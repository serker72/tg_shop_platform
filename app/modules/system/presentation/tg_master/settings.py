"""Master Bot dialog "Settings" (``settings.manage``): maintenance, IAM cache TTL, retention.

``when`` is render-only: the getters re-check ``settings.manage`` on the server and every
handler re-checks it before switching windows; the service itself calls ``require``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Final

from aiogram.enums import ContentType, ParseMode
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.markdown import hbold
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import MessageInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Group, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _
from app.modules.iam.permissions import SETTINGS_MANAGE
from app.modules.iam.presentation.tg_master.common import snapshot_of
from app.modules.system.models import (
    FILE_LOGS_RETENTION_DAYS_MAX,
    FILE_LOGS_RETENTION_DAYS_MIN,
    RETENTION_MONTHS_MAX,
    RETENTION_MONTHS_MIN,
)
from app.modules.system.service import (
    IAM_CACHE_TTL_SECONDS_MAX,
    IAM_CACHE_TTL_SECONDS_MIN,
    SystemSettingsService,
)
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    compose,
    compose_heading,
    denied_text,
    error_text,
    mutate,
    nav_texts,
    notice_and_alert,
    register_error_texts,
    register_stale_cache_texts,
    resolve,
)
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    confirm_row,
    nav_menu_row,
    nav_texts_getter,
)

__all__ = ["FIELDS", "SettingsSG", "parse_value", "settings_dialog"]

FIELD_KEY: Final = "field"
TARGET_KEY: Final = "maintenance"
#: ``dialog_data`` key of a pending retention decrease: ``{"field": "ua"|"audit", "value": N}``.
RETENTION_KEY: Final = "retention_decrease"
_FIELD_UNITS: Final = {"ttl": "сек.", "ua": "мес.", "audit": "мес.", "files": "дн."}
_RETENTION_FIELDS: Final = ("ua", "audit")
#: Editable numeric field -> (min, max).
FIELDS: Final[dict[str, tuple[int, int]]] = {
    "ttl": (IAM_CACHE_TTL_SECONDS_MIN, IAM_CACHE_TTL_SECONDS_MAX),
    "ua": (RETENTION_MONTHS_MIN, RETENTION_MONTHS_MAX),
    "audit": (RETENTION_MONTHS_MIN, RETENTION_MONTHS_MAX),
    "files": (FILE_LOGS_RETENTION_DAYS_MIN, FILE_LOGS_RETENTION_DAYS_MAX),
}
_FIELD_ATTRIBUTES: Final = {
    "ttl": "iam_cache_ttl_seconds",
    "ua": "user_activity_retention_months",
    "audit": "audit_logs_retention_months",
    "files": "file_logs_retention_days",
}


def _error_messages() -> dict[str, str]:
    return {
        "retention_guard": _(
            "Изменение отменено: конфигурация pg_partman для audit_logs небезопасна "
            "(архивирование партиций выключено). Пока она не исправлена, сроки хранения "
            "логов изменить нельзя. Обратитесь к администратору БД."
        ),
        "retention_config_error": _(
            "Изменение отменено: конфигурация pg_partman для таблиц логов не найдена "
            "или некорректна. Обратитесь к администратору БД."
        ),
        "settings_busy": _(
            "Настройки сейчас изменяются другим процессом, повторите через несколько секунд."
        ),
        "system_settings_missing": _(
            "Системные настройки не инициализированы. Обратитесь к администратору."
        ),
        "invalid_moderation_flag": _("Некорректное значение флага модерации."),
    }


def settings_cache_warning() -> str:
    return _("Настройки сохранены, но другие процессы увидят изменение с задержкой до 1 мин.")


register_error_texts(_error_messages)
register_stale_cache_texts({"settings": settings_cache_warning})


class SettingsSG(StatesGroup):
    main = State()
    current_values = State()
    confirm = State()
    edit = State()
    retention_confirm = State()


def parse_value(field: str, raw: str | None) -> int | None:
    """Integer of ``raw`` inside the range of ``field``; anything else -> ``None``.

    ASCII digits only: ``int()`` would also accept ``"1_000"``, ``"+5"`` and non-ASCII digits.
    """
    low, high = FIELDS[field]
    text = (raw or "").strip()
    if not (text.isascii() and text.isdecimal()):
        return None
    value = int(text)
    return value if low <= value <= high else None


def _allowed(manager: DialogManager) -> bool:
    return snapshot_of(manager).decide(SETTINGS_MANAGE).allowed


def _field_title(field: str) -> str:
    return {
        "ttl": _("⏱ TTL кэша прав"),
        "ua": _("🗄 user_activity"),
        "audit": _("🗄 audit_logs"),
        "files": _("📁 Файловые логи"),
    }[field]


def _texts() -> dict[str, Any]:
    return {
        **nav_texts(),
        "can_global": False,
        "btn_global_moderation": _("🛡 Глобальная модерация"),
        "btn_binance": _("🟡 Binance"),
        "btn_userbot_platform": _("🔑 Ключи Telegram"),
        "btn_current_values": _("📋 Текущие значения"),
        **{f"btn_{field}": _field_title(field) for field in FIELDS},
    }


def _settings_value_lines(settings: Any) -> list[str]:
    on = bool(settings.is_maintenance_mode)
    global_on = bool(getattr(settings, "global_requires_moderation", False))
    return [
        _("Технические работы: {state}").format(state=_("включены") if on else _("выключены")),
        _("Глобальная модерация: {state}").format(
            state=_("включена") if global_on else _("выключена")
        ),
        f"{_field_title('ttl')} (сек.): {settings.iam_cache_ttl_seconds}",
        f"{_field_title('ua')} (мес.): {settings.user_activity_retention_months}",
        f"{_field_title('audit')} (мес.): {settings.audit_logs_retention_months}",
        f"{_field_title('files')} (дн.): {settings.file_logs_retention_days}",
    ]


async def main_getter(dialog_manager: DialogManager, **_kw: Any) -> dict[str, Any]:
    data = _texts()
    if not _allowed(dialog_manager):
        return {**data, "allowed": False, "text": compose(dialog_manager, denied_text())}
    try:
        await (await resolve(dialog_manager, SystemSettingsService)).get()
    except DomainError as error:
        return {**data, "allowed": False, "text": compose(dialog_manager, error_text(error.code))}
    is_super = snapshot_of(dialog_manager).is_superuser
    return {
        **data,
        "allowed": True,
        "can_global": is_super,
        "text": compose_heading(dialog_manager, _("Системные настройки")),
        "btn_maintenance": _("🔧 Техработы"),
        "btn_global_moderation": (_("🛡 Глобальная модерация")),
    }


async def current_values_getter(dialog_manager: DialogManager, **_kw: Any) -> dict[str, Any]:
    data = _texts()
    if not _allowed(dialog_manager):
        return {**data, "allowed": False, "text": compose(dialog_manager, denied_text())}
    try:
        settings = await (await resolve(dialog_manager, SystemSettingsService)).get()
    except DomainError as error:
        return {**data, "allowed": False, "text": compose(dialog_manager, error_text(error.code))}
    return {
        **data,
        "allowed": True,
        "text": compose_heading(
            dialog_manager, _("Текущие значения"), "", *_settings_value_lines(settings)
        ),
    }


async def confirm_getter(dialog_manager: DialogManager, **_kw: Any) -> dict[str, Any]:
    data = _texts()
    if not _allowed(dialog_manager):
        return {**data, "allowed": False, "text": denied_text()}
    enabled = bool(dialog_manager.dialog_data.get(TARGET_KEY))
    question = (
        _("Включить режим технических работ? Боты будут отвечать только администраторам.")
        if enabled
        else _("Выключить режим технических работ?")
    )
    return {**data, "allowed": True, "text": question}


def _pending_retention(manager: DialogManager) -> tuple[str, int] | None:
    """Validated pending decrease from ``dialog_data``; anything malformed -> ``None``."""
    pending = manager.dialog_data.get(RETENTION_KEY)
    if not isinstance(pending, dict):
        return None
    field, value = pending.get("field"), pending.get("value")
    if field not in _RETENTION_FIELDS or isinstance(value, bool) or not isinstance(value, int):
        return None
    low, high = FIELDS[field]
    return (field, value) if low <= value <= high else None


async def retention_confirm_getter(dialog_manager: DialogManager, **_kw: Any) -> dict[str, Any]:
    data = _texts()
    pending = _pending_retention(dialog_manager)
    if not _allowed(dialog_manager) or pending is None:
        return {**data, "allowed": False, "text": denied_text()}
    field, value = pending
    question = (
        _("Партиции user_activity старше {n} мес. будут удалены безвозвратно. Продолжить?")
        if field == "ua"
        else _("Партиции audit_logs старше {n} мес. будут отсоединены и архивированы. Продолжить?")
    ).format(n=value)
    return {**data, "allowed": True, "text": question}


async def edit_getter(dialog_manager: DialogManager, **_kw: Any) -> dict[str, Any]:
    data = _texts()
    field = dialog_manager.dialog_data.get(FIELD_KEY)
    if not _allowed(dialog_manager) or field not in FIELDS:
        return {**data, "text": compose(dialog_manager, denied_text())}
    try:
        settings = await (await resolve(dialog_manager, SystemSettingsService)).get()
    except DomainError as error:
        return {**data, "text": compose(dialog_manager, error_text(error.code))}
    low, high = FIELDS[field]
    current = _("Текущее значение: {value}").format(
        value=getattr(settings, _FIELD_ATTRIBUTES[field])
    )
    title = f"{_field_title(field)} ({_FIELD_UNITS[field]})"
    prompt = _("Введите новое значение — целое число от {low} до {high}.").format(
        low=low, high=high
    )
    return {**data, "text": compose(dialog_manager, hbold(title), current, prompt)}


async def _deny(callback: CallbackQuery) -> None:
    await callback.answer(denied_text(), show_alert=True)


async def _on_maintenance(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    if not _allowed(manager):
        await _deny(callback)
        return
    try:
        settings = await (await resolve(manager, SystemSettingsService)).get()
    except DomainError as error:
        await callback.answer(error_text(error.code), show_alert=True)
        return
    manager.dialog_data[TARGET_KEY] = not bool(settings.is_maintenance_mode)
    await manager.switch_to(SettingsSG.confirm)


async def _on_confirm(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    if not _allowed(manager):
        await _deny(callback)
        return
    target = manager.dialog_data.pop(TARGET_KEY, None)
    if not isinstance(target, bool):
        # Repeated / forged "Yes" or lost FSM data: never guess the target state.
        await notice_and_alert(manager, _("Некорректное действие, повторите."))
        await manager.switch_to(SettingsSG.main)
        return
    enabled = target
    actor = actor_id(manager)
    await mutate(manager, SystemSettingsService, lambda s: s.set_maintenance(actor, enabled))
    await manager.switch_to(SettingsSG.main)


async def _on_global_moderation(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    if not snapshot_of(manager).is_superuser:  # server-side, not just visibility
        await _deny(callback)
        return
    try:
        settings = await (await resolve(manager, SystemSettingsService)).get()
    except DomainError as error:
        await callback.answer(error_text(error.code), show_alert=True)
        return
    enabled = not bool(getattr(settings, "global_requires_moderation", False))
    actor = actor_id(manager)
    await mutate(
        manager, SystemSettingsService, lambda s: s.set_global_requires_moderation(actor, enabled)
    )
    await manager.switch_to(SettingsSG.main)


async def _on_binance_platform(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    """task-01b: platform Binance credentials - superuser only, server-side."""
    if not snapshot_of(manager).is_superuser:
        await _deny(callback)
        return
    from app.modules.billing.presentation.tg_master.states import BinancePlatformSG

    await manager.start(BinancePlatformSG.menu)


async def _on_userbot_platform(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    """IA menu A (F20): the platform Telegram keys are a platform configuration -> «Настройки»
    (moved from «Внешние группы»); superuser only, server-side."""
    if not snapshot_of(manager).is_superuser:
        await _deny(callback)
        return
    from app.modules.userbot.presentation.tg_master.states import UserbotPlatformSG

    await manager.start(UserbotPlatformSG.menu)


async def _on_edit(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    if not _allowed(manager):
        await _deny(callback)
        return
    manager.dialog_data[FIELD_KEY] = str(button.widget_id)
    await manager.switch_to(SettingsSG.edit)


def _setter(
    field: str, value: int, actor: int
) -> Callable[[SystemSettingsService], Awaitable[Any]]:
    if field == "ttl":
        return lambda s: s.set_iam_cache_ttl(actor, value)
    if field == "files":
        return lambda s: s.set_file_logs_retention_days(actor, value)
    if field == "ua":
        return lambda s: s.set_retention(actor, user_activity_months=value)
    return lambda s: s.set_retention(actor, audit_logs_months=value)


async def _on_input(message: Message, widget: MessageInput, manager: DialogManager) -> None:
    field = manager.dialog_data.get(FIELD_KEY)
    if not _allowed(manager) or field not in FIELDS:
        await message.answer(denied_text())
        return
    value = parse_value(field, message.text)
    if value is None:
        low, high = FIELDS[field]
        await notice_and_alert(
            manager,
            _("Некорректное значение: нужно целое число от {low} до {high}.").format(
                low=low, high=high
            ),
        )
        return
    if field in _RETENTION_FIELDS:
        try:
            current = await (await resolve(manager, SystemSettingsService)).get()
        except DomainError as error:
            await notice_and_alert(manager, error_text(error.code))
            return
        stored = (
            current.user_activity_retention_months
            if field == "ua"
            else current.audit_logs_retention_months
        )
        if value < stored:
            # Partitions are dropped / archived: ask before calling the service.
            manager.dialog_data[RETENTION_KEY] = {"field": field, "value": value}
            manager.dialog_data.pop(FIELD_KEY, None)
            await manager.switch_to(SettingsSG.retention_confirm)
            return
    await mutate(manager, SystemSettingsService, _setter(field, value, actor_id(manager)))
    manager.dialog_data.pop(FIELD_KEY, None)
    await manager.switch_to(SettingsSG.main)


async def _on_retention_confirm(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    if not _allowed(manager):
        manager.dialog_data.pop(RETENTION_KEY, None)
        await _deny(callback)
        return
    pending = _pending_retention(manager)
    manager.dialog_data.pop(RETENTION_KEY, None)
    if pending is None:
        # Repeated / forged "Yes" or lost FSM data: never guess the value.
        await notice_and_alert(manager, _("Некорректное действие, повторите."))
        await manager.switch_to(SettingsSG.main)
        return
    field, value = pending
    await mutate(manager, SystemSettingsService, _setter(field, value, actor_id(manager)))
    await manager.switch_to(SettingsSG.main)


async def _on_retention_cancel(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    manager.dialog_data.pop(RETENTION_KEY, None)
    await manager.switch_to(SettingsSG.main)


def settings_dialog() -> Dialog:
    return Dialog(
        Window(
            Format("{text}"),
            Group(
                Button(
                    Format("{btn_maintenance}"),
                    id="mnt",
                    on_click=_on_maintenance,
                    when="allowed",
                ),
                *(
                    Button(Format(f"{{btn_{field}}}"), id=field, on_click=_on_edit, when="allowed")
                    for field in FIELDS
                ),
                Button(
                    Format("{btn_global_moderation}"),
                    id="global_moderation",
                    on_click=_on_global_moderation,
                    when="can_global",
                ),
                Button(
                    Format("{btn_binance}"),
                    id="binance_platform",
                    on_click=_on_binance_platform,
                    when="can_global",
                ),
                Button(
                    Format("{btn_userbot_platform}"),
                    id="userbot_platform",
                    on_click=_on_userbot_platform,
                    when="can_global",
                ),
                SwitchTo(
                    Format("{btn_current_values}"),
                    id="s_cur",
                    state=SettingsSG.current_values,
                    when="allowed",
                ),
                width=3,
            ),
            Cancel(Format("{btn_back}")),
            state=SettingsSG.main,
            parse_mode=ParseMode.HTML,
            getter=main_getter,
        ),
        Window(
            Format("{text}"),
            nav_menu_row(SwitchTo(Format("{btn_back}"), id="s_cur_back", state=SettingsSG.main)),
            state=SettingsSG.current_values,
            parse_mode=ParseMode.HTML,
            getter=current_values_getter,
        ),
        Window(
            Format("{text}"),
            confirm_row(
                Button(Format("{btn_yes}"), id="yes", on_click=_on_confirm, when="allowed"),
                SettingsSG.main,
                "no",
            ),
            state=SettingsSG.confirm,
            getter=confirm_getter,
        ),
        Window(
            Format("{text}"),
            MessageInput(_on_input, content_types=[ContentType.TEXT]),
            nav_menu_row(SwitchTo(Format("{btn_back}"), id="back", state=SettingsSG.main)),
            state=SettingsSG.edit,
            getter=edit_getter,
            parse_mode=ParseMode.HTML,
        ),
        Window(
            Format("{text}"),
            # «Нет» keeps its own handler (it drops the retention draft), hence ``no_widget``.
            confirm_row(
                Button(
                    Format("{btn_yes}"),
                    id="ret_yes",
                    on_click=_on_retention_confirm,
                    when="allowed",
                ),
                SettingsSG.main,
                "ret_no",
                no_widget=Button(Format("{btn_no}"), id="ret_no", on_click=_on_retention_cancel),
            ),
            state=SettingsSG.retention_confirm,
            getter=retention_confirm_getter,
        ),
        getter=nav_texts_getter,
    )
