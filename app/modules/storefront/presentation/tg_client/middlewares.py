"""Outer update middlewares of the client bot (task 12).

Order in :func:`app.entrypoints.bot_worker.app.build_dispatcher`: tracing -> i18n ->
ClickLog -> Maintenance (ClickLog wraps Maintenance: a blocked update is logged with
``result="maintenance"``). Shared click-log mechanics live in
:mod:`app.shared_kernel.presentation.tg_clicklog`. Middlewares never write the DB
themselves: click-log goes to the ``ActivityLogger`` buffer, the locale loader reads
through its own read-only session. Private chats only (user decision, review A1): i18n
and the maintenance stub skip other chats, click-log still records every update.
``bot_id``/``telegram_bot_id``/``tenant_id`` come from ``BotRunner``'s
``dispatcher.feed_update(...)`` kwargs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Protocol
from uuid import UUID

import structlog
from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Chat, TelegramObject, Update, User
from aiogram.utils.i18n import I18n

from app.core.i18n import DEFAULT_LOCALE
from app.core.i18n import gettext as _
from app.modules.iam.language_resolver import resolve_language
from app.modules.logging.events import ActivityEvent
from app.modules.logging.models import utc_now
from app.modules.logging.ports import ActivityLogger
from app.shared_kernel.presentation.tg_clicklog import (
    MAINTENANCE_BLOCKED_KEY,
    MAINTENANCE_RESULT,
    TEXT_MARKER,
    describe_update,
    send_stub,
)

__all__ = [
    "LANGUAGE_CONTEXT_KEY",
    "LOCALE_KEY",
    "MAINTENANCE_BLOCKED_KEY",
    "MAINTENANCE_RESULT",
    "SOURCE",
    "TEXT_MARKER",
    "ClientClickLogMiddleware",
    "ClientI18nMiddleware",
    "ClientMaintenanceMiddleware",
    "LanguageContext",
    "LocaleLoader",
    "MaintenanceFlag",
    "describe_update",
]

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


class ClientClickLogMiddleware(BaseMiddleware):
    """Enqueue an ``ActivityEvent`` (``telegram_bot_id`` = ``bots.telegram_bot_id``).

    Wraps Maintenance: an update answered with the stub is logged with
    ``result="maintenance"``. Free text is replaced by :data:`TEXT_MARKER`; only the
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
                    result=MAINTENANCE_RESULT if data.get(MAINTENANCE_BLOCKED_KEY) else None,
                    created_at=created_at,
                )
            )
        except Exception as error:  # click-log must never break the update
            _log.warning("client_bot_click_log_failed", error=type(error).__name__)
