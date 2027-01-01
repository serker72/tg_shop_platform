"""``tenant.logs`` consumer (milestone III, tenant-log-streams W3): per-tenant log streams.

Durable shared queue + DLQ (:func:`declare_tenant_log_topology` runs BEFORE ``broker.start()``
and is NOT gated by bot_runtime). FastStream 0.7.8 handles every delivery in its own task, so a
slow chat never blocks another one; inside ONE ``(tenant, stream)`` the deliveries are
serialised FIFO by an ``asyncio.Lock`` taken as the FIRST await of ``deliver`` (the guarantee
holds inside ONE ``bot_worker`` process - compose runs one replica; with more replicas the order
between them is not guaranteed) and paced by a per-chat Lua sliding window (``log:rate:<chat_id>``,
media is loaded inside that lock right before the send - B1).
:data:`TENANT_LOG_CHAT_LIMIT_PER_MINUTE` messages per 60 s; an album costs ``len(media)``
tokens - user decision 2). The text is rendered in the tenant's language (explicit gettext
translation, pattern of ``mailings._send_report``) and in the tenant's time zone.

Error policy (user decision 3 - the channel is switched off STRICTLY on permanent errors):

* invalid envelope / unknown type, any other ``TelegramBadRequest`` ->
  ``RejectMessage(requeue=False)`` -> DLQ + the ``tenant_log_dead_letter`` event
  (the message is kept in the DLQ, never lost);
* ``TelegramUnauthorizedError`` on the log bot login (invalid ``LOG_BOT_TOKEN``, fix-plan 1 /
  B7) -> the session is "misconfigured": every delivery is ACKed and skipped with ONE warning
  per hour per process (``tenant_log_skipped_misconfigured_token``), never dead-lettered;
  the login is retried after a ``bot_worker`` restart only. The same error AFTER the login
  (token revoked mid-flight) follows the ``telegram_api_error`` dead letter;
* ``TelegramForbiddenError`` (any) and ``TelegramBadRequest`` whose description matches
  ``chat not found`` / ``message thread not found`` -> ``disable_by_system`` of the channel
  a personal Master Bot message to the active ``tenants.manage`` holders (role ``admin`` +
  superusers), ACK;
* ``TelegramRetryAfter`` -> ``sleep(retry_after + 1)`` (one sleep <= 120 s, <= 15 min in total),
  then the transient policy;
* transient (network / Telegram server / storage / Redis / DB / exhausted RetryAfter /
  ``TelegramRetryAfter`` on the log bot login) -> backoff (2 / 4 / 8 s) and requeue with the
  ``x-tenant-log-attempt`` header, after :data:`TRANSIENT_MAX_ATTEMPTS` -> DLQ. A transient
  failure of the auto-disable BEFORE its commit (a DB ``SQLAlchemyError`` on the way to the
  personal message - a ``RedisError`` of one holder check is swallowed per holder by
  ``_manage_holders``) is requeued as well, never dead-lettered (fix-plan 1 / A3) - the
  redelivery repeats the whole disable. A transient failure on the very commit of the disable
  (in-doubt commit: the connection is lost, ``committed=False``) -> requeue as well; the
  redelivery sees the channel already OFF -> ACK without the DM (the DM is NOT re-sent -
  accepted, same class as the B8 window). AFTER the commit it is a warning + ACK (fix-plan 3 /
  D2).

Delivery is at-least-once WITHOUT de-duplication (user decision 5): the ACK follows the send,
so a crash between the two re-delivers the event and the channel may show a rare duplicate.
"""

from __future__ import annotations

import asyncio
import gettext as gettext_module
import html
import re
import time
from collections.abc import Awaitable, Callable, Hashable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final, cast
from uuid import UUID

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
from aiogram.types import BufferedInputFile, InputMediaPhoto, InputMediaVideo
from faststream import AckPolicy
from faststream.exceptions import NackMessage, RejectMessage
from faststream.rabbit import Channel, RabbitBroker, RabbitMessage, RabbitQueue
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.i18n import DEFAULT_LOCALE, I18N_DOMAIN, LOCALES_DIR
from app.entrypoints.bot_worker.rate_limit import SlidingWindowRateLimiter
from app.modules.iam.cache import PermissionCache
from app.modules.iam.language_resolver import resolve_language
from app.modules.iam.log_channel_repository import TenantLogChannelRepository
from app.modules.iam.log_channel_service import TenantLogChannelService
from app.modules.iam.models import Language, Role, Tenant, TenantSettings, User, UserRole
from app.modules.iam.permissions import ROLE_ADMIN, TENANTS_MANAGE
from app.modules.iam.service import PermissionService
from app.shared_kernel.domain.storage import (
    StorageError,
    StorageObjectNotFoundError,
    StorageService,
    StorageUnavailableError,
)
from app.shared_kernel.infrastructure.telegram_session import (
    build_bot_session,
    build_log_bot_session,
    master_bot_proxy_url,
)
from app.shared_kernel.infrastructure.tenant_log_events import (
    TENANT_LOG_DLQ_QUEUE,
    TENANT_LOG_ENVELOPE_VERSION,
    TENANT_LOG_QUEUE,
    LogStream,
    TenantLogEventType,
    as_event_type,
    as_log_stream,
    stream_of,
)
from app.shared_kernel.presentation.telegram_text import CAPTION_MAX_CHARS, split_text, utf16_len
from app.shared_kernel.timezones import format_dt

__all__ = [
    "ATTEMPT_HEADER",
    "MEDIA_MAX",
    "RETRY_AFTER_SINGLE_WAIT",
    "RETRY_AFTER_TOTAL_WAIT",
    "TENANT_LOG_CHAT_LIMIT_PER_MINUTE",
    "TENANT_LOG_PREFETCH",
    "TENANT_LOG_QUEUE_ARGUMENTS",
    "TRANSIENT_BACKOFF_MAX",
    "TRANSIENT_MAX_ATTEMPTS",
    "Envelope",
    "TenantLogConsumer",
    "build_plan",
    "declare_tenant_log_topology",
    "load_media",
    "load_mailing_media",
    "parse_envelope",
    "register_tenant_log_consumer",
    "render_event",
]

#: Dead-letter routing of the main queue (same shape as ``BILLING_QUEUE_ARGUMENTS``); the
#: subscriber must declare the queue with exactly these arguments.
TENANT_LOG_QUEUE_ARGUMENTS: Final[dict[str, Any]] = {
    "x-dead-letter-exchange": "",
    "x-dead-letter-routing-key": TENANT_LOG_DLQ_QUEUE,
}
#: Attempt counter of the bounded transient requeue (pattern of ``billing.ATTEMPT_HEADER``).
ATTEMPT_HEADER: Final = "x-tenant-log-attempt"
TRANSIENT_MAX_ATTEMPTS: Final = 3
#: Backoff before a transient re-publish: ``min(2 * 2 ** attempts, 10)`` s per task (2 / 4 / 8 s).
TRANSIENT_BACKOFF_MAX: Final = 10
#: B1 (OOM): max unacknowledged ``tenant.logs`` deliveries per consumer channel. A waiting
#: delivery holds no media (it is loaded inside the stream lock); the bound caps the parallel
#: deliveries (and their DB sessions) one ``bot_worker`` keeps in memory.
TENANT_LOG_PREFETCH: Final = 20
#: Per-chat sliding window (user decision 2: an album costs ``len(media)`` tokens).
TENANT_LOG_CHAT_LIMIT_PER_MINUTE: Final = 15
RATE_WINDOW_SECONDS: Final = 60.0
RATE_KEY_PREFIX: Final = "log:rate"
#: RetryAfter wait: one sleep <= 120 s, <= 15 min in total, then the transient policy.
RETRY_AFTER_SINGLE_WAIT: Final = 120
RETRY_AFTER_TOTAL_WAIT: Final = 15 * 60
#: ``sendMediaGroup`` accepts 2..10 items; extra keys of an event are ignored.
MEDIA_MAX: Final = 10
#: Cap of ONE mailing media file of a ``mailing_started`` log event (bot-worker memory
#: guard, ``BOT_WORKER_MEM_LIMIT``): a bigger file is a warning, the text goes without it.
TENANT_LOG_MEDIA_MAX_BYTES: Final = 20 * 1024 * 1024
#: ``LOG_BOT_TOKEN`` empty: one warning per process per hour, every message is ACKed.
NO_TOKEN_WARNING_INTERVAL: Final = 3600.0
#: aiogram raises ``TelegramBadRequest`` with such descriptions for a lost chat / topic.
_PERMANENT_BAD_REQUEST: Final = re.compile(
    r"chat not found|message thread not found", re.IGNORECASE
)
_PHOTO_EXTENSIONS: Final = ("jpg", "jpeg", "png", "webp")
_VIDEO_EXTENSIONS: Final = ("mp4", "mov", "mkv", "webm")

_log = structlog.get_logger(__name__)

LogBotFactory = Callable[[Any], Awaitable[Bot | None]]


class _RetryAfterExhausted(Exception):
    """The total RetryAfter wait is used up; handled by the bounded requeue."""


class _PermanentChannelError(Exception):
    """The chat / topic is unreachable for the bot: the channel is switched off by the system."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


#: Transient infrastructure failures eligible for the bounded requeue (never disable a channel).
#: aiogram's aiohttp session wraps every ``aiohttp.ClientError`` / ``asyncio.TimeoutError`` into
#: ``TelegramNetworkError``; ``TimeoutError``/``OSError`` cover the rest of the socket errors.
TRANSIENT_ERRORS: Final = (
    TelegramNetworkError,
    TelegramServerError,
    RestartingTelegram,
    TimeoutError,
    OSError,
    RedisError,
    SQLAlchemyError,
    StorageUnavailableError,
    TelegramRetryAfter,  # raised by the log bot login; the sends handle theirs inside the loop
    _RetryAfterExhausted,
)


async def declare_tenant_log_topology(broker: RabbitBroker) -> None:
    """Declare the durable queue (with its DLQ arguments) and the DLQ before ``broker.start()``."""
    await broker.declare_queue(RabbitQueue(TENANT_LOG_DLQ_QUEUE, durable=True))
    await broker.declare_queue(
        RabbitQueue(
            TENANT_LOG_QUEUE,
            durable=True,
            arguments=cast(Any, TENANT_LOG_QUEUE_ARGUMENTS),
        )
    )


# --- envelope -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Envelope:
    """A parsed ``tenant.logs`` message."""

    tenant_id: UUID
    stream: LogStream
    event_type: TenantLogEventType
    payload: dict[str, Any]
    occurred_at: datetime


def parse_envelope(body: Any) -> Envelope:
    """Validate the envelope; ``KeyError`` / ``TypeError`` / ``ValueError`` -> dead letter."""
    if not isinstance(body, Mapping):
        raise TypeError("envelope must be a JSON object")
    if body.get("v") != TENANT_LOG_ENVELOPE_VERSION:
        raise ValueError(f"unsupported envelope version {body.get('v')!r}")
    tenant_id = UUID(str(body["tenant_id"]))
    stream = as_log_stream(str(body["stream"]))
    event_type = as_event_type(str(body["type"]))
    if stream_of(event_type) is not stream:
        raise ValueError(
            f"event {event_type.value!r} does not belong to the stream {stream.value!r}"
        )
    payload = body["payload"]
    if not isinstance(payload, Mapping):
        raise TypeError("payload must be a JSON object")
    occurred_at = datetime.fromisoformat(str(body["occurred_at"]))
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        occurred_at = occurred_at.replace(tzinfo=UTC)
    return Envelope(tenant_id, stream, event_type, dict(payload), occurred_at)


def _attempts(message: RabbitMessage) -> int:
    try:
        return max(0, int(message.headers.get(ATTEMPT_HEADER, "0")))
    except (TypeError, ValueError):
        return 0


# --- DB lookups (module level: unit tests substitute them) -----------------------------------


async def _enabled_channel(session: AsyncSession, tenant_id: UUID, stream: LogStream) -> Any | None:
    """The channel only when it is switched on (the delivery side skips disabled ones)."""
    return await TenantLogChannelRepository(session).get_enabled(tenant_id, stream.value)


async def _render_context(session: AsyncSession, tenant_id: UUID) -> tuple[str, str]:
    """``(language code, IANA time zone)`` of the tenant (``resolve_language`` chain)."""
    stmt = (
        select(TenantSettings.default_language_code, Tenant.timezone)
        .outerjoin(TenantSettings, TenantSettings.tenant_id == Tenant.id)
        .where(Tenant.id == tenant_id)
    )
    row = (await session.execute(stmt)).first()
    language, timezone_id = (row[0], row[1]) if row is not None else (None, None)
    rows = (
        await session.execute(
            select(Language.code, Language.is_default).where(
                Language.is_active.is_(True), Language.is_deleted.is_(False)
            )
        )
    ).all()
    active = {code for code, _ in rows}
    global_default = next((code for code, is_default in rows if is_default), None)
    code = resolve_language(None, language, active_codes=active, global_default=global_default)
    return code, timezone_id or "UTC"


async def _manage_holders(session: AsyncSession, permissions: Any | None) -> list[int]:
    """Telegram ids of the active ``tenants.manage`` holders: role ``admin`` + superusers
    (B8), confirmed through ``PermissionService.check`` when one is given."""
    role_id = await session.scalar(select(Role.id).where(Role.slug == ROLE_ADMIN))
    holders: set[int] = set()
    if role_id is not None:
        role_users = await session.scalars(
            select(User.telegram_user_id)
            .join(UserRole, UserRole.user_id == User.id)
            .where(
                UserRole.role_id == role_id,
                User.is_active.is_(True),
                User.is_deleted.is_(False),
            )
        )
        holders.update(int(value) for value in role_users)
    superusers = await session.scalars(
        select(User.telegram_user_id).where(
            User.is_superuser.is_(True),
            User.is_active.is_(True),
            User.is_deleted.is_(False),
        )
    )
    holders.update(int(value) for value in superusers)
    confirmed: list[int] = []
    for telegram_user_id in sorted(holders):
        if permissions is None:
            confirmed.append(telegram_user_id)
            continue
        try:
            decision = await permissions.check(telegram_user_id, TENANTS_MANAGE)
        except RedisError as exc:
            # A3: a Redis hiccup on ONE holder must not fail the whole disable (the channel is
            # switched off already); the holder is skipped. A DB failure of the disable itself
            # is requeued by ``handle``.
            _log.warning(
                "tenant_log_holder_check_failed", holder=telegram_user_id, error=type(exc).__name__
            )
            continue
        if bool(getattr(decision, "allowed", True)):
            confirmed.append(telegram_user_id)
    return confirmed


# --- rendering (explicit gettext: the tenant's language, pattern of ``mailings._send_report``) --


def _value(value: Any, gettext: Callable[[str], str]) -> str:
    """Human value of an audit / payload field (bool -> да/нет, lists and mappings joined)."""
    if value is None:
        return "—"
    if isinstance(value, bool):
        return gettext("да") if value else gettext("нет")
    if isinstance(value, Mapping):
        return ", ".join(f"{key}: {_value(item, gettext)}" for key, item in value.items()) or "—"
    if isinstance(value, (list, tuple, set)):
        return ", ".join(_value(item, gettext) for item in value) or "—"
    return str(value)


def _time_line(gettext: Callable[[str], str], occurred_at: datetime, timezone_id: str) -> str:
    try:
        rendered = format_dt(occurred_at, timezone_id)
    except ValueError:
        rendered = format_dt(occurred_at, "UTC")
    return gettext("🕐 {time}").format(time=rendered)


def _moderation_switch(changes: Any) -> tuple[str, bool] | None:
    """``(field, enabled)`` of a moderation switch payload, ``None`` for any other change."""
    if not isinstance(changes, Mapping) or len(changes) != 1:
        return None
    field, change = next(iter(changes.items()))
    if field not in _MODERATION_FIELDS or not isinstance(change, Mapping):
        return None
    after = change.get("after")
    return (str(field), bool(after)) if isinstance(after, bool) else None


def _settings_labels(gettext: Callable[[str], str]) -> dict[str, str]:
    return {
        "is_store_open": gettext("Магазин открыт"),
        "is_buy_enabled": gettext("Покупки включены"),
        "is_refill_enabled": gettext("Пополнение включено"),
        "is_referral_enabled": gettext("Реферальная программа включена"),
        "is_captcha_enabled": gettext("Каптча включена"),
        "is_notifications_enabled": gettext("Уведомления включены"),
        "default_language_code": gettext("Язык по умолчанию"),
        "support_chat_id": gettext("Чат поддержки"),
        "news_chat_id": gettext("Канал новостей"),
        "currency": gettext("Валюта"),
        # Fix-wave III, task 4: the moderation switches.
        "requires_moderation": gettext("Модерация магазина"),
        "global_requires_moderation": gettext("Глобальная модерация"),
    }


#: A ``settings_change`` made of exactly ONE of these keys is rendered as a moderation
#: switch sentence (fix-wave III, task 4) instead of the generic "settings changed" block.
_MODERATION_FIELDS: Final = ("requires_moderation", "global_requires_moderation")


def _detail_labels(gettext: Callable[[str], str]) -> dict[str, str]:
    return {
        "name": gettext("Название"),
        "deleted": gettext("Удалено"),
        "restored": gettext("Восстановлено"),
        "removed": gettext("Удалён"),
        "prices": gettext("Цены"),
        "is_active": gettext("Активен"),
        "is_unlimited": gettext("Безлимит"),
        "media": gettext("Медиа"),
        "description": gettext("Описание"),
        "sort_order": gettext("Порядок"),
        "section_id": gettext("Раздел"),
        "subcategory_id": gettext("Подкатегория"),
        "linked": gettext("Привязано"),
        "count": gettext("Затронуто"),
        "permissions": gettext("Права"),
        "granted": gettext("Выданы"),
        "revoked": gettext("Отозваны"),
        "role": gettext("Роль"),
        "applied": gettext("Назначено"),
        "skipped": gettext("Пропущено"),
        "slug": gettext("Slug"),
        "permission": gettext("Право"),
        "tenant_id": gettext("Магазин"),
        "is_granted": gettext("Выдано"),
        "expires_at": gettext("Действует до"),
        "reason": gettext("Причина"),
        "rejected": gettext("Отклонено"),
        "is_fixed": gettext("Фиксированная цена"),
        "telegram_user_name": gettext("Username"),
        "is_superuser": gettext("Суперпользователь"),
        "timezone": gettext("Часовой пояс"),
        "customer_id": gettext("Покупатель"),
        "telegram_user_id": gettext("Telegram ID"),
        "username": gettext("Username"),
        "replaced_sanction_id": gettext("Заменена санкция"),
    }


def _action_label(action: str, labels: Mapping[str, str], gettext: Callable[[str], str]) -> str:
    return gettext(labels[action]) if action in labels else action


def _role_actions(gettext: Callable[[str], str]) -> dict[str, str]:
    return {
        "create": gettext("создание"),
        "rename": gettext("переименование"),
        "change_slug": gettext("смена slug"),
        "activate": gettext("активация"),
        "deactivate": gettext("деактивация"),
        "delete": gettext("удаление"),
        "set_permissions": gettext("изменение прав"),
        "assign_role": gettext("назначение роли"),
        "revoke_role": gettext("отзыв роли"),
        "upsert_override": gettext("переопределение права"),
        "remove_override": gettext("удаление переопределения"),
    }


def _staff_actions(gettext: Callable[[str], str]) -> dict[str, str]:
    return {
        "add": gettext("добавление"),
        "activate": gettext("активация"),
        "disable": gettext("отключение"),
        "remove": gettext("удаление"),
        "restore": gettext("восстановление"),
        "assign_moderator": gettext("назначение модератором"),
        "unassign_moderator": gettext("снятие модератора"),
    }


def _catalog_actions(gettext: Callable[[str], str]) -> dict[str, str]:
    return {
        "create": gettext("создание"),
        "rename": gettext("переименование"),
        "update": gettext("изменение"),
        "delete": gettext("удаление"),
        "price_change": gettext("изменение цен"),
        "set_active": gettext("вкл/выкл"),
        "set_unlimited": gettext("безлимит"),
        "reorder_products": gettext("изменение порядка позиций"),
        "set_media": gettext("медиа"),
        "move": gettext("перемещение"),
        "restore": gettext("восстановление"),
        "link_subcategory": gettext("привязка подкатегории"),
        "unlink_subcategory": gettext("отвязка подкатегории"),
        "update_description": gettext("изменение описания"),
        "bulk_set_active": gettext("массовое вкл/выкл"),
        "bulk_set_prices": gettext("массовое изменение цен"),
        "copy_placement": gettext("копирование размещения"),
        "set_sort_order": gettext("изменение порядка размещения"),
    }


def _catalog_entities(gettext: Callable[[str], str]) -> dict[str, str]:
    return {
        "section": gettext("Раздел"),
        "category": gettext("Категория"),
        "subcategory": gettext("Подкатегория"),
        "product": gettext("Позиция"),
        "product_placement": gettext("Размещение позиции"),
    }


def _stock_actions(gettext: Callable[[str], str]) -> dict[str, str]:
    return {
        "approve": gettext("одобрение"),
        "reject": gettext("отклонение"),
        "set_fixed": gettext("закрепление"),
        "update_description": gettext("изменение описания"),
        "archive": gettext("архивирование"),
    }


def _details_lines(
    details: Any, gettext: Callable[[str], str], *, skip: tuple[str, ...] = (), limit: int = 12
) -> list[str]:
    """Compact ``• label: value`` lines of an audit payload; unknown keys keep their name."""
    if not isinstance(details, Mapping):
        return []
    labels = _detail_labels(gettext)
    lines: list[str] = []
    for key, value in details.items():
        if key in skip:
            continue
        lines.append(
            gettext("• {field}: {value}").format(
                field=labels.get(key, key), value=_value(value, gettext)
            )
        )
        if len(lines) >= limit:
            break
    return lines


def _actor_line(payload: Mapping[str, Any], gettext: Callable[[str], str]) -> list[str]:
    actor = payload.get("actor_display")
    return [gettext("👤 Кто: {actor}").format(actor=_value(actor, gettext))] if actor else []


def render_event(
    event_type: TenantLogEventType,
    payload: Mapping[str, Any],
    *,
    gettext: Callable[[str], str],
    occurred_at: datetime,
    timezone_id: str,
) -> str:
    """Text of one event (msgid = Russian, ``gettext`` = the tenant's translation)."""
    lines: list[str] = []
    if event_type is TenantLogEventType.PURCHASE:
        currency = payload.get("currency") or ""
        lines += [
            gettext("🛒 Покупка #{number}").format(number=payload.get("purchase_number", "—")),
            gettext("👤 Покупатель: {customer}").format(
                customer=_value(
                    payload.get("customer_display") or payload.get("customer_id"), gettext
                )
            ),
            gettext("📦 Позиция: {product}").format(
                product=_value(payload.get("product_title") or payload.get("product_id"), gettext)
            ),
            gettext("🔢 Количество: {quantity}").format(
                quantity=_value(payload.get("quantity"), gettext)
            ),
            gettext("💰 Сумма: {amount} {currency}").format(
                amount=_value(payload.get("amount"), gettext), currency=currency
            ),
            gettext("💳 Баланс: {balance} {currency}").format(
                balance=_value(payload.get("balance_after"), gettext), currency=currency
            ),
        ]
        # task-01c (remark 8): the full path, the description / text and the media of the
        # delivered goods. Old payloads without the keys render exactly as before.
        if payload.get("category_path"):
            lines.append(
                gettext("📂 Раздел: {path}").format(
                    path=_value(payload.get("category_path"), gettext)
                )
            )
        if payload.get("item_description"):
            lines.append(
                gettext("📝 Описание: {description}").format(
                    description=_value(payload.get("item_description"), gettext)
                )
            )
        media_keys = payload.get("item_media_keys") or []
        if media_keys:
            lines.append(
                gettext("📎 Медиа: {count}").format(
                    count=len(media_keys) if isinstance(media_keys, list) else 1
                )
            )
    elif event_type is TenantLogEventType.TOPUP:
        currency = payload.get("currency") or ""
        lines += [
            gettext("💰 Пополнение баланса"),
            gettext("🏦 Провайдер: {provider}").format(
                provider=_value(payload.get("provider"), gettext)
            ),
            gettext("👤 Клиент: {customer}").format(
                customer=_value(
                    payload.get("customer_display") or payload.get("customer_id"), gettext
                )
            ),
            gettext("💰 Сумма: {amount} {currency}").format(
                amount=_value(payload.get("amount"), gettext), currency=currency
            ),
            gettext("💳 Баланс: {balance} {currency}").format(
                balance=_value(payload.get("balance_after"), gettext), currency=currency
            ),
        ]
        if payload.get("txid"):
            lines.append(gettext("🔗 TxID: {txid}").format(txid=payload["txid"]))
    elif event_type is TenantLogEventType.BALANCE_ADJUSTMENT:
        currency = payload.get("currency") or ""
        lines += [
            gettext("⚖️ Корректировка баланса"),
            gettext("👤 Клиент: {customer}").format(
                customer=_value(
                    payload.get("customer_display") or payload.get("customer_id"), gettext
                )
            ),
            gettext("💰 Сумма: {amount} {currency}").format(
                amount=_value(payload.get("amount"), gettext), currency=currency
            ),
            gettext("📝 Причина: {reason}").format(reason=_value(payload.get("reason"), gettext)),
            gettext("💳 Новый баланс: {balance} {currency}").format(
                balance=_value(payload.get("new_balance"), gettext), currency=currency
            ),
        ]
    elif event_type is TenantLogEventType.SETTINGS_CHANGE:
        changes = payload.get("changes")
        moderation = _moderation_switch(changes)
        if moderation is not None:
            # Fix-wave III, task 4: "moderation of the shop switched" (+ shop, author).
            field, enabled = moderation
            if field == "global_requires_moderation":
                header = (
                    gettext("🛡 Модерация всех магазинов включена")
                    if enabled
                    else gettext("🛡 Модерация всех магазинов выключена")
                )
            else:
                header = (
                    gettext("🛡 Модерация магазина включена")
                    if enabled
                    else gettext("🛡 Модерация магазина выключена")
                )
            lines.append(header)
            if payload.get("shop_name"):
                lines.append(
                    gettext("📦 Магазин: {name}").format(
                        name=_value(payload.get("shop_name"), gettext)
                    )
                )
            lines += _actor_line(payload, gettext)
            lines.append(_time_line(gettext, occurred_at, timezone_id))
            return "\n".join(lines)
        lines.append(gettext("⚙️ Изменение настроек магазина"))
        labels = _settings_labels(gettext)
        for field, change in changes.items() if isinstance(changes, Mapping) else []:
            before = change.get("before") if isinstance(change, Mapping) else None
            after = change.get("after") if isinstance(change, Mapping) else change
            lines.append(
                gettext("• {field}: {before} → {after}").format(
                    field=labels.get(field, field),
                    before=_value(before, gettext),
                    after=_value(after, gettext),
                )
            )
        lines += _actor_line(payload, gettext)
    elif event_type is TenantLogEventType.ROLE_CHANGE:
        lines.append(
            gettext("🔐 Роли: {action}").format(
                action=_action_label(
                    str(payload.get("action", "")), _role_actions(gettext), gettext
                )
            )
        )
        if payload.get("entity_type") == "role":
            lines.append(
                gettext("📦 Роль: {title}").format(
                    title=_value(payload.get("entity_title"), gettext)
                )
            )
        else:
            lines.append(
                gettext("👤 Сотрудник: {title}").format(
                    title=_value(payload.get("entity_title"), gettext)
                )
            )
        lines += _details_lines(payload.get("details"), gettext)
        lines += _actor_line(payload, gettext)
    elif event_type is TenantLogEventType.STAFF_CHANGE:
        lines += [
            gettext("👥 Персонал: {action}").format(
                action=_action_label(
                    str(payload.get("action", "")), _staff_actions(gettext), gettext
                )
            ),
            gettext("👤 Сотрудник: {staff}").format(
                staff=_value(payload.get("staff_display"), gettext)
            ),
        ]
        lines += _details_lines(payload.get("details"), gettext)
        lines += _actor_line(payload, gettext)
    elif event_type is TenantLogEventType.CATALOG_CHANGE:
        details = payload.get("details")
        lines += [
            gettext("🛍 Каталог: {action}").format(
                action=_action_label(
                    str(payload.get("action", "")), _catalog_actions(gettext), gettext
                )
            ),
            gettext("📦 {entity}: {title}").format(
                entity=_catalog_entities(gettext).get(
                    str(payload.get("entity_type")), gettext("Сущность")
                ),
                title=_value(payload.get("entity_title") or payload.get("entity_id"), gettext),
            ),
        ]
        # Bulk operations: the count is shown, the id list is not (compact).
        skip = ("entity_ids",) if isinstance(details, Mapping) and "count" in details else ()
        lines += _details_lines(details, gettext, skip=skip)
        lines += _actor_line(payload, gettext)
    elif event_type is TenantLogEventType.STOCK_UPLOAD:
        media_keys = payload.get("media_keys") or []
        lines += [
            gettext("📥 Загрузка стока"),
            gettext("📦 Позиция: {product}").format(
                product=_value(payload.get("product_title"), gettext)
            ),
            gettext("🔢 Товаров: {count}").format(
                count=_value(payload.get("items_count"), gettext)
            ),
            gettext("📎 Медиа: {count}").format(
                count=len(media_keys) if isinstance(media_keys, list) else 0
            ),
        ]
        lines += _actor_line(payload, gettext)
    elif event_type is TenantLogEventType.STOCK_ITEM_CHANGE:
        action = str(payload.get("action", ""))
        action_label = _action_label(action, _stock_actions(gettext), gettext)
        if action == "set_fixed":
            # task-01c (remark 19): the pin is a first-class event of the 4th stream.
            pinned = (payload.get("details") or {}).get("is_fixed")
            action_label = gettext("📌 Закрепление") if pinned else gettext("📌 Открепление")
        lines += [
            gettext("🏷 Сток: {action}").format(action=action_label),
            gettext("📦 Позиция: {product}").format(
                product=_value(payload.get("product_title"), gettext)
            ),
        ]
        lines += _details_lines(payload.get("details"), gettext)
        lines += _actor_line(payload, gettext)
    elif event_type is TenantLogEventType.MAILING_STARTED:
        lines.append(
            gettext("📨 Рассылка запущена: {title}").format(
                title=_value(payload.get("title"), gettext)
            )
        )
        if payload.get("audience_count") is not None:
            lines.append(gettext("👥 Получатели: {count}").format(count=payload["audience_count"]))
    elif event_type is TenantLogEventType.MAILING_FINISHED:
        status = (
            gettext("завершена") if payload.get("status") == "COMPLETED" else gettext("провалена")
        )
        lines += [
            gettext("📨 Рассылка {status}: {title}").format(
                status=status, title=_value(payload.get("title"), gettext)
            ),
            gettext("✅ Отправлено: {count}").format(count=_value(payload.get("sent"), gettext)),
            gettext("❌ Ошибок: {count}").format(count=_value(payload.get("failed"), gettext)),
            gettext("🚫 Заблокировано: {count}").format(
                count=_value(payload.get("blocked"), gettext)
            ),
        ]
    elif event_type is TenantLogEventType.CUSTOMER_MUTED:
        raw_customer = (
            f"@{payload['username']}"
            if payload.get("username")
            else str(payload.get("telegram_user_id") or payload.get("customer_id") or "—")
        )
        customer_label = html.escape(raw_customer)
        expires = payload.get("expires_at")
        duration = html.escape(gettext("бессрочно") if not expires else str(expires))
        lines += [
            gettext("🚫 Мут покупателя: {customer}").format(customer=customer_label),
            gettext("⏳ Срок: {expires}").format(expires=duration),
        ]
        if payload.get("reason"):
            lines.append(
                gettext("📝 Причина: {reason}").format(reason=html.escape(str(payload["reason"])))
            )
    elif event_type is TenantLogEventType.CUSTOMER_UNMUTED:
        raw_customer = (
            f"@{payload['username']}"
            if payload.get("username")
            else str(payload.get("telegram_user_id") or payload.get("customer_id") or "—")
        )
        customer_label = html.escape(raw_customer)
        lines += [
            gettext("✅ Снят мут покупателя: {customer}").format(customer=customer_label),
        ]
        if payload.get("reason"):
            lines.append(
                gettext("📝 Причина: {reason}").format(reason=html.escape(str(payload["reason"])))
            )
    lines.append(_time_line(gettext, occurred_at, timezone_id))
    return "\n".join(lines)


def stream_title(stream: LogStream, gettext: Callable[[str], str]) -> str:
    """Human title of a stream (admin notification, W4 may reuse it)."""
    return {
        LogStream.CLIENTS: gettext("Клиенты"),
        LogStream.CATALOG: gettext("Каталог"),
        LogStream.OPS: gettext("Операции"),
        LogStream.STOCK: gettext("Загрузки и одобрения товара"),
    }[stream]


# --- delivery plan ------------------------------------------------------------------------


@dataclass(slots=True)
class Media:
    """One file re-read from the storage (``file_id`` of another bot is invalid).

    ``kind``: ``photo`` | ``video`` (stock media, by extension) or ``animation`` |
    ``document`` (mailing media, by the explicit ``media_type`` of the event).
    """

    kind: str
    file: BufferedInputFile


#: ``Media.kind`` -> bot method of a single media file (``send_captioned``).
_MEDIA_SENDERS: Final[Mapping[str, str]] = {
    "photo": "send_photo",
    "video": "send_video",
    "animation": "send_animation",
    "document": "send_document",
}
#: ``media_type`` values of a mailing the log channel can attach (``text`` has no file).
_MAILING_MEDIA_KINDS: Final = frozenset({"photo", "video", "animation", "document"})


@dataclass(slots=True)
class Plan:
    """What to send: text parts (<= 4096 UTF-16 units each), media, and the caption policy."""

    texts: list[str]
    media: list[Media]
    caption: str | None  # set when the WHOLE text fits into a caption (<= 1024 units)


async def load_media(storage: StorageService, keys: Any, **context: Any) -> list[Media]:
    """``BufferedInputFile`` per storage key (first :data:`MEDIA_MAX`); photo/video by extension.
    ``context`` (tenant, stream, message id, trace parent) goes into the
    ``tenant_log_media_missing`` warning (D5)."""
    media: list[Media] = []
    for key in list(keys)[:MEDIA_MAX] if isinstance(keys, (list, tuple)) else []:
        try:
            data = await storage.get(key)
        except StorageObjectNotFoundError:
            # B5: a missing file is not worth a dead letter - the text goes without it.
            _log.warning("tenant_log_media_missing", key=str(key), **context)
            continue
        extension = key.rsplit(".", 1)[-1].lower() if "." in key else ""
        media.append(
            Media(
                kind="video" if extension in _VIDEO_EXTENSIONS else "photo",
                file=BufferedInputFile(data, filename=key.rsplit("/", 1)[-1]),
            )
        )
    return media


async def load_mailing_media(
    storage: StorageService, payload: Mapping[str, Any], **context: Any
) -> list[Media]:
    """Fix-wave III, task 4: the media of a ``mailing_started`` event.

    The bytes are read from the storage INSIDE the stream lock (B1); an unreadable file is a
    ``tenant_log_media_missing`` warning (D5) and the text goes without it. A file over
    :data:`TENANT_LOG_MEDIA_MAX_BYTES` (``tenant_log_media_too_large``) and any other storage
    error, a timeout included (``tenant_log_media_unavailable``), are warnings too: the
    text is sent without the media. Old payloads without the media keys never touch the
    storage.
    """
    key, kind = payload.get("media_ref"), payload.get("media_type")
    if not isinstance(key, str) or not key or kind not in _MAILING_MEDIA_KINDS:
        return []
    try:
        data = await storage.get(key)
    except StorageObjectNotFoundError:
        _log.warning("tenant_log_media_missing", key=key, **context)
        return []
    except StorageError as error:
        # Bot-worker memory guard: a slow / failed storage read must not fail the event.
        _log.warning("tenant_log_media_unavailable", key=key, error=str(error), **context)
        return []
    if len(data) > TENANT_LOG_MEDIA_MAX_BYTES:
        _log.warning(
            "tenant_log_media_too_large",
            key=key,
            size=len(data),
            limit=TENANT_LOG_MEDIA_MAX_BYTES,
            **context,
        )
        return []
    return [
        Media(
            kind=str(kind),
            file=BufferedInputFile(data, filename=key.rsplit("/", 1)[-1]),
        )
    ]


def build_plan(text: str, media: list[Media]) -> Plan:
    """Caption policy: the whole text <= 1024 UTF-16 units with media -> one caption; otherwise
    the full text first (split into parts), then the media without a caption."""
    if media and utf16_len(text) <= CAPTION_MAX_CHARS:
        return Plan([], media, caption=text)
    return Plan(split_text(text), media, caption=None)


class _ChatLocks:
    """One ``asyncio.Lock`` per key (``(tenant_id, stream)``): FIFO inside ONE stream of ONE
    shop, other streams / shops are never blocked (pattern of the mailing chat locks)."""

    def __init__(self) -> None:
        self._locks: dict[Hashable, asyncio.Lock] = {}

    def __call__(self, chat_id: Hashable) -> asyncio.Lock:
        lock = self._locks.get(chat_id)
        if lock is None:
            lock = self._locks[chat_id] = asyncio.Lock()
        return lock


async def _default_log_bot_factory(settings: Any) -> Bot | None:
    return await build_log_bot_session(settings)


class _LogBotSession:
    """Lazily created log bot session, one per process (``get_me`` login on creation).

    ``None`` when ``LOG_BOT_TOKEN`` is empty OR Telegram rejects it (401 on ``get_me``, B7):
    the consumer ACKs and warns once per hour per process. A rejected token is not retried
    until ``bot_worker`` restarts (the same as the empty token); it is never dead-lettered.
    """

    def __init__(
        self, factory: LogBotFactory, settings: Any, *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._factory = factory
        self._settings = settings
        self._clock = clock
        self._lock = asyncio.Lock()
        self._bot: Any = None
        self._no_token = False
        self._misconfigured = False
        self._warned_at: float | None = None

    async def get(self) -> Any:
        async with self._lock:
            if self._bot is None and not self._no_token and not self._misconfigured:
                try:
                    self._bot = await self._factory(self._settings)  # login errors propagate
                    self._no_token = self._bot is None
                except TelegramUnauthorizedError:
                    self._misconfigured = True  # B7: "not configured", see the docstring
            if self._bot is not None:
                return self._bot
            now = self._clock()
            if self._warned_at is None or now - self._warned_at >= NO_TOKEN_WARNING_INTERVAL:
                self._warned_at = now
                if self._misconfigured:
                    _log.warning(
                        "tenant_log_skipped_misconfigured_token",
                        hint="LOG_BOT_TOKEN is rejected by Telegram (401): tenant log streams "
                        "are not delivered; fix the token and restart bot_worker",
                    )
                else:
                    _log.warning(
                        "tenant_log_skipped_no_token",
                        hint="LOG_BOT_TOKEN is empty: tenant log streams are not delivered",
                    )
            return None

    async def aclose(self) -> None:
        """Close the log bot session (``bot_worker`` shutdown, A7/B9); idempotent, errors are
        warnings only."""
        async with self._lock:
            bot, self._bot = self._bot, None
            if bot is None:
                return
            try:
                await bot.session.close()
            except Exception as exc:  # noqa: BLE001 - the shutdown must not fail here
                _log.warning("tenant_log_bot_close_failed", error=type(exc).__name__)


async def _notify_admins(
    holders: list[int],
    *,
    stream: LogStream,
    shop: str,
    reason: str,
    gettext: Callable[[str], str],
    settings: Any,
) -> None:
    """Personal Master Bot message to the ``tenants.manage`` holders; errors are warnings only."""
    token = settings.telegram.master_bot_token
    if token is None or not holders:
        _log.warning(
            "tenant_log_admin_notify_failed",
            reason="master_bot_token_unset" if token is None else "no_holders",
        )
        return
    text = gettext(
        "⚠️ Лог-канал «{stream}» магазина «{shop}» выключен автоматически.\n"
        "Причина: {reason}\n"
        "Настройте канал в карточке магазина → Лог-каналы."
    ).format(stream=stream_title(stream, gettext), shop=shop, reason=reason)
    try:
        bot = Bot(
            token.get_secret_value(), session=build_bot_session(master_bot_proxy_url(settings))
        )
        try:
            for telegram_user_id in holders:
                try:
                    await bot.send_message(telegram_user_id, text)
                except Exception as exc:  # noqa: BLE001 - notification must not break the ACK
                    _log.warning(
                        "tenant_log_admin_notify_failed",
                        reason="send_failed",
                        error=type(exc).__name__,
                        holder=telegram_user_id,
                    )
        finally:
            await bot.session.close()
    except Exception as exc:  # noqa: BLE001 - session build/close errors are warnings too
        _log.warning(
            "tenant_log_admin_notify_failed", reason="bot_session_failed", error=type(exc).__name__
        )


@dataclass(slots=True)
class TenantLogConsumer:
    """The registered subscriber plus the shutdown hook of its log bot session (A7/B9)."""

    handle: Callable[[dict[str, Any], RabbitMessage], Awaitable[None]]
    aclose: Callable[[], Awaitable[None]]


def register_tenant_log_consumer(
    broker: RabbitBroker,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    storage: StorageService,
    redis: Redis,
    settings: Any,
    bot_factory: LogBotFactory | None = None,
) -> TenantLogConsumer:
    """Subscribe to ``tenant.logs`` (production DLQ arguments, ``REJECT_ON_ERROR``).

    Explicit ``handle(body, message)`` signature (FastStream 0.7.8 DI rule). ``bot_factory``
    builds the log bot session (default: :func:`build_log_bot_session`) - tests inject a fake.
    """
    log_bot = _LogBotSession(bot_factory or _default_log_bot_factory, settings)
    limiter = SlidingWindowRateLimiter(
        redis,
        TENANT_LOG_CHAT_LIMIT_PER_MINUTE,
        window_seconds=RATE_WINDOW_SECONDS,
        key_prefix=RATE_KEY_PREFIX,
    )
    locks = _ChatLocks()

    async def send_with_retry(
        chat_id: int, call: Callable[[], Awaitable[Any]], *, tokens: int
    ) -> None:
        """One rate-limited send; RetryAfter waits (<= 120 s per sleep, <= 15 min in total)."""
        waited = 0.0
        while True:
            await limiter.acquire(chat_id, tokens=tokens)
            try:
                await call()
                return
            except TelegramRetryAfter as exc:
                pause = max(1.0, float(exc.retry_after) + 1.0)
                if waited + pause > RETRY_AFTER_TOTAL_WAIT:
                    raise _RetryAfterExhausted(
                        f"RetryAfter wait exceeded {RETRY_AFTER_TOTAL_WAIT}s"
                    ) from exc
                pause = min(pause, RETRY_AFTER_SINGLE_WAIT)
                waited += pause
                _log.info(
                    "tenant_log_retry_after_wait",
                    chat_id=chat_id,
                    retry_after=exc.retry_after,
                    pause=pause,
                    waited=waited,
                )
                await asyncio.sleep(pause)

    def send_captioned(bot: Any, chat_id: int, thread_id: int | None, plan: Plan) -> Any:
        """1 media -> send_photo/send_video, 2..10 -> send_media_group (caption on the first)."""
        caption = plan.caption
        first = plan.media[0]
        if len(plan.media) == 1:
            sender = getattr(bot, _MEDIA_SENDERS[first.kind])
            return sender(
                chat_id,
                first.file,
                caption=caption,
                message_thread_id=thread_id,
                parse_mode="HTML",
            )
        inputs = [
            (
                InputMediaPhoto(
                    media=item.file, caption=caption if index == 0 else None, parse_mode="HTML"
                )
                if item.kind == "photo"
                else InputMediaVideo(
                    media=item.file, caption=caption if index == 0 else None, parse_mode="HTML"
                )
            )
            for index, item in enumerate(plan.media)
        ]
        return bot.send_media_group(chat_id, inputs, message_thread_id=thread_id)

    async def deliver(envelope: Envelope, context: dict[str, Any]) -> tuple[int, int | None]:
        """Resolve the channel, render, send; returns ``(chat_id, thread_id)`` for the logs.

        Order (fix-plan 1): the ``(tenant_id, stream)`` lock is the FIRST await, so the
        deliveries of one stream are serialised in arrival order - FIFO inside ONE process only
        (with more than one ``bot_worker`` replica the order between replicas is NOT
        guaranteed; compose runs one). The log bot login (``get_me``) precedes the DB session
        (A4), media is loaded INSIDE the lock right before the send and dropped right after it
        (B1: no re-read bytes are kept while waiting for the lock).
        """
        async with locks((envelope.tenant_id, envelope.stream)):
            bot = await log_bot.get()
            if bot is None:
                return 0, None
            async with session_factory() as session:
                channel = await _enabled_channel(session, envelope.tenant_id, envelope.stream)
                if channel is None:
                    # R33 (task-06): info, not debug - the root level is INFO
                    # (app/core/process.py), a debug event never reached Loki.
                    _log.info(
                        "tenant_log_skipped_disabled",
                        tenant_id=str(envelope.tenant_id),
                        stream=envelope.stream.value,
                        type=envelope.event_type.value,
                    )
                    return 0, None
                language, timezone_id = await _render_context(session, envelope.tenant_id)
                chat_id, thread_id = int(channel.chat_id), channel.message_thread_id
            translation = gettext_module.translation(
                I18N_DOMAIN, str(LOCALES_DIR), languages=[language, DEFAULT_LOCALE], fallback=True
            )
            text = render_event(
                envelope.event_type,
                envelope.payload,
                gettext=translation.gettext,
                occurred_at=envelope.occurred_at,
                timezone_id=timezone_id,
            )
            media: list[Media] = []
            try:
                if envelope.event_type is TenantLogEventType.STOCK_UPLOAD:
                    media = await load_media(storage, envelope.payload.get("media_keys"), **context)
                elif envelope.event_type is TenantLogEventType.MAILING_STARTED:
                    # Fix-wave III, task 4: the mailing media rides with the start event.
                    media = await load_mailing_media(storage, envelope.payload, **context)
                plan = build_plan(text, media)
                try:
                    if plan.caption is not None:
                        await send_with_retry(
                            chat_id,
                            partial(send_captioned, bot, chat_id, thread_id, plan),
                            tokens=len(plan.media),
                        )
                    else:
                        for part in plan.texts:
                            await send_with_retry(
                                chat_id,
                                partial(
                                    bot.send_message,
                                    chat_id,
                                    part,
                                    message_thread_id=thread_id,
                                    parse_mode="HTML",
                                ),
                                tokens=1,
                            )
                        if plan.media:
                            await send_with_retry(
                                chat_id,
                                partial(send_captioned, bot, chat_id, thread_id, plan),
                                tokens=len(plan.media),
                            )
                except TelegramForbiddenError as exc:
                    raise _PermanentChannelError(f"TelegramForbiddenError: {exc.message}") from exc
                except TelegramBadRequest as exc:
                    if _PERMANENT_BAD_REQUEST.search(exc.message):
                        raise _PermanentChannelError(f"TelegramBadRequest: {exc.message}") from exc
                    raise
                _log.info(
                    "tenant_log_sent",
                    tenant_id=str(envelope.tenant_id),
                    stream=envelope.stream.value,
                    type=envelope.event_type.value,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    parts=len(plan.texts),
                    media=len(plan.media),
                    message_id=context.get("message_id"),  # B10
                    traceparent=context.get("traceparent"),
                )
            finally:
                media.clear()  # B1: the re-read bytes are released with the stream lock
            return chat_id, thread_id

    async def requeue(
        body: dict[str, Any],
        message: RabbitMessage,
        attempts: int,
        exc: BaseException,
        context: dict[str, Any],
    ) -> None:
        """Transient failure: requeue with the attempt header (cap 3), then dead-letter."""
        if attempts + 1 >= TRANSIENT_MAX_ATTEMPTS:
            _log.error(
                "tenant_log_dead_letter",
                reason="transient_exhausted",
                error=type(exc).__name__,
                **context,
            )
            raise RejectMessage(requeue=False) from exc
        headers = {**message.headers, ATTEMPT_HEADER: str(attempts + 1)}
        # B2: an outage of a few seconds must not burn all the attempts within milliseconds.
        backoff = min(2 * 2**attempts, TRANSIENT_BACKOFF_MAX)
        _log.warning(
            "tenant_log_requeue_transient",
            next_attempt=attempts + 1,
            backoff=backoff,
            error=type(exc).__name__,
            **context,
        )
        await asyncio.sleep(backoff)  # per task: other deliveries are not delayed
        try:
            await broker.publish(body, queue=TENANT_LOG_QUEUE, headers=headers, persist=True)
        except Exception as publish_error:  # noqa: BLE001 - keep the message: plain requeue
            raise NackMessage(requeue=True) from publish_error

    async def disable(
        envelope: Envelope, error: _PermanentChannelError, context: dict[str, Any]
    ) -> None:
        """Permanent error: switch the channel off by the system and notify the holders.

        D2 (fix-plan 3, variant 1): the shop, the language and the holders are read BEFORE the
        commit of the disable. A transient failure on that way rolls back - ``handle`` requeues
        and the redelivery repeats the WHOLE disable, so the holders get their message (the only
        transient that really reaches ``handle`` from here is a DB ``SQLAlchemyError``: a
        ``RedisError`` of ONE holder check is swallowed per holder by ``_manage_holders``). A
        transient failure AFTER the commit is accepted like the shutdown window below: warning
        ``tenant_log_channel_disable_post_commit_failed`` + ACK, never a requeue (the redelivery
        would ACK-skip the switched-off channel without the DM or dead-letter it).

        Accepted window (B8, in-doubt commit): a transient error on the very ``commit()`` of the
        disable (the connection is lost while the server may have committed) -> ``committed``
        stays ``False`` -> requeue -> the redelivery sees the channel already switched off and
        is ACKed without the DM; the DM is NOT re-sent.

        Shutdown window (B8, accepted and documented - fix-plan 1): a cancellation between the
        commit of the disable and the personal message leaves the channel OFF without the DM;
        the redelivery sees no enabled channel and is ACKed, the DM is NOT re-sent. The channel
        state is visible in the shop card -> "Log channels".

        Shutdown longer than ``graceful_timeout`` (15 s): in-flight deliveries are NOT cancelled
        by the broker stop; a delivery sleeping in a ``RetryAfter`` wait at the moment of the log
        bot session ``aclose()`` fails with ``RuntimeError("Session is closed")`` (not a transient
        here) -> DLQ; recovery is the manual replay from the DLQ described in the ops doc.
        """
        reason = error.reason.strip()[:200] or type(error).__name__
        committed = False
        try:
            async with session_factory() as session:
                # D2: everything the personal message needs is read BEFORE the commit - a
                # transient failure here rolls back and the redelivery repeats the whole disable.
                shop = await session.scalar(
                    select(Tenant.name).where(Tenant.id == envelope.tenant_id)
                )
                language = (await _render_context(session, envelope.tenant_id))[0]
                holders = await _manage_holders(
                    session, PermissionService(session, PermissionCache(redis))
                )
                changed = await TenantLogChannelService(session).disable_by_system(
                    envelope.tenant_id, envelope.stream.value, reason
                )
                committed = True
            _log.error(
                "tenant_log_channel_disabled",
                reason=reason,
                changed=changed is not None,
                holders=len(holders) if changed is not None else 0,
                **context,
            )
            if changed is not None and holders:
                translation = gettext_module.translation(
                    I18N_DOMAIN,
                    str(LOCALES_DIR),
                    languages=[language, DEFAULT_LOCALE],
                    fallback=True,
                )
                await _notify_admins(
                    holders,
                    stream=envelope.stream,
                    shop=str(shop or envelope.tenant_id),
                    reason=reason,
                    gettext=translation.gettext,
                    settings=settings,
                )
        except TRANSIENT_ERRORS as exc:
            if not committed:
                raise  # nothing is switched off yet: ``handle`` requeues, the redelivery retries
            # The channel is OFF already: a requeue would be ACK-skipped by the redelivery (no
            # enabled channel) without the DM or dead-lettered - accepted like the B8 window.
            _log.warning(
                "tenant_log_channel_disable_post_commit_failed",
                error=type(exc).__name__,
                **context,
            )

    async def handle(body: dict[str, Any], message: RabbitMessage) -> None:
        message_id = getattr(message, "message_id", None)
        traceparent = message.headers.get("traceparent")
        try:
            envelope = parse_envelope(body)
        except (KeyError, TypeError, ValueError) as exc:
            # B10: the message id + trace parent only - never the payload.
            _log.error(
                "tenant_log_dead_letter",
                reason="invalid_envelope",
                error=str(exc)[:200],
                message_id=message_id,
                traceparent=traceparent,
            )
            raise RejectMessage(requeue=False) from exc
        attempts = _attempts(message)
        context: dict[str, Any] = {
            "tenant_id": str(envelope.tenant_id),
            "stream": envelope.stream.value,
            "type": envelope.event_type.value,
            "attempt": attempts,
            "message_id": message_id,
            "traceparent": traceparent,
        }
        try:
            await deliver(envelope, context)
        except TRANSIENT_ERRORS as exc:
            await requeue(body, message, attempts, exc, context)
        except _PermanentChannelError as exc:
            try:
                await disable(envelope, exc, context)
            except TRANSIENT_ERRORS as transient:
                # A3 / D2: a DB hiccup BEFORE the commit of the disable is requeued, not
                # dead-lettered (the channel is still on, the redelivery repeats the whole
                # disable); a RedisError of one holder check is swallowed inside
                # ``_manage_holders``; after the commit ``disable`` ACKs with a warning itself.
                await requeue(body, message, attempts, transient, context)
        except (TelegramBadRequest, TelegramUnauthorizedError) as exc:
            _log.error(
                "tenant_log_dead_letter",
                reason="telegram_api_error",
                error=str(exc)[:200],
                **context,
            )
            raise RejectMessage(requeue=False) from exc

    broker.subscriber(
        RabbitQueue(
            TENANT_LOG_QUEUE, durable=True, arguments=cast(Any, TENANT_LOG_QUEUE_ARGUMENTS)
        ),
        channel=Channel(prefetch_count=TENANT_LOG_PREFETCH),  # B1 (OOM): bounded unacked
        ack_policy=AckPolicy.REJECT_ON_ERROR,
    )(handle)
    return TenantLogConsumer(handle=handle, aclose=log_bot.aclose)
