"""Catalog admin dialogs of the Master Bot (task-05, R-III.1 / R-III.4).

Opened from the shop card (the "Bots"/"Mailings" pattern): ``decide(products.view,
tenant_id)`` -> ``manager.start(CatalogSG.<list>, data={"tenant_id": ...})`` (the shop card
opens the list windows directly, task-01b). Every
getter/handler re-checks read access on the server through ``load_tenant`` and the
service (``when`` is cosmetics only, a forged callback still reaches hidden buttons).
Lists use the unified pager (``PagerScrollingGroup`` + ``Select``); item ids are short
UUID hexes (callback_data <= 64 bytes). Localized texts are read with ``get_localized``
in the shop default language; writes go to that key only (service).
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from decimal import Decimal
from functools import partial
from html import escape
from io import BytesIO
from operator import itemgetter
from typing import Any, Final, cast
from urllib.parse import urlsplit
from uuid import UUID

import structlog
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, ContentType, Message
from aiogram_dialog import Dialog, DialogManager, ShowMode, Window
from aiogram_dialog.widgets.input import MessageInput, TextInput
from aiogram_dialog.widgets.kbd import (
    Button,
    Cancel,
    Column,
    Group,
    ListGroup,
    Multiselect,
    Row,
    Select,
    SwitchTo,
)
from aiogram_dialog.widgets.text import Const, Format

from app.core.i18n import gettext as _
from app.modules.catalog.presentation.tg_master.common import (
    compose_plain,
    load_tenant_cached,
    shop_nav_getter,
)
from app.modules.catalog.presentation.tg_master.states import CatalogSG, ItemsSG
from app.modules.catalog.service import (
    NAME_MAX_CHARS,
    PLACEMENT_SORT_ORDER_MAX,
    CatalogService,
    PlacementCopyResult,
    parse_price,
)
from app.modules.catalog.service_diagnostics import (
    ISSUE_INACTIVE,
    ISSUE_NO_AVAILABLE,
    ISSUE_NO_PLACEMENT,
    ISSUE_NO_PRICE,
    ISSUE_SHOP_CLOSED,
    CatalogDiagnosticsService,
    ProductDiagnostic,
)
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.iam.permissions import PRODUCTS_DELETE, PRODUCTS_EDIT
from app.modules.iam.presentation.tg_master.common import parse_uuid, snapshot_of
from app.shared_kernel.domain.exceptions import DomainError, PermissionDeniedError, ValidationError
from app.shared_kernel.domain.localization import get_localized
from app.shared_kernel.domain.media_fetch import (
    CARD_PHOTO_CONTENT_TYPES,
    MediaError,
    MediaFetcher,
    validate_media_url,
)
from app.shared_kernel.infrastructure.base_repository import MAX_SCOPED_LIMIT
from app.shared_kernel.presentation.pager import PagerScrollingGroup
from app.shared_kernel.presentation.tg.pagination import (
    clamp_page,
    has_next,
    has_prev,
    make_page_handler,
    page_nav_row,
    page_slice,
    records_info,
    total_pages,
)
from app.shared_kernel.presentation.tg_master.common import (
    NOTICE_KEY,
    actor_id,
    answer_alert,
    compose,
    compose_heading,
    denied_text,
    error_text,
    media_error_text,
    mutate,
    nav_texts,
    notice_and_alert,
    popup_of_mutate,
    register_error_texts,
    resolve,
    short,
)
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    list_handler,
    nav_menu_row,
    nav_wizard_texts,
    wizard_back,
    wizard_back_button,
    wizard_nav_row,
)

PAGE_HEIGHT = 8
DIAG_PAGE_SIZE = 8
_DIAG_PAGE_KEY = "diag_page"
PHOTO_MAX_BYTES = 10 * 1024 * 1024
#: Shop currencies of the price fields (fix-wave III, task 2).
PRICE_CODES: Final[tuple[str, ...]] = ("RUB", "USD", "EUR")
#: One-price windows of override prices: a number or «-» (reset to the base price).
_OVERRIDE_MODES: Final[frozenset[str]] = frozenset({"placement", "bulk_placement"})
#: One-price windows of the base prices (edit / bulk, fix-wave III review): «-» clears the
#: price of the chosen NON-base currency; the create window keeps the number-only parser.
_DASH_CLEAR_MODES: Final[frozenset[str]] = frozenset({"edit", "bulk"})
#: Refusal of clearing the price of the shop currency (dialog pre-check and service guard).
BASE_PRICE_CLEAR_REFUSED: Final = _(
    "Нельзя очистить цену в основной валюте магазина ({currency}). "
    "Сначала смените валюту магазина или выключите позицию."
)
#: Input hint of the edit / bulk price windows.
_DASH_HINT: Final = _("«-» — очистить цену в не основной валюте магазина; «0» не принимается.")


def _tenant(manager: DialogManager) -> UUID:
    data = manager.start_data
    parsed = parse_uuid(data.get("tenant_id") if isinstance(data, dict) else None)
    if parsed is None:
        raise DomainError("Tenant not found", code="tenant_not_found")
    return parsed


async def _service(manager: DialogManager) -> CatalogService:
    # Read access of this update (the tenant is loaded once per update, see
    # ``load_tenant_cached``: the heading getter runs in the same render).
    if await load_tenant_cached(manager, _tenant(manager)) is None:
        raise DomainError("Tenant not found", code="tenant_not_found")
    return await resolve(manager, CatalogService)


def _product_in_use_text(*, items_on_sale: int = 0, placements: int = 0, **_extra: object) -> str:
    """Alert of a refused deletion: the title, a «; »-separated counter per blocker, then
    what to do first. ONE plain line on purpose: a callback popup is single-line
    (:func:`alert_text`, the BF2 convention), the same text is the notice of the window."""
    lines = [_("Невозможно удалить позицию:")]
    if items_on_sale:
        lines.append(_("• товаров в продаже: {n}").format(n=items_on_sale))
    if placements:
        lines.append(_("• активных размещений: {n}").format(n=placements))
    if items_on_sale and placements:
        hint = _("снимите товары и удалите размещения")
    elif items_on_sale:
        hint = _("снимите товары")
    else:
        hint = _("удалите размещения")
    lines.append(_("Сначала {action}.").format(action=hint))
    return " ".join(lines)


def _error_messages() -> dict[str, str | Callable[..., str]]:
    return {
        "tenant_not_found": _("Магазин не найден."),
        "tenant_inactive": _("Магазин доступен только для просмотра."),
        "permission_denied": _("Нет доступа."),
        "section_not_found": _("Раздел не найден."),
        "category_not_found": _("Категория не найдена."),
        "subcategory_not_found": _("Подкатегория не найдена."),
        "product_not_found": _("Позиция не найдена."),
        "placement_not_found": _("Размещение не найдено."),
        "section_not_empty": _("В разделе есть категории — сначала перенесите или удалите их."),
        "subcategory_in_use": _("Подкатегория используется размещениями."),
        "category_in_use": _(
            "В категории есть подкатегории или размещения — сначала перенесите или удалите их."
        ),
        "product_in_use": _product_in_use_text,
        "placement_exists": _("Позиция уже размещена в этой подкатегории."),
        "nothing_selected": _("Ничего не выбрано."),
        "nothing_to_change": _("Нечего менять: не указана ни одна цена."),
        "invalid_name": _("Название должно содержать от 1 до 128 символов."),
        "invalid_price": _("Некорректная цена: положительное число, до двух знаков после запятой."),
        "invalid_product_price": _("Нужно указать ровно одну цену — в валюте магазина."),
        "unknown_shop_currency": _("Валюта магазина не распознана."),
        "base_price_clear_refused": BASE_PRICE_CLEAR_REFUSED,
        "invalid_sort_order": _("Некорректный порядок: целое число от 0 до 1000000."),
        "invalid_description": _("Описание слишком длинное."),
        "invalid_placement_description": _("Описание слишком длинное (до 1024 символов)."),
        "catalog_save_failed": _("Не удалось сохранить, повторите попытку."),
        "tenant_mismatch": _("Нет доступа."),
        "entity_not_found": _("Элемент не найден."),
        "media_required": _("Товар должен содержать медиа (фото или видео)."),
        "invalid_media": _("Неподдерживаемый тип медиа."),
        "item_sold": _("Проданный товар неизменяем."),
        "item_not_found": _("Товар не найден."),
        "media_too_large": _("Файл слишком большой (до 10 МБ)."),
        "item_not_available": _("Архивировать можно только доступный товар."),
    }


register_error_texts(_error_messages)


def _denied(manager: DialogManager, **extra: Any) -> dict[str, Any]:
    return {
        "text": escape(compose(manager, _("Нет доступа."))),
        "items": [],
        # Card buttons carry when-flags and are hidden on deny; normal gettext labels
        # keep any rendered button valid (empty text breaks Telegram keyboards).
        "can_sections": False,
        "can_add": False,
        "can_view": False,
        "can_edit": False,
        "can_bulk": False,
        "can_copy": False,
        "btn_rename": _("✏️ Имя"),
        "btn_categories": _("🏷 Категории"),
        "btn_move": _("➡️ В раздел"),
        "btn_links": _("🔗 Подкатегории"),
        "btn_add": _("➕ Добавить"),
        "btn_prices": _("💰 Цены"),
        "btn_description": _("📝 Описание"),
        "btn_sort_order": _("↕️ Порядок: {order}").format(order="—"),
        "btn_copy": _("📋 Копировать"),
        "btn_toggle": _("🔘 Активность"),
        "btn_unlimited": _("♾ Бесконечный"),
        "btn_media": _("🖼 Медиа"),
        "btn_placements": _("📍 Размещения"),
        "btn_bulk": _("✏️ Массово"),
        "btn_copy_apply": _("📋 Копировать"),
        "btn_bulk_activate": _("▶️ Активировать"),
        "btn_bulk_deactivate": _("⏸ Деактивировать"),
        "btn_items": _("📦 Товары"),
        "btn_pending": _("⏳ Очередь одобрения"),
        "btn_visibility": _("🩺 Проверить видимость"),
        "btn_diagnostics": _("🩺 Диагностика"),
        "page_info": "",
        "can_prev": False,
        "can_next": False,
        "btn_prev": _("⬅️ Назад"),
        "btn_next": _("➡️ Далее"),
        **nav_texts(),
        **extra,
    }


def _opt_id(manager: DialogManager, key: str) -> UUID | None:
    return parse_uuid(manager.dialog_data.get(key))


def _need_id(manager: DialogManager, key: str) -> UUID:
    parsed = _opt_id(manager, key)
    if parsed is None:
        raise DomainError("Entity not found", code="entity_not_found")
    return parsed


def _item_uuid(item: str | None) -> UUID:
    parsed = parse_uuid(item)
    if parsed is None:
        raise DomainError("Entity not found", code="entity_not_found")
    return parsed


def _pick_item(item: str | None, callback: CallbackQuery) -> str:
    """Item id from the widget event, falling back to the callback data suffix.

    The pager-wrapped item buttons always carry the id as the last ``:``-separated
    part, so forged/rewritten callbacks resolve the same way.
    """
    if item:
        return item
    return (callback.data or "").rsplit(":", 1)[-1]


def _hex_ids(values: Any) -> list[UUID]:
    out: list[UUID] = []
    for value in values:
        parsed = parse_uuid(value)
        if parsed is not None:
            out.append(parsed)
    return out


def _mark(flag: bool) -> str:
    return "✅" if flag else "▫️"


def _active_mark(flag: bool) -> str:
    """Activity indicator of the section/category/subcategory lists (task-01b п.5)."""
    return "🟢" if flag else "⚪"


def _static_list_widget(widget_id: str, on_click: Any) -> Column:
    """Rows of ONE server-side page (task-01f): no client pager, the page comes from data."""
    return Column(
        Select(
            Format("{item[1]}"),
            id=widget_id,
            item_id_getter=itemgetter(0),
            items="items",
            on_click=on_click,
        )
    )


def _list_widget(widget_id: str, on_click: Any) -> PagerScrollingGroup:
    return PagerScrollingGroup(
        Select(
            Format("{item[1]}"),
            id=widget_id,
            item_id_getter=itemgetter(0),
            items="items",
            on_click=on_click,
        ),
        id=f"{widget_id}_pg",
        width=1,
        height=PAGE_HEIGHT,
        hide_on_single_page=True,
    )


def _back(state: Any, widget_id: str) -> SwitchTo:
    return SwitchTo(Format("{btn_back}"), id=widget_id, state=state)


def _currency_row(prefix: str, on_click: Any, *, when: str) -> Row:
    """RUB / USD / EUR choice row of a price window: one button per shop currency, the
    id ``<prefix>_cur_<code>`` (fix-wave III, task 2)."""
    return Row(
        *(
            Button(
                Format("{btn_" + code.lower() + "}"),
                id=f"{prefix}_cur_{code.lower()}",
                on_click=on_click(code),
                when=when,
            )
            for code in PRICE_CODES
        )
    )


async def _name_input(message: Message, widget: Any, manager: DialogManager, error: Any) -> None:
    await notice_and_alert(manager, _("Некорректное значение, попробуйте ещё раз."))


def _price_factory(text: str) -> str:
    try:
        return str(parse_price(text))
    except ValidationError:
        raise ValueError("invalid price") from None


# --- main ----------------------------------------------------------------------------------


async def on_open_pending(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    try:
        tenant_id = _tenant(manager)
        await _service(manager)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    await manager.start(ItemsSG.pending, data={"tenant_id": str(tenant_id)})


async def on_open_items(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    try:
        tenant_id = _tenant(manager)
        product_id = _need_id(manager, "product_id")
        await _service(manager)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    await manager.start(
        ItemsSG.list, data={"tenant_id": str(tenant_id), "product_id": str(product_id)}
    )


# --- sections ------------------------------------------------------------------------------


async def sections_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        page = await service.list_sections(actor_id(manager), tenant_id)
        rows = page.rows
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager, can_add=False)
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    return {
        "text": compose_heading(
            manager, _("Разделы"), *extra, *(() if rows else (_("Разделов пока нет."),))
        ),
        "items": [
            (
                s.id.hex,
                f"{_active_mark(s.is_active)} {short(get_localized(s.name_i18n, lang, lang))}",
            )
            for s in rows
        ],
        "can_add": True,
        "btn_add": _("➕ Добавить"),
        "can_edit": True,
        "btn_deleted": _("🗑 Удалённые"),
        **nav_texts(),
    }


async def on_section_item(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        service = await _service(manager)
        section = await service.get_section(actor_id(manager), _tenant(manager), _item_uuid(item))
    except DomainError:
        await notice_and_alert(manager, _("Раздел не найден."))
        return
    manager.dialog_data["section_id"] = section.id.hex
    await manager.switch_to(CatalogSG.section_card)


async def section_card_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        section = await service.get_section(
            actor_id(manager), tenant_id, _need_id(manager, "section_id")
        )
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager)
    return {
        "text": compose_heading(
            manager, _("Раздел: {name}").format(name=get_localized(section.name_i18n, lang, lang))
        ),
        "btn_rename": _("✏️ Имя"),
        "btn_categories": _("🏷 Категории"),
        "can_edit": True,
        **nav_texts(),
    }


async def on_section_name(message: Message, widget: Any, manager: DialogManager, data: str) -> None:
    tenant_id = _tenant(manager)
    actor = actor_id(manager)
    section_id = _opt_id(manager, "section_id")
    if section_id is not None and manager.dialog_data.get("edit_section"):
        outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.rename_section(actor, tenant_id, section_id, name=data),
        )
    else:
        outcome = await mutate(
            manager, CatalogService, lambda s: s.create_section(actor, tenant_id, name=data)
        )
    manager.dialog_data.pop("edit_section", None)
    if outcome.ok:
        await manager.switch_to(CatalogSG.sections)


async def on_section_rename(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    manager.dialog_data["edit_section"] = True
    await manager.switch_to(CatalogSG.section_form)


async def on_section_add(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    manager.dialog_data.pop("edit_section", None)
    await manager.switch_to(CatalogSG.section_form)


async def on_section_delete(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.delete_section(
            actor_id(manager), _tenant(manager), _need_id(manager, "section_id")
        ),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.sections)


async def on_section_categories(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    await manager.switch_to(CatalogSG.categories)


async def section_form_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    editing = bool(dialog_manager.dialog_data.get("edit_section"))
    return {
        "text": escape(
            compose(
                dialog_manager,
                _("Введите название раздела") if not editing else _("Новое название раздела"),
            )
        ),
        **nav_texts(),
        **nav_wizard_texts(),
    }


# --- categories ----------------------------------------------------------------------------


async def categories_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    section_id = _opt_id(manager, "section_id")
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        page = await service.list_categories(actor_id(manager), tenant_id, section_id=section_id)
        rows = page.rows
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager, can_add=False)
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    return {
        "text": compose_heading(
            manager,
            _("Категории раздела") if section_id else _("Категории"),
            *extra,
            *(() if rows else (_("Категорий пока нет."),)),
        ),
        "items": [
            (
                c.id.hex,
                f"{_active_mark(c.is_active)} {short(get_localized(c.name_i18n, lang, lang))}",
            )
            for c in rows
        ],
        "can_add": section_id is not None,
        "btn_add": _("➕ Добавить"),
        "can_edit": True,
        "btn_deleted": _("🗑 Удалённые"),
        **nav_texts(),
    }


async def on_category_item(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        service = await _service(manager)
        category = await service.get_category(actor_id(manager), _tenant(manager), _item_uuid(item))
    except DomainError:
        await notice_and_alert(manager, _("Категория не найдена."))
        return
    manager.dialog_data["category_id"] = category.id.hex
    await manager.switch_to(CatalogSG.category_card)


async def category_form_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    editing = bool(dialog_manager.dialog_data.get("edit_category"))
    return {
        "text": escape(
            compose(
                dialog_manager,
                _("Введите название категории") if not editing else _("Новое название категории"),
            )
        ),
        **nav_texts(),
        **nav_wizard_texts(),
    }


async def on_category_name(
    message: Message, widget: Any, manager: DialogManager, data: str
) -> None:
    tenant_id = _tenant(manager)
    actor = actor_id(manager)
    category_id = _opt_id(manager, "category_id")
    if category_id is not None and manager.dialog_data.get("edit_category"):
        outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.rename_category(actor, tenant_id, category_id, name=data),
        )
    else:
        section_id = _opt_id(manager, "section_id")
        if section_id is None:
            await notice_and_alert(manager, _("Сначала выберите раздел."))
            return
        outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.create_category(actor, tenant_id, section_id=section_id, name=data),
        )
    manager.dialog_data.pop("edit_category", None)
    if outcome.ok:
        await manager.switch_to(CatalogSG.categories)


async def on_category_rename(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    manager.dialog_data["edit_category"] = True
    await manager.switch_to(CatalogSG.category_form)


async def on_category_add(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    manager.dialog_data.pop("edit_category", None)
    await manager.switch_to(CatalogSG.category_form)


async def category_card_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        category = await service.get_category(
            actor_id(manager), tenant_id, _need_id(manager, "category_id")
        )
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager)
    name = get_localized(category.name_i18n, lang, lang)
    return {
        "text": compose_heading(manager, _("Категория: {name}").format(name=name)),
        "btn_rename": _("✏️ Имя"),
        "btn_move": _("➡️ В раздел"),
        "btn_links": _("🔗 Подкатегории"),
        "can_edit": snapshot_of(manager).decide(PRODUCTS_EDIT, tenant_id).allowed,
        "can_move": snapshot_of(manager).decide(PRODUCTS_EDIT, tenant_id).allowed,
        "can_delete": snapshot_of(manager).decide(PRODUCTS_DELETE, tenant_id).allowed,
        "can_links": True,
        **nav_texts(),
    }


async def on_category_delete(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.delete_category(
            actor_id(manager), _tenant(manager), _need_id(manager, "category_id")
        ),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.categories)


#: Search query of the «➡️ В раздел» window (task-01f); kept across pages.
CATEGORY_MOVE_QUERY_KEY = "category_move_query"
#: 0-based page of the server-side paged section list (task-01f).
CATEGORY_MOVE_PAGE_KEY = "category_move_page"


async def category_move_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        lang = await service.shop_language(actor_id(manager), tenant_id)
        current = manager.dialog_data.get("section_id")
        current_id: UUID | None = None
        if current:
            try:
                current_id = UUID(str(current))
            except ValueError:
                current_id = None
        if current_id is None:
            # the card may be opened from the all-categories list: take it from the category
            try:
                category = await service.get_category(
                    actor_id(manager), tenant_id, _need_id(manager, "category_id")
                )
                current_id = category.section_id
            except DomainError:
                current_id = None
        query = str(manager.dialog_data.get(CATEGORY_MOVE_QUERY_KEY) or "").strip() or None
        page_no = int(manager.dialog_data.get(CATEGORY_MOVE_PAGE_KEY) or 0)
        page = await service.list_sections(
            actor_id(manager),
            tenant_id,
            query=query,
            limit=PAGE_HEIGHT,
            offset=page_no * PAGE_HEIGHT,
            exclude_id=current_id,
        )
    except DomainError:
        # every Format()/when() key of the window must exist in EVERY branch (KeyError otherwise)
        return {
            **_denied(manager),
            **_category_move_denied_extra(),
        }
    items = [
        (
            s.id.hex,
            f"{_active_mark(s.is_active)} {short(get_localized(s.name_i18n, lang, lang))}",
        )
        for s in page.rows
    ]
    extra: tuple[str, ...] = ()
    if query and not items and page_no == 0:
        extra = (_("Ничего не найдено."),)
    return {
        "text": compose_heading(manager, _("Выберите раздел"), *extra),
        "items": items,
        "query": query or "",
        "can_clear": bool(query),
        # task-01i: shared pagination helpers (ids/keys/texts unchanged; the section
        # list is server-paged with ``truncated`` only - no total, so the line keeps
        # the task-01f format «Записи N–M»)
        "can_prev": has_prev(page_no),
        "can_next": page.truncated,
        "page_info": _("Записи {first}–{last}").format(
            first=page_no * PAGE_HEIGHT + 1,
            last=page_no * PAGE_HEIGHT + len(items),
        ),
        "btn_prev": _("⬅️ Назад"),
        "btn_next": _("➡️ Далее"),
        "btn_search": _("🔎 Поиск"),
        "btn_search_clear": _("✖️ Сбросить"),
        "search_hint": _("Введите часть названия раздела:"),
        **nav_texts(),
    }


async def on_category_move_page(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    """task-01f/01i: «⬅️ Назад»/「➡️ Далее» step the server-side page; the query is kept."""
    step = -1 if str(callback.data or "").startswith("cm_prev") else 1
    await make_page_handler(CATEGORY_MOVE_PAGE_KEY, step=step)(callback, button, manager)
    await manager.switch_to(CatalogSG.category_move)


def _category_move_denied_extra() -> dict[str, Any]:
    """Keys of the ``category_move`` window absent from ``_denied()`` (KeyError guard)."""
    return {
        "search_hint": "",
        "can_clear": False,
        "btn_search_clear": "",
        "page_info": "",
        "can_prev": False,
        "can_next": False,
        "btn_prev": "",
        "btn_next": "",
    }


async def on_category_move(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    if item is None:
        # task-01f: no target section chosen - the same refusal as an unknown id
        await notice_and_alert(manager, error_text("item_not_found"))
        return
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        category_id = _need_id(manager, "category_id")
        section_id = _item_uuid(item)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        await manager.switch_to(CatalogSG.category_move)
        return
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.move_category(actor, tenant_id, category_id, section_id=section_id),
    )
    if outcome.ok:
        if getattr(outcome.value, "noop", False):
            await notice_and_alert(manager, _("Без изменений."))
        # task-01f: the card context follows the category - «Назад» leads to the NEW section.
        manager.dialog_data["section_id"] = section_id.hex
        manager.dialog_data.pop(CATEGORY_MOVE_QUERY_KEY, None)
        manager.dialog_data.pop(CATEGORY_MOVE_PAGE_KEY, None)
        await manager.switch_to(CatalogSG.category_card)


async def on_category_move_search(
    message: Message, widget: Any, manager: DialogManager, value: str
) -> None:
    """task-01f: a new search query restarts the list from the first page."""
    manager.dialog_data[CATEGORY_MOVE_QUERY_KEY] = value.strip()
    manager.dialog_data[CATEGORY_MOVE_PAGE_KEY] = 0
    await manager.switch_to(CatalogSG.category_move)


async def on_category_move_search_clear(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    """task-01f: «✖️ Сбросить» drops the query and shows the full list from the first page."""
    manager.dialog_data.pop(CATEGORY_MOVE_QUERY_KEY, None)
    manager.dialog_data[CATEGORY_MOVE_PAGE_KEY] = 0
    await manager.switch_to(CatalogSG.category_move)


async def on_category_move_error(
    message: Message, widget: Any, manager: DialogManager, error: ValueError
) -> None:
    await notice_and_alert(manager, str(error))


async def category_links_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        category_id = _need_id(manager, "category_id")
        page = await service.list_subcategories(actor_id(manager), tenant_id)
        rows = page.rows
        linked = set(
            await service.category_subcategory_ids(actor_id(manager), tenant_id, category_id)
        )
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager)
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    return {
        "text": compose_heading(
            manager, _("Подкатегории категории (нажмите для переключения)"), *extra
        ),
        "items": [
            (
                sc.id.hex,
                f"{_mark(sc.id in linked)} {short(get_localized(sc.name_i18n, lang, lang))}",
            )
            for sc in rows
        ],
        **nav_texts(),
    }


async def on_category_link(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        category_id = _need_id(manager, "category_id")
        subcategory_id = _item_uuid(item)
        service = await _service(manager)
        linked = set(await service.category_subcategory_ids(actor, tenant_id, category_id))
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    await mutate(
        manager,
        CatalogService,
        lambda s: s.toggle_category_link(
            actor, tenant_id, category_id, subcategory_id, linked=subcategory_id not in linked
        ),
    )


# --- subcategories -------------------------------------------------------------------------


async def subcategories_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        page = await service.list_subcategories(actor_id(manager), tenant_id)
        rows = page.rows
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager, can_add=False)
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    return {
        "text": compose_heading(
            manager, _("Подкатегории"), *extra, *(() if rows else (_("Подкатегорий пока нет."),))
        ),
        "items": [
            (
                sc.id.hex,
                f"{_active_mark(sc.is_active)} {short(get_localized(sc.name_i18n, lang, lang))}",
            )
            for sc in rows
        ],
        "can_add": True,
        "btn_add": _("➕ Добавить"),
        "can_edit": True,
        "btn_deleted": _("🗑 Удалённые"),
        **nav_texts(),
    }


async def on_subcategory_item(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        service = await _service(manager)
        subcategory = await service.get_subcategory(
            actor_id(manager), _tenant(manager), _item_uuid(item)
        )
    except DomainError:
        await notice_and_alert(manager, _("Подкатегория не найдена."))
        return
    manager.dialog_data["subcategory_id"] = subcategory.id.hex
    await manager.switch_to(CatalogSG.subcategory_card)


async def subcategory_form_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    editing = bool(dialog_manager.dialog_data.get("edit_subcategory"))
    return {
        "text": escape(
            compose(
                dialog_manager,
                _("Введите название подкатегории")
                if not editing
                else _("Новое название подкатегории"),
            )
        ),
        **nav_texts(),
        **nav_wizard_texts(),
    }


async def on_subcategory_name(
    message: Message, widget: Any, manager: DialogManager, data: str
) -> None:
    tenant_id = _tenant(manager)
    actor = actor_id(manager)
    subcategory_id = _opt_id(manager, "subcategory_id")
    if subcategory_id is not None and manager.dialog_data.get("edit_subcategory"):
        outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.rename_subcategory(actor, tenant_id, subcategory_id, name=data),
        )
    else:
        outcome = await mutate(
            manager, CatalogService, lambda s: s.create_subcategory(actor, tenant_id, name=data)
        )
    manager.dialog_data.pop("edit_subcategory", None)
    if outcome.ok:
        await manager.switch_to(CatalogSG.subcategories)


async def on_subcategory_rename(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    manager.dialog_data["edit_subcategory"] = True
    await manager.switch_to(CatalogSG.subcategory_form)


async def on_subcategory_add(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    manager.dialog_data.pop("edit_subcategory", None)
    await manager.switch_to(CatalogSG.subcategory_form)


async def subcategory_card_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        subcategory = await service.get_subcategory(
            actor_id(manager), tenant_id, _need_id(manager, "subcategory_id")
        )
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager)
    name = get_localized(subcategory.name_i18n, lang, lang)
    return {
        "text": compose_heading(manager, _("Подкатегория: {name}").format(name=name)),
        "btn_rename": _("✏️ Имя"),
        "btn_media": _("📷 Фото"),
        "btn_media_clear": _("🗑 Удалить фото"),
        "can_clear": bool((subcategory.media or {}).get("card_photo"))
        and snapshot_of(manager).decide(PRODUCTS_EDIT, tenant_id).allowed,
        "can_edit": snapshot_of(manager).decide(PRODUCTS_EDIT, tenant_id).allowed,
        **nav_texts(),
    }


async def on_subcategory_delete(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.delete_subcategory(
            actor_id(manager), _tenant(manager), _need_id(manager, "subcategory_id")
        ),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.subcategories)


# --- products ------------------------------------------------------------------------------


async def products_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        page = await service.list_products(actor_id(manager), tenant_id)
        rows = page.rows
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager, can_add=False)
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    return {
        "text": compose_heading(
            manager, _("Позиции"), *extra, *(() if rows else (_("Позиций пока нет."),))
        ),
        "items": [
            (
                p.id.hex,
                f"{_mark(p.is_active)}{'♾' if p.is_unlimited else ''} "
                f"{short(get_localized(p.name_i18n, lang, lang))}",
            )
            for p in rows
        ],
        "can_add": True,
        "btn_add": _("➕ Добавить"),
        "can_edit": True,
        "btn_deleted": _("🗑 Удалённые"),
        "btn_bulk": _("✏️ Массово"),
        "btn_sort": _("↕️ Порядок"),
        # review F9: the manual order is an editing action (``products.edit``); the
        # service re-checks the right on the server as well
        "can_sort": snapshot_of(manager).decide(PRODUCTS_EDIT, tenant_id).allowed,
        **nav_texts(),
    }


async def on_product_item(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        service = await _service(manager)
        product = await service.get_product(
            actor_id(manager), _tenant(manager), _item_uuid(_pick_item(item, callback))
        )
    except DomainError:
        await notice_and_alert(manager, _("Позиция не найдена."))
        return
    manager.dialog_data["product_id"] = product.id.hex
    await manager.switch_to(CatalogSG.product_card)


async def product_name_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    return {
        "text": escape(compose(dialog_manager, _("Введите название позиции"))),
        **nav_texts(),
        **nav_wizard_texts(),
    }


async def on_product_name(message: Message, widget: Any, manager: DialogManager, data: str) -> None:
    if not data.strip() or len(data.strip()) > NAME_MAX_CHARS:
        await notice_and_alert(manager, _("Название должно содержать от 1 до 128 символов."))
        return
    manager.dialog_data["new_name"] = data.strip()
    await _open_single_price(manager, "create", CatalogSG.product_create_prices)


def _fmt_price(value: Any) -> str:
    """Unpriced currency -> «—» (fix-wave III, task 2), never ``None`` on screen."""
    return "—" if value is None else str(value)


async def _product_stock(
    manager: DialogManager, actor: int, tenant_id: UUID, product_id: UUID
) -> Any | None:
    """Stock counters of the card's product (fix-wave III, task 5); ``None`` when the
    caller may not see the stock (no ``stock.view`` / ``stock.view_own``) - the card then
    carries no stock line."""
    try:
        service = await resolve(manager, CatalogItemsService)
        return await service.product_stock(actor, tenant_id, product_id)
    except DomainError:
        return None


async def product_card_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        product_id = _need_id(manager, "product_id")
        product = await service.get_product(actor_id(manager), tenant_id, product_id)
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager, can_edit=False, can_view=False)
    # Unlimited products never count units; a finite one shows «X / Y».
    stock = (
        None
        if product.is_unlimited
        else await _product_stock(manager, actor_id(manager), tenant_id, product_id)
    )
    lines = [
        _("Цены: {rub} RUB / {usd} USD / {eur} EUR").format(
            rub=_fmt_price(product.price_rub),
            usd=_fmt_price(product.price_usd),
            eur=_fmt_price(product.price_eur),
        ),
        _("Бесконечный: {flag}").format(flag=_("да") if product.is_unlimited else _("нет")),
    ]
    if product.is_unlimited:
        lines.append(_("В наличии: {value}").format(value="∞"))
    elif stock is not None:
        stock_value = f"{stock.available} / {stock.total}"
        # Only ``stock.view_own``: the caller's own units (fix-wave III, task 5).
        template = (
            _("В наличии: {value} (ваши)")
            if getattr(stock, "own_only", False)
            else _("В наличии: {value}")
        )
        lines.append(template.format(value=stock_value))
    lines += [
        _("Активен: {flag}").format(flag=_("да") if product.is_active else _("нет")),
        _("Медиа карточки: {flag}").format(flag=_("есть") if product.media else _("нет")),
    ]
    description = get_localized(product.description_i18n, lang, lang)
    if description:
        lines.append(_("Описание: {text}").format(text=short(description, 200)))
    return {
        "text": compose_plain(manager, *lines),
        "can_view": True,
        "can_edit": True,
        "btn_visibility": _("🩺 Проверить видимость"),
        "btn_rename": _("✏️ Имя"),
        "btn_description": _("📝 Описание"),
        "btn_prices": _("💰 Цены"),
        "btn_media": _("🖼 Медиа"),
        "btn_unlimited": _("♾ Бесконечный"),
        "btn_placements": _("📍 Размещения"),
        "btn_items": _("📦 Товары"),
        **nav_texts(),
    }


def _truncate_name(text: str, limit: int = 60) -> str:
    if limit <= 1:
        return text[:limit]
    if len(text) <= limit:
        return text
    return f"{text[: limit - 1]}…"


def _diag_denied(manager: DialogManager, error: DomainError) -> dict[str, Any]:
    data = _denied(manager, can_edit=False)
    if error.code in {"product_not_found", "tenant_not_found"}:
        data["text"] = escape(compose(manager, error_text(error.code)))
    return data


def _format_diag_body(title: str, header_lines: list[str], row_lines: list[str]) -> str:
    lines = [escape(line) for line in header_lines]
    if row_lines:
        lines.append("")
        lines.extend(escape(line) for line in row_lines)
    return f"<b>{escape(title)}</b>\n\n" + "\n".join(lines)


def _compose_diag_text(
    manager: DialogManager, title: str, header_lines: list[str], row_lines: list[str]
) -> str:
    notice = manager.dialog_data.pop(NOTICE_KEY, "") or ""
    body = _format_diag_body(title, header_lines, row_lines)
    return f"{escape(notice)}\n\n{body}" if notice else body


def _issue_label(code: str) -> str:
    labels = {
        ISSUE_NO_PRICE: _("нет цены"),
        ISSUE_NO_PLACEMENT: _("нет размещения"),
        ISSUE_NO_AVAILABLE: _("нет AVAILABLE"),
        ISSUE_INACTIVE: _("позиция неактивна"),
        ISSUE_SHOP_CLOSED: _("магазин закрыт или неактивен"),
    }
    return labels.get(code, code)


async def diagnostics_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """«🩺 Диагностика» магазина: плоский список проблемных позиций с SQL-пагинацией."""
    manager = dialog_manager
    try:
        tenant_id = _tenant(manager)
        if await load_tenant_cached(manager, tenant_id) is None:
            raise DomainError("Tenant not found", code="tenant_not_found")
        requested_page = int(manager.dialog_data.get(_DIAG_PAGE_KEY) or 0)
        service = await resolve(manager, CatalogDiagnosticsService)
        diag = await service.shop_diagnostics(
            actor_id(manager),
            tenant_id,
            page=requested_page,
            page_size=DIAG_PAGE_SIZE,
        )
    except DomainError as error:
        return _diag_denied(manager, error)
    rows = list(diag.problems)
    total = diag.problem_total
    page_no = clamp_page(diag.page, total_pages(total, DIAG_PAGE_SIZE))
    manager.dialog_data[_DIAG_PAGE_KEY] = page_no
    page_info = records_info(page_no, total, DIAG_PAGE_SIZE)
    status = _("✅ открыт и активен") if diag.shop_open else _("❌ закрыт или неактивен")
    header_lines = [
        _("Магазин: {status}").format(status=status),
        _("Проблемных позиций: {n}").format(n=total),
        _("- нет цены: {n}").format(n=diag.no_price_total),
        _("- нет размещения: {n}").format(n=diag.no_placement_total),
        _("- нет AVAILABLE: {n}").format(n=diag.no_available_total),
    ]
    if page_info:
        header_lines.append(page_info)
    title = _("Диагностика каталога")
    if rows:

        def _build_rows(name_limit: int) -> list[str]:
            return [
                _("{name} — {issues}").format(
                    name=_truncate_name(item.name, name_limit),
                    issues=", ".join(_issue_label(code) for code in item.issues),
                )
                for item in rows
            ]

        row_lines = _build_rows(60)
        notice_preview = str(manager.dialog_data.get(NOTICE_KEY) or "")
        # Reserve headroom for the escaped shop heading (120 * 6 + len("<b>Магазин: </b>\n") = 737).
        heading_len = len(str(kwargs.get("shop_heading") or "")) or 740
        max_body = max(512, 4096 - heading_len - len(escape(notice_preview)) - 4)
        for limit in (50, 40, 30, 20, 12):
            candidate = _format_diag_body(title, header_lines, row_lines)
            if len(candidate) <= max_body:
                break
            row_lines = _build_rows(limit)
        text = _compose_diag_text(manager, title, header_lines, row_lines)
    elif diag.shop_open:
        header_lines.append(_("Проблем нет — каталог готов к показу."))
        text = _compose_diag_text(manager, title, header_lines, [])
    else:
        header_lines.append(_("Проблем нет, но магазин закрыт — каталог не готов к показу."))
        text = _compose_diag_text(manager, title, header_lines, [])
    return {
        "text": text,
        "page_info": page_info,
        "can_prev": has_prev(page_no),
        "can_next": has_next(page_no, total_pages(total, DIAG_PAGE_SIZE)),
        "btn_prev": _("⬅️ Назад"),
        "btn_next": _("➡️ Далее"),
        **nav_texts(),
    }


async def product_visibility_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """«🩺 Проверить видимость» позиции: чек-лист 4 условий + актуальные подсказки."""
    manager = dialog_manager
    try:
        tenant_id = _tenant(manager)
        if await load_tenant_cached(manager, tenant_id) is None:
            raise DomainError("Tenant not found", code="tenant_not_found")
        product_id = _need_id(manager, "product_id")
        service = await resolve(manager, CatalogDiagnosticsService)
        diag: ProductDiagnostic = await service.product_visibility(
            actor_id(manager), tenant_id, product_id
        )
    except DomainError as error:
        return _diag_denied(manager, error)

    def mark(ok: bool) -> str:
        return _("✅") if ok else _("❌")

    status = _("✅ видна на витрине") if diag.visible else _("❌ скрыта на витрине")
    lines = [
        _("Статус: {status}").format(status=status),
        "",
        _("{flag} Активность позиции").format(flag=mark(diag.is_active)),
        _("{flag} Цена в валюте магазина").format(flag=mark(diag.has_price)),
        _("{flag} Активное размещение").format(flag=mark(diag.has_placement)),
        _("{flag} Товар в статусе AVAILABLE").format(flag=mark(diag.has_available)),
    ]
    hints: list[str] = []
    if not diag.shop_open:
        hints.append(_("откройте магазин и включите его"))
    if not diag.is_active:
        hints.append(_("включите активность позиции"))
    if not diag.has_price:
        hints.append(_("укажите цену позиции в валюте магазина"))
    if not diag.has_placement:
        hints.append(_("добавьте активное размещение (раздел → категория → подкатегория)"))
    if not diag.has_available:
        hints.append(_("добавьте хотя бы 1 товар в статусе AVAILABLE"))
    if not diag.visible and not hints:
        hints.append(
            _(
                "задайте базовую цену или цену в активном размещении "
                "(раздел → категория → подкатегория)"
            )
        )
    if hints:
        lines.append("")
        lines.append(_("Чтобы показать позицию на витрине:"))
        lines.extend(_("- {hint}").format(hint=hint) for hint in hints)
    return {
        "text": compose_heading(manager, _("Проверка видимости позиции"), *lines),
        "btn_visibility": _("🩺 Проверить видимость"),
        **nav_texts(),
    }


async def on_product_rename(
    message: Message, widget: Any, manager: DialogManager, data: str
) -> None:
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.update_product(
            actor_id(manager),
            _tenant(manager),
            _need_id(manager, "product_id"),
            name=data,
        ),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.product_card)


async def on_product_description(
    message: Message, widget: Any, manager: DialogManager, data: str
) -> None:
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.update_product(
            actor_id(manager),
            _tenant(manager),
            _need_id(manager, "product_id"),
            description=data,
        ),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.product_card)


async def on_product_unlimited(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        product_id = _need_id(manager, "product_id")
        service = await _service(manager)
        product = await service.get_product(actor, tenant_id, product_id)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    await mutate(
        manager,
        CatalogService,
        lambda s: s.set_product_unlimited(
            actor, tenant_id, product_id, flag=not product.is_unlimited
        ),
    )


async def on_product_delete(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.delete_product(
            actor_id(manager), _tenant(manager), _need_id(manager, "product_id")
        ),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.products)


def _media_reject(reason: str, message: Any, actor: int, tenant_id: Any, **extra: Any) -> None:
    """F9/R6: a refused product photo is one info event with its reason."""
    _log.info(
        "catalog_product_photo_rejected",
        reason=reason,
        content_type=message.content_type,
        file_size=message.photo[-1].file_size if message.photo else None,
        actor=actor,
        tenant_id=str(tenant_id),
        **extra,
    )


async def on_product_media(message: Message, widget: Any, manager: DialogManager) -> None:
    """A Telegram photo OR a direct URL (task-01g п.3.1) for the product card photo."""
    if message.text and not message.photo:
        await on_product_media_url(message, widget, manager)
        return
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        product_id = _need_id(manager, "product_id")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    if not message.photo:
        await notice_and_alert(manager, _("Нужно фото."))
        _media_reject("unsupported_content_type", message, actor, tenant_id)
        return
    try:
        await _service(manager)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    bot = manager.middleware_data["bot"]
    buffer = BytesIO()
    await bot.download(message.photo[-1], destination=buffer)
    data = buffer.getvalue()
    if len(data) > PHOTO_MAX_BYTES:
        await notice_and_alert(manager, _("Файл слишком большой (фото до 10 МБ)."))
        _media_reject("downloaded_size_over_limit", message, actor, tenant_id, downloaded=len(data))
        return
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.set_product_media(actor, tenant_id, product_id, data=data),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.product_card)


async def on_product_media_url(message: Message, widget: Any, manager: DialogManager) -> None:
    """A direct http/https URL -> ``MediaFetcher`` (scheme/redirects/size/type/magic) ->
    storage -> ``set_product_media``; the DB keeps the object key only."""
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        product_id = _need_id(manager, "product_id")
        await _service(manager)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    if not snapshot_of(manager).decide(PRODUCTS_EDIT, tenant_id).allowed:
        await notice_and_alert(manager, error_text("permission_denied"))
        return
    fetcher = await resolve(manager, MediaFetcher)
    try:
        validate_media_url(message.text or "")
        media = await fetcher.fetch(
            message.text or "", allowed_content_types=CARD_PHOTO_CONTENT_TYPES
        )
    except MediaError as error:
        _log.warning(
            "media fetch refused", code=error.code, host=urlsplit(message.text or "").hostname
        )
        await notice_and_alert(manager, media_error_text(error.code))
        return
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.set_product_media(
            actor, tenant_id, product_id, data=media.data, extension=media.ext
        ),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.product_card)


async def _drop_late_media(message: Message, widget: Any, manager: DialogManager) -> None:
    """Media hygiene: late album items arrive after the input window was left."""
    with suppress(TelegramAPIError):
        await message.delete()


async def product_media_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    return {
        "text": escape(compose(dialog_manager, _("Отправьте фото карточки позиции"))),
        **nav_texts(),
    }


async def description_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    return {"text": escape(compose(dialog_manager, _("Введите описание"))), **nav_texts()}


# --- prices (create / edit / bulk / placement override) -------------------------------------


# --- one price in one currency (fix-wave III, task 2) ---------------------------------------


async def _shop_currency(manager: DialogManager) -> str:
    service = await _service(manager)
    return await service.shop_currency(actor_id(manager), _tenant(manager))


async def _open_single_price(manager: DialogManager, mode: str, state: Any) -> None:
    """Open the one-price input; the shop currency shown in the prompt is remembered
    (``price_currency``) and re-checked on save."""
    currency = await _shop_currency(manager)
    manager.dialog_data["price_mode"] = mode
    manager.dialog_data["price_currency"] = currency
    await manager.switch_to(state)


async def on_product_add(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """«➕ Добавить» of the product list: the create wizard (name -> ONE price in the shop
    currency, fix-wave III, task 2); a stale currency of an earlier editing is dropped."""
    manager.dialog_data.pop("price_currency", None)
    manager.dialog_data["price_mode"] = "create"
    await manager.switch_to(CatalogSG.product_name)


def _open_price_currency(state: Any, mode: str) -> Any:
    """Open the currency choice before the one-price input of ``mode``."""

    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        manager.dialog_data.pop("price_currency", None)
        manager.dialog_data["price_mode"] = mode
        await manager.switch_to(state)

    return partial(handler)


def _choose_price_currency(code: str, *, mode: str = "edit", state: Any = None) -> Any:
    """Remember the chosen currency and open the one-price input of ``mode``."""
    target = CatalogSG.product_prices if state is None else state

    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        manager.dialog_data["price_currency"] = code
        manager.dialog_data["price_mode"] = mode
        await manager.switch_to(target)

    return handler


async def bulk_price_currency_getter(
    dialog_manager: DialogManager, **kwargs: Any
) -> dict[str, Any]:
    """Currency choice of the bulk price editing: no values (they differ per entity).

    Serves the product bulk prices and the placement bulk override prices."""
    manager = dialog_manager
    placement_mode = str(manager.dialog_data.get("price_mode", "bulk")) == "bulk_placement"
    selected = manager.dialog_data.get("placement_bulk_ids" if placement_mode else "bulk_ids", [])
    lines = [
        _("Цены (override) выбранных размещений. Выберите валюту:")
        if placement_mode
        else _("Цены выбранных позиций. Выберите валюту:"),
        _("Выбрано: {count}").format(count=len(selected)),
    ]
    codes, marked = _currency_codes_in_order(await _safe_shop_currency(manager))
    # The buttons are positional: the click handler reads the code of its position here.
    manager.dialog_data["currency_order"] = codes
    return {
        "text": escape(compose(manager, *lines)),
        # task-01b п.4: the shop currency goes first with the ✅ marker, the rest keep
        # the PRICE_CODES order.
        "currency_order": codes,
        **{f"btn_cur_{i}": label for i, label in enumerate(_currency_labels(codes, marked=marked))},
        **{f"btn_{code.lower()}": code for code in PRICE_CODES},
        "can_bulk": bool(selected),
        **nav_texts(),
    }


#: Currency buttons of the bulk choice are positional: the handler reads the code of the
#: clicked position from ``dialog_data["currency_order"]`` (the shop currency goes first).
BULK_CURRENCY_POSITIONS = len(PRICE_CODES)


def _currency_codes_in_order(shop_currency: str | None) -> tuple[list[str], bool]:
    """``PRICE_CODES`` with the shop currency first; unknown/absent -> plain order.

    Returns the codes and whether the shop currency was recognised (then it carries ✅)."""
    if shop_currency in PRICE_CODES:
        return [shop_currency, *(c for c in PRICE_CODES if c != shop_currency)], True
    return list(PRICE_CODES), False


def _currency_labels(codes: list[str], *, marked: bool) -> list[str]:
    """Button labels: the shop currency (first) carries the ✅ marker when recognised."""
    return [f"✅ {c}" if marked and i == 0 else c for i, c in enumerate(codes)]


async def _safe_shop_currency(manager: DialogManager) -> str | None:
    try:
        return await _shop_currency(manager)
    except DomainError:
        return None


def _ordered_currency_row(prefix: str, on_click: Any, *, when: str) -> Group:
    """Currency choice where the shop currency goes first (task-01b п.4): one button per
    position, the code is read from ``dialog_data["currency_order"]`` at click time."""
    return Group(
        *(
            Button(
                Format("{btn_cur_" + str(i) + "}"),
                id=f"{prefix}_cur_{i}",
                on_click=on_click(i),
                when=when,
            )
            for i in range(BULK_CURRENCY_POSITIONS)
        ),
        width=3,
    )


def _choose_price_currency_at(position: int, *, mode: str = "edit", state: Any = None) -> Any:
    """Remember the currency of ``position`` (``currency_order``) and open the price input."""
    target = CatalogSG.product_prices if state is None else state

    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        order = manager.dialog_data.get("currency_order") or list(PRICE_CODES)
        code = order[position] if position < len(order) else PRICE_CODES[position]
        manager.dialog_data["price_currency"] = code
        manager.dialog_data["price_mode"] = mode
        await manager.switch_to(target)

    return handler


async def price_currency_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    values = {code: "—" for code in PRICE_CODES}
    try:
        service = await _service(manager)
        product = await service.get_product(
            actor_id(manager), _tenant(manager), _need_id(manager, "product_id")
        )
    except DomainError:
        return _denied(manager, can_edit=False, **{f"btn_{c.lower()}": c for c in PRICE_CODES})
    for code in PRICE_CODES:
        values[code] = _fmt_price(getattr(product, f"price_{code.lower()}"))
    lines = [_("Цены позиции. Выберите валюту, чтобы изменить цену:")]
    lines += [f"{code}: {values[code]}" for code in PRICE_CODES]
    return {
        "text": escape(compose(manager, *lines)),
        "can_edit": True,
        **{f"btn_{code.lower()}": f"{code} {values[code]}" for code in PRICE_CODES},
        **nav_texts(),
    }


async def placement_price_currency_getter(
    dialog_manager: DialogManager, **kwargs: Any
) -> dict[str, Any]:
    """Currency choice of the ONE placement's override prices (fix-wave III, task 2): the
    current override per currency («—» = no override, the base price applies)."""
    manager = dialog_manager
    values = {code: "—" for code in PRICE_CODES}
    try:
        placement = await (await _service(manager)).get_placement(
            actor_id(manager), _tenant(manager), _need_id(manager, "placement_id")
        )
    except DomainError:
        return _denied(manager, can_edit=False, **{f"btn_{c.lower()}": c for c in PRICE_CODES})
    for code in PRICE_CODES:
        values[code] = _fmt_price(getattr(placement, f"price_override_{code.lower()}"))
    lines = [_("Цены размещения (override). Выберите валюту, чтобы изменить цену:")]
    lines += [f"{code}: {values[code]}" for code in PRICE_CODES]
    return {
        "text": escape(compose(manager, *lines)),
        "can_edit": True,
        **{f"btn_{code.lower()}": f"{code} {values[code]}" for code in PRICE_CODES},
        **nav_texts(),
    }


async def single_price_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    mode = str(manager.dialog_data.get("price_mode", "edit"))
    currency = str(manager.dialog_data.get("price_currency") or "")
    if not currency:
        try:
            currency = await _shop_currency(manager)
        except DomainError:
            # Read access is re-checked on the server in every getter (a forged
            # callback reaches a hidden window).
            return _denied(manager)
        manager.dialog_data["price_currency"] = currency
    if mode == "bulk":
        prompt = _("Введите одну цену для выбранных позиций в валюте {currency}:")
    elif mode == "bulk_placement":
        prompt = _(
            "Введите одну цену (override) для выбранных размещений в валюте {currency}; "
            "«-» — сброс к базовой цене:"
        )
    elif mode == "placement":
        prompt = _(
            "Введите цену (override) размещения в валюте {currency}; «-» — сброс к базовой цене:"
        )
    else:
        prompt = (
            _("Введите цену позиции в валюте магазина ({currency}):")
            if mode == "create"
            else _("Введите цену позиции в валюте {currency}:")
        )
    # Edit / bulk (fix-wave III review): «-» clears the price of a non-base currency.
    hint = _DASH_HINT if mode in _DASH_CLEAR_MODES else ""
    # Product context of the windows of ONE product / placement comes from the dialog
    # getter (``product_heading``): the create and bulk windows carry none.
    return {
        "text": escape(compose(manager, prompt.format(currency=currency), hint)),
        **nav_texts(),
        **nav_wizard_texts(),
    }


async def _single_price_error(
    message: Message, widget: Any, manager: DialogManager, error: Any
) -> None:
    # Fix-wave III review: the window is re-rendered with the notice - the old message
    # (left without buttons) is deleted instead of staying above the new one.
    manager.show_mode = ShowMode.DELETE_AND_SEND
    mode = str(manager.dialog_data.get("price_mode", "edit"))
    if mode in _OVERRIDE_MODES:
        await notice_and_alert(
            manager,
            _(
                "Некорректная цена: введите положительное число, до двух знаков после запятой, "
                "или «-» для сброса."
            ),
        )
        return
    if mode in _DASH_CLEAR_MODES:
        await notice_and_alert(
            manager,
            _(
                "Некорректная цена: введите положительное число, до двух знаков после запятой, "
                "или «-» для очистки цены."
            ),
        )
        return
    await notice_and_alert(
        manager, _("Некорректная цена: введите положительное число, до двух знаков после запятой.")
    )


def _override_price_factory(text: str) -> str:
    """One override price: a positive number or «-» (reset to the base price)."""
    if text.strip() == "-":
        return "-"
    return _price_factory(text)


async def _single_price_entered(
    message: Message, widget: Any, manager: DialogManager, data: str
) -> None:
    # Fix-wave III review: after the input the window (or the next one) is rendered anew -
    # the old message is deleted instead of being left above it without buttons.
    manager.show_mode = ShowMode.DELETE_AND_SEND
    try:
        await _single_price_apply(manager, None if data == "-" else Decimal(data))
    except DomainError as error:
        text = error_text(error.code)
        if error.code == "base_price_clear_refused":
            # The service guard names no currency: the one of the window is substituted.
            text = text.format(currency=str(manager.dialog_data.get("price_currency") or ""))
        await notice_and_alert(manager, text)


async def _single_price_apply(manager: DialogManager, value: Decimal | None) -> None:
    mode = str(manager.dialog_data.get("price_mode", "edit"))
    shown = str(manager.dialog_data.get("price_currency") or "")
    if mode in _OVERRIDE_MODES and shown not in PRICE_CODES:
        # The override kwargs are keyed by the chosen currency: a corrupted / stale dialog
        # data must not build an unknown key (the service would refuse it as an unexpected
        # keyword after the read of the placement).
        raise DomainError(f"Unknown shop currency {shown!r}", code="unknown_shop_currency")
    if mode == "placement":
        # One override price of ONE placement (fix-wave III, task 2): the currency chosen by the
        # user, «-» resets that override to NULL (base price); the other columns are not touched.
        placement_id = _need_id(manager, "placement_id")
        placement_kw: dict[str, Any] = (
            {f"clear_price_{shown.lower()}": True}
            if value is None
            else {f"price_{shown.lower()}": value}
        )
        placement_outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.update_placement(
                actor_id(manager), _tenant(manager), placement_id, **placement_kw
            ),
        )
        if placement_outcome.ok:
            # Back to the override price list of the placement (stages B/C).
            await manager.switch_to(CatalogSG.placement_price_currency)
        return
    if mode == "bulk_placement":
        # Bulk override prices (fix-wave III, task 2): one currency chosen by the user,
        # one price for every selected placement («-» = reset to NULL); the other
        # override columns are not touched.
        ids = _hex_ids(manager.dialog_data.get("placement_bulk_ids", []))
        price_kw: dict[str, Any] = (
            {f"clear_price_{shown.lower()}": True}
            if value is None
            else {f"price_{shown.lower()}": value}
        )
        bulk_pl_outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.bulk_set_placement_prices(
                actor_id(manager), _tenant(manager), ids, **price_kw
            ),
        )
        if bulk_pl_outcome.ok:
            manager.dialog_data["placement_bulk_ids"] = []
            await manager.switch_to(CatalogSG.placement_bulk)
        return
    if mode == "create":
        # Creation prices in the shop currency: the one shown in the prompt has to be
        # still current (the edit window sets an arbitrary chosen currency).
        current = await _shop_currency(manager)
        if current != shown:
            # The shop currency changed between the prompt and the save: nothing is
            # written, the price has to be entered again in the new currency.
            manager.dialog_data["price_currency"] = current
            await notice_and_alert(
                manager,
                _("Валюта магазина изменилась на {currency}. Введите цену заново.").format(
                    currency=current
                ),
            )
            # The name draft is kept: back to the price step, now in the new currency.
            await manager.switch_to(CatalogSG.product_create_prices)
            return
    currency = shown
    # (RUB, USD, EUR): the entered value in the chosen column, None = untouched.
    rub, usd, eur = (value if code == currency else None for code in PRICE_CODES)
    actor = actor_id(manager)
    tenant_id = _tenant(manager)
    if value is None:
        # «-» of the edit / bulk windows (fix-wave III review, variant A): clears the price
        # of the chosen currency only. The shop currency's price is refused here (the
        # service guards it too - ``base_price_clear_refused``). The create window never
        # gets ``None``: its parser accepts positive numbers only.
        if currency == await _shop_currency(manager):
            await notice_and_alert(manager, BASE_PRICE_CLEAR_REFUSED.format(currency=currency))
            return
        clear_kw: dict[str, Any] = {f"clear_price_{currency.lower()}": True}
        if mode == "bulk":
            ids = _hex_ids(manager.dialog_data.get("bulk_ids", []))
            bulk_clear = await mutate(
                manager,
                CatalogService,
                lambda s: s.bulk_set_product_prices(actor, tenant_id, ids, **clear_kw),
            )
            if bulk_clear.ok:
                manager.dialog_data["bulk_ids"] = []
                await manager.switch_to(CatalogSG.bulk)
            return
        clear_outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.set_product_prices(
                actor, tenant_id, _need_id(manager, "product_id"), **clear_kw
            ),
        )
        if clear_outcome.ok:
            # Back to the price list of the product (stages B/C).
            await manager.switch_to(CatalogSG.product_price_currency)
        return
    if mode == "bulk":
        # Bulk prices (fix-wave III, task 2): one currency chosen by the user, one
        # price for every selected product; the other columns are not touched.
        ids = _hex_ids(manager.dialog_data.get("bulk_ids", []))
        bulk_outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.bulk_set_product_prices(
                actor, tenant_id, ids, price_rub=rub, price_usd=usd, price_eur=eur
            ),
        )
        if bulk_outcome.ok:
            manager.dialog_data["bulk_ids"] = []
            await manager.switch_to(CatalogSG.bulk)
        return
    if mode == "create":
        name = str(manager.dialog_data.get("new_name", ""))
        create_outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.create_product(
                actor, tenant_id, name=name, price_rub=rub, price_usd=usd, price_eur=eur
            ),
        )
        if create_outcome.ok and create_outcome.value is not None:
            manager.dialog_data["product_id"] = create_outcome.value.id.hex
            await manager.switch_to(CatalogSG.product_card)
        return
    product_id = _need_id(manager, "product_id")
    edit_outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.set_product_prices(
            actor, tenant_id, product_id, price_rub=rub, price_usd=usd, price_eur=eur
        ),
    )
    if edit_outcome.ok:
        # Back to the price list of the product (stages B/C).
        await manager.switch_to(CatalogSG.product_price_currency)


async def _cleanup_create(manager: DialogManager) -> None:
    """Drop catalog create-wizard drafts (navigation ids are kept)."""
    for key in (
        "new_name",
        "price_mode",
        "copy_ids",
        "price_currency",
        "edit_section",
        "edit_category",
        "edit_subcategory",
    ):
        manager.dialog_data.pop(key, None)


def _form_back(edit_key: str, card_state: Any, list_state: Any) -> Any:
    """Shared create/edit form «Назад»: edit -> card, create -> list + cleanup."""

    async def handler(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
        if manager.dialog_data.get(edit_key):
            await manager.switch_to(card_state)
        else:
            await _cleanup_create(manager)
            await manager.switch_to(list_state)

    return handler


def _single_price_window(
    state: Any,
    prefix: str,
    back_widget: Any,
    *,
    override: bool = False,
    dash_clear: bool = False,
) -> Window:
    """One price in the shop currency / chosen currency (fix-wave III, task 2);
    ``override`` = an override price: a positive number or «-» (reset to the base price);
    ``dash_clear`` = a base price of the edit / bulk windows (fix-wave III review): «-"
    clears the column of a NON-base currency (the create window keeps ``_price_factory``)."""
    return Window(
        Format("{shop_heading}{product_heading}{text}"),
        TextInput(
            id=f"{prefix}_val",
            type_factory=(_override_price_factory if override or dash_clear else _price_factory),
            on_success=_single_price_entered,
            on_error=_single_price_error,
        ),
        back_widget,
        state=state,
        parse_mode=ParseMode.HTML,
        getter=single_price_getter,
    )


# --- placements ----------------------------------------------------------------------------


async def _subcategory_names(manager: DialogManager) -> tuple[dict[UUID, str], bool]:
    service = await _service(manager)
    tenant_id = _tenant(manager)
    page = await service.list_subcategories(actor_id(manager), tenant_id)
    lang = await service.shop_language(actor_id(manager), tenant_id)
    names = {sc.id: get_localized(sc.name_i18n, lang, lang) for sc in page.rows}
    return names, page.truncated


async def placements_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        product_id = _need_id(manager, "product_id")
        page = await service.list_placements(actor_id(manager), tenant_id, product_id)
        rows = page.rows
        names = (await _subcategory_names(manager))[0]
    except DomainError:
        return _denied(manager, can_add=False)
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    # Product context (fix-wave III review): the admin sees whose placements these are.
    items = []
    for p in rows:
        override = any(
            getattr(p, f"price_override_{c}") is not None for c in ("rub", "usd", "eur")
        ) or bool(p.description_override_i18n)
        name = short(names.get(p.subcategory_id, "?"))
        items.append((p.id.hex, f"{_mark(p.is_active)}{'✏️' if override else ''} {name}"))
    return {
        "text": compose_heading(
            manager,
            _("Размещения позиции"),
            *extra,
            *((_("Размещений пока нет."),) if not rows else ()),
        ),
        "items": items,
        "can_add": snapshot_of(manager).decide(PRODUCTS_EDIT, tenant_id).allowed,
        "btn_multi": _("📦 Разместить"),
        "btn_add": _("➕ Разместить"),
        "btn_bulk": _("✏️ Массово"),
        **nav_texts(),
    }


async def on_placement_item(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        service = await _service(manager)
        placement = await service.get_placement(
            actor_id(manager), _tenant(manager), _item_uuid(item)
        )
    except DomainError:
        await notice_and_alert(manager, _("Размещение не найдено."))
        return
    manager.dialog_data["placement_id"] = placement.id.hex
    await manager.switch_to(CatalogSG.placement_card)


async def placement_pick_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        names, sub_truncated = await _subcategory_names(manager)
    except DomainError:
        return _denied(manager)
    extra = (_("Показаны первые 100 записей."),) if sub_truncated else ()
    return {
        "text": compose_heading(manager, _("Выберите подкатегорию"), *extra),
        "items": [(sid.hex, short(name)) for sid, name in names.items()],
        **nav_texts(),
        **nav_wizard_texts(),
    }


async def on_placement_pick(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        product_id = _need_id(manager, "product_id")
        subcategory_id = _item_uuid(item)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.create_placement(actor, tenant_id, product_id, subcategory_id),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.placements)


# --- task-01g: multiselect of subcategories for a placement (atomic batch) -----------------


# --- task-01g: multiselect of subcategories for a placement (atomic batch) -----------------
#
# Review 2A: the Multiselect widget is the single source of truth - its checked set survives
# page switches (aiogram-dialog keeps it per item_id); no dialog_data draft is kept.

PLACEMENT_PAGE_KEY = "placement_page"


async def on_open_placement_multiselect(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    manager.dialog_data.pop(PLACEMENT_PAGE_KEY, None)
    widget = manager.find("pl_sub")
    if widget is not None:
        await widget.reset_checked()
    await manager.switch_to(CatalogSG.placement_subcategories)


async def placement_subcategories_getter(
    dialog_manager: DialogManager, **kwargs: Any
) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        product_id = _need_id(manager, "product_id")
        lang = await service.shop_language(actor_id(manager), tenant_id)
        page_no = int(manager.dialog_data.get(PLACEMENT_PAGE_KEY) or 0)
        page = await service.list_subcategories_paged(
            actor_id(manager),
            tenant_id,
            limit=PAGE_HEIGHT,
            offset=page_no * PAGE_HEIGHT,
            exclude_product_id=product_id,
        )
    except DomainError:
        return _denied(
            manager,
            can_edit=False,
            btn_confirm="",
            btn_all="",
            btn_none="",
            btn_prev="",
            btn_next="",
            can_prev=False,
            can_next=False,
        )
    return {
        "text": compose_heading(manager, _("Выберите подкатегории")),
        "items": [(s.id.hex, short(get_localized(s.name_i18n, lang, lang))) for s in page.rows],
        "can_prev": page_no > 0,
        "can_next": page.truncated,
        "btn_prev": _("⬅️ Назад"),
        "btn_next": _("➡️ Далее"),
        "btn_all": _("✅ Выбрать все"),
        "btn_none": _("⬜ Снять все"),
        "btn_confirm": _("💾 Подтвердить"),
        **nav_texts(),
    }


async def on_placement_page(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    delta = -1 if str(callback.data).startswith("pl_prev") else 1
    page_no = max(0, int(manager.dialog_data.get(PLACEMENT_PAGE_KEY) or 0) + delta)
    manager.dialog_data[PLACEMENT_PAGE_KEY] = page_no
    await manager.switch_to(CatalogSG.placement_subcategories)


async def on_placement_select_all(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    """«✅ Выбрать все»: check every subcategory of the shop - all server pages (review B9)."""
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        _need_id(manager, "product_id")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    widget = manager.find("pl_sub")
    if widget is None:
        return
    offset = 0
    while True:
        page = await service.list_subcategories_paged(
            actor_id(manager), tenant_id, limit=MAX_SCOPED_LIMIT, offset=offset
        )
        for row in page.rows:
            await widget.set_checked(row.id.hex, True)
        offset += len(page.rows)
        if not page.truncated or not page.rows:
            break
    await manager.switch_to(CatalogSG.placement_subcategories)


async def on_placement_select_none(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    widget = manager.find("pl_sub")
    if widget is not None:
        await widget.reset_checked()
    await manager.switch_to(CatalogSG.placement_subcategories)


async def on_placement_confirm(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    widget = manager.find("pl_sub")
    checked = widget.get_checked() if widget is not None else None
    draft = sorted(str(item) for item in (checked or ()))
    if not draft:
        await notice_and_alert(manager, _("Выберите хотя бы одну подкатегорию."))
        return
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        product_id = _need_id(manager, "product_id")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.add_placements(actor, tenant_id, product_id, [UUID(h) for h in draft]),
    )
    if outcome.ok:
        if widget is not None:
            await widget.reset_checked()
        manager.dialog_data.pop(PLACEMENT_PAGE_KEY, None)
        await manager.switch_to(CatalogSG.placements)


# --- task-01g: media of a subcategory (card photo; Telegram photo or a direct URL) -----------


async def subcategory_media_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        subcategory = await service.get_subcategory(
            actor_id(manager), tenant_id, _need_id(manager, "subcategory_id")
        )
    except DomainError:
        return _denied(
            manager,
            can_edit=False,
            can_clear=False,
            btn_media_clear="",
            url_hint="",
        )
    media = subcategory.media if isinstance(subcategory.media, dict) else {}
    return {
        "text": compose_heading(manager, _("Фото подкатегории")),
        "has_photo": bool(media.get("card_photo")),
        "can_clear": bool(media.get("card_photo"))
        and snapshot_of(manager).decide(PRODUCTS_EDIT, tenant_id).allowed,
        "btn_media_clear": _("🗑 Удалить фото"),
        "url_hint": _("Или отправьте прямую ссылку (http/https) на фото:"),
        **nav_texts(),
    }


async def _check_subcategory_media_right(
    manager: DialogManager,
) -> tuple[int, UUID, UUID] | None:
    """The right and the ids are checked BEFORE any download (review A7)."""
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        subcategory_id = _need_id(manager, "subcategory_id")
        if not snapshot_of(manager).decide(PRODUCTS_EDIT, tenant_id).allowed:
            raise DomainError("products.edit required", code="permission_denied")
        return actor, tenant_id, subcategory_id
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return None


async def on_subcategory_media_input(message: Message, widget: Any, manager: DialogManager) -> None:
    """Photo -> ``on_subcategory_media_photo``; text -> ``on_subcategory_media_url`` (URL)."""
    if message.photo:
        await on_subcategory_media_photo(message, widget, manager)
    elif message.text:
        await on_subcategory_media_url(message, widget, manager)
    else:
        await notice_and_alert(manager, _("Нужно фото или ссылка."))


async def on_subcategory_media_photo(message: Message, widget: Any, manager: DialogManager) -> None:
    """A Telegram photo -> ``set_subcategory_media`` (the service saves the object)."""
    if not message.photo:
        await notice_and_alert(manager, _("Нужно фото."))
        return
    ids = await _check_subcategory_media_right(manager)
    if ids is None:
        return
    actor, tenant_id, subcategory_id = ids
    bot = manager.middleware_data["bot"]
    buffer = BytesIO()
    await bot.download(message.photo[-1], destination=buffer)
    data = buffer.getvalue()
    if len(data) > PHOTO_MAX_BYTES:
        await notice_and_alert(manager, _("Файл слишком большой (фото до 10 МБ)."))
        return
    await _save_subcategory_photo(manager, data, "jpg", actor, tenant_id, subcategory_id)


async def on_subcategory_media_url(message: Message, widget: Any, manager: DialogManager) -> None:
    """A direct URL -> ``MediaFetcher`` (SSRF/scheme/redirects/size/type/magic; images only
    for a card) -> ``set_subcategory_media``. The right is checked before the download."""
    ids = await _check_subcategory_media_right(manager)
    if ids is None:
        return
    actor, tenant_id, subcategory_id = ids
    fetcher = await resolve(manager, MediaFetcher)
    try:
        validate_media_url(message.text or "")
        media = await fetcher.fetch(
            message.text or "", allowed_content_types=CARD_PHOTO_CONTENT_TYPES
        )
    except MediaError as error:
        _log.warning(
            "media fetch refused", code=error.code, host=urlsplit(message.text or "").hostname
        )
        await notice_and_alert(manager, media_error_text(error.code))
        return
    await _save_subcategory_photo(manager, media.data, media.ext, actor, tenant_id, subcategory_id)


async def _save_subcategory_photo(
    manager: DialogManager,
    data: bytes,
    ext: str,
    actor: int,
    tenant_id: UUID,
    subcategory_id: UUID,
) -> None:
    """The service saves the object and the key in one contract (review A7)."""
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.set_subcategory_media(
            actor, tenant_id, subcategory_id, data=data, extension=ext
        ),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.subcategory_card)


async def on_subcategory_media_clear(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        subcategory_id = _need_id(manager, "subcategory_id")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.clear_subcategory_media(actor, tenant_id, subcategory_id),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.subcategory_card)


async def placement_card_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        placement = await service.get_placement(
            actor_id(manager), tenant_id, _need_id(manager, "placement_id")
        )
        names = (await _subcategory_names(manager))[0]
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager, can_edit=False)
    # Product context (fix-wave III review): the product of the placement.
    lines = [
        _("Активно: {flag}").format(flag=_("да") if placement.is_active else _("нет")),
        _("Переопределения: {rub} / {usd} / {eur}").format(
            rub=placement.price_override_rub if placement.price_override_rub is not None else "—",
            usd=placement.price_override_usd if placement.price_override_usd is not None else "—",
            eur=placement.price_override_eur if placement.price_override_eur is not None else "—",
        ),
    ]
    description = get_localized(placement.description_override_i18n, lang, lang)
    if description:
        lines.append(_("Описание: {text}").format(text=short(description, 200)))
    return {
        "text": compose_heading(
            manager,
            _("Размещение: {name}").format(name=names.get(placement.subcategory_id, "?")),
            *lines,
        ),
        "can_edit": True,
        "btn_prices": _("💰 Цены"),
        "btn_description": _("📝 Описание"),
        "btn_sort_order": _("↕️ Порядок: {order}").format(order=placement.sort_order),
        "btn_copy": _("📋 Копировать"),
        "btn_toggle": _("🔘 Активность"),
        **nav_texts(),
    }


async def on_placement_toggle(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        placement_id = _need_id(manager, "placement_id")
        service = await _service(manager)
        placement = await service.get_placement(actor, tenant_id, placement_id)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    await mutate(
        manager,
        CatalogService,
        lambda s: s.set_placement_active(
            actor, tenant_id, placement_id, flag=not placement.is_active
        ),
    )


async def on_placement_delete(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.delete_placement(
            actor_id(manager), _tenant(manager), _need_id(manager, "placement_id")
        ),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.placements)


async def on_placement_description(
    message: Message, widget: Any, manager: DialogManager, data: str
) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        placement_id = _need_id(manager, "placement_id")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    # BF1: «-» (after trimming) resets the override to the product description - the
    # service removes the default-language key on an empty string.
    text = data.strip()
    description = "" if text == "-" else text
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.update_placement(actor, tenant_id, placement_id, description=description),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.placement_card)


async def placement_description_getter(
    dialog_manager: DialogManager, **kwargs: Any
) -> dict[str, Any]:
    return {
        "text": escape(
            compose(
                dialog_manager,
                _("Введите описание размещения («-» или пусто — сброс к описанию позиции)."),
            )
        ),
        **nav_texts(),
    }


def _sort_order_value(text: str) -> int | None:
    """``int`` in ``0..PLACEMENT_SORT_ORDER_MAX``, else ``None`` (the service validates again)."""
    value = text.strip()
    if not value.isdecimal():
        return None
    number = int(value)
    return number if number <= PLACEMENT_SORT_ORDER_MAX else None


async def placement_sort_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    return {
        "text": escape(
            compose(
                dialog_manager,
                _("Порядок сортировки размещения"),
                _("Введите целое число от 0 до 1000000 (меньше — выше в списке):"),
            )
        ),
        **nav_texts(),
    }


async def on_placement_sort_order(
    message: Message, widget: Any, manager: DialogManager, data: str
) -> None:
    """BF1: a bad input keeps the window (notice); a valid one returns to the card."""
    value = _sort_order_value(data)
    if value is None:
        await notice_and_alert(manager, error_text("invalid_sort_order"))
        return
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        placement_id = _need_id(manager, "placement_id")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.update_placement(actor, tenant_id, placement_id, sort_order=value),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.placement_card)


async def placement_copy_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        names = (await _subcategory_names(manager))[0]
    except DomainError:
        return _denied(manager, can_copy=False)
    selected = set(manager.dialog_data.get("copy_ids", []))
    return {
        "text": compose_heading(manager, _("Отметьте подкатегории и нажмите «Копировать»")),
        "items": [
            (sid.hex, f"{_mark(sid.hex in selected)} {short(name)}") for sid, name in names.items()
        ],
        "can_copy": True,
        "btn_copy_apply": _("📋 Копировать"),
        **nav_texts(),
        **nav_wizard_texts(),
    }


async def on_copy_toggle(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    item = _pick_item(item, callback)
    selected = list(manager.dialog_data.get("copy_ids", []))
    if item in selected:
        selected.remove(item)
    else:
        selected.append(item)
    manager.dialog_data["copy_ids"] = selected


async def on_copy_apply(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        placement_id = _need_id(manager, "placement_id")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    ids = _hex_ids(manager.dialog_data.get("copy_ids", []))
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.copy_placement(actor, tenant_id, placement_id, ids),
        popup=False,
    )
    if not outcome.ok:
        await popup_of_mutate(manager, ok=False)
        return
    manager.dialog_data["copy_ids"] = []
    # BF1: the explicit counters replace the generic «Готово.»/«Без изменений.» notice.
    result = cast(PlacementCopyResult, outcome.value)
    if result.copied:
        lines = [_("Скопировано размещений: {copied}").format(copied=result.copied)]
        if result.skipped:
            lines.append(_("Пропущено (уже размещено): {skipped}").format(skipped=result.skipped))
    else:
        lines = [_("Ничего не скопировано: выбранные подкатегории уже содержат позицию.")]
    await notice_and_alert(manager, "\n".join(lines))
    await manager.switch_to(CatalogSG.placements)


# --- bulk editing --------------------------------------------------------------------------


async def bulk_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        page = await service.list_products(actor_id(manager), tenant_id)
        rows = page.rows
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager, can_bulk=False)
    selected = set(manager.dialog_data.get("bulk_ids", []))
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    return {
        "text": compose_heading(
            manager,
            _("Массовое редактирование: отметьте позиции"),
            *extra,
            _("Выбрано: {count}").format(count=len(selected)),
        ),
        "items": [
            (
                p.id.hex,
                f"{_mark(p.id.hex in selected)} {short(get_localized(p.name_i18n, lang, lang))}",
            )
            for p in rows
        ],
        "can_bulk": True,
        "btn_bulk_activate": _("▶️ Активировать"),
        "btn_bulk_deactivate": _("⏸ Деактивировать"),
        "btn_prices": _("💰 Цены выбранных"),
        **nav_texts(),
    }


async def on_bulk_toggle(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    item = _pick_item(item, callback)
    selected = list(manager.dialog_data.get("bulk_ids", []))
    if item in selected:
        selected.remove(item)
    else:
        selected.append(item)
    manager.dialog_data["bulk_ids"] = selected


def _bulk_active(flag: bool) -> Any:
    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        try:
            actor = actor_id(manager)
            tenant_id = _tenant(manager)
        except DomainError as error:
            await notice_and_alert(manager, error_text(error.code))
            return
        ids = _hex_ids(manager.dialog_data.get("bulk_ids", []))
        outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.bulk_set_products_active(actor, tenant_id, ids, flag=flag),
        )
        if outcome.ok:
            manager.dialog_data["bulk_ids"] = []

    return handler


async def on_open_copy(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    manager.dialog_data["copy_ids"] = []  # fresh selection on entry (review N6)
    await manager.switch_to(CatalogSG.placement_copy)


async def on_open_bulk(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    manager.dialog_data["bulk_ids"] = []
    await manager.switch_to(CatalogSG.bulk)


# --- products sort (task-01b п.2): «↕️ Порядок» --------------------------------------------
#
# task-01i: «↕️ Порядок» - ONE window. Every row is ``N · name`` | ⬆️ | ⬇️ (three
# ``Select`` widgets over the same items); the order is edited in a draft
# (``dialog_data["sort_order_draft"]`` - hex ids, shared by all pages), the page is
# switched manually (``dialog_data["sort_page"]``, shared pagination helpers). Nothing
# is written until «💾 Сохранить» (ONE ``reorder_products`` batch).

#: Draft of the list order (hex ids, shared by all pages of the sort window).
SORT_DRAFT_KEY = "sort_order_draft"
#: 0-based page of the sort window.
SORT_PAGE_KEY = "sort_page"
#: Texts of the row buttons (``Const`` would hide them from gettext; the getter supplies them).
SORT_UP_TEXT = "⬆️"
SORT_DOWN_TEXT = "⬇️"


async def _sort_products(
    manager: DialogManager,
) -> tuple[list[str], dict[str, Any], str, bool]:
    """Ordered draft, the products known to it (``{hex: product}``), the shop language and
    the truncation flag of the list (``MAX_SCOPED_LIMIT`` - review F6).

    The draft is pruned in place to the positions that still exist, so the swap indices
    and the automatic page switch are computed over the live list (review A3)."""
    service = await _service(manager)
    tenant_id = _tenant(manager)
    lang = await service.shop_language(actor_id(manager), tenant_id)
    page = await service.list_products(actor_id(manager), tenant_id)
    known = {p.id.hex: p for p in page.rows}
    draft = manager.dialog_data.get(SORT_DRAFT_KEY)
    if draft is None:
        draft = list(known)
    else:
        draft[:] = [h for h in draft if h in known]
    manager.dialog_data[SORT_DRAFT_KEY] = draft
    return draft, known, lang, page.truncated


async def _known_sort_hexes(manager: DialogManager) -> set[str]:
    """Hex ids of the positions that still exist (``list_products`` of the current tenant)."""
    try:
        service = await _service(manager)
        page = await service.list_products(actor_id(manager), _tenant(manager))
    except DomainError:
        return set()
    return {p.id.hex for p in page.rows}


def _sort_page(manager: DialogManager, total: int) -> int:
    """Current sort page clamped into the list (every render, after a stale jump)."""
    page_no = clamp_page(
        int(manager.dialog_data.get(SORT_PAGE_KEY) or 0), total_pages(total, PAGE_HEIGHT)
    )
    manager.dialog_data[SORT_PAGE_KEY] = page_no
    return page_no


def _sort_denied_extra() -> dict[str, Any]:
    """Keys of the ``products_sort`` window absent from ``_denied()`` - EVERY key the
    window resolves (``Format``/``when``/``items=``) must be here: aiogram-dialog raises
    ``KeyError`` on a missing one (review A1)."""
    return {
        "items": [],
        "items_up": [],
        "items_down": [],
        "page_info": "",
        "can_prev": False,
        "can_next": False,
        "btn_prev": "",
        "btn_next": "",
        "btn_save": "",
        "can_save": False,
    }


def _can_sort(manager: DialogManager) -> bool:
    """Right to edit the order (``products.edit``) - both the entry button and the
    server side of the sort window (review B2)."""
    return snapshot_of(manager).decide(PRODUCTS_EDIT, _tenant(manager)).allowed


async def products_sort_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        if not _can_sort(manager):
            raise PermissionDeniedError()
        draft, known, lang, truncated = await _sort_products(manager)
    except DomainError:
        return {**_denied(manager, can_add=False), **_sort_denied_extra()}
    extra = (_("Показаны первые 100 записей."),) if truncated else ()
    if truncated:
        extra = (*extra, _("Порядок можно сохранить только для полного списка."))
    live = draft
    page_no = _sort_page(manager, len(live))
    rows = page_slice(live, page_no, PAGE_HEIGHT)
    first_index = page_no * PAGE_HEIGHT
    # (hex id, row text) - the row buttons are plain ``Const`` texts
    items: list[tuple[str, str]] = [
        (h, f"{first_index + offset + 1} · {short(get_localized(known[h].name_i18n, lang, lang))}")
        for offset, h in enumerate(rows)
    ]
    return {
        "text": compose_heading(manager, _("Порядок позиций"), *extra),
        # the grid stays aligned: all three widgets render the same rows; an edge
        # button (first row ⬆️ / last row ⬇️) is a no-op in the handler
        "items": items,
        "items_up": items,
        "items_down": items,
        # review F6/F7: no save for a truncated or empty draft
        "can_save": bool(live) and not truncated,
        "btn_save": _("💾 Сохранить"),
        "page_info": records_info(page_no, len(live), PAGE_HEIGHT, total_is_exact=not truncated),
        "can_prev": has_prev(page_no),
        "can_next": has_next(page_no, total_pages(len(live), PAGE_HEIGHT)),
        "btn_prev": _("⬅️ Назад"),
        "btn_next": _("➡️ Далее"),
        **nav_texts(),
    }


async def on_open_sort(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    if not _can_sort(manager):
        await notice_and_alert(manager, denied_text())
        return
    manager.dialog_data.pop(SORT_DRAFT_KEY, None)
    manager.dialog_data[SORT_PAGE_KEY] = 0
    await manager.switch_to(CatalogSG.products_sort)


def _sort_rows_widget() -> Any:
    return ListGroup(
        Row(
            Button(
                Format("{item[1]}"),
                id="ps_i",
                on_click=_noop_sort_click,
            ),
            Button(
                Const(SORT_UP_TEXT),
                id="ps_u",
                on_click=on_sort_up,
            ),
            Button(
                Const(SORT_DOWN_TEXT),
                id="ps_d",
                on_click=on_sort_down,
            ),
        ),
        id="ps_g",
        items="items",
        item_id_getter=itemgetter(0),
    )


async def _noop_sort_click(
    callback: CallbackQuery,
    widget: Any,
    manager: DialogManager,
    item: str | None = None,
) -> None:
    """The row label: a click on it only acknowledges the callback (review A8)."""
    with suppress(TelegramAPIError):
        await callback.answer()


async def _on_sort_move(
    callback: CallbackQuery,
    widget: Any,
    manager: DialogManager,
    item: str | None,
    *,
    up: bool,
) -> None:
    """Swap the row with its neighbour in the draft; the window follows it across the
    page boundary (``sort_page``). An unknown hex (forged callback) and the edges of the
    list change nothing. Nothing is written to the DB."""
    hex_id = str(item or getattr(manager, "item_id", None) or "")
    draft = list(manager.dialog_data.get(SORT_DRAFT_KEY) or [])
    # review A3: positions deleted since the window was opened do not take part in the
    # swap (they are pruned in place, the indices stay those of the live list)
    draft[:] = [h for h in draft if h in await _known_sort_hexes(manager)]
    if hex_id not in draft:
        return
    index = draft.index(hex_id)
    target = index - 1 if up else index + 1
    if not 0 <= target < len(draft):
        with suppress(TelegramAPIError):
            await callback.answer()
        return
    draft[index], draft[target] = draft[target], draft[index]
    manager.dialog_data[SORT_DRAFT_KEY] = draft
    manager.dialog_data[SORT_PAGE_KEY] = target // PAGE_HEIGHT
    manager.show_mode = ShowMode.EDIT


async def on_sort_up(
    callback: CallbackQuery,
    widget: Any,
    manager: DialogManager,
    item: str | None = None,
) -> None:
    await _on_sort_move(callback, widget, manager, item, up=True)


async def on_sort_down(
    callback: CallbackQuery,
    widget: Any,
    manager: DialogManager,
    item: str | None = None,
) -> None:
    await _on_sort_move(callback, widget, manager, item, up=False)


async def on_sort_prev(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await _sort_prev(callback, button, manager)


async def on_sort_next(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await _sort_next(callback, button, manager)


#: Named page handlers (review A5): built once, not on every click.
_sort_prev = make_page_handler(SORT_PAGE_KEY, step=-1)
_sort_next = make_page_handler(SORT_PAGE_KEY, step=1)


async def on_sort_save(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    if not _can_sort(manager):
        await notice_and_alert(manager, denied_text())
        return
    try:
        tenant_id = _tenant(manager)
        _draft, known, _lang, truncated = await _sort_products(manager)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    if truncated:
        await notice_and_alert(manager, _("Порядок можно сохранить только для полного списка."))
        return
    # review F5: positions deleted since the draft was built are dropped, not failed on.
    draft = [h for h in (manager.dialog_data.get(SORT_DRAFT_KEY) or []) if h in known]
    if not draft:
        manager.dialog_data.pop(SORT_DRAFT_KEY, None)
        manager.dialog_data.pop(SORT_PAGE_KEY, None)
        await notice_and_alert(manager, _("Позиций пока нет."))
        return
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.reorder_products(actor_id(manager), tenant_id, _hex_ids(draft)),
    )
    if outcome.ok:
        manager.dialog_data.pop(SORT_DRAFT_KEY, None)
        manager.dialog_data.pop(SORT_PAGE_KEY, None)
        await manager.switch_to(CatalogSG.products)


async def on_open_placement_bulk(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    manager.dialog_data["placement_bulk_ids"] = []
    await manager.switch_to(CatalogSG.placement_bulk)


async def placement_bulk_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        product_id = _need_id(manager, "product_id")
        page = await service.list_placements(actor_id(manager), tenant_id, product_id)
        names = (await _subcategory_names(manager))[0]
    except DomainError:
        return _denied(manager, can_bulk=False)
    selected = set(manager.dialog_data.get("placement_bulk_ids", []))
    return {
        "text": compose_heading(
            manager,
            _("Массовое редактирование размещений"),
            _("Выбрано: {count}").format(count=len(selected)),
        ),
        "items": [
            (p.id.hex, f"{_mark(p.id.hex in selected)} {short(names.get(p.subcategory_id, '?'))}")
            for p in page.rows
        ],
        "can_bulk": True,
        "btn_bulk_activate": _("▶️ Активировать"),
        "btn_bulk_deactivate": _("⏸ Деактивировать"),
        "btn_prices": _("💰 Цены выбранных"),
        **nav_texts(),
    }


async def on_placement_bulk_toggle(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    item = _pick_item(item, callback)
    selected = list(manager.dialog_data.get("placement_bulk_ids", []))
    if item in selected:
        selected.remove(item)
    else:
        selected.append(item)
    manager.dialog_data["placement_bulk_ids"] = selected


def _placement_bulk_active(flag: bool) -> Any:
    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        try:
            actor = actor_id(manager)
            tenant_id = _tenant(manager)
        except DomainError as error:
            await notice_and_alert(manager, error_text(error.code))
            return
        ids = _hex_ids(manager.dialog_data.get("placement_bulk_ids", []))
        outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.bulk_set_placements_active(actor, tenant_id, ids, flag=flag),
        )
        if outcome.ok:
            manager.dialog_data["placement_bulk_ids"] = []

    return handler


# --- soft delete / restore (task 3) --------------------------------------------------------

#: Popup of a restore: ``is_active`` is left untouched by the service.
RESTORED_TEXT = _(
    "Восстановлено: {n}. Активность не изменялась — при необходимости включите записи вручную."
)
#: entity -> (list method of the service, restore-many method, list state to go back to).
_DELETED: Final[dict[str, tuple[str, str, Any]]] = {
    "sections": ("list_deleted_sections", "restore_many_sections", CatalogSG.sections),
    "categories": ("list_deleted_categories", "restore_many_categories", CatalogSG.categories),
    "subcategories": (
        "list_deleted_subcategories",
        "restore_many_subcategories",
        CatalogSG.subcategories,
    ),
    "products": ("list_deleted_products", "restore_many_products", CatalogSG.products),
}
_DELETED_WIDGET_SUFFIX = "_del_sel"


def _deleted_widget_id(entity: str) -> str:
    """Per-entity id of the multiselect: the checked set is never inherited by another window."""
    return f"{entity}{_DELETED_WIDGET_SUFFIX}"


#: Entity -> dialog_data key of the parent the list was opened from (optional filter).
_DELETED_PARENT: Final[dict[str, str]] = {"categories": "section_id"}


def _deleted_window(manager: DialogManager) -> Any:
    """The window of the current state (its ``del_sel`` multiselect is the one to act on)."""
    state = manager.current_context().state
    # aiogram-dialog runtime API: ``DialogManager`` of the protocol has no ``dialog`` yet.
    dialog = cast(Any, manager).dialog()
    return next(window for window in dialog.windows.values() if window.state == state)


def _deleted_selector(manager: DialogManager) -> Any | None:
    """The ``Multiselect`` of the current «Удалённые» window (id ``<entity>_del_sel``)."""
    window = _deleted_window(manager)
    stack = [getattr(window, "keyboard", None)]
    while stack:
        widget = stack.pop()
        if str(getattr(widget, "widget_id", "")).endswith(_DELETED_WIDGET_SUFFIX):
            return widget
        stack.extend(getattr(widget, "buttons", ()) or getattr(widget, "children", ()) or ())
    return None


async def _noop_toggle(*_args: Any) -> None:
    """``on_state_changed`` is mandatory for ``Multiselect``; the checked set is kept in it."""


def on_open_deleted(state: Any) -> Any:
    """«🗑 Удалённые»: the selection of the window is reset on every entry."""

    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        await manager.switch_to(state)
        selector = _deleted_selector(manager)
        if selector is not None:
            await selector.reset_checked(callback, manager)

    return handler


def on_reset_selected(state: Any) -> Any:
    """«🧹 Сбросить выбор»: uncheck everything and render the window anew."""

    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        selector = _deleted_selector(manager)
        if selector is not None:
            await selector.reset_checked(callback, manager)
        await manager.switch_to(state)

    return handler


def on_restore_selected(entity: str) -> Any:
    """«♻️ Восстановить отмеченные»: server-side ids, one permission check for the batch."""

    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        selector = _deleted_selector(manager)
        checked = list(selector.get_checked(manager)) if selector is not None else []
        if not checked:
            await answer_alert(manager, _("Ничего не выбрано."), alert=True)
            return
        tenant_id = _tenant(manager)
        # ``when`` is cosmetic: the restore right is re-checked on the server.
        if not snapshot_of(manager).decide(PRODUCTS_DELETE, tenant_id).allowed:
            await answer_alert(manager, error_text("permission_denied"), alert=True)
            return
        list_method, restore_method, _back_state = _DELETED[entity]
        outcome = await mutate(
            manager,
            CatalogService,
            lambda s: getattr(s, restore_method)(
                actor_id(manager), tenant_id, [UUID(hex=value) for value in checked]
            ),
            popup=False,
        )
        if not outcome.ok:
            await popup_of_mutate(manager, ok=False)
            return
        result: dict[str, list[UUID]] = outcome.value or {"ok": [], "skipped": []}
        restored = len(result["ok"])
        skipped = len(result["skipped"])
        text = RESTORED_TEXT.format(n=restored)
        if skipped:
            text += " " + _("Пропущено: {k}.").format(k=skipped)
        if selector is not None:
            await selector.reset_checked(callback, manager)
        await notice_and_alert(manager, text, alert=False)
        await manager.switch_to(manager.current_context().state)

    return handler


def _deleted_getter(entity: str) -> Any:
    list_method, _restore_method, _back_state = _DELETED[entity]
    title = {
        "sections": _("Удалённые разделы: {n}"),
        "categories": _("Удалённые категории: {n}"),
        "subcategories": _("Удалённые подкатегории: {n}"),
        "products": _("Удалённые позиции: {n}"),
    }[entity]

    async def getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
        manager = dialog_manager
        try:
            service = await _service(manager)
            tenant_id = _tenant(manager)
            parent_key = _DELETED_PARENT.get(entity)
            parent_id = parse_uuid(manager.dialog_data.get(parent_key)) if parent_key else None
            parent: dict[str, UUID] = {parent_key: parent_id} if parent_key and parent_id else {}
            page = await getattr(service, list_method)(actor_id(manager), tenant_id, **parent)
            lang = await service.shop_language(actor_id(manager), tenant_id)
        except DomainError:
            return {
                **_denied(manager, can_edit=False, rows=[]),
                "btn_restore": _("♻️ Восстановить"),
                "btn_reset": _("🧹 Сбросить"),
            }
        rows = page.rows
        extra = (_("Показаны первые {n} записей.").format(n=len(rows)),) if page.truncated else ()
        return {
            "text": compose_heading(manager, title.format(n=len(rows)), *extra),
            "rows": [(row.id.hex, short(get_localized(row.name_i18n, lang, lang))) for row in rows],
            **nav_texts(),
            "btn_restore": _("♻️ Восстановить"),
            "btn_reset": _("🧹 Сбросить"),
        }

    return getter


def _deleted_windows() -> list[Window]:
    windows = []
    for entity, (_list_method, _restore_method, back_state) in _DELETED.items():
        state = getattr(CatalogSG, f"{entity}_deleted")
        windows.append(
            Window(
                Format("{shop_heading}{product_heading}{text}"),
                PagerScrollingGroup(
                    Multiselect(
                        Format("☑️ {item[1]}"),
                        Format("⬜ {item[1]}"),
                        id=_deleted_widget_id(entity),
                        item_id_getter=itemgetter(0),
                        items="rows",
                        on_state_changed=_noop_toggle,
                    ),
                    id=f"{entity}_del_pg",
                    width=1,
                    height=PAGE_HEIGHT,
                    hide_on_single_page=True,
                ),
                Row(
                    Button(
                        Format("{btn_restore}"),
                        id="restore_selected",
                        on_click=on_restore_selected(entity),
                    ),
                    Button(
                        Format("{btn_reset}"),
                        id="reset_selected",
                        on_click=on_reset_selected(state),
                    ),
                ),
                nav_menu_row(
                    SwitchTo(Format("{btn_back}"), id=f"{entity}_del_back", state=back_state)
                ),
                state=state,
                parse_mode=ParseMode.HTML,
                getter=_deleted_getter(entity),
            )
        )
    return windows


# --- dialog assembly -----------------------------------------------------------------------


def catalog_dialog() -> Dialog:
    # task-01b: the intermediate «Каталог» screen (CatalogSG.main) is gone - the shop card
    # starts the section/category/subcategory/products windows directly.
    return Dialog(
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("sec_item", on_section_item),
            Row(
                Button(Format("{btn_add}"), id="sec_add", on_click=on_section_add, when="can_add"),
            ),
            Button(
                Format("{btn_deleted}"),
                id="sec_deleted",
                on_click=on_open_deleted(CatalogSG.sections_deleted),
                when="can_edit",
            ),
            nav_menu_row(Cancel(Format("{btn_back}"), id="sec_back")),
            state=CatalogSG.sections,
            parse_mode=ParseMode.HTML,
            getter=sections_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            TextInput(
                id="sec_name", type_factory=str, on_success=on_section_name, on_error=_name_input
            ),
            wizard_nav_row(
                wizard_back_button(
                    _form_back("edit_section", CatalogSG.section_card, CatalogSG.sections)
                ),
                list_state=CatalogSG.sections,
                cleanup=_cleanup_create,
            ),
            state=CatalogSG.section_form,
            parse_mode=ParseMode.HTML,
            getter=section_form_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            Row(
                Button(
                    Format("{btn_rename}"),
                    id="sec_rename",
                    on_click=on_section_rename,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_categories}"),
                    id="sec_cats",
                    on_click=on_section_categories,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_delete}"),
                    id="sec_delete",
                    on_click=on_section_delete,
                    when="can_edit",
                ),
            ),
            nav_menu_row(_back(CatalogSG.sections, "sec_card_back")),
            state=CatalogSG.section_card,
            parse_mode=ParseMode.HTML,
            getter=section_card_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("cat_item", on_category_item),
            Row(
                Button(Format("{btn_add}"), id="cat_add", on_click=on_category_add, when="can_add"),
            ),
            Button(
                Format("{btn_deleted}"),
                id="cat_deleted",
                on_click=on_open_deleted(CatalogSG.categories_deleted),
                when="can_edit",
            ),
            nav_menu_row(Cancel(Format("{btn_back}"), id="cat_back_list")),
            state=CatalogSG.categories,
            parse_mode=ParseMode.HTML,
            getter=categories_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            TextInput(
                id="cat_name", type_factory=str, on_success=on_category_name, on_error=_name_input
            ),
            wizard_nav_row(
                wizard_back_button(
                    _form_back("edit_category", CatalogSG.category_card, CatalogSG.categories)
                ),
                list_state=CatalogSG.categories,
                cleanup=_cleanup_create,
            ),
            state=CatalogSG.category_form,
            parse_mode=ParseMode.HTML,
            getter=category_form_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            Group(
                Button(
                    Format("{btn_rename}"),
                    id="cat_rename",
                    on_click=on_category_rename,
                    when="can_edit",
                ),
                SwitchTo(
                    Format("{btn_move}"),
                    id="cat_move",
                    state=CatalogSG.category_move,
                    when="can_move",
                ),
                SwitchTo(
                    Format("{btn_links}"),
                    id="cat_links",
                    state=CatalogSG.category_links,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_delete}"),
                    id="cat_delete",
                    on_click=on_category_delete,
                    when="can_edit",
                ),
                width=2,
            ),
            nav_menu_row(_back(CatalogSG.categories, "cat_card_back")),
            state=CatalogSG.category_card,
            parse_mode=ParseMode.HTML,
            getter=category_card_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            Format("{search_hint}"),
            Format("{page_info}"),
            _static_list_widget("cm_pick", on_category_move),
            # task-01i: shared prev/next row (ids cm_prev/cm_next unchanged)
            page_nav_row("cm", on_prev=on_category_move_page, on_next=on_category_move_page),
            TextInput(
                id="cm_search",
                type_factory=str,
                on_success=on_category_move_search,
                on_error=on_category_move_error,
            ),
            Button(
                Format("{btn_search_clear}"),
                id="cm_search_clear",
                on_click=on_category_move_search_clear,
                when="can_clear",
            ),
            nav_menu_row(_back(CatalogSG.category_card, "move_back")),
            state=CatalogSG.category_move,
            parse_mode=ParseMode.HTML,
            getter=category_move_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("link_item", on_category_link),
            nav_menu_row(_back(CatalogSG.category_card, "links_back")),
            state=CatalogSG.category_links,
            parse_mode=ParseMode.HTML,
            getter=category_links_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("sub_item", on_subcategory_item),
            Row(
                Button(
                    Format("{btn_add}"), id="sub_add", on_click=on_subcategory_add, when="can_add"
                ),
            ),
            Button(
                Format("{btn_deleted}"),
                id="sub_deleted",
                on_click=on_open_deleted(CatalogSG.subcategories_deleted),
                when="can_edit",
            ),
            nav_menu_row(Cancel(Format("{btn_back}"), id="sub_back")),
            state=CatalogSG.subcategories,
            parse_mode=ParseMode.HTML,
            getter=subcategories_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            TextInput(
                id="sub_name",
                type_factory=str,
                on_success=on_subcategory_name,
                on_error=_name_input,
            ),
            wizard_nav_row(
                wizard_back_button(
                    _form_back(
                        "edit_subcategory", CatalogSG.subcategory_card, CatalogSG.subcategories
                    )
                ),
                list_state=CatalogSG.subcategories,
                cleanup=_cleanup_create,
            ),
            state=CatalogSG.subcategory_form,
            parse_mode=ParseMode.HTML,
            getter=subcategory_form_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            Row(
                Button(
                    Format("{btn_rename}"),
                    id="sub_rename",
                    on_click=on_subcategory_rename,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_delete}"),
                    id="sub_delete",
                    on_click=on_subcategory_delete,
                    when="can_edit",
                ),
                # task-01g: the card photo of the subcategory (products.edit, like rename/delete)
                SwitchTo(
                    Format("{btn_media}"),
                    id="subcat_media",
                    state=CatalogSG.subcategory_media,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_media_clear}"),
                    id="subcat_media_clear",
                    on_click=on_subcategory_media_clear,
                    when="can_clear",
                ),
            ),
            nav_menu_row(_back(CatalogSG.subcategories, "sub_card_back")),
            state=CatalogSG.subcategory_card,
            parse_mode=ParseMode.HTML,
            getter=subcategory_card_getter,
        ),
        # task-01g: photo of the subcategory - a Telegram photo or a direct URL (validated)
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            Format("{url_hint}"),
            # A photo or a direct URL in one input: ``MessageInput`` owns the window's text
            # events (a ``TextInput`` next to it never fires), so the handler dispatches.
            MessageInput(
                on_subcategory_media_input,
                content_types=[ContentType.PHOTO, ContentType.ANY],
            ),
            Button(
                Format("{btn_media_clear}"),
                id="subcat_media_clear",
                on_click=on_subcategory_media_clear,
                when="can_clear",
            ),
            nav_menu_row(_back(CatalogSG.subcategory_card, "subcat_media_back")),
            state=CatalogSG.subcategory_media,
            parse_mode=ParseMode.HTML,
            getter=subcategory_media_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("prod_item", on_product_item),
            Row(
                Button(
                    Format("{btn_add}"),
                    id="prod_add",
                    on_click=on_product_add,
                    when="can_add",
                ),
                Button(Format("{btn_bulk}"), id="prod_bulk", on_click=on_open_bulk, when="can_add"),
            ),
            # task-01b: «↕️ Порядок» and «🗑 Удалённые» share a row (compact grid:
            # no single-button row).
            Row(
                Button(
                    Format("{btn_sort}"), id="prod_sort", on_click=on_open_sort, when="can_sort"
                ),
                Button(
                    Format("{btn_deleted}"),
                    id="prod_deleted",
                    on_click=on_open_deleted(CatalogSG.products_deleted),
                    when="can_edit",
                ),
            ),
            nav_menu_row(Cancel(Format("{btn_back}"), id="prod_back")),
            state=CatalogSG.products,
            parse_mode=ParseMode.HTML,
            getter=products_getter,
        ),
        # task-01i: «↕️ Порядок» in ONE window - the list order is edited in a draft
        # (dialog_data) and saved with ONE batch call; ⬆️/⬇️ sit in the row, the page
        # is switched manually (shared pagination helpers).
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            Format("{page_info}"),
            _sort_rows_widget(),
            page_nav_row("ps", on_prev=on_sort_prev, on_next=on_sort_next),
            Row(
                Button(
                    Format("{btn_save}"),
                    id="prod_sort_save",
                    on_click=on_sort_save,
                    when="can_save",
                ),
            ),
            nav_menu_row(_back(CatalogSG.products, "prod_sort_back")),
            state=CatalogSG.products_sort,
            parse_mode=ParseMode.HTML,
            getter=products_sort_getter,
        ),
        *_deleted_windows(),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            TextInput(
                id="prod_name", type_factory=str, on_success=on_product_name, on_error=_name_input
            ),
            wizard_nav_row(
                wizard_back_button(list_handler(CatalogSG.products, _cleanup_create)),
                list_state=CatalogSG.products,
                cleanup=_cleanup_create,
                show_list=False,
            ),
            state=CatalogSG.product_name,
            parse_mode=ParseMode.HTML,
            getter=product_name_getter,
        ),
        Window(
            Format("{shop_heading}{text}"),
            page_nav_row(
                "diag",
                on_prev=make_page_handler(_DIAG_PAGE_KEY, step=-1),
                on_next=make_page_handler(_DIAG_PAGE_KEY, step=1),
            ),
            nav_menu_row(Cancel(Format("{btn_back}"), id="diag_back")),
            state=CatalogSG.diagnostics,
            parse_mode=ParseMode.HTML,
            getter=diagnostics_getter,
        ),
        _single_price_window(
            CatalogSG.product_create_prices,
            "cp",
            wizard_nav_row(
                wizard_back(CatalogSG.product_name),
                list_state=CatalogSG.products,
                cleanup=_cleanup_create,
            ),
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _currency_row("pc", _choose_price_currency, when="can_edit"),
            nav_menu_row(_back(CatalogSG.product_card, "pp_cur_back")),
            state=CatalogSG.product_price_currency,
            parse_mode=ParseMode.HTML,
            getter=price_currency_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            Group(
                SwitchTo(
                    Format("{btn_rename}"),
                    id="pc_rename",
                    state=CatalogSG.product_rename,
                    when="can_edit",
                ),
                SwitchTo(
                    Format("{btn_visibility}"),
                    id="pc_visibility",
                    state=CatalogSG.product_diagnostics,
                    when="can_view",
                ),
                SwitchTo(
                    Format("{btn_description}"),
                    id="pc_desc",
                    state=CatalogSG.product_description,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_prices}"),
                    id="pc_prices",
                    on_click=_open_price_currency(CatalogSG.product_price_currency, "edit"),
                    when="can_edit",
                ),
                SwitchTo(
                    Format("{btn_media}"),
                    id="pc_media",
                    state=CatalogSG.product_media,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_unlimited}"),
                    id="pc_unlimited",
                    on_click=on_product_unlimited,
                    when="can_edit",
                ),
                SwitchTo(
                    Format("{btn_placements}"),
                    id="pc_placements",
                    state=CatalogSG.placements,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_items}"),
                    id="pc_items",
                    on_click=on_open_items,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_delete}"),
                    id="pc_delete",
                    on_click=on_product_delete,
                    when="can_edit",
                ),
                width=3,
            ),
            MessageInput(
                _drop_late_media,
                content_types=[
                    ContentType.PHOTO,
                    ContentType.VIDEO,
                    ContentType.ANIMATION,
                    ContentType.DOCUMENT,
                ],
            ),
            nav_menu_row(_back(CatalogSG.products, "pc_back")),
            state=CatalogSG.product_card,
            parse_mode=ParseMode.HTML,
            getter=product_card_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            nav_menu_row(_back(CatalogSG.product_card, "pdiag_back")),
            state=CatalogSG.product_diagnostics,
            parse_mode=ParseMode.HTML,
            getter=product_visibility_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            TextInput(
                id="pc_new_name",
                type_factory=str,
                on_success=on_product_rename,
                on_error=_name_input,
            ),
            nav_menu_row(_back(CatalogSG.product_card, "pc_rename_back")),
            state=CatalogSG.product_rename,
            parse_mode=ParseMode.HTML,
            getter=product_name_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            TextInput(
                id="pc_desc_input",
                type_factory=str,
                on_success=on_product_description,
                on_error=_name_input,
            ),
            nav_menu_row(_back(CatalogSG.product_card, "pc_desc_back")),
            state=CatalogSG.product_description,
            parse_mode=ParseMode.HTML,
            getter=description_getter,
        ),
        _single_price_window(
            CatalogSG.product_prices,
            "pp",
            nav_menu_row(_back(CatalogSG.product_price_currency, "pp_back")),
            dash_clear=True,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            MessageInput(on_product_media, content_types=[ContentType.PHOTO, ContentType.ANY]),
            nav_menu_row(_back(CatalogSG.product_card, "media_back")),
            state=CatalogSG.product_media,
            parse_mode=ParseMode.HTML,
            getter=product_media_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("pl_item", on_placement_item),
            Row(
                SwitchTo(
                    Format("{btn_add}"), id="pl_add", state=CatalogSG.placement_pick, when="can_add"
                ),
                Button(
                    Format("{btn_bulk}"),
                    id="pl_bulk",
                    on_click=on_open_placement_bulk,
                    when="can_add",
                ),
            ),
            # task-01g: «📦 Разместить» - several subcategories at once (atomic batch)
            Row(
                SwitchTo(
                    Format("{btn_multi}"),
                    id="pl_multi",
                    state=CatalogSG.placement_subcategories,
                    on_click=on_open_placement_multiselect,
                    when="can_add",
                ),
            ),
            nav_menu_row(_back(CatalogSG.product_card, "pl_back")),
            state=CatalogSG.placements,
            parse_mode=ParseMode.HTML,
            getter=placements_getter,
        ),
        # task-01g: multiselect of subcategories (server pages, draft shared by pages)
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            Column(
                Multiselect(
                    Format("✅ {item[1]}"),
                    Format("⬜ {item[1]}"),
                    id="pl_sub",
                    item_id_getter=itemgetter(0),
                    items="items",
                )
            ),
            Row(
                Button(
                    Format("{btn_prev}"), id="pl_prev", on_click=on_placement_page, when="can_prev"
                ),
                Button(
                    Format("{btn_next}"), id="pl_next", on_click=on_placement_page, when="can_next"
                ),
            ),
            Row(
                Button(Format("{btn_all}"), id="pl_all", on_click=on_placement_select_all),
                Button(Format("{btn_none}"), id="pl_none", on_click=on_placement_select_none),
            ),
            Button(Format("{btn_confirm}"), id="pl_confirm", on_click=on_placement_confirm),
            nav_menu_row(_back(CatalogSG.placements, "pl_multi_back")),
            state=CatalogSG.placement_subcategories,
            parse_mode=ParseMode.HTML,
            getter=placement_subcategories_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("pick_item", on_placement_pick),
            wizard_nav_row(
                wizard_back_button(list_handler(CatalogSG.placements, _cleanup_create)),
                list_state=CatalogSG.placements,
                cleanup=_cleanup_create,
                show_list=False,
            ),
            state=CatalogSG.placement_pick,
            parse_mode=ParseMode.HTML,
            getter=placement_pick_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            Group(
                Button(
                    Format("{btn_prices}"),
                    id="plc_prices",
                    on_click=_open_price_currency(CatalogSG.placement_price_currency, "placement"),
                    when="can_edit",
                ),
                SwitchTo(
                    Format("{btn_description}"),
                    id="plc_desc",
                    state=CatalogSG.placement_description,
                    when="can_edit",
                ),
                SwitchTo(
                    Format("{btn_sort_order}"),
                    id="plc_sort",
                    state=CatalogSG.placement_sort_order,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_copy}"),
                    id="plc_copy",
                    on_click=on_open_copy,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_toggle}"),
                    id="plc_toggle",
                    on_click=on_placement_toggle,
                    when="can_edit",
                ),
                Button(
                    Format("{btn_delete}"),
                    id="plc_delete",
                    on_click=on_placement_delete,
                    when="can_edit",
                ),
                width=2,
            ),
            nav_menu_row(_back(CatalogSG.placements, "plc_back")),
            state=CatalogSG.placement_card,
            parse_mode=ParseMode.HTML,
            getter=placement_card_getter,
        ),
        # Placement override prices (fix-wave III, task 2): currency choice -> one price / «-».
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _currency_row(
                "plc_cur",
                lambda code: _choose_price_currency(
                    code, mode="placement", state=CatalogSG.placement_prices
                ),
                when="can_edit",
            ),
            nav_menu_row(_back(CatalogSG.placement_card, "plc_cur_back")),
            state=CatalogSG.placement_price_currency,
            parse_mode=ParseMode.HTML,
            getter=placement_price_currency_getter,
        ),
        _single_price_window(
            CatalogSG.placement_prices,
            "plp",
            nav_menu_row(_back(CatalogSG.placement_price_currency, "plp_back")),
            override=True,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            TextInput(
                id="plc_desc_input",
                type_factory=str,
                on_success=on_placement_description,
                on_error=_name_input,
            ),
            nav_menu_row(_back(CatalogSG.placement_card, "plc_desc_back")),
            state=CatalogSG.placement_description,
            parse_mode=ParseMode.HTML,
            getter=placement_description_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            TextInput(
                id="plc_sort_input",
                type_factory=str,
                on_success=on_placement_sort_order,
                on_error=_name_input,
            ),
            nav_menu_row(_back(CatalogSG.placement_card, "plc_sort_back")),
            state=CatalogSG.placement_sort_order,
            parse_mode=ParseMode.HTML,
            getter=placement_sort_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("copy_item", on_copy_toggle),
            Row(
                Button(
                    Format("{btn_copy_apply}"),
                    id="copy_apply",
                    on_click=on_copy_apply,
                    when="can_copy",
                ),
            ),
            wizard_nav_row(
                wizard_back(CatalogSG.placement_card),
                list_state=CatalogSG.placements,
                cleanup=_cleanup_create,
            ),
            state=CatalogSG.placement_copy,
            parse_mode=ParseMode.HTML,
            getter=placement_copy_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("bulk_item", on_bulk_toggle),
            Group(
                Button(
                    Format("{btn_bulk_activate}"),
                    id="bulk_on",
                    on_click=_bulk_active(True),
                    when="can_bulk",
                ),
                Button(
                    Format("{btn_bulk_deactivate}"),
                    id="bulk_off",
                    on_click=_bulk_active(False),
                    when="can_bulk",
                ),
                Button(
                    Format("{btn_prices}"),
                    id="bulk_prices",
                    on_click=_open_price_currency(CatalogSG.bulk_prices_currency, "bulk"),
                    when="can_bulk",
                ),
                width=2,
            ),
            nav_menu_row(_back(CatalogSG.products, "bulk_back")),
            state=CatalogSG.bulk,
            parse_mode=ParseMode.HTML,
            getter=bulk_getter,
        ),
        # Bulk prices (fix-wave III, task 2): currency choice -> one price.
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _ordered_currency_row(
                "bpc",
                lambda i: _choose_price_currency_at(i, mode="bulk", state=CatalogSG.bulk_prices),
                when="can_bulk",
            ),
            nav_menu_row(_back(CatalogSG.bulk, "bpc_back")),
            state=CatalogSG.bulk_prices_currency,
            parse_mode=ParseMode.HTML,
            getter=bulk_price_currency_getter,
        ),
        _single_price_window(
            CatalogSG.bulk_prices,
            "bp",
            nav_menu_row(_back(CatalogSG.bulk_prices_currency, "bp_back")),
            dash_clear=True,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("plbulk_item", on_placement_bulk_toggle),
            Group(
                Button(
                    Format("{btn_bulk_activate}"),
                    id="plbulk_on",
                    on_click=_placement_bulk_active(True),
                    when="can_bulk",
                ),
                Button(
                    Format("{btn_bulk_deactivate}"),
                    id="plbulk_off",
                    on_click=_placement_bulk_active(False),
                    when="can_bulk",
                ),
                Button(
                    Format("{btn_prices}"),
                    id="plbulk_prices",
                    on_click=_open_price_currency(
                        CatalogSG.placement_bulk_prices_currency, "bulk_placement"
                    ),
                    when="can_bulk",
                ),
                width=2,
            ),
            nav_menu_row(_back(CatalogSG.placements, "plbulk_back")),
            state=CatalogSG.placement_bulk,
            parse_mode=ParseMode.HTML,
            getter=placement_bulk_getter,
        ),
        # Bulk override prices (fix-wave III, task 2): currency choice -> one price.
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _currency_row(
                "pbpc",
                lambda code: _choose_price_currency(
                    code, mode="bulk_placement", state=CatalogSG.placement_bulk_prices
                ),
                when="can_bulk",
            ),
            nav_menu_row(_back(CatalogSG.placement_bulk, "pbpc_back")),
            state=CatalogSG.placement_bulk_prices_currency,
            parse_mode=ParseMode.HTML,
            getter=bulk_price_currency_getter,
        ),
        _single_price_window(
            CatalogSG.placement_bulk_prices,
            "pbp",
            nav_menu_row(_back(CatalogSG.placement_bulk_prices_currency, "pbp_back")),
            override=True,
        ),
        getter=shop_nav_getter,
    )


_log = structlog.get_logger(__name__)
