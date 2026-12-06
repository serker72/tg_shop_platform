"""Periodic task ``orders.redeliver`` (task-10 §7 + fix-wave 1).

Scans PAID orders whose media delivery never completed (``delivered_at IS NULL``),
older than the grace window (300 s against the UI-delivery race), under the attempt
cap (10), batched ORDER BY created_at. Per order: resolve Customer/ShopBot FIRST
(a skip never burns an attempt); the attempt counter is incremented atomically
(``UPDATE ... +1 WHERE delivered_at IS NULL RETURNING``) exactly once per pass, at
the first actual Telegram send. Permanent per-file failures (missing object,
TelegramBadRequest) skip the file; when no transient failure remains the order is
marked delivered with a final error log (it never reaches the cap). Transient
failures retry on the next slot (at-least-once, the whole order is resent).
RetryAfter is slept only up to REDELIVERY_RETRY_AFTER_MAX_SECONDS (mailings
policy); the batch/threshold pair plus the pass budget keep the worst pass under
the every(300) scheduler lock TTL of 600 s. The in-process ``_FILE_IDS`` cache of
the storefront is deliberately NOT reused (cross-worker state rule).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

import structlog
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile
from sqlalchemy import Select, select, update

from app.core.i18n import gettext as _
from app.modules.bot_manager.models import Bot as ShopBot
from app.modules.bot_manager.models import Customer
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.catalog.models import ProductItem
from app.modules.orders.models import Order, OrderItem
from app.shared_kernel.domain.storage import StorageError, StorageService, StorageUnavailableError
from app.shared_kernel.infrastructure.telegram_session import build_bot_session

if TYPE_CHECKING:
    from faststream.rabbit import RabbitBroker
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.core.config import Settings

REDELIVER_TASK: Final = "orders.redeliver"
#: fix-1: worst pass = batch x 3 RetryAfter attempts x threshold = 6*3*30 = 540 s,
#: under the every(300) lock TTL (600 s); the pass budget bounds multi-file orders too.
REDELIVERY_BATCH_LIMIT: Final = 6
REDELIVERY_MAX_ATTEMPTS: Final = 10
#: Grace window against the race with the in-UI delivery of buy_confirm.
REDELIVERY_GRACE_SECONDS: Final = 300
#: fix-1: RetryAfter above this is a pass failure, never a sleep (mailings policy).
REDELIVERY_RETRY_AFTER_MAX_SECONDS: Final = 30
#: fix-1: hard wall-clock budget of one scan pass (deadline checks between orders
#: and before every sleep) - keeps any pass under the 600 s scheduler lock TTL.
REDELIVERY_PASS_BUDGET_SECONDS: Final = 540
#: Telegram caption limit is 1024 UTF-16 code units (not Python characters).
CAPTION_MAX_CHARS: Final = 1024

_log = structlog.get_logger(__name__)

BotFactory = Callable[[str, str | None], Any]


class _AlreadyDelivered(Exception):
    """The atomic increment found delivered_at set (UI or another replica won)."""


def _default_bot_factory(token: str, proxy_url: str | None) -> Bot:
    return Bot(token, session=build_bot_session(proxy_url))


def truncate_caption(text: str, limit: int = CAPTION_MAX_CHARS) -> str:
    """Cut to ``limit`` UTF-16 code units + ellipsis; never split a surrogate pair."""
    if len(text.encode("utf-16-le")) // 2 <= limit:
        return text
    cut = text.encode("utf-16-le")[: (limit - 1) * 2].decode("utf-16-le", errors="ignore")
    return cut + "…"


def redelivery_scan_stmt(now: datetime) -> Select[Any]:
    """The scan statement (unit-tested): PAID, undelivered, under cap, past grace."""
    return (
        select(Order)
        .where(
            Order.status == "PAID",
            Order.delivered_at.is_(None),
            Order.delivery_attempts < REDELIVERY_MAX_ATTEMPTS,
            Order.created_at < now - timedelta(seconds=REDELIVERY_GRACE_SECONDS),
        )
        .order_by(Order.created_at.asc())
        .limit(REDELIVERY_BATCH_LIMIT)
    )


async def _increment_attempt(
    session_factory: async_sessionmaker[AsyncSession], order_id: UUID
) -> int | None:
    """Atomic +1 (no ORM read-modify-write); ``None`` when already delivered."""
    async with session_factory.begin() as session:
        return (
            await session.execute(
                update(Order)
                .where(Order.id == order_id, Order.delivered_at.is_(None))
                .values(delivery_attempts=Order.delivery_attempts + 1)
                .returning(Order.delivery_attempts)
            )
        ).scalar_one_or_none()


async def _send_media(
    bot: Any,
    telegram_user_id: int,
    items: Any,
    storage: StorageService,
    *,
    on_first_send: Callable[[], Awaitable[None]],
    deadline: float,
) -> tuple[bool, list[str]]:
    """Send the units' media; returns (transient_failed, permanent_failed_keys).

    StorageUnavailableError aborts the whole order for this pass (transient, no
    increment when it happens before the first send). Permanent per-file errors
    (StorageObjectNotFoundError / TelegramBadRequest) skip the file without a
    retry. RetryAfter sleeps only within the threshold and the pass deadline.
    """
    transient = False
    permanent: list[str] = []
    for item in items:
        media = item.media if isinstance(item.media, dict) else {}
        files = media.get("files", [])
        if not isinstance(files, list):
            continue
        for ref in files:
            if not isinstance(ref, dict):
                continue
            key = ref.get("key")
            if not isinstance(key, str) or not key:
                continue
            kind = ref.get("kind", "photo")
            caption = truncate_caption(item.description) if item.description else None
            for attempt in range(3):
                try:
                    data = await storage.get(key)
                except StorageUnavailableError as error:
                    _log.warning(
                        "order_redelivery_storage_unavailable",
                        key=key,
                        error_type=type(error).__name__,
                    )
                    return True, permanent  # abort the order, retry next slot
                except StorageError as error:
                    _log.warning(
                        "order_redelivery_file_permanent",
                        key=key,
                        error_type=type(error).__name__,
                    )
                    permanent.append(key)
                    break
                try:
                    await on_first_send()
                    payload = BufferedInputFile(data, filename=key.rsplit("/", 1)[-1])
                    if kind == "video":
                        await bot.send_video(telegram_user_id, payload, caption=caption)
                    else:
                        await bot.send_photo(telegram_user_id, payload, caption=caption)
                except TelegramRetryAfter as error:
                    if (
                        attempt < 2
                        and error.retry_after <= REDELIVERY_RETRY_AFTER_MAX_SECONDS
                        and time.monotonic() + error.retry_after <= deadline
                    ):
                        await asyncio.sleep(error.retry_after)
                        continue
                    _log.warning(
                        "order_redelivery_file_transient",
                        key=key,
                        error_type=type(error).__name__,
                        retry_after=error.retry_after,
                    )
                    transient = True
                    break
                except TelegramBadRequest as error:
                    _log.warning(
                        "order_redelivery_file_permanent",
                        key=key,
                        error_type=type(error).__name__,
                    )
                    permanent.append(key)
                    break
                except TelegramAPIError as error:
                    _log.warning(
                        "order_redelivery_file_transient",
                        key=key,
                        error_type=type(error).__name__,
                    )
                    transient = True
                    break
                else:
                    break
    return transient, permanent


async def deliver_order(
    session_factory: async_sessionmaker[AsyncSession],
    order_id: UUID,
    *,
    storage: StorageService,
    bot_factory: BotFactory,
    settings: Any = None,
    deadline: float | None = None,
) -> bool:
    """One redelivery pass for one order; ``True`` only when it gets delivered.

    Customer/ShopBot are resolved FIRST - a skip burns no attempt. The attempt is
    incremented atomically exactly once, at the first actual Telegram send. No
    transient failure left -> delivered_at (+ final error log for permanently
    broken files); a transient failure keeps delivered_at NULL for the next slot.
    Already-delivered rows return ``False`` (the done-metric is not inflated).
    """
    if deadline is None:
        deadline = time.monotonic() + REDELIVERY_PASS_BUDGET_SECONDS
    async with session_factory() as session:
        order = await session.scalar(
            select(Order).where(Order.id == order_id, Order.delivered_at.is_(None))
        )
        if order is None:
            return False  # already delivered by the UI or another replica
        tenant_id, customer_id = order.tenant_id, order.customer_id
        customer = await session.scalar(select(Customer).where(Customer.id == customer_id))
        bot_row = await session.scalar(
            select(ShopBot)
            .where(
                ShopBot.tenant_id == tenant_id,
                ShopBot.is_active.is_(True),
                ShopBot.is_deleted.is_(False),
            )
            .order_by(ShopBot.created_at.asc())
            .limit(1)
        )
        proxy_url: str | None = None
        if (
            bot_row is not None
            and settings is not None
            and settings.proxy.tenants_use_proxy
            and bot_row.proxy_id is not None
        ):
            proxy = await ProxyRepository(session).get(bot_row.proxy_id)
            proxy_url = proxy.url if proxy is not None else None
        items = (
            await session.scalars(
                select(ProductItem)
                .join(OrderItem, OrderItem.product_item_id == ProductItem.id)
                .where(OrderItem.order_id == order_id)
            )
        ).all()
    if customer is None or bot_row is None:
        # fix-1: a skip (no customer / no active bot) never burns an attempt.
        _log.warning("order_redelivery_skipped", order_id=str(order_id))
        return False
    attempts: int | None = None

    async def _first_send() -> None:
        nonlocal attempts
        if attempts is None:
            value = await _increment_attempt(session_factory, order_id)
            if value is None:
                raise _AlreadyDelivered
            attempts = value

    bot = bot_factory(bot_row.encrypted_token, proxy_url)
    try:
        try:
            transient, permanent = await _send_media(
                bot,
                customer.telegram_user_id,
                items,
                storage,
                on_first_send=_first_send,
                deadline=deadline,
            )
        except _AlreadyDelivered:
            return False
        if not transient:
            async with session_factory.begin() as session:
                await session.execute(
                    update(Order)
                    .where(Order.id == order_id, Order.delivered_at.is_(None))
                    .values(delivered_at=datetime.now(UTC))
                )
            if permanent:
                # fix-1: permanently broken files never drive the order to the cap.
                _log.error(
                    "order_redelivery_permanent_files_failed",
                    order_id=str(order_id),
                    keys=permanent,
                )
            try:
                await bot.send_message(customer.telegram_user_id, _("Ваш заказ доставлен."))
            except TelegramAPIError:
                pass  # the goods are delivered; the notice is best effort
            return True
        _log.warning("order_redelivery_attempt_failed", order_id=str(order_id), attempts=attempts)
        if attempts is not None and attempts >= REDELIVERY_MAX_ATTEMPTS:
            _log.error("order_redelivery_attempts_exhausted", order_id=str(order_id))
        return False
    finally:
        session_obj = getattr(bot, "session", None)
        if session_obj is not None:
            await session_obj.close()


async def redeliver_orders(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    storage: StorageService,
    settings: Any = None,
    bot_factory: BotFactory | None = None,
) -> int:
    """One scan pass over undelivered PAID orders; returns the delivered count."""
    factory = bot_factory or _default_bot_factory
    now = datetime.now(UTC)
    deadline = time.monotonic() + REDELIVERY_PASS_BUDGET_SECONDS
    async with session_factory() as session:
        orders = list((await session.scalars(redelivery_scan_stmt(now))).all())
    delivered = 0
    for order in orders:
        if time.monotonic() >= deadline:
            _log.warning("order_redelivery_pass_budget_exhausted", remaining=len(orders))
            break
        try:
            if await deliver_order(
                session_factory,
                order.id,
                storage=storage,
                bot_factory=factory,
                settings=settings,
                deadline=deadline,
            ):
                delivered += 1
        except Exception:
            _log.exception("order_redelivery_failed", order_id=str(order.id))
    return delivered


def register_orders_tasks(
    registry: Any,
    broker: RabbitBroker,
    *,
    settings: Settings,
    session_factory: async_sessionmaker[AsyncSession],
    storage: StorageService,
) -> Any:
    """Register ``orders.redeliver`` (Schedule.every) + competing-consumer subscriber.

    Pattern of ``register_billing_tasks``: NOT gated by bot_runtime, no new
    relay queue; the scheduler lock dedupes the slot across replicas.
    """
    from faststream import AckPolicy
    from faststream.rabbit import RabbitQueue

    from app.core.scheduler import Schedule, ScheduledTask, task_queue

    task = registry.register(
        ScheduledTask(
            name=REDELIVER_TASK,
            schedule=Schedule.every(settings.orders.redelivery_poll_seconds),
            queue=task_queue(REDELIVER_TASK),
            catch_up=False,
        )
    )

    async def handle_redeliver(body: dict[str, Any]) -> None:
        try:
            delivered = await redeliver_orders(session_factory, storage=storage, settings=settings)
        except Exception:
            # REJECT_ON_ERROR: no redelivery loop; the next slot repeats the
            # idempotent scan (delivered_at guards the double send).
            _log.exception(
                "scheduled_task_failed",
                task=REDELIVER_TASK,
                scheduled_at=body.get("scheduled_at"),
            )
            raise
        _log.info(
            "scheduled_task_done",
            task=REDELIVER_TASK,
            scheduled_at=body.get("scheduled_at"),
            delivered=delivered,
        )

    broker.subscriber(RabbitQueue(task.queue, durable=True), ack_policy=AckPolicy.REJECT_ON_ERROR)(
        handle_redeliver
    )
    return task
