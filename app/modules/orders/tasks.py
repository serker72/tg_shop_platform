"""Periodic task ``orders.redeliver`` (task-10 §7 + fix-waves 1-2).

Scans PAID orders whose media delivery never completed (``delivered_at IS NULL``),
older than the grace window (300 s against the UI-delivery race), under the attempt
cap (10), ORDER BY created_at. Per order: resolve Customer/ShopBot FIRST (a skip
never burns an attempt); the attempt counter is incremented atomically
(``UPDATE ... +1 WHERE delivered_at IS NULL RETURNING``) exactly once per pass, at
the first real delivery attempt: the first Telegram send, or the first
``StorageObjectNotFoundError`` (F28 B).

Failure classes (F28 = A+B+C, owner decision 2026-12-18 — REFINES decision B of
task-10):

* transient - retried on the next slot (at-least-once, the whole order is
  resent): ``StorageObjectNotFoundError`` (the object may be restored - scenario
  P.9->M.6; burned as an attempt so the cap of 10 x 5 min and the
  ``OrderRedeliveryAttemptsExhausted`` alert are reached even with zero sends),
  ``TelegramRetryAfter`` above the sleep policy, other ``TelegramAPIError``,
  ``StorageUnavailableError`` (aborts the whole order, burns nothing before the
  first attempt), the pass deadline;
* permanent - the file is skipped for good, never retried: ``TelegramBadRequest``
  (Telegram rejected the file) and any other ``StorageError``.

Outcome of a pass (A + C): ``delivered_at`` and the notice are set ONLY when no
transient failure remains and NOT every file failed permanently with zero sends.
All files permanent + nothing sent -> not delivered, no notice, error log
``order_redelivery_permanent_files_failed``, the order stays in the scan (an
attempt is burned only if a real send was tried - otherwise the anti-starvation
marker is set, PLAN Q5). Partial permanent (>= 1 file sent) -> ``delivered_at``,
the notice "Часть товаров не удалось доставить - обратитесь в поддержку.", the
same error log, and the order is NOT counted by the ``delivered`` metric (manual
delivery per docs/ops/orders-redelivery.md). >= 1 file sent and nothing
permanent -> ``delivered_at`` + "Ваш заказ доставлен.".

Pass budget (fix-2): the actual limiter is the hard wall-clock deadline
(``REDELIVERY_PASS_BUDGET_SECONDS``), checked between orders AND before every
storage.get / Telegram send / RetryAfter sleep inside the file loops; a multi-file
order that crosses the deadline aborts as a transient failure (already-sent files
stay sent). RetryAfter sleeps are additionally bounded by
``REDELIVERY_RETRY_AFTER_MAX_SECONDS`` (mailings policy). Together they keep any
pass under the every(300) scheduler lock TTL of 600 s; the batch size is only a
throughput knob, not a budget proof.

Anti-starvation (fix-2): an order that made no progress (no active Customer/Bot,
or a transient abort before the first send) gets a Redis marker
``order:redeliver:skip:<order_id>`` (SETNX EX 1800). The scan reads a wider window
(``REDELIVERY_SCAN_WINDOW``) by created_at, filters marked orders and processes up
to ``REDELIVERY_BATCH_LIMIT`` unmarked ones - a stuck head never starves the tail.
Redis only (cross-worker); Redis errors fail open to the legacy behaviour.
The in-process ``_FILE_IDS`` cache of the storefront is deliberately NOT reused.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

import structlog
from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram.types import BufferedInputFile
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import Select, select, update

from app.core.i18n import gettext as _
from app.modules.bot_manager.models import Bot as ShopBot
from app.modules.bot_manager.models import Customer
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.catalog.models import ProductItem
from app.modules.orders.models import Order, OrderItem
from app.shared_kernel.domain.storage import (
    StorageError,
    StorageObjectNotFoundError,
    StorageService,
    StorageUnavailableError,
)
from app.shared_kernel.infrastructure.telegram_session import build_bot_session
from app.shared_kernel.presentation.telegram_text import (
    CAPTION_MAX_CHARS as CAPTION_MAX_CHARS,
)
from app.shared_kernel.presentation.telegram_text import (
    truncate_caption as truncate_caption,
)

if TYPE_CHECKING:
    from faststream.rabbit import RabbitBroker
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.core.config import Settings

REDELIVER_TASK: Final = "orders.redeliver"
#: fix-2: throughput knob (orders processed per pass), NOT a budget proof - the
#: hard deadline below is the actual limiter (see the module docstring).
REDELIVERY_BATCH_LIMIT: Final = 6
#: fix-2: wider created_at window read before filtering the Redis skip markers.
REDELIVERY_SCAN_WINDOW: Final = 50
REDELIVERY_MAX_ATTEMPTS: Final = 10
#: Grace window against the race with the in-UI delivery of buy_confirm.
REDELIVERY_GRACE_SECONDS: Final = 300
#: fix-1: RetryAfter above this is a pass failure, never a sleep (mailings policy).
REDELIVERY_RETRY_AFTER_MAX_SECONDS: Final = 30
#: fix-2: hard wall-clock budget of one scan pass, checked between orders AND
#: before every storage.get / Telegram send / sleep inside the file loops; a
#: multi-file order aborts as transient once it crosses the deadline. Keeps any
#: pass under the every(300) scheduler lock TTL (600 s).
REDELIVERY_PASS_BUDGET_SECONDS: Final = 540
#: fix-2: anti-starvation marker of a no-progress order (Redis only, cross-worker).
REDELIVERY_SKIP_MARKER_PREFIX: Final = "order:redeliver:skip:"
REDELIVERY_SKIP_MARKER_TTL_SECONDS: Final = 1800
# W5 п.14: CAPTION_MAX_CHARS / truncate_caption are re-exported from shared_kernel.

_log = structlog.get_logger(__name__)

BotFactory = Callable[[str, str | None], Any]


class _AlreadyDelivered(Exception):
    """The atomic increment found delivered_at set (UI or another replica won)."""


def _default_bot_factory(token: str, proxy_url: str | None) -> Bot:
    return Bot(token, session=build_bot_session(proxy_url))


def redelivery_scan_stmt(now: datetime, limit: int = REDELIVERY_BATCH_LIMIT) -> Select[Any]:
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
        .limit(limit)
    )


async def _mark_skip(redis: Redis | None, order_id: UUID) -> None:
    """fix-2: deprioritize a no-progress order for the marker TTL (fail open)."""
    if redis is None:
        return
    try:
        await redis.set(
            f"{REDELIVERY_SKIP_MARKER_PREFIX}{order_id}",
            "1",
            nx=True,
            ex=REDELIVERY_SKIP_MARKER_TTL_SECONDS,
        )
    except RedisError as error:
        _log.warning(
            "order_redelivery_skip_marker_failed",
            order_id=str(order_id),
            error_type=type(error).__name__,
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


@dataclass(frozen=True, slots=True)
class _SendResult:
    """Outcome of :func:`_send_media` for one order (F28 A+B+C).

    ``sent`` counts the files actually handed to Telegram; ``permanent`` lists
    the keys skipped for good (never retried by this task); ``transient`` is set
    when at least one file has to be retried on the next slot (the whole order
    is resent, at-least-once).
    """

    transient: bool
    permanent: list[str]
    sent: int


async def _send_media(
    bot: Any,
    telegram_user_id: int,
    items: Any,
    storage: StorageService,
    *,
    on_first_attempt: Callable[[], Awaitable[None]],
    deadline: float,
) -> _SendResult:
    """Send the units' media; returns the pass outcome (F28 A+B+C).

    fix-2: the deadline is checked before EVERY storage.get and Telegram send (and
    at every file/attempt loop head); crossing it aborts the order as a transient
    failure - already-sent files stay sent (at-least-once), the attempt is never
    burned beyond the first delivery attempt of the pass. StorageUnavailableError
    aborts the whole order (transient, nothing burned before the first attempt).
    F28 B: StorageObjectNotFoundError is TRANSIENT per file - the object may be
    restored later (P.9->M.6) - and counts as a real delivery attempt (the cap
    and its alert must be reachable without a single send). Permanent per-file
    errors (TelegramBadRequest / any other StorageError) skip the file without a
    retry. RetryAfter sleeps only within the threshold and the pass deadline.
    """
    transient = False
    permanent: list[str] = []
    sent = 0
    for item in items:
        if time.monotonic() >= deadline:
            return _SendResult(True, permanent, sent)
        media = item.media if isinstance(item.media, dict) else {}
        files = media.get("files", [])
        if not isinstance(files, list):
            continue
        for ref in files:
            if time.monotonic() >= deadline:
                return _SendResult(True, permanent, sent)
            if not isinstance(ref, dict):
                continue
            key = ref.get("key")
            if not isinstance(key, str) or not key:
                continue
            kind = ref.get("kind", "photo")
            caption = truncate_caption(item.description) if item.description else None
            for attempt in range(3):
                if time.monotonic() >= deadline:
                    return _SendResult(True, permanent, sent)
                try:
                    data = await storage.get(key)
                except StorageUnavailableError as error:
                    _log.warning(
                        "order_redelivery_storage_unavailable",
                        key=key,
                        error_type=type(error).__name__,
                    )
                    return _SendResult(True, permanent, sent)  # abort, retry next slot
                except StorageObjectNotFoundError as error:
                    # F28 B: a missing object is TRANSIENT (it may be restored,
                    # P.9->M.6) and is a real delivery attempt - burned even
                    # without a send, so the cap and its alert are reachable.
                    await on_first_attempt()
                    _log.warning(
                        "order_redelivery_file_transient",
                        key=key,
                        error_type=type(error).__name__,
                    )
                    transient = True
                    break
                except StorageError as error:
                    _log.warning(
                        "order_redelivery_file_permanent",
                        key=key,
                        error_type=type(error).__name__,
                    )
                    permanent.append(key)
                    break
                if time.monotonic() >= deadline:
                    return _SendResult(True, permanent, sent)
                try:
                    await on_first_attempt()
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
                    sent += 1
                    break
    return _SendResult(transient, permanent, sent)


async def deliver_order(
    session_factory: async_sessionmaker[AsyncSession],
    order_id: UUID,
    *,
    storage: StorageService,
    bot_factory: BotFactory,
    settings: Any = None,
    deadline: float | None = None,
    redis: Redis | None = None,
) -> bool:
    """One redelivery pass for one order; ``True`` only when fully delivered (metric).

    Customer/ShopBot are resolved FIRST - a skip burns no attempt and gets the
    anti-starvation marker. The attempt is incremented atomically exactly once, at
    the first real delivery attempt (first Telegram send, or the first
    ``StorageObjectNotFoundError`` — F28 B).

    F28 = A+B+C (owner decision 2026-12-18, refines decision B of task-10):

    * transient failure left -> ``delivered_at`` stays NULL for the next slot (a
      pass without any delivery attempt also gets the marker); the cap logs
      ``order_redelivery_attempts_exhausted``;
    * F28 A: every file failed permanently and nothing was sent -> NOT delivered,
      no notice, error log ``order_redelivery_permanent_files_failed``; the order
      stays in the scan. PLAN Q5: the pass burns an attempt only if a real send
      was tried (``TelegramBadRequest``); otherwise it gets the skip marker;
    * F28 C: partial permanent (>= 1 file sent) -> ``delivered_at`` + the notice
      "Часть товаров не удалось доставить - обратитесь в поддержку." + the same
      error log, but ``False`` - the ``delivered`` metric does not count it
      (manual delivery per docs/ops/orders-redelivery.md);
    * no permanent failure and >= 1 file sent -> ``delivered_at`` +
      "Ваш заказ доставлен." + ``True`` (an order without any file reference is
      finalized the same way - there is nothing to deliver).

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
        # fix-2: mark it so a stuck head never starves the tail.
        _log.warning("order_redelivery_skipped", order_id=str(order_id))
        await _mark_skip(redis, order_id)
        return False
    attempts: int | None = None

    async def _first_attempt() -> None:
        nonlocal attempts
        if attempts is None:
            value = await _increment_attempt(session_factory, order_id)
            if value is None:
                raise _AlreadyDelivered
            attempts = value

    bot = bot_factory(bot_row.encrypted_token, proxy_url)
    try:
        try:
            result = await _send_media(
                bot,
                customer.telegram_user_id,
                items,
                storage,
                on_first_attempt=_first_attempt,
                deadline=deadline,
            )
        except _AlreadyDelivered:
            return False
        if result.transient:
            _log.warning(
                "order_redelivery_attempt_failed", order_id=str(order_id), attempts=attempts
            )
        elif result.permanent and result.sent == 0:
            # F28 A: every file was skipped for good and nothing reached the
            # client - NOT delivered, no notice; the order stays in the scan.
            _log.error(
                "order_redelivery_permanent_files_failed",
                order_id=str(order_id),
                keys=result.permanent,
                sent=0,
                attempts=attempts,
            )
        else:
            async with session_factory.begin() as session:
                await session.execute(
                    update(Order)
                    .where(Order.id == order_id, Order.delivered_at.is_(None))
                    .values(delivered_at=datetime.now(UTC))
                )
            if result.permanent:
                # F28 C: partial permanent - final for this task (never retried),
                # but the client is told and the ``delivered`` metric skips it.
                _log.error(
                    "order_redelivery_permanent_files_failed",
                    order_id=str(order_id),
                    keys=result.permanent,
                    sent=result.sent,
                    attempts=attempts,
                )
                notice = _("Часть товаров не удалось доставить — обратитесь в поддержку.")
                counted = False
            else:
                notice = _("Ваш заказ доставлен.")
                counted = True
            try:
                await bot.send_message(customer.telegram_user_id, notice)
            except TelegramAPIError as error:
                # the goods are delivered; the notice is best effort - but visible
                _log.warning(
                    "order_redelivery_notice_failed",
                    order_id=str(order_id),
                    error_type=type(error).__name__,
                )
            return counted
        if attempts is None:
            # fix-2 / PLAN Q5: the pass made no real delivery attempt, so it burns
            # nothing - deprioritize it exactly like a skip so the tail keeps moving.
            await _mark_skip(redis, order_id)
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
    redis: Redis | None = None,
) -> int:
    """One scan pass over undelivered PAID orders; returns the delivered count.

    fix-2: reads a wider created_at window, filters the Redis skip markers and
    processes up to ``settings.orders.redelivery_batch_limit`` unmarked orders
    (anti-starvation). W5 п.16б: the batch size is an env knob
    (ORDERS_REDELIVERY_BATCH_LIMIT); without settings the constant default applies.
    """
    factory = bot_factory or _default_bot_factory
    batch_limit = (
        settings.orders.redelivery_batch_limit if settings is not None else REDELIVERY_BATCH_LIMIT
    )
    now = datetime.now(UTC)
    deadline = time.monotonic() + REDELIVERY_PASS_BUDGET_SECONDS
    async with session_factory() as session:
        candidates = list(
            (await session.scalars(redelivery_scan_stmt(now, limit=REDELIVERY_SCAN_WINDOW))).all()
        )
    orders: list[Order] = []
    for candidate in candidates:
        if len(orders) >= batch_limit:
            break
        if redis is not None:
            try:
                if await redis.exists(f"{REDELIVERY_SKIP_MARKER_PREFIX}{candidate.id}"):
                    continue
            except RedisError as error:
                _log.warning(
                    "order_redelivery_skip_marker_failed",
                    order_id=str(candidate.id),
                    error_type=type(error).__name__,
                )
        orders.append(candidate)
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
                redis=redis,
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
    redis: Redis,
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
            delivered = await redeliver_orders(
                session_factory, storage=storage, settings=settings, redis=redis
            )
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
