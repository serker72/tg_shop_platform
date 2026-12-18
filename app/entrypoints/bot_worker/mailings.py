"""``bot.mailings`` consumer: durable shared queue, competing consumers (task 13b).

R2-a: a mailing is taken with a conditional DB claim (QUEUED, or RUNNING with an expired
``claimed_at``); the claim is heartbeated every batch and released on a bounded requeue.
Recipients are the PENDING delivery rows frozen at launch (R4-a), iterated in keyset
batches with short transactions (F9) - no DB transaction is held across a network send.
Transient failures (network / Telegram server / storage / Redis / DB) use a bounded
requeue (attempt counter in headers, cap 3); after the cap the remaining PENDING rows and
the mailing become FAILED and the creator is notified. An ambiguous outcome is never SENT.

Catalog buttons (task-10, F19 R29) are delivered with the mailing-only ``sf:mc:``/``sf:ms:``/
``sf:mp:`` callbacks: the client bot renders them as a NEW message, the mailing itself is
never edited. Templates deleted before launch stay in the snapshot as ``dropped`` tombstones
(F19 R28): never delivered, reported to the creator as «Пропущено удалённых кнопок».
"""

from __future__ import annotations

import asyncio
import gettext as gettext_module
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, Protocol, cast
from uuid import UUID, uuid4

import structlog
from aiogram import Bot
from aiogram.exceptions import (
    RestartingTelegram,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message
from faststream import AckPolicy
from faststream.exceptions import NackMessage, RejectMessage
from faststream.rabbit import RabbitBroker, RabbitMessage, RabbitQueue
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.i18n import DEFAULT_LOCALE, I18N_DOMAIN, LOCALES_DIR
from app.entrypoints.bot_worker.rate_limit import MailingRateLimiter as MailingRateLimiter
from app.modules.bot_manager.models import Bot as ShopBot
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.iam.models import TenantSettings, User
from app.modules.mailings.metrics import MailingsMetrics
from app.modules.mailings.models import (
    DELIVERY_STATUS_BLOCKED,
    DELIVERY_STATUS_FAILED,
    DELIVERY_STATUS_SENT,
    MAILING_STATUS_COMPLETED,
    MAILING_STATUS_FAILED,
    Mailing,
)
from app.modules.mailings.publisher import MAILING_QUEUE
from app.modules.mailings.repository import MailingRepository
from app.modules.mailings.service import (
    catalog_button_target_exists,
    dropped_button_count,
    is_dropped_button,
)
from app.shared_kernel.domain.storage import StorageService, StorageUnavailableError
from app.shared_kernel.infrastructure.telegram_session import build_bot_session
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    tenant_log_idempotency_key,
)

MAILING_DLQ: Final = "bot.mailings.dlq"
MAILING_QUEUE_ARGUMENTS: Final[dict[str, Any]] = {
    "x-dead-letter-exchange": "",
    "x-dead-letter-routing-key": MAILING_DLQ,
}
#: R2-a: claim TTL and bounded transient requeue policy.
CLAIM_TTL_SECONDS: Final = 120
TRANSIENT_MAX_ATTEMPTS: Final = 3
RETRY_AFTER_MAX_ATTEMPTS: Final = 3
ATTEMPT_HEADER: Final = "x-mailing-attempt"
#: F1: a RetryAfter at/above this margin would outlive the claim TTL -> defer via requeue
#: instead of sleeping inside the batch (which would let a second replica take over).
RETRY_AFTER_REQUEUE_THRESHOLD: Final = CLAIM_TTL_SECONDS - 20


class _RetryAfterTooLong(Exception):
    """F1: retry_after exceeds the claim TTL margin; handled by the bounded requeue."""


#: Transient infrastructure failures eligible for a bounded requeue (never SENT).
TRANSIENT_ERRORS: Final = (
    TelegramNetworkError,
    TelegramServerError,
    RestartingTelegram,
    TimeoutError,
    OSError,
    StorageUnavailableError,
    RedisError,
    SQLAlchemyError,
    _RetryAfterTooLong,
)
#: R1-a: only these confirmed texts deactivate the customer; other 403 -> FAILED.
_BLOCK_CONFIRMATIONS: Final = ("bot was blocked by the user", "user is deactivated")
_log = structlog.get_logger(__name__)


class _Customer(Protocol):
    @property
    def id(self) -> UUID: ...
    @property
    def telegram_user_id(self) -> int: ...


#: Per-bot sliding-window limiter of the delivery (R2-a) lives in ``rate_limit.py`` since
#: tenant-log-streams W3 (``tokens`` for albums); the mailings behaviour is unchanged.

#: task-10 p.2 + F19 R29: mailing-only ``sf:m*`` callbacks (<= 64 bytes). The storefront
#: prefixes ``sf:c:``/``sf:sub:`` are NOT used: they edit the clicked message in place and
#: would overwrite the mailing; ``sf:mp:`` already was mailing-only (task-10). The list
#: entries carry the page marker ``:0`` (first page, clamped to 1 by the service): a
#: rendered storefront screen always has pages >= 1, so the client bot can tell the
#: mailing button press from pagination / F7 re-entry on the entry screen.
_CATALOG_CALLBACKS: Final[dict[str, str]] = {
    "category": "sf:mc:{hex}:0",
    "subcategory": "sf:ms:{hex}:0",
    "product": "sf:mp:{hex}",
}


async def mailing_keyboard(
    snapshot: Sequence[dict[str, Any]],
    *,
    target_exists: Callable[[str, str], Awaitable[bool]] | None = None,
    mailing_id: UUID | None = None,
) -> tuple[InlineKeyboardMarkup | None, int]:
    """Delivery keyboard from the snapshot; returns (markup, skipped_invalid_count).

    ``link`` stays a URL button; catalog types become ``sf:mc:``/``sf:ms:``/``sf:mp:``
    callbacks after a live tenant-scoped revalidation (task-10 p.2/p.4). An invalid
    catalog target is skipped with a warning - the mailing never fails; ``contest`` stays
    a IV stub dropped silently as before. Launch-time tombstones (template deleted, F19
    R28) are never delivered and are not counted as invalid. Every callback_data is
    <= 64 bytes by construction.
    """
    rows: list[list[InlineKeyboardButton]] = []
    skipped = 0
    for entry in snapshot:
        if is_dropped_button(entry):
            continue
        button_type = str(entry.get("button_type", ""))
        if button_type == "link":
            rows.append([InlineKeyboardButton(text=entry["label"], url=entry["target_value"])])
            continue
        template = _CATALOG_CALLBACKS.get(button_type)
        if template is None:
            continue
        target = str(entry.get("target_value", ""))
        try:
            target_hex = UUID(target).hex
        except ValueError:
            target_hex = ""
        valid = (
            bool(target_hex)
            and target_exists is not None
            and await target_exists(button_type, target)
        )
        if not valid:
            skipped += 1
            _log.warning(
                "mailing_button_skipped",
                mailing_id=str(mailing_id) if mailing_id is not None else None,
                button_type=button_type,
                target_value=target,
            )
            continue
        rows.append(
            [
                InlineKeyboardButton(
                    text=entry["label"], callback_data=template.format(hex=target_hex)
                )
            ]
        )
    return (InlineKeyboardMarkup(inline_keyboard=rows) if rows else None), skipped


def _extract_file_id(message: Message, media_type: str) -> str | None:
    match media_type:
        case "photo":
            return message.photo[-1].file_id if message.photo else None
        case "video":
            return message.video.file_id if message.video else None
        case "animation":
            return message.animation.file_id if message.animation else None
        case "document":
            return message.document.file_id if message.document else None
    return None


BotFactory = Callable[[str, str | None], Any]
#: (settings, creator_tg_id, mailing, locale, skipped_buttons, dropped_buttons) -
#: skipped_buttons by task-10 p.4, dropped_buttons by F19 R28.
ReportSender = Callable[..., Awaitable[None]]


def _default_bot_factory(token: str, proxy_url: str | None) -> Bot:
    return Bot(token, session=build_bot_session(proxy_url))


async def send_to_customer(
    bot: Any,
    customer: _Customer,
    *,
    delivery_id: UUID,
    mailing_id: UUID,
    telegram_bot_id: int,
    text: str,
    media_type: str,
    media_bytes: bytes | None,
    media_filename: str,
    file_id: str | None,
    keyboard: InlineKeyboardMarkup | None,
    limiter: MailingRateLimiter,
    repo: MailingRepository,
    session: AsyncSession,
    owner: UUID,
    metrics: MailingsMetrics | None = None,
) -> str | None:
    """Settle one PENDING delivery; return the shop-bot ``file_id`` for the batch cache.

    RetryAfter - pause and retry up to a cap, then FAILED (F11). Forbidden - BLOCKED +
    deactivation only for confirmed texts (R1-a), other 403 -> FAILED. Other BadRequest ->
    FAILED. Transient network/server errors propagate (bounded requeue), never SENT.
    Unauthorized is fatal and re-raised. Each settle is its own short transaction (F9).
    """
    for attempt in range(RETRY_AFTER_MAX_ATTEMPTS):
        await limiter.acquire(telegram_bot_id)
        try:
            if media_type == "text":
                await bot.send_message(customer.telegram_user_id, text, reply_markup=keyboard)
                new_file_id = None
            else:
                payload: Any = (
                    file_id
                    if file_id is not None
                    else BufferedInputFile(media_bytes or b"", filename=media_filename)
                )
                sent: Message = await getattr(bot, f"send_{media_type}")(
                    customer.telegram_user_id, payload, caption=text, reply_markup=keyboard
                )
                new_file_id = _extract_file_id(sent, media_type)
        except TelegramRetryAfter as exc:
            _log.info("mailing_retry_after", mailing_id=str(mailing_id), seconds=exc.retry_after)
            if attempt + 1 >= RETRY_AFTER_MAX_ATTEMPTS:
                await repo.settle_delivery(
                    delivery_id, DELIVERY_STATUS_FAILED, error_message="retry_after_exhausted"
                )
                await session.commit()
                if metrics:
                    metrics.send_error("retry_after_exhausted")
                return None
            if exc.retry_after >= RETRY_AFTER_REQUEUE_THRESHOLD:
                # F1: sleeping this long would expire the claim; defer to a bounded requeue.
                raise _RetryAfterTooLong(str(exc.retry_after)) from exc
            await asyncio.sleep(exc.retry_after)
            # W2: refresh the claim after every sleep so sleep+send never outlives the TTL.
            await repo.heartbeat(mailing_id, owner)
            await session.commit()
            continue
        except TelegramUnauthorizedError:
            raise
        except TelegramForbiddenError as exc:
            confirmed = any(text in str(exc.message).lower() for text in _BLOCK_CONFIRMATIONS)
            if confirmed:
                await repo.settle_delivery(
                    delivery_id, DELIVERY_STATUS_BLOCKED, error_message="bot blocked"
                )
                await repo.deactivate_customer(customer.id)
                if metrics:
                    metrics.send_error("blocked")
            else:
                await repo.settle_delivery(
                    delivery_id, DELIVERY_STATUS_FAILED, error_message=str(exc)[:500]
                )
                if metrics:
                    metrics.send_error("forbidden_other")
            await session.commit()
            return None
        except TelegramBadRequest as exc:
            await repo.settle_delivery(
                delivery_id, DELIVERY_STATUS_FAILED, error_message=str(exc)[:500]
            )
            await session.commit()
            if metrics:
                metrics.send_error("bad_request")
            return None
        await repo.settle_delivery(delivery_id, DELIVERY_STATUS_SENT, sent_at=datetime.now(UTC))
        await session.commit()
        return new_file_id
    return None


def _report_text(
    translation: gettext_module.NullTranslations,
    mailing: Mailing,
    *,
    skipped_buttons: int = 0,
    dropped_buttons: int = 0,
) -> str:
    """Creator report: counters + optional lines for dropped (launch, F19) and invalid
    (delivery, task-10) buttons - both lines only when the counter is non-zero."""
    text = translation.gettext(
        "Рассылка завершена ({status}): отправлено {sent}, заблокировано {blocked}, "
        "ошибок {failed} из {total}."
    ).format(
        status=mailing.status,
        sent=mailing.sent_count,
        blocked=mailing.blocked_count,
        failed=mailing.failed_count,
        total=mailing.total_recipients,
    )
    if dropped_buttons:
        text += " " + translation.gettext("Пропущено удалённых кнопок: {count}.").format(
            count=dropped_buttons
        )
    if skipped_buttons:
        text += " " + translation.gettext("Пропущено невалидных кнопок: {count}.").format(
            count=skipped_buttons
        )
    return text


async def _send_report(
    settings: Settings,
    telegram_user_id: int,
    mailing: Mailing,
    locale: str,
    skipped_buttons: int = 0,
    dropped_buttons: int = 0,
) -> None:
    """T4-a / R6-a: direct send via a dedicated Master Bot session, creator locale."""
    token = settings.telegram.master_bot_token
    if token is None:
        _log.warning("mailing_report_skipped", reason="master_bot_token_unset")
        return
    proxy = settings.proxy
    proxy_url = (
        proxy.master_bot_proxy_url.get_secret_value()
        if proxy.master_bot_use_proxy and proxy.master_bot_proxy_url is not None
        else None
    )
    translation = gettext_module.translation(
        I18N_DOMAIN, str(LOCALES_DIR), languages=[locale, DEFAULT_LOCALE], fallback=True
    )
    text = _report_text(
        translation, mailing, skipped_buttons=skipped_buttons, dropped_buttons=dropped_buttons
    )
    bot = Bot(token.get_secret_value(), session=build_bot_session(proxy_url))
    try:
        await bot.send_message(telegram_user_id, text)
    finally:
        await bot.session.close()


async def _notify_creator(
    session: AsyncSession,
    mailing: Mailing,
    *,
    settings: Settings,
    report_sender: ReportSender | None,
    skipped_buttons: int = 0,
    dropped_buttons: int | None = None,
) -> None:
    """Creator report (COMPLETED and FAILED alike); ``dropped_buttons`` defaults to the
    launch-time tombstones of the snapshot (F19 R28) - derived here, in one place."""
    if dropped_buttons is None:
        dropped_buttons = dropped_button_count(mailing.buttons_snapshot)
    row = (
        await session.execute(
            select(User.telegram_user_id, TenantSettings.default_language_code)
            .outerjoin(TenantSettings, TenantSettings.tenant_id == mailing.tenant_id)
            .where(User.id == mailing.created_by)
        )
    ).first()
    if row is None:
        return
    creator_tg_id, locale = row[0], row[1] or DEFAULT_LOCALE
    try:
        await (report_sender or _send_report)(
            settings, creator_tg_id, mailing, locale, skipped_buttons, dropped_buttons
        )
    except Exception as exc:
        _log.warning("mailing_report_failed", mailing_id=str(mailing.id), error=type(exc).__name__)


async def process_mailing(
    session: AsyncSession,
    mailing_id: UUID,
    *,
    settings: Settings,
    storage: StorageService,
    limiter: MailingRateLimiter,
    bot_factory: BotFactory = _default_bot_factory,
    report_sender: ReportSender | None = None,
    metrics: MailingsMetrics | None = None,
    owner: UUID | None = None,
    tenant_log: TenantLogPublisher | None = None,
) -> str:
    """Claim -> PENDING batches -> COMPLETED/FAILED + report. Returns the terminal result.

    ``skipped`` means the mailing was not claimable (terminal, DRAFT, or a live claim of
    another replica) - a no-op ack. Transient infrastructure errors propagate to the
    caller's bounded-requeue policy; an ambiguous send is never marked SENT.
    """
    repo = MailingRepository(session)
    owner = owner if owner is not None else uuid4()
    mailing = await repo.claim(mailing_id, ttl_seconds=CLAIM_TTL_SECONDS, owner=owner)
    await session.commit()
    if mailing is None:
        _log.info("mailing_claim_skipped", mailing_id=str(mailing_id))
        return "skipped"
    bot_row = (
        await session.scalars(select(ShopBot).where(ShopBot.id == mailing.bot_id))
    ).one_or_none()
    if bot_row is None or bot_row.is_deleted:
        await repo.fail_remaining_pending(mailing.id, "bot_unavailable", owner=owner)
        counts, updated = await repo.finish(mailing.id, MAILING_STATUS_FAILED, owner=owner)
        await _publish_finished(
            tenant_log, session, mailing, MAILING_STATUS_FAILED, counts, updated
        )
        await session.commit()
        if not updated:  # W1: lost the claim -> no duplicate report/metric
            return "skipped"
        if metrics:
            metrics.finished(MAILING_STATUS_FAILED)
        _apply_counts(mailing, MAILING_STATUS_FAILED, counts)
        await _notify_creator(session, mailing, settings=settings, report_sender=report_sender)
        return MAILING_STATUS_FAILED
    proxy_url: str | None = None
    if settings.proxy.tenants_use_proxy and bot_row.proxy_id is not None:
        proxy = await ProxyRepository(session).get(bot_row.proxy_id)
        proxy_url = proxy.url if proxy is not None else None
    await session.commit()
    # storage.get is outside the send loop; StorageUnavailableError -> transient policy.
    media_bytes = await storage.get(mailing.media_ref) if mailing.media_ref else None
    media_filename = mailing.media_ref.rsplit("/", 1)[-1] if mailing.media_ref else "file"

    async def _target_exists(button_type: str, target_value: str) -> bool:
        return await catalog_button_target_exists(
            session, mailing.tenant_id, button_type, target_value
        )

    keyboard, skipped_buttons = await mailing_keyboard(
        mailing.buttons_snapshot, target_exists=_target_exists, mailing_id=mailing.id
    )
    bot = bot_factory(bot_row.encrypted_token, proxy_url)
    fatal = False
    last_beat = time.monotonic()
    try:
        last_id: UUID | None = None
        while True:
            batch = await repo.pending_batch(
                mailing.id, after_id=last_id, limit=settings.mailing.batch_size
            )
            await session.commit()  # close the read txn before any network send (F9)
            if not batch:
                break
            last_id = batch[-1][0]
            await repo.heartbeat(mailing.id, owner)
            await session.commit()
            last_beat = time.monotonic()
            file_id: str | None = None  # cache scope: (batch, bot); never a foreign file_id
            for delivery_id, customer in batch:
                # F1: keep the claim alive during a long batch (many short RetryAfter sleeps).
                if time.monotonic() - last_beat > CLAIM_TTL_SECONDS / 2:
                    await repo.heartbeat(mailing.id, owner)
                    await session.commit()
                    last_beat = time.monotonic()
                try:
                    new_file_id = await send_to_customer(
                        bot,
                        customer,
                        delivery_id=delivery_id,
                        mailing_id=mailing.id,
                        telegram_bot_id=bot_row.telegram_bot_id,
                        text=mailing.text,
                        media_type=mailing.media_type,
                        media_bytes=media_bytes,
                        media_filename=media_filename,
                        file_id=file_id,
                        keyboard=keyboard,
                        limiter=limiter,
                        repo=repo,
                        session=session,
                        owner=owner,
                        metrics=metrics,
                    )
                except TelegramUnauthorizedError:
                    _log.error("mailing_invalid_token", mailing_id=str(mailing.id))
                    if metrics:
                        metrics.send_error("invalid_token")
                    fatal = True
                    break
                if new_file_id is not None:
                    file_id = new_file_id
            if fatal:
                break
    finally:
        await bot.session.close()
    if fatal:
        await repo.fail_remaining_pending(mailing.id, "invalid_token", owner=owner)
    status = MAILING_STATUS_FAILED if fatal else MAILING_STATUS_COMPLETED
    counts, updated = await repo.finish(mailing.id, status, owner=owner)
    # Tenant log event in the SAME transaction as the final counts (lost claim -> nothing).
    await _publish_finished(tenant_log, session, mailing, status, counts, updated)
    await session.commit()
    if not updated:  # W1: a takeover finished it first -> no duplicate report/metric
        return "skipped"
    if metrics:
        metrics.finished(status)
    _log.info(
        "mailing_finished",
        mailing_id=str(mailing.id),
        status=status,
        sent=counts.get(DELIVERY_STATUS_SENT, 0),
        blocked=counts.get(DELIVERY_STATUS_BLOCKED, 0),
        failed=counts.get(DELIVERY_STATUS_FAILED, 0),
    )
    _apply_counts(mailing, status, counts)
    await _notify_creator(
        session,
        mailing,
        settings=settings,
        report_sender=report_sender,
        skipped_buttons=skipped_buttons,
    )
    return status


def _apply_counts(mailing: Mailing, status: str, counts: dict[str, int]) -> None:
    """F4: mirror the aggregated counters onto the ORM object before the report."""
    mailing.status = status
    mailing.sent_count = counts.get(DELIVERY_STATUS_SENT, 0)
    mailing.blocked_count = counts.get(DELIVERY_STATUS_BLOCKED, 0)
    mailing.failed_count = counts.get(DELIVERY_STATUS_FAILED, 0)


def _mailing_title(mailing: Mailing) -> str:
    """``mailings`` has no title column: the log title is the first line of the text
    (<= 80 chars); a ``title`` / ``name`` attribute wins when a model adds one later.
    """
    title = getattr(mailing, "title", None) or getattr(mailing, "name", None)
    if title:
        return str(title)
    lines = (getattr(mailing, "text", "") or "").strip().splitlines()
    return lines[0].strip()[:80] if lines else ""


async def _publish_finished(
    tenant_log: TenantLogPublisher | None,
    session: AsyncSession,
    mailing: Mailing,
    status: str,
    counts: Mapping[str, int],
    updated: bool,
) -> None:
    """``mailing_finished`` into ``tenant.logs`` (stream ``ops``) INSIDE the transaction that
    fixed the final counts (before its commit). No publisher / lost claim / no enabled
    channel -> nothing; the delivery result never depends on it.
    """
    if tenant_log is None or not updated:
        return
    await tenant_log.publish(
        session,
        tenant_id=mailing.tenant_id,
        stream=LogStream.OPS,
        event_type=TenantLogEventType.MAILING_FINISHED,
        payload={
            "mailing_id": str(mailing.id),
            "title": _mailing_title(mailing),
            "sent": counts.get(DELIVERY_STATUS_SENT, 0),
            "failed": counts.get(DELIVERY_STATUS_FAILED, 0),
            "blocked": counts.get(DELIVERY_STATUS_BLOCKED, 0),
            "status": status,
        },
        idempotency_key=tenant_log_idempotency_key(TenantLogEventType.MAILING_FINISHED, mailing.id),
    )


async def _fail_exhausted(
    session_factory: async_sessionmaker[AsyncSession],
    mailing_id: UUID,
    *,
    settings: Settings,
    report_sender: ReportSender | None,
    metrics: MailingsMetrics | None,
    owner: UUID,
    tenant_log: TenantLogPublisher | None = None,
) -> None:
    """After the transient cap: remaining PENDING -> FAILED, mailing FAILED + report."""
    async with session_factory() as session:
        repo = MailingRepository(session)
        mailing = await repo.get(mailing_id)
        if mailing is None or mailing.status in (
            MAILING_STATUS_COMPLETED,
            MAILING_STATUS_FAILED,
        ):
            return
        if mailing.claim_owner != owner:  # W1: a stale worker must not touch a live claim
            return
        await repo.fail_remaining_pending(mailing_id, "transient_attempts_exhausted", owner=owner)
        counts, updated = await repo.finish(mailing_id, MAILING_STATUS_FAILED, owner=owner)
        await _publish_finished(
            tenant_log, session, mailing, MAILING_STATUS_FAILED, counts, updated
        )
        await session.commit()
        if not updated:  # W1: no row fenced -> skip report/metric (no duplicate)
            return
        if metrics:
            metrics.finished(MAILING_STATUS_FAILED)
        _apply_counts(mailing, MAILING_STATUS_FAILED, counts)
        await _notify_creator(session, mailing, settings=settings, report_sender=report_sender)


async def declare_mailing_topology(broker: RabbitBroker) -> None:
    """Declare the DLQ before ``broker.start()`` (pattern of ``bot.commands.dlq``)."""
    await broker.declare_queue(RabbitQueue(MAILING_DLQ, durable=True))


def register_mailing_consumer(
    broker: RabbitBroker,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    redis: Redis,
    settings: Settings,
    storage: StorageService,
    bot_factory: BotFactory = _default_bot_factory,
    report_sender: ReportSender | None = None,
    metrics: MailingsMetrics | None = None,
    tenant_log: TenantLogPublisher | None = None,
) -> Callable[[dict[str, Any], RabbitMessage], Awaitable[None]]:
    """One durable shared-queue subscriber per replica (competing consumers).

    The explicit ``handle(body: dict, message: RabbitMessage)`` signature is mandatory for
    FastStream 0.7.8 DI. Transient failures republish with an incremented attempt header
    (bounded requeue, cap 3); after the cap the mailing is failed and the creator notified.
    """
    limiter = MailingRateLimiter(redis, settings.mailing.rate_per_second)

    async def handle(body: dict[str, Any], message: RabbitMessage) -> None:
        try:
            mailing_id = UUID(str(body["mailing_id"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise RejectMessage(requeue=False) from exc
        try:
            attempts = int(message.headers.get(ATTEMPT_HEADER, "0"))
        except (TypeError, ValueError):
            attempts = 0
        owner = uuid4()
        try:
            async with session_factory() as session:
                await process_mailing(
                    session,
                    mailing_id,
                    settings=settings,
                    storage=storage,
                    limiter=limiter,
                    bot_factory=bot_factory,
                    report_sender=report_sender,
                    metrics=metrics,
                    owner=owner,
                    tenant_log=tenant_log,
                )
        except TRANSIENT_ERRORS as exc:
            if metrics:
                metrics.send_error("transient")  # F3: feeds MailingSendErrorsTransient
            if attempts + 1 >= TRANSIENT_MAX_ATTEMPTS:
                _log.error(
                    "mailing_transient_exhausted", mailing_id=str(mailing_id), attempts=attempts + 1
                )
                await _fail_exhausted(
                    session_factory,
                    mailing_id,
                    settings=settings,
                    report_sender=report_sender,
                    metrics=metrics,
                    owner=owner,
                    tenant_log=tenant_log,
                )
                return
            _log.warning(
                "mailing_transient_requeue", mailing_id=str(mailing_id), attempts=attempts + 1
            )
            async with session_factory() as session:
                await MailingRepository(session).release_claim(mailing_id, owner)
                await session.commit()
            headers = {**message.headers, ATTEMPT_HEADER: str(attempts + 1)}
            try:
                await broker.publish(body, queue=MAILING_QUEUE, headers=headers)
            except Exception:
                raise NackMessage(requeue=True) from exc
            return
        _log.info(
            "mailing_done",
            mailing_id=str(mailing_id),
            traceparent=message.headers.get("traceparent"),
        )

    broker.subscriber(
        RabbitQueue(MAILING_QUEUE, durable=True, arguments=cast(Any, MAILING_QUEUE_ARGUMENTS)),
        ack_policy=AckPolicy.REJECT_ON_ERROR,
    )(handle)
    return handle


__all__ = [
    "CLAIM_TTL_SECONDS",
    "MAILING_DLQ",
    "TRANSIENT_MAX_ATTEMPTS",
    "MailingRateLimiter",
    "declare_mailing_topology",
    "mailing_keyboard",
    "process_mailing",
    "register_mailing_consumer",
    "send_to_customer",
]
