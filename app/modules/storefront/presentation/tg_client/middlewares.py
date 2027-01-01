"""Outer update middlewares of the client bot (task 12).

Order in :func:`app.entrypoints.bot_worker.app.build_dispatcher`: tracing -> i18n ->
ClickLog -> Maintenance -> Captcha (ClickLog wraps Maintenance: a blocked update is logged with
``result="maintenance"``; the captcha-blocked ones with ``result="captcha"``). Shared click-log
mechanics live in
:mod:`app.shared_kernel.presentation.tg_clicklog`. Middlewares never write the DB
themselves: click-log goes to the ``ActivityLogger`` buffer, the locale loader reads
through its own read-only session. Private chats only (user decision, review A1): i18n
and the maintenance stub skip other chats, click-log still records every update.
``bot_id``/``telegram_bot_id``/``tenant_id`` come from ``BotRunner``'s
``dispatcher.feed_update(...)`` kwargs.
"""

from __future__ import annotations

import math
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol, cast
from uuid import UUID

import structlog
from aiogram import BaseMiddleware, Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import DeleteMessage, SendMessage, SendPhoto
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Chat,
    Message,
    TelegramObject,
    Update,
    User,
)
from aiogram.utils.i18n import I18n
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.i18n import DEFAULT_LOCALE
from app.core.i18n import gettext as _
from app.modules.bot_manager.models import Customer
from app.modules.iam.language_resolver import resolve_language
from app.modules.iam.models import TenantSettings
from app.modules.logging.events import ActivityEvent
from app.modules.logging.models import utc_now
from app.modules.logging.ports import ActivityLogger
from app.modules.storefront.presentation.tg_client.captcha import (
    CAPTCHA_CALLBACK_PREFIX,
    ENABLED_CACHE_TTL_SECONDS,
    ERRORS_LIMIT,
    PAYLOAD_MAX_LENGTH,
    Challenge,
    TokenCheck,
    cache_enabled,
    captcha_keyboard,
    challenge_key,
    check_token,
    clear_errors,
    cooldown_remaining,
    delete_challenge,
    delete_payload,
    draw_challenge,
    get_cached_enabled,
    get_message_id,
    get_payload,
    rate_limit_key,
    register_error,
    remember_message,
    save_challenge,
    save_payload,
    start_cooldown,
    take_regenerate_slot,
    take_regeneration_slot,
)
from app.shared_kernel.presentation.tg_clicklog import (
    MAINTENANCE_BLOCKED_KEY,
    MAINTENANCE_RESULT,
    TEXT_MARKER,
    describe_update,
    send_stub,
)

__all__ = [
    "CAPTCHA_BLOCKED_KEY",
    "CAPTCHA_RESULT",
    "CAPTCHA_CALLBACK_PREFIX",
    "LANGUAGE_CONTEXT_KEY",
    "LOCALE_KEY",
    "MAINTENANCE_BLOCKED_KEY",
    "MAINTENANCE_RESULT",
    "MUTED_BLOCKED_KEY",
    "MUTED_RESULT",
    "RATE_LIMITED_BLOCKED_KEY",
    "RATE_LIMITED_RESULT",
    "SOURCE",
    "TEXT_MARKER",
    "CaptchaGate",
    "CaptchaState",
    "ClientCaptchaMiddleware",
    "ClientClickLogMiddleware",
    "ClientI18nMiddleware",
    "ClientMaintenanceMiddleware",
    "ClientRateLimitMiddleware",
    "ClientSanctionMiddleware",
    "CustomerCaptchaGate",
    "LanguageContext",
    "LocaleLoader",
    "MaintenanceFlag",
    "RateLimiterProtocol",
    "SanctionGate",
    "StartCommand",
    "StartFlow",
    "TenantRateLimitProvider",
    "describe_update",
    "parse_start",
]

#: ``data`` key set by :class:`ClientSanctionMiddleware` when a muted customer is blocked.
MUTED_BLOCKED_KEY: Final = "client_muted_blocked"
#: ``user_activity.result`` recorded for a muted update.
MUTED_RESULT: Final = "muted"
#: ``data`` key set by :class:`ClientRateLimitMiddleware` when an update exceeds the limit.
RATE_LIMITED_BLOCKED_KEY: Final = "client_rate_limited_blocked"
#: ``user_activity.result`` recorded for a rate-limited update.
RATE_LIMITED_RESULT: Final = "rate_limited"

#: ``data`` key of the resolved locale of the update author.
LOCALE_KEY: Final = "client_locale"
#: ``data`` key of the :class:`LanguageContext` loaded by :class:`ClientI18nMiddleware`.
LANGUAGE_CONTEXT_KEY: Final = "client_language_context"
#: ``user_activity.source`` of the client bot events.
SOURCE: Final = "client_bot"


@dataclass(frozen=True, slots=True)
class LanguageContext:
    """Live languages + defaults of one read, fed into :func:`resolve_language`."""

    choices: tuple[tuple[str, str], ...]
    tenant_default: str | None
    global_default: str | None

    def resolve(self, user_code: str | None) -> str:
        return resolve_language(
            user_code,
            self.tenant_default,
            active_codes={code for code, _name in self.choices},
            global_default=self.global_default,
        )


Handler = Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]]
#: ``(telegram_user_id, tenant_id, telegram language_code)`` -> (locale, languages read).
LocaleLoader = Callable[[int, UUID, str | None], Awaitable[tuple[str, LanguageContext]]]

_log = structlog.get_logger(__name__)


class MaintenanceFlag(Protocol):
    async def is_on(self) -> bool: ...


class SanctionGate(Protocol):
    async def is_muted(self, tenant_id: UUID, telegram_user_id: int) -> bool: ...


class RateLimiterProtocol(Protocol):
    async def try_acquire(
        self,
        key: int | str,
        *,
        tokens: int = 1,
        limit: int | None = None,
        window_seconds: float | None = None,
    ) -> bool: ...


class TenantRateLimitProvider(Protocol):
    async def get_limits(self, tenant_id: UUID) -> tuple[int | None, float | None]: ...


class ClientI18nMiddleware(BaseMiddleware):
    """Per-update locale = the resolved customer language (Q16/Q18), private chats only.

    The loaded :class:`LanguageContext` is put into ``data`` for the handlers (no second
    read). A loader failure never blocks the customer: the default locale is used (best
    effort). Without an i18n catalog, a user, a tenant or a private chat the update passes
    through as is.
    """

    def __init__(self, i18n: I18n | None, loader: LocaleLoader) -> None:
        self._i18n = i18n
        self._loader = loader

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        user: User | None = data.get("event_from_user")
        tenant_id: UUID | None = data.get("tenant_id")
        chat: Chat | None = data.get("event_chat")
        if (
            self._i18n is None
            or user is None
            or tenant_id is None
            or chat is None
            or chat.type != "private"
        ):
            return await handler(event, data)
        context: LanguageContext | None = None
        try:
            locale, context = await self._loader(user.id, tenant_id, user.language_code)
        except Exception as error:  # best effort: the customer flow must not break
            _log.warning(
                "client_bot_locale_load_failed",
                telegram_user_id=user.id,
                error=type(error).__name__,
            )
            locale = DEFAULT_LOCALE
        data[LOCALE_KEY] = locale
        if context is not None:
            data[LANGUAGE_CONTEXT_KEY] = context
        with self._i18n.context(), self._i18n.use_locale(locale):
            return await handler(event, data)


class ClientMaintenanceMiddleware(BaseMiddleware):
    """Maintenance on: block every customer (Q4); the localized stub is private-only."""

    def __init__(self, gate: MaintenanceFlag) -> None:
        self._gate = gate

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        if not await self._gate.is_on():
            return await handler(event, data)
        data[MAINTENANCE_BLOCKED_KEY] = True
        chat: Chat | None = data.get("event_chat")
        if chat is not None and chat.type == "private":
            try:
                await send_stub(
                    event, data.get("bot"), _("Идут технические работы. Попробуйте позже.")
                )
            except TelegramAPIError as error:  # blocked bot / stale callback: best effort
                _log.warning("client_bot_maintenance_stub_failed", error=type(error).__name__)
        return None


def _is_successful_payment(event: TelegramObject) -> bool:
    """Decision 2A (task-02): never drop an already charged ``successful_payment`` update."""
    return (
        isinstance(event, Update)
        and event.message is not None
        and event.message.successful_payment is not None
    )


class ClientSanctionMiddleware(BaseMiddleware):
    """Mute active: block the customer with ``send_stub`` and mark ``MUTED_BLOCKED_KEY``."""

    def __init__(self, gate: SanctionGate) -> None:
        self._gate = gate

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        if _is_successful_payment(event):
            return await handler(event, data)
        user: User | None = data.get("event_from_user")
        tenant_id: UUID | None = data.get("tenant_id")
        if user is None or tenant_id is None:
            return await handler(event, data)
        try:
            muted = await self._gate.is_muted(tenant_id, user.id)
        except Exception as error:  # fail open: sanction lookup must not kill the bot
            _log.warning("client_bot_sanction_check_failed", error=type(error).__name__)
            return await handler(event, data)
        if not muted:
            return await handler(event, data)
        data[MUTED_BLOCKED_KEY] = True
        chat: Chat | None = data.get("event_chat")
        if chat is not None and chat.type == "private":
            try:
                await send_stub(event, data.get("bot"), _("Вы ограничены в использовании бота."))
            except TelegramAPIError as error:  # blocked bot / stale callback: best effort
                _log.warning("client_bot_muted_stub_failed", error=type(error).__name__)
        return None


class ClientRateLimitMiddleware(BaseMiddleware):
    """Per-``(tenant, user)`` sliding-window limiter; blocks with ``send_stub`` (fail-open)."""

    def __init__(
        self,
        limiter: RateLimiterProtocol,
        *,
        default_limit: int,
        default_window_seconds: float,
        limits_provider: TenantRateLimitProvider | None = None,
    ) -> None:
        if default_limit < 1:
            raise ValueError("default_limit must be a positive integer")
        if not math.isfinite(default_window_seconds) or default_window_seconds <= 0:
            raise ValueError("default_window_seconds must be positive")
        self._limiter = limiter
        self._default_limit = int(default_limit)
        self._default_window_seconds = float(default_window_seconds)
        self._limits_provider = limits_provider

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        if _is_successful_payment(event):
            return await handler(event, data)
        user: User | None = data.get("event_from_user")
        tenant_id: UUID | None = data.get("tenant_id")
        if user is None or tenant_id is None:
            return await handler(event, data)
        limit = self._default_limit
        window = self._default_window_seconds
        if self._limits_provider is not None:
            try:
                tenant_limit, tenant_window = await self._limits_provider.get_limits(tenant_id)
                if tenant_limit is not None and tenant_limit >= 1:
                    limit = int(tenant_limit)
                if tenant_window is not None and math.isfinite(tenant_window) and tenant_window > 0:
                    window = float(tenant_window)
            except Exception as error:
                _log.warning("client_bot_rate_limit_settings_failed", error=type(error).__name__)
        allowed = await self._limiter.try_acquire(
            f"{tenant_id}:{user.id}",
            limit=limit,
            window_seconds=window,
        )
        if allowed:
            return await handler(event, data)
        data[RATE_LIMITED_BLOCKED_KEY] = True
        chat: Chat | None = data.get("event_chat")
        if chat is not None and chat.type == "private":
            try:
                await send_stub(
                    event,
                    data.get("bot"),
                    _("Слишком много запросов. Попробуйте через несколько секунд."),
                )
            except TelegramAPIError as error:  # blocked bot / stale callback: best effort
                _log.warning("client_bot_rate_limit_stub_failed", error=type(error).__name__)
        return None


class ClientClickLogMiddleware(BaseMiddleware):
    """Enqueue an ``ActivityEvent`` (``telegram_bot_id`` = ``bots.telegram_bot_id``).

    Wraps Maintenance: an update answered with the stub is logged with
    ``result="maintenance"``; a newcomer update blocked by the captcha with
    ``result="captcha"``. Free text is replaced by :data:`TEXT_MARKER`; only the
    ``/start`` command word is kept. Never raises.
    """

    def __init__(self, activity: ActivityLogger) -> None:
        self._activity = activity

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        user: User | None = data.get("event_from_user")
        telegram_bot_id: int | None = data.get("telegram_bot_id")
        if not isinstance(event, Update) or user is None or telegram_bot_id is None:
            return await handler(event, data)
        created_at = utc_now()
        try:
            return await handler(event, data)
        finally:
            self._log(event, user, data, telegram_bot_id, created_at)

    def _log(
        self,
        update: Update,
        user: User,
        data: dict[str, Any],
        telegram_bot_id: int,
        created_at: datetime,
    ) -> None:
        action_type, callback_data, button = describe_update(update)
        try:
            self._activity.log(
                ActivityEvent(
                    telegram_bot_id=telegram_bot_id,
                    action_type=action_type,
                    tenant_id=data.get("tenant_id"),
                    telegram_user_id=user.id,
                    username=user.username,
                    user_type="customer",
                    source=SOURCE,
                    callback_data=callback_data,
                    button=button,
                    result=(
                        MAINTENANCE_RESULT
                        if data.get(MAINTENANCE_BLOCKED_KEY)
                        else MUTED_RESULT
                        if data.get(MUTED_BLOCKED_KEY)
                        else RATE_LIMITED_RESULT
                        if data.get(RATE_LIMITED_BLOCKED_KEY)
                        else CAPTCHA_RESULT
                        if data.get(CAPTCHA_BLOCKED_KEY)
                        else None
                    ),
                    created_at=created_at,
                )
            )
        except Exception as error:  # click-log must never break the update
            _log.warning("client_bot_click_log_failed", error=type(error).__name__)


# --- first-/start captcha (milestone III, .tasks/captcha-first-start) --------------------

#: ``data`` flag set by the captcha middleware when it blocked the update.
CAPTCHA_BLOCKED_KEY: Final = "captcha_blocked"
#: ``user_activity.result`` of an update blocked by the first-``/start`` captcha.
CAPTCHA_RESULT: Final = "captcha"


@dataclass(frozen=True, slots=True)
class CaptchaState:
    """Gate read of one update: the tenant toggle and whether the ``customers`` row exists."""

    enabled: bool
    exists: bool


class CaptchaGate(Protocol):
    async def state(self, tenant_id: UUID, telegram_user_id: int) -> CaptchaState: ...


class CustomerCaptchaGate:
    """Tenant toggle (Redis-cached, 60 s) + the existence of the ``customers`` row.

    The stored ``language_code`` cannot tell a newcomer from "language not chosen yet"
    (discovery §1): what matters is the row itself, read BEFORE any upsert. Review W3: the
    toggle is cached per tenant in Redis (``sf:captcha:en:<tenant_id>``, TTL 60 s) - a
    disabled tenant costs no DB roundtrip at all; the ``customers`` EXISTS runs only when
    the toggle is on (cache "1" or the fresh SELECT said so). No invalidation: a toggle
    change in the shop settings applies within a minute (stated in the settings label).
    Redis failure on the cache = warning + the plain SELECT (availability fail-open; the
    gate is never skipped without data); a SELECT failure propagates to the middleware,
    which lets the customer through (gate fail-open).
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        redis: Redis | None = None,
        *,
        cache_ttl_seconds: int = ENABLED_CACHE_TTL_SECONDS,
    ) -> None:
        self._sessions = session_factory
        self._redis = redis
        self._ttl = cache_ttl_seconds

    async def state(self, tenant_id: UUID, telegram_user_id: int) -> CaptchaState:
        enabled = await self._cached_enabled(tenant_id)
        if enabled is False:
            return CaptchaState(enabled=False, exists=False)
        if enabled is None:
            enabled = await self._select_enabled(tenant_id)
            await self._remember(tenant_id, enabled)
            if not enabled:
                return CaptchaState(enabled=False, exists=False)
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(
                        exists().where(
                            Customer.tenant_id == tenant_id,
                            Customer.telegram_user_id == telegram_user_id,
                        )
                    )
                )
            ).one()
        return CaptchaState(enabled=True, exists=bool(row[0]))

    async def _cached_enabled(self, tenant_id: UUID) -> bool | None:
        if self._redis is None:
            return None
        try:
            return await get_cached_enabled(self._redis, tenant_id)
        except RedisError as error:  # the cache is an optimisation: read the DB instead
            _log.warning("client_bot_captcha_flag_cache_failed", error=type(error).__name__)
            return None

    async def _select_enabled(self, tenant_id: UUID) -> bool:
        async with self._sessions() as session:
            value = (
                await session.execute(
                    select(TenantSettings.is_captcha_enabled).where(
                        TenantSettings.tenant_id == tenant_id
                    )
                )
            ).scalar_one_or_none()
        return bool(value)  # no settings row: the toggle cannot be on

    async def _remember(self, tenant_id: UUID, enabled: bool) -> None:
        if self._redis is None:
            return
        try:
            await cache_enabled(self._redis, tenant_id, enabled, ttl_seconds=self._ttl)
        except RedisError as error:  # already logged by the read: one warning per update (WW4)
            _log.debug("client_bot_captcha_flag_cache_failed", error=type(error).__name__)


class StartFlow(Protocol):
    """Regular ``/start`` flow (upsert -> language choice) run after a correct answer."""

    async def __call__(
        self,
        *,
        bot: Bot,
        user: User,
        chat_id: int,
        bot_id: UUID,
        tenant_id: UUID,
        client_language_context: LanguageContext | None,
        payload: str | None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class StartCommand:
    #: Raw deep-link argument of ``/start <payload>`` (<= 64 chars); None when absent.
    payload: str | None


#: ``CommandStart`` shape: the command alone, with a bot mention, with an argument after
#: any whitespace (``/start\nref`` too). Review WW8.
_START_RE: Final = re.compile(r"^/start(?:@\S+)?(?:\s+(\S.*))?$", re.DOTALL)


def parse_start(message: Message) -> StartCommand | None:
    """``/start`` with its RAW argument cut to the Telegram deep-link limit; None otherwise."""
    match = _START_RE.match(message.text or "")
    if match is None:
        return None
    payload = (match.group(1) or "").strip()[:PAYLOAD_MAX_LENGTH]
    return StartCommand(payload=payload or None)


def _cooldown_text(seconds: int) -> str:
    return _("Слишком много неверных ответов. Попробуйте снова через {seconds} сек.").format(
        seconds=seconds
    )


def _unavailable_text() -> str:
    return _("Проверка временно недоступна. Нажмите /start, чтобы получить новое задание.")


async def _send_text(bot: Bot | None, chat_id: int, text: str) -> None:
    if bot is None:
        return
    try:
        await bot(SendMessage(chat_id=chat_id, text=text))
    except TelegramAPIError as error:  # blocked bot etc.: best effort
        _log.warning("client_bot_captcha_send_failed", error=type(error).__name__)


async def _delete_message(bot: Bot | None, chat_id: int | None, message_id: int | None) -> None:
    if bot is None or chat_id is None or message_id is None:
        return
    try:
        await bot(DeleteMessage(chat_id=chat_id, message_id=message_id))
    except TelegramAPIError as error:  # benign: the picture is already gone
        _log.debug("client_bot_captcha_delete_failed", error=type(error).__name__)


async def _alert(callback: CallbackQuery, text: str | None) -> None:
    """Best effort: an alert with the text, a plain spinner clear (``answer()``) without."""
    try:
        if text is None:
            await callback.answer()
        else:
            await callback.answer(text, show_alert=True)
    except TelegramAPIError as error:  # stale query: best effort
        _log.debug("client_bot_captcha_callback_answer_failed", error=type(error).__name__)


class ClientCaptchaMiddleware(BaseMiddleware):
    """First-``/start`` captcha of newcomers; after Maintenance, before the routers.

    A newcomer (no ``customers`` row, captcha enabled for the tenant) may only send
    ``/start`` (draws the challenge, the raw payload is kept in Redis) and press the captcha
    buttons; anything else gets a reminder and is logged as ``result="captcha"``. A correct
    token deletes the challenge and runs the regular ``/start`` flow with the stored payload.
    Redis down: the gate is fail-open (the regular flow runs), the token check is
    fail-closed (never accepted). Independent of ``is_store_open`` - registration stays
    allowed while the shop is closed. Every button press is answered exactly once (review
    W5) and logged as ``client_bot_captcha_answer`` without tokens/answers (WW11).
    """

    def __init__(self, gate: CaptchaGate, redis: Redis, start_flow: StartFlow) -> None:
        self._gate = gate
        self._redis = redis
        self._start_flow = start_flow

    async def __call__(self, handler: Handler, event: TelegramObject, data: dict[str, Any]) -> Any:
        if not isinstance(event, Update):
            return await handler(event, data)
        user: User | None = data.get("event_from_user")
        chat: Chat | None = data.get("event_chat")
        tenant_id: UUID | None = data.get("tenant_id")
        bot_id: UUID | None = data.get("bot_id")
        message, callback = event.message, event.callback_query
        if (
            user is None
            or chat is None
            or chat.type != "private"
            or tenant_id is None
            or bot_id is None
            or (message is None and callback is None)
        ):
            return await handler(event, data)
        try:
            state = await self._gate.state(tenant_id, user.id)
        except Exception as error:  # fail-open: a broken gate read never blocks the customer
            _log.warning("client_bot_captcha_gate_failed", error=type(error).__name__)
            return await handler(event, data)
        if not state.enabled or state.exists:
            return await handler(event, data)
        if message is not None:
            command = parse_start(message)
            if command is None:
                await self._block(event, data)
                return None
            await self._on_start(
                message,
                data,
                bot_id=bot_id,
                tenant_id=tenant_id,
                telegram_user_id=user.id,
                payload=command.payload,
            )
            return None
        if callback is None:
            return await handler(event, data)
        if callback.data is not None and callback.data.startswith(CAPTCHA_CALLBACK_PREFIX):
            await self._on_answer(
                callback, data, bot_id=bot_id, tenant_id=tenant_id, telegram_user_id=user.id
            )
            return None
        await self._block(event, data)
        return None

    async def _block(self, event: Update, data: dict[str, Any]) -> None:
        data[CAPTCHA_BLOCKED_KEY] = True
        try:
            await send_stub(event, data.get("bot"), _("Сначала пройдите проверку."))
        except TelegramAPIError as error:
            _log.warning("client_bot_captcha_reminder_failed", error=type(error).__name__)

    async def _registered(self, tenant_id: UUID, telegram_user_id: int) -> bool:
        """Second gate read after a stale token (review W6/WW3): "no check needed" = the
        toggle went off OR the customer row exists; unknown -> treat as newcomer."""
        try:
            state = await self._gate.state(tenant_id, telegram_user_id)
            return not state.enabled or state.exists
        except Exception as error:
            _log.warning("client_bot_captcha_gate_failed", error=type(error).__name__)
            return False

    async def _verified(
        self,
        data: dict[str, Any],
        *,
        bot: Bot | None,
        user: User,
        chat_id: int,
        bot_id: UUID,
        tenant_id: UUID,
        payload: str | None,
    ) -> None:
        await self._start_flow(
            bot=cast(Bot, bot),
            user=user,
            chat_id=chat_id,
            bot_id=bot_id,
            tenant_id=tenant_id,
            client_language_context=data.get(LANGUAGE_CONTEXT_KEY),
            payload=payload,
        )

    async def _draw(self, data: dict[str, Any], chat_id: int) -> Challenge | None:
        """Render off the loop; a font/Pillow failure never breaks the update (review W4)."""
        try:
            return await draw_challenge()
        except Exception as error:
            _log.warning(
                "client_bot_captcha_render_failed", error=type(error).__name__, exc_info=True
            )
            await _send_text(data.get("bot"), chat_id, _unavailable_text())
            return None

    async def _on_start(
        self,
        message: Message,
        data: dict[str, Any],
        *,
        bot_id: UUID,
        tenant_id: UUID,
        telegram_user_id: int,
        payload: str | None,
    ) -> None:
        bot: Bot | None = data.get("bot")
        user: User = data["event_from_user"]
        key = challenge_key(bot_id, telegram_user_id)
        try:
            remaining = await cooldown_remaining(self._redis, bot_id, telegram_user_id)
            if remaining > 0:
                await _send_text(bot, message.chat.id, _cooldown_text(remaining))
                return
            if not await take_regeneration_slot(self._redis, bot_id, telegram_user_id):
                await _send_text(
                    bot, message.chat.id, _("Проверка уже отправлена. Решите пример на картинке.")
                )
                return
            await save_payload(self._redis, bot_id, telegram_user_id, payload)
            stale = await get_message_id(self._redis, key)
        except RedisError as error:
            # Gate fail-open (task-spec (б)): not a money path, the customer is let through.
            _log.warning("client_bot_captcha_gate_open", error=type(error).__name__)
            await self._verified(
                data,
                bot=bot,
                user=user,
                chat_id=message.chat.id,
                bot_id=bot_id,
                tenant_id=tenant_id,
                payload=payload,
            )
            return
        challenge = await self._draw(data, message.chat.id)
        if challenge is None:
            await self._release_start_slot(bot_id, telegram_user_id)
            return  # the customer is told to retry; /start itself is not broken (W4)
        try:
            await save_challenge(self._redis, key, challenge, payload=payload)
        except RedisError as error:
            _log.warning("client_bot_captcha_gate_open", error=type(error).__name__)
            await self._verified(
                data,
                bot=bot,
                user=user,
                chat_id=message.chat.id,
                bot_id=bot_id,
                tenant_id=tenant_id,
                payload=payload,
            )
            return
        await _delete_message(bot, message.chat.id, stale)  # picture of the previous task
        await self._send(
            data,
            challenge,
            key,
            message.chat.id,
            _("Проверка: решите пример на картинке."),
            bot_id=bot_id,
            telegram_user_id=telegram_user_id,
        )

    async def _release_start_slot(self, bot_id: UUID, telegram_user_id: int) -> None:
        """Review WW2: the /start slot was taken but nothing was drawn - free it for a retry."""
        try:
            await self._redis.delete(rate_limit_key(bot_id, telegram_user_id))
        except RedisError as error:  # best effort: the slot expires by itself in 10 s
            _log.debug("client_bot_captcha_slot_release_failed", error=type(error).__name__)

    async def _send(
        self,
        data: dict[str, Any],
        challenge: Challenge,
        key: str,
        chat_id: int,
        caption: str,
        *,
        bot_id: UUID,
        telegram_user_id: int,
    ) -> None:
        bot: Bot | None = data.get("bot")
        if bot is None:
            return
        try:
            sent = await bot(
                SendPhoto(
                    chat_id=chat_id,
                    photo=BufferedInputFile(challenge.png, filename="captcha.png"),
                    caption=caption,
                    reply_markup=captcha_keyboard(challenge),
                )
            )
        except TelegramAPIError as error:  # blocked bot etc.: best effort
            _log.warning("client_bot_captcha_send_failed", error=type(error).__name__)
            return
        _log.info(
            "client_bot_captcha_issued", telegram_user_id=telegram_user_id, bot_id=str(bot_id)
        )
        try:
            await remember_message(self._redis, key, sent.message_id)
        except RedisError as error:  # the picture stays: its tokens are invalid anyway
            _log.warning("client_bot_captcha_remember_failed", error=type(error).__name__)

    async def _take_regenerate_slot(self, bot_id: UUID, telegram_user_id: int) -> bool:
        """Review W2: a button-press regeneration is slotted separately (SETNX EX 3)."""
        try:
            return await take_regenerate_slot(self._redis, bot_id, telegram_user_id)
        except RedisError as error:
            _log.warning("client_bot_captcha_slot_failed", error=type(error).__name__)
            return False

    async def _regenerate(
        self,
        data: dict[str, Any],
        key: str,
        chat_id: int,
        caption: str,
        *,
        bot_id: UUID,
        telegram_user_id: int,
        payload: str | None,
    ) -> None:
        # New example -> new answer -> new decoys -> new layout; the old tokens die.
        challenge = await self._draw(data, chat_id)
        if challenge is None:
            return
        try:
            await save_challenge(self._redis, key, challenge, payload=payload)
        except RedisError as error:
            _log.warning("client_bot_captcha_regenerate_failed", error=type(error).__name__)
            await _send_text(data.get("bot"), chat_id, _unavailable_text())
            return
        await self._send(
            data, challenge, key, chat_id, caption, bot_id=bot_id, telegram_user_id=telegram_user_id
        )

    async def _on_answer(
        self,
        callback: CallbackQuery,
        data: dict[str, Any],
        *,
        bot_id: UUID,
        tenant_id: UUID,
        telegram_user_id: int,
    ) -> None:
        bot: Bot | None = data.get("bot")
        key = challenge_key(bot_id, telegram_user_id)
        chat_id = (
            callback.message.chat.id if isinstance(callback.message, Message) else telegram_user_id
        )
        message_id = callback.message.message_id if isinstance(callback.message, Message) else None
        token = (callback.data or "").removeprefix(CAPTCHA_CALLBACK_PREFIX)
        check: TokenCheck | None = None
        outcome = "EXPIRED"
        payload: str | None = None
        errors = 0
        cooldown_left = 0
        try:
            remaining = await cooldown_remaining(self._redis, bot_id, telegram_user_id)
            if remaining > 0:
                outcome, cooldown_left = "COOLDOWN", remaining
            else:
                payload = await get_payload(
                    self._redis, key, bot_id=bot_id, telegram_user_id=telegram_user_id
                )
                check = await check_token(self._redis, key, token)
                if check is TokenCheck.CORRECT:
                    outcome = "CORRECT"
                    await delete_challenge(self._redis, key)
                    await delete_payload(self._redis, bot_id, telegram_user_id)
                    await clear_errors(self._redis, bot_id, telegram_user_id)
                elif check is TokenCheck.WRONG:
                    outcome = "WRONG"
                    errors = await register_error(self._redis, bot_id, telegram_user_id)
                    if errors >= ERRORS_LIMIT:
                        await start_cooldown(self._redis, bot_id, telegram_user_id)
                        await clear_errors(self._redis, bot_id, telegram_user_id)
                        await delete_challenge(self._redis, key)
                        cooldown_left = await cooldown_remaining(
                            self._redis, bot_id, telegram_user_id
                        )
                else:
                    outcome = "EXPIRED"
        except RedisError as error:
            # Fail-closed (task-spec (б)): a token is never accepted on a storage failure.
            _log.warning("client_bot_captcha_check_failed", error=type(error).__name__)
            if check is None:
                outcome = "REDIS_ERROR"  # nothing is known about the token
            else:
                errors = 0  # review WW9: the cooldown did not start - never "через 0 сек."

        def logged(result: str) -> None:
            _log.info(
                "client_bot_captcha_answer",
                result=result,
                errors=errors,
                telegram_user_id=str(telegram_user_id),
                bot_id=str(bot_id),
            )

        if outcome in ("EXPIRED", "REDIS_ERROR") and await self._registered(
            tenant_id, telegram_user_id
        ):
            # Review W6: a consumed token clicked twice / cross-worker - the customer already
            # passed: no new picture, just clear the spinner.
            logged(outcome)
            await _alert(callback, None)
            return
        if outcome == "COOLDOWN":
            logged(outcome)
            await _alert(callback, _cooldown_text(cooldown_left))
            return
        replacing = outcome in ("CORRECT", "REDIS_ERROR") or (
            outcome == "WRONG" and errors >= ERRORS_LIMIT
        )
        if replacing:  # the pressed buttons are dead for good: the picture goes now
            await _delete_message(bot, chat_id, message_id)
        if outcome == "CORRECT":
            logged(outcome)
            await _alert(callback, None)
            await self._verified(
                data,
                bot=bot,
                user=callback.from_user,
                chat_id=chat_id,
                bot_id=bot_id,
                tenant_id=tenant_id,
                payload=payload,
            )
            return
        if outcome == "REDIS_ERROR":
            logged(outcome)
            await _alert(callback, None)
            await _send_text(bot, chat_id, _unavailable_text())
            return
        if outcome == "WRONG" and errors >= ERRORS_LIMIT:
            logged(outcome)
            await _alert(callback, None)
            await _send_text(bot, chat_id, _cooldown_text(cooldown_left))
            return
        caption = (
            _("Неверно. Решите новый пример.")
            if outcome == "WRONG"
            else _("Задание устарело. Решите новый пример.")
        )
        if not await self._take_regenerate_slot(bot_id, telegram_user_id):
            # Review W2: an unknown/stale token must not be a free PNG generator.
            # Review W1: nothing is deleted here - the picture stays until a new one exists.
            logged("SLOT_REFUSED")
            if outcome == "WRONG":
                # The pressed token is consumed, the other 5 buttons stay valid: the customer
                # keeps solving the same picture.
                await _alert(callback, _("Неверно. Решите пример на картинке."))
            else:
                await _alert(
                    callback, _("Задание устарело. Нажмите /start, чтобы получить новое задание.")
                )
            return
        logged(outcome)
        await _alert(callback, None)
        await _delete_message(bot, chat_id, message_id)  # old task -> render -> send (W1)
        await self._regenerate(
            data,
            key,
            chat_id,
            caption,
            bot_id=bot_id,
            telegram_user_id=telegram_user_id,
            payload=payload,
        )
