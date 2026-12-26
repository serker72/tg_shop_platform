"""Shared helpers of the Master Bot dialogs: DI lookup, actor, notices, error texts, mutations.

Texts that belong to a module are registered by that module when its dialog code is
imported (shared_kernel never imports ``app.modules.*``):

* :func:`register_error_texts` - a callable returning ``DomainError.code`` -> text; it is
  called on every lookup, so ``gettext`` uses the locale of the current update;
* :func:`register_stale_cache_texts` - cache kind -> callable returning the warning shown
  when a service reports that cache as not reset (:class:`StaleCacheReporting`).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from html import escape
from typing import Any, Final, Protocol, runtime_checkable

import structlog
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message
from aiogram.utils.markdown import hbold
from aiogram_dialog import DialogManager
from dishka.integrations.aiogram import CONTAINER_NAME

from app.core.i18n import gettext as _
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.presentation.tg_master.wizard_nav import nav_wizard_texts

__all__ = [
    "ALERT_LIMIT",
    "CONTAINER_NAME",
    "LABEL_LIMIT",
    "NOTICE_KEY",
    "NOTICE_POPUP_KEY",
    "REPLY_LIMIT",
    "ErrorTexts",
    "Outcome",
    "popup",
    "alert_text",
    "answer_alert",
    "event_of",
    "message_popup",
    "notice_and_alert",
    "popup_of_mutate",
    "reply_text",
    "StaleCacheReporting",
    "actor_id",
    "add_notice",
    "add_notice_and_alert",
    "compose",
    "denied_text",
    "error_text",
    "mutate",
    "nav_texts",
    "register_error_texts",
    "register_stale_cache_texts",
    "resolve",
    "set_notice",
    "short",
    "stale_cache_text",
]

NOTICE_KEY: Final = "notice"
#: Max length of a button caption (longer names are cut with "…").
LABEL_LIMIT: Final = 60

#: Provider of ``DomainError.code`` -> localized text (evaluated per lookup).
ErrorTexts = Callable[[], Mapping[str, str | Callable[..., str]]]

_error_text_providers: list[ErrorTexts] = []
_stale_cache_texts: dict[str, Callable[[], str]] = {}
_log = structlog.get_logger(__name__)


@runtime_checkable
class StaleCacheReporting(Protocol):
    """A write service that tells which caches its last call failed to reset."""

    @property
    def stale_caches(self) -> tuple[str, ...]: ...


def register_error_texts(provider: ErrorTexts) -> None:
    """Add the error texts of a module (idempotent; later providers win on a clash)."""
    if provider not in _error_text_providers:
        _error_text_providers.append(provider)


def register_stale_cache_texts(texts: Mapping[str, Callable[[], str]]) -> None:
    """Warning text per cache kind of :attr:`StaleCacheReporting.stale_caches`."""
    _stale_cache_texts.update(texts)


def actor_id(manager: DialogManager) -> int:
    user_id: int = manager.middleware_data["event_from_user"].id
    return user_id


async def resolve[T](manager: DialogManager, kind: type[T]) -> T:
    """Dependency from the Dishka REQUEST container of the current update."""
    result: T = await manager.middleware_data[CONTAINER_NAME].get(kind)
    return result


# --- texts ---------------------------------------------------------------------------------


def error_text(code: str | None, **details: object) -> str:
    """Localized text of a ``DomainError.code``; an unknown code -> generic text + log.

    ``details`` is the optional ``DomainError.details``: a provider may return a callable
    that formats the text from them (``product_in_use`` names its blockers).
    """
    messages: dict[str, Any] = {}
    for provider in _error_text_providers:
        messages.update(provider())
    if code in messages:
        message: str | Callable[..., str] = messages[code]
        if callable(message):
            return str(message(**details))
        return message
    if code is not None and code.startswith("invalid_"):
        return _("Некорректные данные.")
    _log.warning("master_bot_unknown_error_code", code=code)
    return _("Не удалось выполнить действие.")


def denied_text() -> str:
    return _("Нет доступа.")


def stale_cache_text(kind: str) -> str:
    """Warning of a not reset cache ``kind``; an unregistered kind -> generic text + log."""
    text = _stale_cache_texts.get(kind)
    if text is not None:
        return text()
    _log.warning("master_bot_unknown_stale_cache", kind=kind)
    return _("Изменение сохранено, но кэш обновится с задержкой.")


def short(text: str, limit: int = LABEL_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def set_notice(manager: DialogManager, text: str) -> None:
    manager.dialog_data[NOTICE_KEY] = text


def add_notice(manager: DialogManager, text: str) -> None:
    """Append a line to the pending notice (e.g. after the result of :func:`mutate`)."""
    current = manager.dialog_data.get(NOTICE_KEY) or ""
    manager.dialog_data[NOTICE_KEY] = f"{current}\n{text}" if current else text


# --- callback popups (BF1 F5-A; BF2 P2: every button outcome = notice + popup) ------------


#: Longest text of a callback popup (Telegram's ``answerCallbackQuery`` limit).
ALERT_LIMIT: Final = 200
#: Longest text of a reply message (Telegram's ``sendMessage`` limit).
REPLY_LIMIT: Final = 4096
#: ``middleware_data`` key with the id of the callback already answered with a popup in this
#: update: the first popup wins, a later notice of the same click only updates the window text.
NOTICE_POPUP_KEY: Final = "notice_popup"


def alert_text(text: str) -> str:
    """Popup text of a notice: one plain line (newlines / runs of spaces -> one space), at most
    :data:`ALERT_LIMIT` characters. Notices are plain gettext strings (no HTML/Markdown); a text
    whose hint must survive the cut is passed with the hint first (see the log channels dialog)."""
    plain = " ".join(text.split())
    return plain if len(plain) <= ALERT_LIMIT else plain[: ALERT_LIMIT - 1] + "…"


def reply_text(text: str) -> str:
    """Text of a reply message to the user's input (F6/BF3): the lines are kept (unlike a
    callback popup, a message may have several lines), at most :data:`REPLY_LIMIT` characters."""
    return text if len(text) <= REPLY_LIMIT else text[: REPLY_LIMIT - 1] + "…"


def event_of(manager: DialogManager) -> CallbackQuery | None:
    """The callback of the current update, or ``None`` (a text input, a getter, a manager stub
    without ``event``): only a callback is answered with ``answerCallbackQuery``; the message of
    a text input is answered by :func:`input_popup`."""
    event = getattr(manager, "event", None)
    return event if isinstance(event, CallbackQuery) else None


async def popup(callback: CallbackQuery | None, text: str, *, alert: bool = True) -> None:
    """Popup of ``callback``: a modal alert for a refusal, a toast for a success. A failed answer
    (Telegram unavailable, an expired callback) is logged at debug and never breaks the handler."""
    if callback is None:
        return
    try:
        await callback.answer(alert_text(text), show_alert=alert)
    except TelegramAPIError as error:
        _log.debug("master_bot_alert_failed", error=str(error))


def _popup_key(event: CallbackQuery | Message) -> Any:
    """Id of the answered event: the callback id, else the id of the user's message."""
    return getattr(event, "id", None) or getattr(event, "message_id", None) or id(event)


async def answer_alert(manager: DialogManager, text: str, *, alert: bool = True) -> None:
    """``alert`` of the current update, once per event (:data:`NOTICE_POPUP_KEY`): a callback
    (:func:`event_of`) is answered with ``answerCallbackQuery`` (a modal alert / a toast, the
    BF2 convention), the message of a text input (:func:`input_popup`) with one reply to the
    user's message (:func:`message_popup`; a modal alert is not available for a message). The
    notice in the window stays the primary channel; an update that has nothing to answer (a
    getter, a manager stub) is skipped."""
    event = getattr(manager, "event", None)
    if isinstance(event, Message):
        if not alert:
            return  # a success sends nothing - and does not spend the one reply of the update
        await _answer_once(manager, event, text, alert=True)
        return
    callback = event_of(manager)
    if callback is not None:
        await _answer_once(manager, callback, text, alert=alert)


async def _answer_once(
    manager: DialogManager, event: CallbackQuery | Message, text: str, *, alert: bool
) -> None:
    data = getattr(manager, "middleware_data", None)
    key = _popup_key(event)
    if isinstance(data, dict):
        if data.get(NOTICE_POPUP_KEY) == key:
            return
        data[NOTICE_POPUP_KEY] = key
    if isinstance(event, Message):
        await message_popup(event, text, alert=alert)
    else:
        await popup(event, text, alert=alert)


async def message_popup(event: Message, text: str, *, alert: bool) -> None:
    """Answer to the user's message (F6/BF3, owner's decision (a)). A modal alert exists for
    ``answerCallbackQuery`` only (Bot API; aiogram 3.31 ``Message.answer`` has no ``show_alert``),
    so a REFUSAL of a text input is ONE reply to the user's message (quoted - visibly tied to
    the input) besides the notice in the window; a success (``alert=False`` - a toast for the
    buttons) sends nothing. A failed send is logged at debug and never breaks the handler."""
    if not alert:
        return
    try:
        await event.reply(reply_text(text), allow_sending_without_reply=True)
    except TelegramAPIError as error:
        _log.debug("master_bot_alert_failed", error=str(error))


async def input_popup(manager: DialogManager, text: str, *, alert: bool) -> None:
    """Internal building block (not exported): the reply of a text input outcome WITHOUT a
    notice. The dialogs use :func:`notice_and_alert` / :func:`mutate` (the notice + the reply
    through :func:`answer_alert`); the tests exercise the message path through it."""
    event = getattr(manager, "event", None)
    if isinstance(event, Message):
        await message_popup(event, text, alert=alert)


async def notice_and_alert(
    manager: DialogManager, text: str, *, alert: bool = True, popup: str | None = None
) -> None:
    """``set_notice`` + :func:`answer_alert` of the same text (``popup`` - another text for the
    popup, e.g. a failure with its hint first)."""
    set_notice(manager, text)
    await answer_alert(manager, popup or text, alert=alert)


async def add_notice_and_alert(manager: DialogManager, text: str, *, alert: bool = False) -> None:
    """``add_notice`` + a toast (or an alert) of the ADDED text only (fix-wave A1: a compound
    notice would be cut at 200 characters in the popup; the window shows the whole notice)."""
    add_notice(manager, text)
    await answer_alert(manager, text, alert=alert)


async def popup_of_mutate(manager: DialogManager, *, ok: bool) -> None:
    """The notice just written by :func:`mutate` (the error text, «Готово.» / «Без изменений.»,
    stale-cache warnings) once more: an alert when refused, a toast when done."""
    notice = str(manager.dialog_data.get(NOTICE_KEY) or "")
    if notice:
        await answer_alert(manager, notice, alert=not ok)


def compose(manager: DialogManager, *lines: str) -> str:
    """Window text: the pending notice (shown once) followed by ``lines``."""
    notice = manager.dialog_data.pop(NOTICE_KEY, "") or ""
    body = "\n".join(line for line in lines if line)
    return f"{notice}\n\n{body}" if notice else body


def compose_heading(manager: DialogManager, title: str, *lines: str) -> str:
    """Like compose, but render a bold title and escape all plain-text content."""
    notice = manager.dialog_data.pop(NOTICE_KEY, "") or ""
    body = "\n".join((hbold(title), *(escape(line) for line in lines if line)))
    return f"{escape(notice)}\n\n{body}" if notice else body


def nav_texts() -> dict[str, Any]:
    # «Да»/«Нет» have a single source: :func:`nav_wizard_texts` of the wizard navigation.
    return {
        **{k: v for k, v in nav_wizard_texts().items() if k in {"btn_yes", "btn_no"}},
        "btn_back": _("⬅️ Назад"),
        "btn_activate": _("▶️ Активировать"),
        "btn_deactivate": _("⏸ Деактивировать"),
        "btn_delete": _("🗑 Удалить"),
        "btn_restore": _("♻️ Восстановить"),
    }


# --- mutations -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Outcome[T]:
    ok: bool
    value: T | None = None
    code: str | None = None


async def mutate[S, T](
    manager: DialogManager,
    kind: type[S],
    call: Callable[[S], Awaitable[T]],
    *,
    popup: bool = True,
) -> Outcome[T]:
    """Run one service mutation; the result (done / no change / error / stale cache)
    becomes a notice of the next rendered window and, for a button click, a popup (an alert when
    refused, a toast when done). ``popup=False`` - the handler shows its own notice afterwards
    (then it calls :func:`popup_of_mutate` / :func:`notice_and_alert` itself)."""
    service = await resolve(manager, kind)
    try:
        result = await call(service)
    except DomainError as error:
        _log.info("master_bot_action_rejected", code=error.code)
        # ``details`` (e.g. the blockers of ``product_in_use``) format the text, if any.
        text = error_text(error.code, **error.details)
        set_notice(manager, text)
        if popup:
            await answer_alert(manager, text, alert=True)
        return Outcome(ok=False, code=error.code)
    # ``_noop`` is the write services' "requested state already held" flag.
    notice = _("Без изменений.") if getattr(service, "_noop", False) else _("Готово.")
    if not getattr(service, "cache_invalidated", True):
        stale = service.stale_caches if isinstance(service, StaleCacheReporting) else ()
        warnings = [stale_cache_text(kind) for kind in stale] or [stale_cache_text("")]
        notice = "\n".join([notice, *dict.fromkeys(warnings)])
    set_notice(manager, notice)
    if popup:
        await answer_alert(manager, notice, alert=False)
    return Outcome(ok=True, value=result)


def media_error_text(code: str | None) -> str:
    """Human text for a ``MediaError`` code of the URL media download (task-01g)."""
    return {
        "media_url_scheme": _("Ссылка должна начинаться с http:// или https://."),
        "media_url_forbidden": _("Ссылка ведёт на закрытый или недоступный адрес."),
        "media_url_redirect": _("Ссылка ведёт на недопустимый адрес (перенаправление)."),
        "media_timeout": _("Сервер не ответил вовремя."),
        "media_too_large": _("Файл слишком большой (до 20 МБ)."),
        "media_content_type": _("Поддерживаются только изображения (JPEG/PNG/WebP/GIF) и MP4."),
        "media_magic": _("Файл не соответствует заявленному типу."),
        "media_unreachable": _("Не удалось скачать файл по ссылке."),
    }.get(code or "", _("Не удалось скачать файл по ссылке."))
