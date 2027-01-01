"""Shops dialog: scoped list, card, create, rename, (de)activate, soft-delete/restore, settings.

Read access is re-checked in every getter/handler (:func:`load_tenant`): a forged
``callback_data`` with a foreign ``tenant_id`` or a hidden button gets "not found"/"no
access" and no data. Mutations are authorized by :class:`TenantAdminService`.
"""

from __future__ import annotations

import re
from datetime import timedelta
from html import escape
from operator import itemgetter
from typing import Any, Final, Literal
from uuid import UUID

import structlog
from aiogram.enums import ParseMode
from aiogram.types import CallbackQuery, Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Column, Group, Select, SwitchTo
from aiogram_dialog.widgets.text import Format, Multi

from app.core.i18n import gettext as _
from app.modules.bot_manager.metrics import tenant_bots_stop_failures_total
from app.modules.bot_manager.service import BotControlService
from app.modules.catalog.presentation.tg_master.states import CatalogSG
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.iam.admin_service import TENANT_SETTINGS_FIELDS, TenantAdminService
from app.modules.iam.chat_ids import parse_chat_id
from app.modules.iam.models import (
    DEFAULT_SHOP_CURRENCY,
    SHOP_CURRENCIES,
    TENANT_SLUG_MAX_LENGTH,
    TENANT_SLUG_PATTERN,
)
from app.modules.iam.permissions import (
    PRODUCTS_VIEW,
    SHOP_DEACTIVATE,
    SHOP_DELETE,
    SHOP_LOG_CHANNELS,
    SHOP_RENAME,
    SHOP_SETTINGS,
    TENANTS_MANAGE,
    TENANTS_VIEW_ALL,
)
from app.modules.iam.presentation.tg_master.common import (
    load_tenant,
    mark,
    snapshot_of,
    status_text,
    yes_no,
)
from app.modules.iam.presentation.tg_master.queries import IamAdminQueries
from app.modules.iam.presentation.tg_master.states import LogChannelsSG, TenantsSG
from app.modules.system.service import SystemSettingsService
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.presentation.pager import PagerScrollingGroup
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    add_notice,
    add_notice_and_alert,
    compose,
    compose_heading,
    denied_text,
    error_text,
    mutate,
    nav_texts,
    notice_and_alert,
    popup_of_mutate,
    resolve,
    short,
)
from app.shared_kernel.presentation.tg_master.shop_heading import make_shop_heading_getter
from app.shared_kernel.presentation.tg_master.tenant_card import (
    TenantCardAction,
    card_action_buttons,
    card_action_visibility,
    register_tenant_card_action,
    set_tenant_card_context,
)
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    confirm_row,
    list_handler,
    nav_menu_row,
    nav_wizard_texts,
    wizard_back,
    wizard_back_button,
    wizard_nav_row,
)
from app.shared_kernel.timezones import TIMEZONE_PRESETS, timezone_page, validate_timezone

__all__ = [
    "NAME_MAX_LENGTH",
    "is_quick_entry_actor",
    "parse_chat_id",
    "parse_name",
    "parse_slug",
    "single_shop_entry",
    "tenants_dialog",
]

_log = structlog.get_logger(__name__)

PAGE_SIZE = 10
NAME_MAX_LENGTH: Final = 128
_LANGUAGE_FIELD = "default_language_code"
_CURRENCY_FIELD = "currency"
_CLEAR = "-"
#: Card buttons come from the registry (BF2 P3): the module dialogs above the shop settings,
#: IAM's own log-channels button below them (the operator's order is unchanged).
_CARD_MAIN: Final = (
    "t_bots",
    "t_btcpay",
    "t_buyers",
    "t_mailings",
    # task-01b: the catalog lists open directly from the card (no intermediate «Каталог»).
    "open_sections",
    "open_categories",
    "open_subcategories",
    "open_products",
    "open_approvals",
)
_CARD_LOWER: Final = ("t_manage",)


def parse_name(text: str) -> str:
    name = text.strip()
    if not 1 <= len(name) <= NAME_MAX_LENGTH:
        raise ValueError("invalid name")
    return name


def parse_slug(text: str) -> str:
    slug = text.strip()
    if len(slug) > TENANT_SLUG_MAX_LENGTH or not re.fullmatch(TENANT_SLUG_PATTERN, slug):
        raise ValueError("invalid slug")
    return slug


def _setting_label(key: str) -> str:
    labels = {
        "is_store_open": _("Магазин открыт"),
        "is_buy_enabled": _("Покупки включены"),
        "is_refill_enabled": _("Пополнение баланса"),
        "is_referral_enabled": _("Реферальная программа"),
        "is_captcha_enabled": _("Каптча при первом входе (применяется в течение минуты)"),
        "is_notifications_enabled": _("Уведомления"),
        "default_language_code": _("Язык по умолчанию"),
        "currency": _("Валюта"),
        "support_chat_id": _("💬 Чат поддержки"),
        "news_chat_id": _("📢 Чат новостей"),
    }
    return labels.get(key, key)


def _fields(kind: str) -> list[str]:
    return [key for key, value in TENANT_SETTINGS_FIELDS.items() if value == kind]


def _can_manage(manager: DialogManager) -> bool:
    return snapshot_of(manager).decide(TENANTS_MANAGE).allowed


def _can_shop(manager: DialogManager, tenant_id: UUID, slug: str) -> bool:
    """Granular shop right ``slug`` of this shop OR the global ``tenants.manage`` (task-01a)."""
    return _can_manage(manager) or bool(snapshot_of(manager).decide(slug, tenant_id).allowed)


#: Confirm-window actions -> the granular right they need.
_ASK_PERMISSIONS: Final[dict[str, str]] = {"delete": SHOP_DELETE, "deactivate": SHOP_DEACTIVATE}


def is_quick_entry_actor(snapshot: Any) -> bool:
    """Quick login (task-01a): a shop-scoped employee only — no superuser, ``tenants.manage``
    or ``tenants.view_all`` (their «Магазины» keeps opening the list)."""
    return not snapshot.is_superuser and not any(
        snapshot.decide(slug).allowed for slug in (TENANTS_MANAGE, TENANTS_VIEW_ALL)
    )


def single_shop_entry(snapshot: Any, tenants: list[Any]) -> Any | None:
    """The shop opened at once from the main menu: the ONLY shop of a quick-entry actor,
    else ``None`` (the list)."""
    if not is_quick_entry_actor(snapshot) or len(tenants) != 1:
        return None
    return tenants[0]


async def _current(manager: DialogManager) -> Any:
    tenant_id = manager.dialog_data.get("tenant_id")
    if tenant_id is None:
        # Quick entry (task-01a): ``manager.start(TenantsSG.card, data={"tenant_id": ...})``
        # lands in ``start_data`` (the nested-dialog pattern of log_channels / effective).
        start = manager.start_data
        tenant_id = start.get("tenant_id") if isinstance(start, dict) else None
    return await load_tenant(manager, tenant_id)


async def _open_manage(manager: DialogManager, tenant_id: UUID) -> None:
    """task-01b (2A): «⚙️ Управление» - the subsection of the rare admin actions of the card."""
    await manager.switch_to(TenantsSG.manage)


async def on_log_channels(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """«📋 Лог-каналы» of «⚙️ Управление»: the granular right and the live state are re-checked
    on the server (a deleted shop has no log channels; a forged id is refused)."""
    found = await _current(manager)
    if found is None:
        await notice_and_alert(manager, error_text("tenant_not_found"))
        return
    if found[0].is_deleted:
        await notice_and_alert(manager, denied_text())
        return
    await _open_log_channels(manager, found[0].id)


async def on_diagnostics(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """«🩺 Диагностика» of «⚙️ Управление»: opens the catalog diagnostics window."""
    found = await _current(manager)
    if found is None:
        await notice_and_alert(manager, error_text("tenant_not_found"))
        return
    tenant = found[0]
    if tenant.is_deleted or not _can_shop(manager, tenant.id, PRODUCTS_VIEW):
        await notice_and_alert(manager, denied_text())
        return
    await manager.start(CatalogSG.diagnostics, data={"tenant_id": str(tenant.id)})


async def _open_log_channels(manager: DialogManager, tenant_id: UUID) -> None:
    """Card button -> the tenant log channels dialog (``shop.log_channels`` / ``tenants.manage``
    re-checked here)."""
    if not _can_shop(manager, tenant_id, SHOP_LOG_CHANNELS):
        await notice_and_alert(manager, denied_text())
        return
    await manager.start(LogChannelsSG.list, data={"tenant_id": str(tenant_id)})


def register_tenant_card_actions() -> None:
    """IAM's own card button + the card readers of :mod:`tenant_card` (called from the package
    ``__init__``; the other modules register their buttons in their packages)."""
    set_tenant_card_context(current=_current, snapshot_of=snapshot_of)
    register_tenant_card_action(
        TenantCardAction(
            id="t_manage",
            label=lambda: _("⚙️ Управление"),
            order=50,
            permission=None,
            open=_open_manage,
            flag="can_manage_section",
            # A deleted shop still opens the subsection: «♻️ Восстановить» lives here.
            require_live=False,
        )
    )


def _not_found(manager: DialogManager, **extra: Any) -> dict[str, Any]:
    return {
        "text": escape(compose(manager, error_text("tenant_not_found"))),
        **extra,
        **nav_texts(),
    }


# --- getters ---------------------------------------------------------------------------


async def list_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    service = await resolve(dialog_manager, TenantAdminService)
    tenants = await service.list_tenants(actor_id(dialog_manager))
    items = [
        (str(t.id), short(f"{t.name} ({t.slug})") + ("" if t.is_active else " ⏸")) for t in tenants
    ]
    title = (
        _("Магазины: {count}").format(count=len(items)) if items else _("Нет доступных магазинов")
    )
    return {
        "text": compose_heading(dialog_manager, title),
        "tenants": items,
        "can_manage": _can_manage(dialog_manager),
        "btn_create": _("➕ Магазин"),
        "btn_deleted": _("🗑 Удалённые"),
        **nav_texts(),
    }


async def deleted_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    if not _can_manage(dialog_manager):
        return {
            "text": escape(compose(dialog_manager, denied_text())),
            "tenants": [],
            **nav_texts(),
        }
    queries = await resolve(dialog_manager, IamAdminQueries)
    tenants = await queries.deleted_tenants()
    title = _("Удалённые магазины: {count}").format(count=len(tenants))
    return {
        "text": compose_heading(dialog_manager, title),
        "tenants": [(str(t.id), short(f"{t.name} ({t.slug})")) for t in tenants],
        **nav_texts(),
    }


_CV_BACK_KEY: Final = "cv_back"


def _tenant_value_lines(
    tenant: Any,
    settings: Any,
    *,
    can_settings: bool = False,
    global_on: bool = False,
) -> list[str]:
    lines: list[str] = []
    if can_settings:
        shop_on = bool(getattr(tenant, "requires_moderation", False))
        lines.append(
            _("Модерация: {state}").format(state=_("включена") if shop_on else _("выключена"))
        )
        tz = getattr(tenant, "timezone", None) or "UTC"
        lines.append(_("Часовой пояс: {timezone}").format(timezone=tz))
    if settings is not None:
        language = getattr(settings, _LANGUAGE_FIELD, None)
        lines.append(f"{_setting_label(_LANGUAGE_FIELD)}: {language or _('глобальный')}")
        if can_settings:
            currency = getattr(settings, _CURRENCY_FIELD, None) or DEFAULT_SHOP_CURRENCY
            lines.append(f"{_setting_label(_CURRENCY_FIELD)}: {currency}")
        for key in _fields("bool"):
            lines.append(f"{_setting_label(key)}: {yes_no(bool(getattr(settings, key)))}")
        for key in _fields("chat"):
            lines.append(f"{_setting_label(key)}: {getattr(settings, key) or '—'}")
    if can_settings and global_on:
        lines.append(_("Модерация принудительно включена глобально"))
    return lines


async def card_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "can_manage": False,
        "is_live": False,
        "is_active": False,
        "is_inactive": False,
        "is_deleted": False,
        "btn_rename": _("✏️ Имя"),
        "btn_settings": _("⚙️ Настройки"),
        "btn_log_channels": _("📋 Лог-каналы"),
        "btn_diagnostics": _("🩺 Диагностика"),
        "btn_timezone": _("Часовой пояс"),
        "btn_current_values": _("📋 Текущие значения"),
    }
    found = await _current(dialog_manager)
    if found is None:
        return _not_found(dialog_manager, **data)
    tenant, _settings = found
    lines = [
        _("Slug: {slug}").format(slug=tenant.slug),
        _("Статус: {status}").format(
            status=status_text(is_active=tenant.is_active, is_deleted=tenant.is_deleted)
        ),
    ]
    snapshot = snapshot_of(dialog_manager)
    tenant_id = tenant.id
    live = not tenant.is_deleted
    manage = _can_manage(dialog_manager)
    # task-01a: management buttons follow the granular shop rights (admin: ``tenants.manage``).
    data.update(
        text=compose_heading(dialog_manager, lines[0], *lines[1:]),
        can_manage=manage,
        is_live=live,
        can_rename=live and _can_shop(dialog_manager, tenant_id, SHOP_RENAME),
        can_settings=live and _can_shop(dialog_manager, tenant_id, SHOP_SETTINGS),
        can_delete=live and _can_shop(dialog_manager, tenant_id, SHOP_DELETE),
        can_deactivate=(
            live and tenant.is_active and _can_shop(dialog_manager, tenant_id, SHOP_DEACTIVATE)
        ),
        can_activate=(
            live and not tenant.is_active and _can_shop(dialog_manager, tenant_id, SHOP_DEACTIVATE)
        ),
        can_restore=(tenant.is_deleted and _can_shop(dialog_manager, tenant_id, SHOP_DELETE)),
    )
    data.update(card_action_visibility(snapshot, tenant_id, live=live))
    data["can_log_channels"] = live and _can_shop(dialog_manager, tenant_id, SHOP_LOG_CHANNELS)
    data["can_diagnostics"] = live and _can_shop(dialog_manager, tenant_id, PRODUCTS_VIEW)
    # task-01b (2A): «⚙️ Управление» gathers the rare admin actions of the card; it is shown
    # when at least one of them (or ``tenants.manage``) is available.
    data["can_manage_section"] = bool(
        manage
        or data["can_rename"]
        or data["can_settings"]
        or data["can_log_channels"]
        or data["can_diagnostics"]
        or data["can_deactivate"]
        or data["can_activate"]
        or data["can_delete"]
        or data["can_restore"]
    )
    data["btn_manage"] = _("⚙️ Управление")
    return {**data, **nav_texts()}


async def settings_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    found = await _current(dialog_manager)
    if found is None or found[0].is_deleted:
        return _not_found(
            dialog_manager,
            flags=[],
            chats=[],
            btn_language="",
            btn_currency="",
            btn_timezone="",
            btn_current_values="",
            can_timezone=False,
            can_shop_moderation=False,
            can_show_cur=False,
        )
    settings = found[1]
    flags = [
        (key, f"{mark(bool(getattr(settings, key, False)))} {_setting_label(key)}")
        for key in _fields("bool")
    ]
    chats = [
        (key, f"{_setting_label(key)}: {getattr(settings, key, None) or '—'}")
        for key in _fields("chat")
    ]
    manage = _can_shop(dialog_manager, found[0].id, SHOP_SETTINGS)
    shop_on = bool(getattr(found[0], "requires_moderation", False))
    # F11: units uploaded under moderation stay «🕓» after it is switched off - the queue
    # size is shown here (``stock.manage`` only: the queue's own gate; a refusal hides it).
    pending: int | None = None
    try:
        items = await resolve(dialog_manager, CatalogItemsService)
        pending = await items.count_pending(actor_id(dialog_manager), found[0].id)
    except DomainError:
        pending = None
    lines = [_("Настройки магазина")]
    if pending:
        lines.append(_("Ожидает одобрения: {count}").format(count=pending))
    return {
        "text": escape(compose(dialog_manager, *lines)),
        "flags": flags,
        "chats": chats,
        "btn_language": _("🌐 Язык"),
        "btn_currency": _("💱 Валюта"),
        "btn_timezone": _("🕐 Часовой пояс") if manage else "",
        "btn_current_values": _("📋 Текущие значения"),
        "can_timezone": manage,
        "can_shop_moderation": manage,
        "can_show_cur": True,
        "btn_shop_moderation": (
            _("⚙️ Выключить модерацию") if shop_on else _("⚙️ Включить модерацию")
        ),
        **nav_texts(),
    }


async def current_values_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    found = await _current(dialog_manager)
    if found is None:
        return _not_found(dialog_manager)
    tenant, settings = found
    can_settings = (not tenant.is_deleted) and _can_shop(dialog_manager, tenant.id, SHOP_SETTINGS)
    global_on = False
    if can_settings:
        try:
            system = await resolve(dialog_manager, SystemSettingsService)
            global_on = bool(getattr(await system.get(), "global_requires_moderation", False))
        except DomainError:
            global_on = False
    lines = _tenant_value_lines(tenant, settings, can_settings=can_settings, global_on=global_on)
    return {
        "text": compose_heading(dialog_manager, _("Текущие значения"), *lines),
        **nav_texts(),
    }


async def on_card_current_values(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    manager.dialog_data[_CV_BACK_KEY] = "card"
    await manager.switch_to(TenantsSG.current_values)


async def on_settings_current_values(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    manager.dialog_data[_CV_BACK_KEY] = "settings"
    await manager.switch_to(TenantsSG.current_values)


async def on_current_values_back(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    target = TenantsSG.card
    if manager.dialog_data.get(_CV_BACK_KEY) == "settings":
        found = await _current(manager)
        if (
            found is not None
            and not found[0].is_deleted
            and _can_shop(manager, found[0].id, SHOP_SETTINGS)
        ):
            target = TenantsSG.settings
    await manager.switch_to(target)


async def language_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    found = await _current(dialog_manager)
    if found is None or found[0].is_deleted:
        return _not_found(dialog_manager, languages=[])
    current = getattr(found[1], _LANGUAGE_FIELD, None)
    queries = await resolve(dialog_manager, IamAdminQueries)
    items = [(_CLEAR, f"{mark(current is None)} {_('Глобальный по умолчанию')}")]
    items += [
        (lang.code, short(f"{mark(current == lang.code)} {lang.name} ({lang.code})"))
        for lang in await queries.live_languages()
    ]
    return {
        "text": escape(compose(dialog_manager, _("Выберите язык по умолчанию магазина"))),
        "languages": items,
        **nav_texts(),
    }


async def currency_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """BF1: one button per :data:`SHOP_CURRENCIES` (the language window pattern)."""
    found = await _current(dialog_manager)
    if found is None or found[0].is_deleted:
        return _not_found(dialog_manager, currencies=[])
    current = getattr(found[1], _CURRENCY_FIELD, None) or DEFAULT_SHOP_CURRENCY
    return {
        "text": escape(compose(dialog_manager, _("Выберите валюту магазина"))),
        "currencies": [(code, f"{mark(current == code)} {code}") for code in SHOP_CURRENCIES],
        **nav_texts(),
    }


async def prompt_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    state = dialog_manager.current_context().state
    prompts = {
        TenantsSG.create_name: _("Введите название магазина (до 128 символов)"),
        TenantsSG.create_slug: _(
            "Введите slug: латиница в нижнем регистре, цифры и дефисы, до 64 символов"
        ),
        TenantsSG.rename: _("Введите новое название магазина (до 128 символов)"),
        TenantsSG.chat_input: _(
            "Введите ID чата числом, например -1001234567890, или «-», чтобы очистить. "
            "Бот магазина должен быть участником этого чата."
        ),
    }
    return {"text": escape(compose(dialog_manager, prompts.get(state, ""))), **nav_texts()}


async def confirm_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    action = str(dialog_manager.dialog_data.get("confirm", ""))
    slug = _ASK_PERMISSIONS.get(action)
    found = await _current(dialog_manager) if slug is not None else None
    if found is None:
        return _not_found(dialog_manager)
    if not _can_shop(dialog_manager, found[0].id, str(slug)):
        return {"text": escape(compose(dialog_manager, denied_text())), **nav_texts()}
    if found[0].is_deleted or (action == "deactivate" and not found[0].is_active):
        return _not_found(dialog_manager)
    service = await resolve(dialog_manager, BotControlService)
    count = await service.count_for_tenant(found[0].id)
    if action == "delete":
        # Round 3 (user format): bold question with the name, bots line, restore hint.
        lines: list[str] = []
        if count:
            lines.append(
                _("Боты магазина ({count}) будут остановлены, прокси освобождены.").format(
                    count=count
                )
            )
        lines.append(_("После удаления магазин можно будет восстановить."))
        title = _('Удалить магазин "{name}" ?').format(name=found[0].name)
        return {"text": compose_heading(dialog_manager, title, *lines), **nav_texts()}
    text = _("Деактивировать магазин?")
    if count:
        text = _("Деактивировать магазин? Боты магазина ({count}) будут остановлены.").format(
            count=count
        )
    return {"text": escape(compose(dialog_manager, text)), **nav_texts()}


# --- handlers --------------------------------------------------------------------------


async def on_tenant(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str
) -> None:
    if await load_tenant(manager, item) is None:
        await notice_and_alert(manager, error_text("tenant_not_found"))
        return
    manager.dialog_data["tenant_id"] = item
    await manager.switch_to(TenantsSG.card)


async def on_invalid(message: Message, widget: Any, manager: DialogManager, error: Any) -> None:
    await notice_and_alert(manager, _("Некорректное значение, попробуйте ещё раз."))


async def on_invalid_name(
    message: Message, widget: Any, manager: DialogManager, error: Any
) -> None:
    await notice_and_alert(manager, _("Название должно содержать от 1 до 128 символов."))


async def on_create(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    if not _can_manage(manager):
        await notice_and_alert(manager, denied_text())
        return
    manager.dialog_data.pop("new_name", None)
    await manager.switch_to(TenantsSG.create_name)


async def on_name(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    manager.dialog_data["new_name"] = value
    await manager.switch_to(TenantsSG.create_slug)


async def on_slug(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    actor, name = actor_id(manager), str(manager.dialog_data.get("new_name", ""))
    outcome = await mutate(
        manager, TenantAdminService, lambda s: s.create(actor, name=name, slug=value)
    )
    if outcome.ok and outcome.value is not None:
        manager.dialog_data["tenant_id"] = str(outcome.value.id)
        await manager.switch_to(TenantsSG.card)


async def _with_tenant(manager: DialogManager) -> Any:
    """``(actor, tenant)`` of the current card if still readable, else a notice + list."""
    found = await _current(manager)
    if found is None:
        await notice_and_alert(manager, error_text("tenant_not_found"))
        await manager.switch_to(TenantsSG.list)
        return None
    return found


async def on_rename(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    found = await _with_tenant(manager)
    if found is None:
        return
    actor, tenant_id = actor_id(manager), found[0].id
    outcome = await mutate(
        manager, TenantAdminService, lambda s: s.update(actor, tenant_id, name=value)
    )
    if outcome.ok:
        await manager.switch_to(TenantsSG.card)


async def _notify_autostart(manager: DialogManager, tenant_id: UUID) -> None:
    service = await resolve(manager, BotControlService)
    if await service.count_enabled_for_tenant(tenant_id):
        add_notice(manager, _("Боты магазина будут запущены автоматически."))


async def on_activate(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    found = await _with_tenant(manager)
    if found is not None:
        actor, tenant_id = actor_id(manager), found[0].id
        outcome = await mutate(
            manager, TenantAdminService, lambda s: s.activate(actor, tenant_id), popup=False
        )
        tenant = outcome.value
        if outcome.ok and tenant is not None and tenant.is_active and not tenant.is_deleted:
            await _notify_autostart(manager, tenant.id)
        await popup_of_mutate(manager, ok=outcome.ok)


async def on_restore(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    found = await _with_tenant(manager)
    if found is not None:
        actor, tenant_id = actor_id(manager), found[0].id
        outcome = await mutate(
            manager, TenantAdminService, lambda s: s.restore(actor, tenant_id), popup=False
        )
        tenant = outcome.value
        if outcome.ok and tenant is not None and tenant.is_active and not tenant.is_deleted:
            await _notify_autostart(manager, tenant.id)
        await popup_of_mutate(manager, ok=outcome.ok)


async def _open_shop_window(manager: DialogManager, state: Any, slug: str) -> None:
    """«✏️ Имя» / «⚙️ Настройки»: the granular right is re-checked on the server (a forged
    ``callback_data`` without it is refused, not navigated)."""
    found = await _current(manager)
    if found is None:
        await notice_and_alert(manager, error_text("tenant_not_found"))
        return
    if not _can_shop(manager, found[0].id, slug):
        await notice_and_alert(manager, denied_text())
        return
    await manager.switch_to(state)


async def on_rename_prompt(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await _open_shop_window(manager, TenantsSG.rename, SHOP_RENAME)


async def on_settings(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await _open_shop_window(manager, TenantsSG.settings, SHOP_SETTINGS)


async def on_ask(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    # task-01a: ``shop.deactivate`` / ``shop.delete`` (or ``tenants.manage``) on the server.
    found = await _current(manager)
    slug = _ASK_PERMISSIONS.get(str(button.widget_id))
    if found is None:
        await notice_and_alert(manager, error_text("tenant_not_found"))
        return
    if slug is None or not _can_shop(manager, found[0].id, slug):
        await notice_and_alert(manager, denied_text())
        return
    manager.dialog_data["confirm"] = button.widget_id
    await manager.switch_to(TenantsSG.confirm)


async def on_confirm(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    action = manager.dialog_data.pop("confirm", "")
    found = await _with_tenant(manager)
    if found is None:
        return
    slug = _ASK_PERMISSIONS.get(action)
    if slug is None or not _can_shop(manager, found[0].id, slug):
        await notice_and_alert(manager, denied_text())
        await manager.switch_to(TenantsSG.card)
        return
    actor, tenant_id = actor_id(manager), found[0].id
    reason: Literal["tenant_inactive", "tenant_deleted"] = (
        "tenant_deleted" if action == "delete" else "tenant_inactive"
    )
    if action == "delete":
        ok = (
            await mutate(
                manager, TenantAdminService, lambda s: s.soft_delete(actor, tenant_id), popup=False
            )
        ).ok
    elif action == "deactivate":
        ok = (
            await mutate(
                manager, TenantAdminService, lambda s: s.deactivate(actor, tenant_id), popup=False
            )
        ).ok
    else:
        ok = False
    if ok:
        try:
            service = await resolve(manager, BotControlService)
            await service.stop_tenant(tenant_id, reason=reason, actor=actor)
        except Exception as exc:
            tenant_bots_stop_failures_total.inc("failure")
            _log.warning(
                "tenant_bots_stop_failed",
                tenant_id=str(tenant_id),
                reason=reason,
                error_type=type(exc).__name__,
            )
            warning = (
                _(
                    "Магазин удалён, но остановка ботов не подтверждена — "
                    "боты будут остановлены воркером автоматически."
                )
                if action == "delete"
                else _(
                    "Магазин деактивирован, но остановка ботов не подтверждена — "
                    "боты будут остановлены воркером автоматически."
                )
            )
            await add_notice_and_alert(manager, warning, alert=True)
    await popup_of_mutate(manager, ok=ok)
    await manager.switch_to(TenantsSG.card)


async def _update_settings(manager: DialogManager, changes: dict[str, Any]) -> bool:
    found = await _with_tenant(manager)
    if found is None:
        return False
    actor, tenant_id = actor_id(manager), found[0].id
    outcome = await mutate(
        manager, TenantAdminService, lambda s: s.update_settings(actor, tenant_id, changes)
    )
    return outcome.ok


async def on_shop_moderation(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    found = await _current(manager)
    if found is None:
        await notice_and_alert(manager, error_text("tenant_not_found"))
        return
    if not _can_shop(manager, found[0].id, SHOP_SETTINGS):
        await notice_and_alert(manager, denied_text())
        return
    enabled = not bool(getattr(found[0], "requires_moderation", False))
    actor, tenant_id = actor_id(manager), found[0].id
    await mutate(
        manager, TenantAdminService, lambda s: s.set_requires_moderation(actor, tenant_id, enabled)
    )


async def on_flag(callback: CallbackQuery, widget: Any, manager: DialogManager, item: str) -> None:
    found = await _current(manager)
    if found is None or found[1] is None or item not in _fields("bool"):
        await notice_and_alert(manager, error_text("tenant_not_found"))
        return
    await _update_settings(manager, {item: not bool(getattr(found[1], item))})


async def _timezone_tenant(manager: DialogManager) -> Any:
    found = await _current(manager)
    if found is None or not _can_shop(manager, found[0].id, SHOP_SETTINGS):
        return None
    return found[0] if not found[0].is_deleted else None


def _timezone_nav(
    label: str, widget_id: str, state: Any, *, when: str | None = None, back: bool = False
) -> Button:
    async def navigate(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        allowed = await _timezone_tenant(manager) is not None
        if not allowed:
            await callback.answer(denied_text(), show_alert=True)
            if not back:
                return
        for key in ("timezone_query", "timezone_page", "timezone_shown", "timezone_has_next"):
            manager.dialog_data.pop(key, None)
        if allowed:
            await manager.switch_to(state)
        else:
            await manager.done()

    return Button(Format(label), id=widget_id, on_click=navigate, when=when)


async def timezone_presets_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    tenant = await _timezone_tenant(dialog_manager)
    if tenant is None:
        return _not_found(dialog_manager, zones=[], btn_search="")
    current = getattr(tenant, "timezone", "UTC")
    return {
        "text": escape(compose(dialog_manager, _("Выберите часовой пояс"))),
        "zones": [(z, f"{'✅' if z == current else '▫️'} {z}") for z in TIMEZONE_PRESETS],
        "btn_search": _("🔍 Поиск"),
        **nav_texts(),
    }


async def on_timezone_value(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str
) -> None:
    tenant = await _timezone_tenant(manager)
    if tenant is None:
        await callback.answer(denied_text(), show_alert=True)
        return
    state = manager.current_context().state
    zones: tuple[str, ...] = ()
    if state == TenantsSG.timezone_presets:
        zones = TIMEZONE_PRESETS
    elif state == TenantsSG.timezone_results:
        zones = manager.dialog_data.get("timezone_shown", ())
    try:
        value = validate_timezone(item)
        if value not in zones:
            raise ValueError("Timezone not shown")
    except ValueError:
        await notice_and_alert(manager, error_text("invalid_timezone"))
        return
    outcome = await mutate(
        manager, TenantAdminService, lambda s: s.set_timezone(actor_id(manager), tenant.id, value)
    )
    if outcome.ok:
        await manager.switch_to(TenantsSG.settings)


async def on_timezone_search(
    message: Message, widget: Any, manager: DialogManager, value: str
) -> None:
    if await _timezone_tenant(manager) is None:
        await notice_and_alert(manager, denied_text())
        return
    manager.dialog_data["timezone_query"] = value
    manager.dialog_data["timezone_page"] = 0
    await manager.switch_to(TenantsSG.timezone_results)


async def timezone_search_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    if await _timezone_tenant(dialog_manager) is None:
        return _not_found(dialog_manager)
    return {
        "text": escape(
            compose(dialog_manager, _("Введите город, IANA zone или смещение (например +2)"))
        ),
        **nav_texts(),
    }


def _format_utc_offset(offset: timedelta) -> str:
    sign = "-" if offset < timedelta() else "+"
    hours, minutes = divmod(abs(offset) // timedelta(minutes=1), 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


async def timezone_results_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    data = dialog_manager.dialog_data
    data.pop("timezone_shown", None)
    data.pop("timezone_has_next", None)
    if await _timezone_tenant(dialog_manager) is None or "timezone_query" not in data:
        return _not_found(dialog_manager, zones=[], has_next=False, btn_next=_("➡️ Далее"))
    query = data["timezone_query"]
    rows, has_next = timezone_page(query, data.get("timezone_page", 0))
    data["timezone_shown"] = [zone for zone, _ in rows]
    data["timezone_has_next"] = has_next
    return {
        "text": escape(
            compose(dialog_manager, _("Результаты поиска: {query}").format(query=query))
        ),
        "zones": [(z, f"{z} ({_format_utc_offset(offset)})") for z, offset in rows],
        "has_next": has_next,
        "btn_next": _("➡️ Далее"),
        **nav_texts(),
    }


async def on_timezone_next(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    if await _timezone_tenant(manager) is None:
        await callback.answer(denied_text(), show_alert=True)
        return
    if not manager.dialog_data.get("timezone_has_next"):
        return
    manager.dialog_data["timezone_page"] += 1
    await manager.switch_to(TenantsSG.timezone_results)


async def on_language(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str
) -> None:
    if await _update_settings(manager, {_LANGUAGE_FIELD: None if item == _CLEAR else item}):
        await manager.switch_to(TenantsSG.settings)


async def on_currency(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str
) -> None:
    """BF1: a forged ``item`` outside :data:`SHOP_CURRENCIES` is refused without a call.

    The same currency -> no change (back to settings); ``currency_locked`` and other
    errors leave the user in the selection window with the error notice. Every button
    outcome is also a popup (F5-A): a refusal - an alert, a success / no change - a toast.
    """
    if item not in SHOP_CURRENCIES:
        await notice_and_alert(manager, error_text("invalid_currency"))
        return
    ok = await _update_settings(manager, {_CURRENCY_FIELD: item})
    await popup_of_mutate(manager, ok=ok)
    if ok:
        await manager.switch_to(TenantsSG.settings)


async def on_chat_field(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str
) -> None:
    if item not in _fields("chat"):
        return
    manager.dialog_data["chat_field"] = item
    await manager.switch_to(TenantsSG.chat_input)


async def on_chat(message: Message, widget: Any, manager: DialogManager, value: int | None) -> None:
    field = str(manager.dialog_data.get("chat_field", ""))
    if await _update_settings(manager, {field: value}):
        await manager.switch_to(TenantsSG.settings)


# --- dialog ----------------------------------------------------------------------------


def _back(state: Any, widget_id: str) -> SwitchTo:
    return SwitchTo(Format("{btn_back}"), id=widget_id, state=state)


def _select(widget_id: str, items: str, on_click: Any) -> Select[str]:
    return Select(
        Format("{item[1]}"),
        id=widget_id,
        item_id_getter=itemgetter(0),
        items=items,
        on_click=on_click,
    )


async def _cleanup_create(manager: DialogManager) -> None:
    manager.dialog_data.pop("new_name", None)


async def _wizard_texts(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, str]:
    return nav_wizard_texts()


_shop_heading_getter = make_shop_heading_getter(
    lambda manager: (
        manager.dialog_data.get("tenant_id")
        or (manager.start_data.get("tenant_id") if isinstance(manager.start_data, dict) else None)
    )
)


def tenants_dialog() -> Dialog:
    """New :class:`Dialog` instance (a dialog router can be included only once)."""
    text = Format("{text}")
    shop_text = Multi(Format("{shop_heading}"), Format("{text}"), sep="")
    return Dialog(
        Window(
            text,
            PagerScrollingGroup(
                _select("t_sel", "tenants", on_tenant),
                id="t_scroll",
                width=1,
                height=PAGE_SIZE,
                hide_on_single_page=True,
            ),
            Button(Format("{btn_create}"), id="t_create", on_click=on_create, when="can_manage"),
            SwitchTo(
                Format("{btn_deleted}"), id="t_deleted", state=TenantsSG.deleted, when="can_manage"
            ),
            Cancel(Format("{btn_back}")),
            state=TenantsSG.list,
            parse_mode=ParseMode.HTML,
            getter=list_getter,
        ),
        Window(
            text,
            PagerScrollingGroup(
                _select("t_del_sel", "tenants", on_tenant),
                id="t_del_scroll",
                width=1,
                height=PAGE_SIZE,
                hide_on_single_page=True,
            ),
            nav_menu_row(_back(TenantsSG.list, "t_del_back")),
            state=TenantsSG.deleted,
            parse_mode=ParseMode.HTML,
            getter=deleted_getter,
        ),
        Window(
            shop_text,
            # task-01e + test_tenants_card_grid: 11 card buttons (9 main + t_manage + t_cur_values)
            # -> rows of three (3+3+3+2), keeping the compact-grid invariant.
            Group(
                *card_action_buttons(ids=_CARD_MAIN).buttons,
                *card_action_buttons(ids=_CARD_LOWER).buttons,
                Button(
                    Format("{btn_current_values}"),
                    id="t_cur_values",
                    on_click=on_card_current_values,
                ),
                width=3,
            ),
            nav_menu_row(_back(TenantsSG.list, "t_card_back")),
            state=TenantsSG.card,
            parse_mode=ParseMode.HTML,
            getter=[card_getter, _shop_heading_getter],
        ),
        # task-01b (2A): «⚙️ Управление» - the rare admin actions of the shop, moved from the
        # card top level; the handlers and their server-side right checks are the same.
        Window(
            shop_text,
            Group(
                Button(
                    Format("{btn_settings}"),
                    id="t_settings",
                    on_click=on_settings,
                    when="can_settings",
                ),
                Button(
                    Format("{btn_log_channels}"),
                    id="t_log_channels",
                    on_click=on_log_channels,
                    when="can_log_channels",
                ),
                Button(
                    Format("{btn_diagnostics}"),
                    id="t_diagnostics",
                    on_click=on_diagnostics,
                    when="can_diagnostics",
                ),
                width=2,
            ),
            Group(
                Button(
                    Format("{btn_rename}"),
                    id="t_rename",
                    on_click=on_rename_prompt,
                    when="can_rename",
                ),
                Button(
                    Format("{btn_deactivate}"),
                    id="deactivate",
                    on_click=on_ask,
                    when="can_deactivate",
                ),
                width=2,
            ),
            Group(
                Button(
                    Format("{btn_activate}"),
                    id="t_activate",
                    on_click=on_activate,
                    when="can_activate",
                ),
                Button(Format("{btn_delete}"), id="delete", on_click=on_ask, when="can_delete"),
                Button(
                    Format("{btn_restore}"), id="t_restore", on_click=on_restore, when="can_restore"
                ),
                width=2,
            ),
            nav_menu_row(_back(TenantsSG.card, "t_manage_back")),
            state=TenantsSG.manage,
            parse_mode=ParseMode.HTML,
            getter=[card_getter, _shop_heading_getter],
        ),
        Window(
            text,
            TextInput(
                id="t_name", type_factory=parse_name, on_success=on_name, on_error=on_invalid_name
            ),
            wizard_nav_row(
                wizard_back_button(list_handler(TenantsSG.list, _cleanup_create), id="t_name_back"),
                list_state=TenantsSG.list,
                cleanup=_cleanup_create,
                show_list=False,
            ),
            state=TenantsSG.create_name,
            getter=prompt_getter,
        ),
        Window(
            text,
            TextInput(
                id="t_slug", type_factory=parse_slug, on_success=on_slug, on_error=on_invalid
            ),
            wizard_nav_row(
                wizard_back(TenantsSG.create_name, id="t_slug_back"),
                list_state=TenantsSG.list,
                cleanup=_cleanup_create,
            ),
            state=TenantsSG.create_slug,
            getter=prompt_getter,
        ),
        Window(
            shop_text,
            TextInput(
                id="t_new_name",
                type_factory=parse_name,
                on_success=on_rename,
                on_error=on_invalid_name,
            ),
            nav_menu_row(
                _back(TenantsSG.manage, "t_rename_back")
            ),  # review F10: back to «⚙️ Управление»
            state=TenantsSG.rename,
            parse_mode=ParseMode.HTML,
            getter=[prompt_getter, _shop_heading_getter],
        ),
        Window(
            shop_text,
            Column(
                _select("t_flag", "flags", on_flag),
            ),
            Group(
                Button(
                    Format("{btn_shop_moderation}"),
                    id="t_shop_moderation",
                    on_click=on_shop_moderation,
                    when="can_shop_moderation",
                ),
                SwitchTo(Format("{btn_language}"), id="t_lang", state=TenantsSG.language),
                SwitchTo(Format("{btn_currency}"), id="t_currency", state=TenantsSG.currency),
                _timezone_nav(
                    "{btn_timezone}", "t_timezone", TenantsSG.timezone_presets, when="can_timezone"
                ),
                Button(
                    Format("{btn_current_values}"),
                    id="t_set_cur",
                    on_click=on_settings_current_values,
                    when="can_show_cur",
                ),
                width=3,
            ),
            Column(
                _select("t_chat", "chats", on_chat_field),
            ),
            nav_menu_row(
                _back(TenantsSG.manage, "t_settings_back")
            ),  # review F10: back to «⚙️ Управление»
            state=TenantsSG.settings,
            parse_mode=ParseMode.HTML,
            getter=[settings_getter, _shop_heading_getter],
        ),
        Window(
            shop_text,
            nav_menu_row(
                Button(Format("{btn_back}"), id="t_cv_back", on_click=on_current_values_back)
            ),
            state=TenantsSG.current_values,
            parse_mode=ParseMode.HTML,
            getter=[current_values_getter, _shop_heading_getter],
        ),
        Window(
            shop_text,
            Column(
                _select("t_lang_sel", "languages", on_language),
            ),
            nav_menu_row(_back(TenantsSG.settings, "t_lang_back")),
            state=TenantsSG.language,
            parse_mode=ParseMode.HTML,
            getter=[language_getter, _shop_heading_getter],
        ),
        Window(
            shop_text,
            Column(_select("t_cur_sel", "currencies", on_currency)),
            nav_menu_row(_back(TenantsSG.settings, "t_cur_back")),
            state=TenantsSG.currency,
            parse_mode=ParseMode.HTML,
            getter=[currency_getter, _shop_heading_getter],
        ),
        Window(
            shop_text,
            Column(_select("tz_preset", "zones", on_timezone_value)),
            _timezone_nav(
                "{btn_search}", "tz_search", TenantsSG.timezone_search, when="btn_search"
            ),
            nav_menu_row(_timezone_nav("{btn_back}", "tz_back", TenantsSG.settings, back=True)),
            state=TenantsSG.timezone_presets,
            parse_mode=ParseMode.HTML,
            getter=[timezone_presets_getter, _shop_heading_getter],
        ),
        Window(
            shop_text,
            TextInput(id="tz_query", on_success=on_timezone_search),
            nav_menu_row(
                _timezone_nav("{btn_back}", "tz_search_back", TenantsSG.timezone_presets, back=True)
            ),
            state=TenantsSG.timezone_search,
            parse_mode=ParseMode.HTML,
            getter=[timezone_search_getter, _shop_heading_getter],
        ),
        Window(
            shop_text,
            Column(_select("tz_result", "zones", on_timezone_value)),
            Button(Format("{btn_next}"), id="tz_next", on_click=on_timezone_next, when="has_next"),
            nav_menu_row(
                _timezone_nav(
                    "{btn_back}", "tz_results_back", TenantsSG.timezone_presets, back=True
                )
            ),
            state=TenantsSG.timezone_results,
            parse_mode=ParseMode.HTML,
            getter=[timezone_results_getter, _shop_heading_getter],
        ),
        Window(
            shop_text,
            TextInput(
                id="t_chat_id", type_factory=parse_chat_id, on_success=on_chat, on_error=on_invalid
            ),
            nav_menu_row(_back(TenantsSG.settings, "t_chat_back")),
            state=TenantsSG.chat_input,
            parse_mode=ParseMode.HTML,
            getter=[prompt_getter, _shop_heading_getter],
        ),
        Window(
            shop_text,
            confirm_row(
                Button(Format("{btn_yes}"), id="t_yes", on_click=on_confirm), TenantsSG.card, "t_no"
            ),
            state=TenantsSG.confirm,
            getter=[confirm_getter, _shop_heading_getter],
            parse_mode=ParseMode.HTML,
        ),
        getter=_wizard_texts,
    )
