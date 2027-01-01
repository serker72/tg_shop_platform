"""Tenant log channels dialog (milestone III, tenant-log-streams W4): the 3 streams of a shop.

Shop card («Лог-каналы», global ``tenants.manage``) -> list of ``clients`` / ``catalog`` /
``ops`` with their state -> stream window (chat id, forum topic, on/off, test send) -> chat id /
topic input. ``when`` of the widgets is render-only, so every getter and handler re-checks the
shop scope (:func:`load_tenant`) and ``tenants.manage`` on the server; the mutations are
authorized again by :class:`~app.modules.iam.log_channel_service.TenantLogChannelService`.

The test send goes straight from the handler through the log service bot
(:func:`~app.shared_kernel.infrastructure.telegram_session.build_log_bot_session`,
``LOG_BOT_TOKEN``) - the same bot the ``bot_worker`` consumer uses. A failed test never switches
the channel off (only the consumer does so on permanent Telegram errors) and is logged as
``tenant_log_test_send_failed``; both Telegram calls (login, send) are bounded by
:data:`_TEST_TIMEOUT`.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from html import escape
from operator import itemgetter
from typing import Any, Final
from uuid import UUID, uuid4

import structlog
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramUnauthorizedError,
)
from aiogram.types import CallbackQuery, Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Column, Group, Select, SwitchTo
from aiogram_dialog.widgets.text import Format, Multi

from app.core.config import Settings
from app.core.i18n import gettext as _
from app.modules.iam.chat_ids import parse_chat_id, parse_thread_id
from app.modules.iam.log_channel_service import UNSET, TenantLogChannelService, UnsetTopic
from app.modules.iam.models import LOG_STREAMS, Tenant, TenantLogChannel
from app.modules.iam.permissions import (
    SHOP_LOG_CHANNELS,
    TENANTS_MANAGE,
)
from app.modules.iam.presentation.tg_master.common import load_tenant, snapshot_of
from app.modules.iam.presentation.tg_master.states import LogChannelsSG
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.infrastructure.telegram_session import build_log_bot_session
from app.shared_kernel.presentation.tg_master.common import (
    NOTICE_KEY,
    actor_id,
    answer_alert,
    compose,
    compose_heading,
    denied_text,
    error_text,
    mutate,
    nav_texts,
    notice_and_alert,
    popup_of_mutate,
    resolve,
)
from app.shared_kernel.presentation.tg_master.shop_heading import make_shop_heading_getter
from app.shared_kernel.presentation.tg_master.wizard_nav import nav_menu_row, nav_texts_getter
from app.shared_kernel.timezones import format_dt

__all__ = [
    "ChatIdClearNotAllowed",
    "log_channels_dialog",
    "parse_required_chat_id",
]

_log = structlog.get_logger(__name__)

#: aiogram error descriptions of a lost topic / chat (same wording as the consumer's regex).
_THREAD_NOT_FOUND: Final = re.compile(r"message thread not found", re.IGNORECASE)
_CHAT_NOT_FOUND: Final = re.compile(r"chat not found", re.IGNORECASE)
#: Longest Telegram error description shown in the notice / written to the log.
_DESCRIPTION_LIMIT: Final = 200
#: One Telegram call of the test send (login, send) may take this long. aiogram's own default is
#: 60 s per call, which kept the callback spinner up to ~2 min when Telegram does not answer.
_TEST_TIMEOUT: Final = 15.0


class ChatIdClearNotAllowed(ValueError):
    """``-`` in the chat id input: a channel can not exist without a chat.

    UX decision (W4): the chat id is never cleared - the stream is switched off with the
    «Выключить» button instead, so the input reports the mistake and keeps the channel.
    """


def parse_required_chat_id(text: str) -> int:
    """Chat id of the stream input; ``-`` (clear) is refused with :class:`ChatIdClearNotAllowed`."""
    value = parse_chat_id(text)
    if value is None:
        raise ChatIdClearNotAllowed("chat id is required")
    return value


# --- access / data -----------------------------------------------------------------------


def _can_manage(manager: DialogManager, tenant_id: UUID | None = None) -> bool:
    """``tenants.manage`` (global) OR the granular ``shop.log_channels`` of this shop (task-01a)."""
    snapshot = snapshot_of(manager)
    return snapshot.decide(TENANTS_MANAGE).allowed or (
        tenant_id is not None
        and snapshot.decide(SHOP_LOG_CHANNELS, _parse_uuid(tenant_id) or uuid4()).allowed
    )


def _parse_uuid(value: Any) -> UUID | None:
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


def _stream(manager: DialogManager) -> str:
    stream = str(manager.dialog_data.get("stream", ""))
    return stream if stream in LOG_STREAMS else ""


def _tenant_id(manager: DialogManager) -> Any:
    """Shop id of the nested dialog: ``manager.start(..., data=...)`` -> ``start_data``."""
    data = manager.start_data
    return data.get("tenant_id") if isinstance(data, dict) else None


async def _scope(manager: DialogManager) -> tuple[Tenant | None, str]:
    """``(shop, refusal text)``: the shop of the dialog while the actor may read it and holds
    ``shop.log_channels`` for it (or ``tenants.manage``); a deleted / foreign / unknown shop ->
    ``tenant_not_found`` (text empty when the shop is returned)."""
    tenant_id = _tenant_id(manager)
    if not _can_manage(manager, tenant_id):
        return None, denied_text()  # no right (checked before any read of the shop)
    found = await load_tenant(manager, tenant_id)
    if found is None or found[0].is_deleted:
        return None, error_text("tenant_not_found")
    return found[0], ""


async def _service(manager: DialogManager) -> TenantLogChannelService:
    return await resolve(manager, TenantLogChannelService)


async def _channel(manager: DialogManager, tenant: Tenant, stream: str) -> TenantLogChannel | None:
    """Current channel of the stream; a refused read becomes a notice and "not configured"."""
    try:
        return await (await _service(manager)).get_channel(actor_id(manager), tenant.id, stream)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return None


def _stream_title(stream: str) -> str:
    """Same titles as ``tenant_logs.stream_title`` of the consumer (msgid shared in the catalog)."""
    return {
        "clients": _("Клиенты"),
        "catalog": _("Каталог"),
        "ops": _("Операции"),
        "stock": _("Загрузки и одобрения товара"),
    }.get(stream, stream)


def _stream_line(stream: str, channel: TenantLogChannel | None) -> str:
    """List row: ✅ on / ⛔ off with the chat (+ topic), ⚪ not configured."""
    title = _stream_title(stream)
    if channel is None:
        return _("⚪ {title} — не настроен").format(title=title)
    where = str(channel.chat_id)
    if channel.message_thread_id is not None:
        where += _(", топик #{thread}").format(thread=channel.message_thread_id)
    template = _("✅ {title} — {where}") if channel.is_enabled else _("⛔ {title} — {where}")
    return template.format(title=title, where=where)


def _state_line(channel: TenantLogChannel | None) -> str:
    if channel is None:
        return _("Состояние: ⚪ не настроен")
    return _("Состояние: ✅ включён") if channel.is_enabled else _("Состояние: ⛔ выключен")


def _refused(manager: DialogManager, text: str, **extra: Any) -> dict[str, Any]:
    """Refusal window: ``text`` and only the nav buttons. A pending notice with the same text (set
    by :func:`_channel` right before the re-render) is shown once."""
    if manager.dialog_data.get(NOTICE_KEY) == text:
        manager.dialog_data.pop(NOTICE_KEY, None)
    return {"text": escape(compose(manager, text)), **extra, **nav_texts()}


# --- getters -----------------------------------------------------------------------------


async def list_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    empty: dict[str, Any] = {"streams": []}
    tenant, refusal = await _scope(dialog_manager)
    if tenant is None:
        return _refused(dialog_manager, refusal, **empty)
    try:
        channels = await (await _service(dialog_manager)).list_channels(
            actor_id(dialog_manager), tenant.id
        )
    except DomainError as error:
        return _refused(dialog_manager, error_text(error.code), **empty)
    by_stream = {channel.stream: channel for channel in channels}
    return {
        "text": compose_heading(
            dialog_manager,
            _("Лог-каналы"),
            _(
                "Три потока событий магазина доставляются сервис-ботом логов в ваши чаты. "
                "Нажмите на поток, чтобы настроить канал."
            ),
        ),
        "streams": [
            (stream, _stream_line(stream, by_stream.get(stream))) for stream in LOG_STREAMS
        ],
        **nav_texts(),
    }


async def stream_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    stream = _stream(dialog_manager)
    if not stream:
        return _refused(dialog_manager, error_text("invalid_log_stream"), allowed=False)
    tenant, refusal = await _scope(dialog_manager)
    if tenant is None:
        return _refused(dialog_manager, refusal, allowed=False)
    try:
        channel = await (await _service(dialog_manager)).get_channel(
            actor_id(dialog_manager), tenant.id, stream
        )
    except DomainError as error:  # e.g. ``tenants.manage`` revoked in the open dialog
        return _refused(
            dialog_manager,
            error_text(error.code),
            allowed=False,
            has_channel=False,
            has_thread=False,
        )
    lines = [_state_line(channel)]
    if channel is not None:
        lines.append(_("chat_id: {chat_id}").format(chat_id=channel.chat_id))
        if channel.message_thread_id is not None:
            lines.append(_("Топик форума: #{thread}").format(thread=channel.message_thread_id))
    lines += [
        _(
            "Подсказка:\n"
            "• chat_id — отрицательное число вида -100…\n"
            "• топик — id темы форума (для обычных чатов не задаётся)\n"
            "• смена chat_id или топика включает поток\n"
            "Сообщения отправляет сервис-бот логов — он должен быть участником чата с правом "
            "отправки (для форума — управления темами)."
        ),
    ]
    has_channel = channel is not None
    has_thread = has_channel and channel.message_thread_id is not None  # type: ignore[union-attr]
    enabled = has_channel and channel.is_enabled  # type: ignore[union-attr]
    return {
        "text": compose_heading(
            dialog_manager, _("Поток «{title}»").format(title=_stream_title(stream)), *lines
        ),
        "has_channel": has_channel,
        "has_thread": has_thread,
        "allowed": True,
        "btn_chat": _("🆔 Задать chat_id"),
        "btn_thread": _("#️⃣ Задать топик"),
        "btn_clear_thread": _("❌ Убрать топик"),
        "btn_toggle": _("⏸ Выключить") if enabled else _("▶️ Включить"),
        "btn_test": _("📤 Тестовая отправка"),
        **nav_texts(),
    }


async def prompt_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    prompts = {
        LogChannelsSG.chat_input: "\n".join(
            (
                _(
                    "Введите <b>chat_id</b> группы или канала числом, например "
                    "<code>-1001234567890</code>."
                ),
                _("Сервис-бот логов должен быть участником чата."),
                _(
                    "При смене <b>chat_id</b> топик сбрасывается — задайте его заново при "
                    "необходимости."
                ),
                _("<b>chat_id</b> нельзя очистить — поток отключается кнопкой «Выключить»."),
            )
        ),
        LogChannelsSG.thread_input: _(
            "Введите id темы форума положительным числом или «-», чтобы убрать топик. "
            "Изменение топика включает поток."
        ),
    }
    state = dialog_manager.current_context().state
    body = prompts.get(state, "")
    notice = dialog_manager.dialog_data.pop(NOTICE_KEY, "") or ""
    if notice:  # rendered as HTML: escape the dynamic part
        notice = escape(notice)
    return {"text": f"{notice}\n\n{body}" if notice else body, **nav_texts()}


# --- callback popups (F5-A) -------------------------------------------------------------


def _hint_first(text: str) -> str | None:
    """Popup text of a failure notice (<result>, newline, <hint>): the hint goes first so that
    the 200-character cut of :func:`alert_text` keeps it (the notice shows the result first)."""
    head, sep, hint = text.partition(chr(10))
    return f"{hint} {head}" if sep and hint else None


# --- navigation --------------------------------------------------------------------------


async def on_stream(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str
) -> None:
    """List row -> stream window; a forged stream id is refused."""
    tenant, refusal = await _scope(manager)
    if tenant is None or item not in LOG_STREAMS:
        await callback.answer(refusal or denied_text(), show_alert=True)
        return
    manager.dialog_data["stream"] = item
    await manager.switch_to(LogChannelsSG.stream)


async def on_chat_input(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    tenant, refusal = await _scope(manager)
    if tenant is None or not _stream(manager):
        await callback.answer(refusal or denied_text(), show_alert=True)
        return
    await manager.switch_to(LogChannelsSG.chat_input)


async def on_thread_input(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """«Задать топик»: a topic exists only for a configured channel (re-checked server-side)."""
    tenant, refusal = await _scope(manager)
    stream = _stream(manager)
    if tenant is None or not stream:
        await callback.answer(refusal or denied_text(), show_alert=True)
        return
    if await _channel(manager, tenant, stream) is None:
        await callback.answer(error_text("log_channel_not_found"), show_alert=True)
        return
    await manager.switch_to(LogChannelsSG.thread_input)


# --- mutations ----------------------------------------------------------------------------


async def _save(
    manager: DialogManager,
    tenant: Tenant,
    stream: str,
    *,
    chat_id: int,
    thread_id: int | None | UnsetTopic = UNSET,
) -> bool:
    """``set_channel`` with the given chat id (the service switches the stream on).
    ``thread_id``: ``UNSET`` (default) - the topic is not given (kept for the same chat, dropped
    for a new one), ``None`` - reset, a number - a new topic."""
    actor = actor_id(manager)
    outcome = await mutate(
        manager,
        TenantLogChannelService,
        lambda service: service.set_channel(actor, tenant.id, stream, chat_id, thread_id),
    )
    return outcome.ok


async def on_toggle(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    tenant, refusal = await _scope(manager)
    stream = _stream(manager)
    if tenant is None or not stream:
        await callback.answer(refusal or denied_text(), show_alert=True)
        return
    channel = await _channel(manager, tenant, stream)
    if channel is None:
        if not manager.dialog_data.get(NOTICE_KEY):  # a refusal of the service is kept as is
            await notice_and_alert(manager, error_text("log_channel_not_found"))
        await answer_alert(manager, str(manager.dialog_data[NOTICE_KEY]))  # F5-A
        return
    outcome = await mutate(
        manager,
        TenantLogChannelService,
        lambda service: service.set_enabled(
            actor_id(manager), tenant.id, stream, not channel.is_enabled
        ),
    )
    await popup_of_mutate(manager, ok=outcome.ok)  # F5-A


async def on_thread_clear(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    tenant, refusal = await _scope(manager)
    stream = _stream(manager)
    if tenant is None or not stream:
        await callback.answer(refusal or denied_text(), show_alert=True)
        return
    channel = await _channel(manager, tenant, stream)
    if channel is None:
        if not manager.dialog_data.get(NOTICE_KEY):  # a refusal of the service is kept as is
            await notice_and_alert(manager, error_text("log_channel_not_found"))
        await answer_alert(manager, str(manager.dialog_data[NOTICE_KEY]))  # F5-A
        return
    saved = await _save(manager, tenant, stream, chat_id=channel.chat_id, thread_id=None)
    await popup_of_mutate(manager, ok=saved)  # F5-A


async def on_chat_id(message: Message, widget: Any, manager: DialogManager, value: int) -> None:
    """New chat id: ``set_channel`` keeps the topic while the chat id is the same and drops it
    when the chat changes (a topic id belongs to its chat - F26); the stream is switched on."""
    tenant, refusal = await _scope(manager)
    stream = _stream(manager)
    if tenant is None or not stream:
        await notice_and_alert(manager, refusal or denied_text())
        return
    if await _save(manager, tenant, stream, chat_id=value):  # the topic: UNSET - kept (F26)
        await manager.switch_to(LogChannelsSG.stream)


async def on_thread_id(
    message: Message, widget: Any, manager: DialogManager, value: int | None
) -> None:
    """New topic (``-`` -> ``None``): the chat id of the configured channel is kept."""
    tenant, refusal = await _scope(manager)
    stream = _stream(manager)
    if tenant is None or not stream:
        await notice_and_alert(manager, refusal or denied_text())
        return
    channel = await _channel(manager, tenant, stream)
    if channel is None:
        if not manager.dialog_data.get(NOTICE_KEY):  # a refusal of the service is kept as is
            await notice_and_alert(manager, error_text("log_channel_not_found"))
        return
    if await _save(manager, tenant, stream, chat_id=channel.chat_id, thread_id=value):
        await manager.switch_to(LogChannelsSG.stream)


async def on_invalid_chat_id(
    message: Message, widget: Any, manager: DialogManager, error: Any
) -> None:
    if isinstance(error, ChatIdClearNotAllowed):
        await notice_and_alert(
            manager,
            _(
                "chat_id нельзя очистить — чтобы остановить поток, "
                "выключите его кнопкой «Выключить»."
            ),
        )
        return
    await notice_and_alert(
        manager, _("Некорректный chat_id: введите целое число, например -1001234567890.")
    )


async def on_invalid_thread_id(
    message: Message, widget: Any, manager: DialogManager, error: Any
) -> None:
    await notice_and_alert(
        manager,
        _("Некорректный id топика: введите положительное целое число или «-», чтобы убрать топик."),
    )


# --- test send ----------------------------------------------------------------------------


def _test_text(tenant: Tenant, stream: str) -> str:
    """Test message: stream, shop, time in the shop timezone (like the consumer's time line)."""
    return "\n".join(
        (
            _("🧪 Тестовое сообщение лог-канала"),
            _("🏪 Магазин: {name}").format(name=tenant.name),
            _("📋 Поток: {title}").format(title=_stream_title(stream)),
            _("🕐 {time}").format(
                time=format_dt(datetime.now(UTC), getattr(tenant, "timezone", "UTC"))
            ),
        )
    )


def _cut(description: str) -> str:
    return description if len(description) <= _DESCRIPTION_LIMIT else description[:199] + "…"


def _describe(error: BaseException) -> str:
    """Description shown to the tenant admin: Telegram's own text (cut), a fixed text for a network
    error (the aiohttp message names the platform's proxy host:port), the type name of any other
    exception (its text may carry internal details) - the details go to the log only."""
    if isinstance(error, TelegramNetworkError):
        return _("Telegram недоступен: сетевая ошибка, повторите позже")
    if not isinstance(error, TelegramAPIError):
        return type(error).__name__
    return _cut(str(getattr(error, "message", "") or error))


def _detail(error: BaseException) -> str:
    """Raw description of a failure for the log (``error.message`` of aiogram / ``str``), cut."""
    return _cut(str(getattr(error, "message", "") or error) or type(error).__name__)


def _fail_log(tenant: Tenant, stream: str, channel: TenantLogChannel, error: BaseException) -> None:
    """Every refused test send is one warning: the type and the raw description of the error, no
    message text (``docs/ops/tenant-log-streams.md`` and the demo script expect the event in all
    the failure branches)."""
    _log.warning(
        "tenant_log_test_send_failed",
        tenant_id=str(tenant.id),
        stream=stream,
        chat_id=channel.chat_id,
        message_thread_id=channel.message_thread_id,
        error_type=type(error).__name__,
        description=_detail(error),
    )


def _login_hint(error: BaseException) -> str | None:
    """Hint of a failed login: an invalid token is the platform administrator's matter."""
    if isinstance(error, TelegramUnauthorizedError):
        return _("Токен сервис-бота логов невалиден — обратитесь к администратору платформы.")
    return None


def _failed(error: BaseException, hint: str | None = None) -> str:
    text = _("❌ Не удалось отправить: {description}").format(description=_describe(error))
    return f"{text}\n{hint}" if hint else text


async def on_test(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Synchronous test send through the log service bot (works for a switched-off channel too);
    a failed test never switches the channel off. Every Telegram call is bounded by
    :data:`_TEST_TIMEOUT`, every failure is logged by :func:`_fail_log`."""
    tenant, refusal = await _scope(manager)
    stream = _stream(manager)
    if tenant is None or not stream:
        await callback.answer(refusal or denied_text(), show_alert=True)
        return
    channel = await _channel(manager, tenant, stream)
    if channel is None:
        if not manager.dialog_data.get(NOTICE_KEY):  # a refusal of the service is kept as is
            await notice_and_alert(manager, _("Сначала задайте chat_id."))
        await answer_alert(manager, str(manager.dialog_data[NOTICE_KEY]))  # F5-A
        return
    settings = await resolve(manager, Settings)
    try:
        bot = await asyncio.wait_for(build_log_bot_session(settings), timeout=_TEST_TIMEOUT)
    except TimeoutError as error:
        _fail_log(tenant, stream, channel, error)
        await notice_and_alert(
            manager,
            _failed(error, _("Telegram не отвечает, повторите позже")),
            popup=_hint_first(_failed(error, _("Telegram не отвечает, повторите позже"))),
        )
        return
    except Exception as error:  # noqa: BLE001 - a failed login must not crash the dialog
        _fail_log(tenant, stream, channel, error)
        await notice_and_alert(
            manager,
            _failed(error, _login_hint(error)),
            popup=_hint_first(_failed(error, _login_hint(error))),
        )
        return
    if bot is None:
        await notice_and_alert(
            manager,
            _(
                "⚠️ Сервис-бот логов не настроен (LOG_BOT_TOKEN пуст) — "
                "обратитесь к администратору платформы."
            ),
            popup=_hint_first(
                _(
                    "⚠️ Сервис-бот логов не настроен (LOG_BOT_TOKEN пуст) — "
                    "обратитесь к администратору платформы."
                )
            ),
        )
        return
    try:
        await asyncio.wait_for(
            bot.send_message(
                channel.chat_id,
                _test_text(tenant, stream),
                message_thread_id=channel.message_thread_id,
            ),
            timeout=_TEST_TIMEOUT,
        )
    except TimeoutError as error:
        _fail_log(tenant, stream, channel, error)
        await notice_and_alert(
            manager,
            _failed(error, _("Telegram не отвечает, повторите позже")),
            popup=_hint_first(_failed(error, _("Telegram не отвечает, повторите позже"))),
        )
    except TelegramForbiddenError as error:
        _fail_log(tenant, stream, channel, error)
        await notice_and_alert(
            manager,
            _failed(
                error,
                _(
                    "Добавьте сервис-бота логов в группу с правом отправки сообщений "
                    "(для форума — управления темами)."
                ),
            ),
            popup=_hint_first(
                _failed(
                    error,
                    _(
                        "Добавьте сервис-бота логов в группу с правом отправки сообщений "
                        "(для форума — управления темами)."
                    ),
                )
            ),
        )
    except TelegramBadRequest as error:
        _fail_log(tenant, stream, channel, error)
        hint = (
            _("Проверьте id темы форума.")
            if _THREAD_NOT_FOUND.search(_describe(error))
            else (
                _("Проверьте chat_id и добавьте сервис-бота логов в чат.")
                if _CHAT_NOT_FOUND.search(_describe(error))
                else _("Проверьте chat_id, топик и права сервис-бота логов в чате.")
            )
        )
        await notice_and_alert(
            manager, _failed(error, hint), popup=_hint_first(_failed(error, hint))
        )
    except TelegramAPIError as error:  # network, RetryAfter, server, unauthorized token
        _fail_log(tenant, stream, channel, error)
        await notice_and_alert(
            manager,
            _failed(
                error,
                _login_hint(error)
                or _("Проверьте права сервис-бота логов; при сбое сети повторите позже."),
            ),
            popup=_hint_first(
                _failed(
                    error,
                    _login_hint(error)
                    or _("Проверьте права сервис-бота логов; при сбое сети повторите позже."),
                )
            ),
        )
    except Exception as error:  # noqa: BLE001 - the dialog reports any unexpected failure
        _fail_log(tenant, stream, channel, error)
        await notice_and_alert(manager, _failed(error), popup=_hint_first(_failed(error)))
    else:
        _log.info(
            "tenant_log_test_sent",
            tenant_id=str(tenant.id),
            stream=stream,
            chat_id=channel.chat_id,
            thread_id=channel.message_thread_id,
        )
        await notice_and_alert(manager, _("✅ Тестовое сообщение отправлено"), alert=False)
        await answer_alert(manager, _("✅ Тестовое сообщение отправлено"), alert=False)  # toast
    finally:
        await bot.session.close()


# --- dialog ------------------------------------------------------------------------------


_shop_heading_getter = make_shop_heading_getter(_tenant_id)


def log_channels_dialog() -> Dialog:
    """New :class:`Dialog` instance (a dialog router can be included only once)."""
    text = Multi(Format("{shop_heading}"), Format("{text}"), sep="")
    return Dialog(
        Window(
            text,
            Column(
                Select(
                    Format("{item[1]}"),
                    id="lc_sel",
                    item_id_getter=itemgetter(0),
                    items="streams",
                    on_click=on_stream,
                )
            ),
            nav_menu_row(Cancel(Format("{btn_back}"), id="lc_list_back")),
            state=LogChannelsSG.list,
            parse_mode=ParseMode.HTML,
            getter=[list_getter, _shop_heading_getter],
        ),
        Window(
            text,
            Group(
                Button(
                    Format("{btn_chat}"),
                    id="lc_chat",
                    on_click=on_chat_input,
                    when="allowed",
                ),
                Button(
                    Format("{btn_thread}"),
                    id="lc_thread",
                    on_click=on_thread_input,
                    when="has_channel",
                ),
                Button(
                    Format("{btn_clear_thread}"),
                    id="lc_thread_clear",
                    on_click=on_thread_clear,
                    when="has_thread",
                ),
                Button(
                    Format("{btn_toggle}"), id="lc_toggle", on_click=on_toggle, when="has_channel"
                ),
                Button(Format("{btn_test}"), id="lc_test", on_click=on_test, when="allowed"),
                width=2,
            ),
            nav_menu_row(SwitchTo(Format("{btn_back}"), id="lc_back", state=LogChannelsSG.list)),
            state=LogChannelsSG.stream,
            parse_mode=ParseMode.HTML,
            getter=[stream_getter, _shop_heading_getter],
        ),
        Window(
            text,
            TextInput(
                id="lc_chat_id",
                type_factory=parse_required_chat_id,
                on_success=on_chat_id,
                on_error=on_invalid_chat_id,
            ),
            nav_menu_row(
                SwitchTo(Format("{btn_back}"), id="lc_chat_back", state=LogChannelsSG.stream)
            ),
            state=LogChannelsSG.chat_input,
            getter=[prompt_getter, _shop_heading_getter],
            parse_mode=ParseMode.HTML,
        ),
        Window(
            text,
            TextInput(
                id="lc_thread_id",
                type_factory=parse_thread_id,
                on_success=on_thread_id,
                on_error=on_invalid_thread_id,
            ),
            nav_menu_row(
                SwitchTo(Format("{btn_back}"), id="lc_thread_back", state=LogChannelsSG.stream)
            ),
            state=LogChannelsSG.thread_input,
            parse_mode=ParseMode.HTML,
            getter=[prompt_getter, _shop_heading_getter],
        ),
        getter=nav_texts_getter,
    )
