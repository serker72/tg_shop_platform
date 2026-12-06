"""Periodic task ``orders.redeliver`` (task-10 §7).

Scans PAID orders whose media delivery never completed (``delivered_at IS NULL``),
older than the grace window (300 s against the UI-delivery race), under the attempt
cap (10), batched LIMIT 100 ORDER BY created_at. Each pass: +1 attempt, load the
OrderItems media, send through the shop's client bot (pattern of the billing
``_notify_customer``); success marks ``delivered_at`` and notifies the customer.
At-least-once: a rare duplicate send is accepted; the in-process ``_FILE_IDS``
cache of the storefront is deliberately NOT reused (cross-worker state rule).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

import structlog
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.types import BufferedInputFile
from sqlalchemy import Select, select, update

from app.core.i18n import gettext as _
from app.modules.bot_manager.models import Bot as ShopBot
from app.modules.bot_manager.models import Customer
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.catalog.models import ProductItem
from app.modules.orders.models import Order, OrderItem
from app.shared_kernel.domain.storage import StorageError, StorageService
from app.shared_kernel.infrastructure.telegram_session import build_bot_session

if TYPE_CHECKING:
    from faststream.rabbit import RabbitBroker
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.core.config import Settings

REDELIVER_TASK: Final = "orders.redeliver"
REDELIVERY_BATCH_LIMIT: Final = 100
REDELIVERY_MAX_ATTEMPTS: Final = 10
#: Grace window against the race with the in-UI delivery of buy_confirm.
REDELIVERY_GRACE_SECONDS: Final = 300
CAPTION_MAX_CHARS: Final = 1024

_log = structlog.get_logger(__name__)

BotFactory = Callable[[str, str | None], Any]


def _default_bot_factory(token: str, proxy_url: str | None) -> Bot:
    return Bot(token, session=build_bot_session(proxy_url))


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


async def _send_media(bot: Any, telegram_user_id: int, items: Any, storage: StorageService) -> bool:
    """Send every unit's media files; fresh bytes each time (no file_id cache)."""
    all_ok = True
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
            caption = item.description or None
            if caption and len(caption) > CAPTION_MAX_CHARS:
                caption = caption[: CAPTION_MAX_CHARS - 1] + "…"
            delivered = False
            for attempt in range(3):
                try:
                    payload = BufferedInputFile(
                        await storage.get(key), filename=key.rsplit("/", 1)[-1]
                    )
                    if kind == "video":
                        await bot.send_video(telegram_user_id, payload, caption=caption)
                    else:
                        await bot.send_photo(telegram_user_id, payload, caption=caption)
                except TelegramRetryAfter as error:
                    if attempt < 2:
                        await asyncio.sleep(error.retry_after)
                        continue
                    _log.warning(
                        "order_redelivery_media_failed",
                        key=key,
                        error_type=type(error).__name__,
                    )
                    break
                except (StorageError, TelegramAPIError) as error:
                    _log.warning(
                        "order_redelivery_media_failed",
                        key=key,
                        error_type=type(error).__name__,
                    )
                    break
                else:
                    delivered = True
                    break
            if not delivered:
                all_ok = False
    return all_ok


async def deliver_order(
    session_factory: async_sessionmaker[AsyncSession],
    order_id: UUID,
    *,
    storage: StorageService,
    bot_factory: BotFactory,
    settings: Any = None,
) -> bool:
    """One redelivery attempt; ``True`` when the order is (now) delivered.

    +1 attempt is committed BEFORE the send (at-least-once); success sets
    ``delivered_at`` in a short tx and sends a best-effort notice. A failure logs
    a warning; reaching the cap logs an error with the order_id (the row then
    drops out of the scan).
    """
    async with session_factory.begin() as session:
        order = await session.scalar(
            select(Order).where(Order.id == order_id, Order.delivered_at.is_(None))
        )
        if order is None:
            return True  # already delivered by the UI or another replica
        order.delivery_attempts += 1
        attempts = order.delivery_attempts
        tenant_id, customer_id = order.tenant_id, order.customer_id
    async with session_factory() as session:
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
        _log.warning("order_redelivery_skipped", order_id=str(order_id), attempts=attempts)
        if attempts >= REDELIVERY_MAX_ATTEMPTS:
            _log.error("order_redelivery_attempts_exhausted", order_id=str(order_id))
        return False
    bot = bot_factory(bot_row.encrypted_token, proxy_url)
    try:
        ok = await _send_media(bot, customer.telegram_user_id, items, storage)
        if ok:
            async with session_factory.begin() as session:
                await session.execute(
                    update(Order)
                    .where(Order.id == order_id, Order.delivered_at.is_(None))
                    .values(delivered_at=datetime.now(UTC))
                )
            try:
                await bot.send_message(customer.telegram_user_id, _("Ваш заказ доставлен."))
            except TelegramAPIError:
                pass  # the goods are delivered; the notice is best effort
        else:
            _log.warning(
                "order_redelivery_attempt_failed", order_id=str(order_id), attempts=attempts
            )
            if attempts >= REDELIVERY_MAX_ATTEMPTS:
                _log.error("order_redelivery_attempts_exhausted", order_id=str(order_id))
        return ok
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
    async with session_factory() as session:
        orders = list((await session.scalars(redelivery_scan_stmt(now))).all())
    delivered = 0
    for order in orders:
        try:
            if await deliver_order(
                session_factory,
                order.id,
                storage=storage,
                bot_factory=factory,
                settings=settings,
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
