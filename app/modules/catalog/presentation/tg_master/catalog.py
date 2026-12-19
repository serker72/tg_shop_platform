"""Catalog admin dialogs of the Master Bot (task-05, R-III.1 / R-III.4).

Opened from the shop card (the "Bots"/"Mailings" pattern): ``decide(products.view,
tenant_id)`` -> ``manager.start(CatalogSG.main, data={"tenant_id": ...})``. Every
getter/handler re-checks read access on the server through ``load_tenant`` and the
service (``when`` is cosmetics only, a forged callback still reaches hidden buttons).
Lists use the unified pager (``PagerScrollingGroup`` + ``Select``); item ids are short
UUID hexes (callback_data <= 64 bytes). Localized texts are read with ``get_localized``
in the shop default language; writes go to that key only (service).
"""

from __future__ import annotations

from contextlib import suppress
from decimal import Decimal
from html import escape
from io import BytesIO
from operator import itemgetter
from typing import Any, cast
from uuid import UUID

import structlog
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, ContentType, Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import MessageInput, TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Column, Row, Select, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _
from app.modules.catalog.presentation.tg_master.states import CatalogSG, ItemsSG
from app.modules.catalog.service import (
    NAME_MAX_CHARS,
    PLACEMENT_SORT_ORDER_MAX,
    CatalogService,
    PlacementCopyResult,
    parse_price,
)
from app.modules.iam.presentation.tg_master.common import load_tenant, parse_uuid
from app.shared_kernel.domain.exceptions import DomainError, ValidationError
from app.shared_kernel.domain.localization import get_localized
from app.shared_kernel.presentation.pager import PagerScrollingGroup
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    compose,
    compose_heading,
    error_text,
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
    nav_texts_getter,
    nav_wizard_texts,
    wizard_back,
    wizard_back_button,
    wizard_nav_row,
)

PAGE_HEIGHT = 8
PHOTO_MAX_BYTES = 10 * 1024 * 1024


def _tenant(manager: DialogManager) -> UUID:
    data = manager.start_data
    parsed = parse_uuid(data.get("tenant_id") if isinstance(data, dict) else None)
    if parsed is None:
        raise DomainError("Tenant not found", code="tenant_not_found")
    return parsed


async def _service(manager: DialogManager) -> CatalogService:
    if await load_tenant(manager, _tenant(manager)) is None:
        raise DomainError("Tenant not found", code="tenant_not_found")
    return await resolve(manager, CatalogService)


def _error_messages() -> dict[str, str]:
    return {
        "tenant_not_found": _("Магазин не найден."),
        "tenant_inactive": _("Магазин доступен только для просмотра."),
        "permission_denied": _("Нет доступа."),
        "section_not_found": _("Раздел не найден."),
        "category_not_found": _("Категория не найдена."),
        "subcategory_not_found": _("Подкатегория не найдена."),
        "product_not_found": _("Товар не найден."),
        "placement_not_found": _("Размещение не найдено."),
        "section_not_empty": _("В разделе есть категории — сначала перенесите или удалите их."),
        "subcategory_in_use": _("Подкатегория используется размещениями."),
        "placement_exists": _("Товар уже размещён в этой подкатегории."),
        "nothing_selected": _("Ничего не выбрано."),
        "invalid_name": _("Название должно содержать от 1 до 128 символов."),
        "invalid_price": _("Некорректные цены: нужно три числа (RUB USD EUR) через пробел."),
        "invalid_sort_order": _("Некорректный порядок: целое число от 0 до 1000000."),
        "invalid_description": _("Описание слишком длинное."),
        "invalid_placement_description": _("Описание слишком длинное (до 1024 символов)."),
        "catalog_save_failed": _("Не удалось сохранить, повторите попытку."),
        "tenant_mismatch": _("Нет доступа."),
        "entity_not_found": _("Элемент не найден."),
        "media_required": _("Единица должна содержать медиа (фото или видео)."),
        "invalid_media": _("Неподдерживаемый тип медиа."),
        "item_sold": _("Проданная единица неизменяема."),
        "item_not_found": _("Единица не найдена."),
        "media_too_large": _("Файл слишком большой (до 10 МБ)."),
        "item_not_available": _("Архивировать можно только доступную единицу."),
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
        "can_edit": False,
        "can_bulk": False,
        "can_copy": False,
        "btn_rename": _("Переименовать"),
        "btn_categories": _("Категории раздела"),
        "btn_move": _("Перенести в раздел"),
        "btn_links": _("Подкатегории (M2M)"),
        "btn_add": _("➕ Добавить"),
        "btn_prices": _("Цены"),
        "btn_description": _("Описание"),
        "btn_sort_order": _("Порядок: {order}").format(order="—"),
        "btn_copy": _("Копировать в подкатегории"),
        "btn_toggle": _("Активность: вкл/выкл"),
        "btn_unlimited": _("♾ Бесконечный: вкл/выкл"),
        "btn_media": _("Медиа карточки"),
        "btn_placements": _("Размещения"),
        "btn_bulk": _("Массовое редактирование"),
        "btn_copy_apply": _("📋 Копировать"),
        "btn_bulk_activate": _("Активировать выбранные"),
        "btn_bulk_deactivate": _("Деактивировать выбранные"),
        "btn_items": _("Единицы"),
        "btn_pending": _("Очередь одобрения"),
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


async def _name_input(message: Message, widget: Any, manager: DialogManager, error: Any) -> None:
    await notice_and_alert(manager, _("Некорректное значение, попробуйте ещё раз."))


def _price_factory(text: str) -> str:
    try:
        return str(parse_price(text))
    except ValidationError:
        raise ValueError("invalid price") from None


def _prices_factory(text: str) -> dict[str, str]:
    tokens = text.split()
    if len(tokens) != 3:
        raise ValueError("three prices expected")
    return {
        field: _price_factory(token)
        for field, token in zip(("rub", "usd", "eur"), tokens, strict=True)
    }


def _override_prices_factory(text: str) -> dict[str, str]:
    tokens = text.split()
    if len(tokens) != 3:
        raise ValueError("three prices expected")
    return {
        field: ("" if part == "-" else _price_factory(part))
        for field, part in zip(("rub", "usd", "eur"), tokens, strict=True)
    }


# --- main ----------------------------------------------------------------------------------


async def main_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    # Root navigation drops the section context: "Категории" from the main menu must
    # show/create across all sections, not a stale one (review M6).
    manager.dialog_data.pop("section_id", None)
    try:
        await _service(manager)
    except DomainError:
        return _denied(manager, can_sections=False)
    return {
        "text": compose_heading(manager, _("Каталог магазина")),
        "can_sections": True,
        "btn_sections": _("Разделы"),
        "btn_categories": _("Категории"),
        "btn_subcategories": _("Подкатегории"),
        "btn_products": _("Товары"),
        "btn_pending": _("Очередь одобрения"),
        **nav_texts(),
    }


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
        "items": [(s.id.hex, short(get_localized(s.name_i18n, lang, lang))) for s in rows],
        "can_add": True,
        "btn_add": _("➕ Добавить"),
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
        "btn_rename": _("Переименовать"),
        "btn_categories": _("Категории раздела"),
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
        "text": compose(
            dialog_manager,
            _("Введите название раздела") if not editing else _("Новое название раздела"),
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
        "items": [(c.id.hex, short(get_localized(c.name_i18n, lang, lang))) for c in rows],
        "can_add": section_id is not None,
        "btn_add": _("➕ Добавить"),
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
        "text": compose(
            dialog_manager,
            _("Введите название категории") if not editing else _("Новое название категории"),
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
        "btn_rename": _("Переименовать"),
        "btn_move": _("Перенести в раздел"),
        "btn_links": _("Подкатегории (M2M)"),
        "can_edit": True,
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


async def category_move_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        page = await service.list_sections(actor_id(manager), tenant_id)
        rows = page.rows
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager)
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    return {
        "text": compose_heading(manager, _("Выберите раздел"), *extra),
        "items": [(s.id.hex, short(get_localized(s.name_i18n, lang, lang))) for s in rows],
        **nav_texts(),
    }


async def on_category_move(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        category_id = _need_id(manager, "category_id")
        section_id = _item_uuid(item)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.move_category(actor, tenant_id, category_id, section_id=section_id),
    )
    if outcome.ok:
        await manager.switch_to(CatalogSG.category_card)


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
        "items": [(sc.id.hex, short(get_localized(sc.name_i18n, lang, lang))) for sc in rows],
        "can_add": True,
        "btn_add": _("➕ Добавить"),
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
        "text": compose(
            dialog_manager,
            _("Введите название подкатегории") if not editing else _("Новое название подкатегории"),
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
        "btn_rename": _("Переименовать"),
        "can_edit": True,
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
            manager, _("Товары"), *extra, *(() if rows else (_("Товаров пока нет."),))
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
        "btn_bulk": _("Массовое редактирование"),
        **nav_texts(),
    }


async def on_product_item(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        service = await _service(manager)
        product = await service.get_product(actor_id(manager), _tenant(manager), _item_uuid(item))
    except DomainError:
        await notice_and_alert(manager, _("Товар не найден."))
        return
    manager.dialog_data["product_id"] = product.id.hex
    await manager.switch_to(CatalogSG.product_card)


async def product_name_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    return {
        "text": compose(dialog_manager, _("Введите название товара")),
        **nav_texts(),
        **nav_wizard_texts(),
    }


async def on_product_name(message: Message, widget: Any, manager: DialogManager, data: str) -> None:
    if not data.strip() or len(data.strip()) > NAME_MAX_CHARS:
        await notice_and_alert(manager, _("Название должно содержать от 1 до 128 символов."))
        return
    manager.dialog_data["new_name"] = data.strip()
    manager.dialog_data["price_mode"] = "create"
    manager.dialog_data["prices"] = {}
    await manager.switch_to(CatalogSG.product_create_prices)


async def product_card_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        product = await service.get_product(
            actor_id(manager), tenant_id, _need_id(manager, "product_id")
        )
        lang = await service.shop_language(actor_id(manager), tenant_id)
    except DomainError:
        return _denied(manager, can_edit=False)
    lines = [
        _("Цены: {rub} RUB / {usd} USD / {eur} EUR").format(
            rub=product.price_rub, usd=product.price_usd, eur=product.price_eur
        ),
        _("Бесконечный: {flag}").format(flag=_("да") if product.is_unlimited else _("нет")),
        _("Активен: {flag}").format(flag=_("да") if product.is_active else _("нет")),
        _("Медиа карточки: {flag}").format(flag=_("есть") if product.media else _("нет")),
    ]
    description = get_localized(product.description_i18n, lang, lang)
    if description:
        lines.append(_("Описание: {text}").format(text=short(description, 200)))
    name = get_localized(product.name_i18n, lang, lang)
    return {
        "text": compose_heading(manager, _("Товар: {name}").format(name=name), *lines),
        "can_edit": True,
        "btn_rename": _("Переименовать"),
        "btn_description": _("Описание"),
        "btn_prices": _("Цены"),
        "btn_media": _("Медиа карточки"),
        "btn_unlimited": _("♾ Бесконечный: вкл/выкл"),
        "btn_placements": _("Размещения"),
        "btn_items": _("Единицы"),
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


async def _drop_late_media(message: Message, widget: Any, manager: DialogManager) -> None:
    """Media hygiene: late album items arrive after the input window was left."""
    with suppress(TelegramAPIError):
        await message.delete()


async def product_media_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    return {"text": compose(dialog_manager, _("Отправьте фото карточки товара")), **nav_texts()}


async def description_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    return {"text": compose(dialog_manager, _("Введите описание")), **nav_texts()}


# --- prices (create / edit / bulk / placement override) -------------------------------------


def _open_prices(mode: str, state: Any) -> Any:
    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        manager.dialog_data["price_mode"] = mode
        manager.dialog_data["prices"] = {}
        await manager.switch_to(state)

    return handler


async def prices_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    mode = str(manager.dialog_data.get("price_mode", "edit"))
    entered = manager.dialog_data.get("prices", {})
    prompt = (
        _("Введите три цены через пробел (RUB USD EUR); «-» — сброс к базовой цене.")
        if mode in ("placement", "bulk_placement")
        else _("Введите три цены через пробел: RUB USD EUR.")
    )
    lines = [prompt]
    for field, label in (("rub", "RUB"), ("usd", "USD"), ("eur", "EUR")):
        lines.append(f"{label}: {entered.get(field) or '—'}")
    return {"text": compose(manager, *lines), **nav_texts(), **nav_wizard_texts()}


async def _price_error(message: Message, widget: Any, manager: DialogManager, error: Any) -> None:
    await notice_and_alert(
        manager, _("Некорректные цены: нужно три числа (RUB USD EUR) через пробел.")
    )


async def _prices_entered(
    message: Message, widget: Any, manager: DialogManager, data: dict[str, str]
) -> None:
    manager.dialog_data["prices"] = data
    await _apply_prices(manager)


async def _apply_prices(manager: DialogManager) -> None:
    try:
        await _apply_prices_inner(manager)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))


async def _apply_prices_inner(manager: DialogManager) -> None:
    mode = str(manager.dialog_data.get("price_mode", "edit"))
    entered = dict(manager.dialog_data.get("prices", {}))
    tenant_id = _tenant(manager)
    actor = actor_id(manager)
    if mode == "placement":
        placement_id = _need_id(manager, "placement_id")
        values = {
            field: (Decimal(entered[field]) if entered.get(field) else None)
            for field in ("rub", "usd", "eur")
        }
        placement_outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.update_placement(
                actor,
                tenant_id,
                placement_id,
                price_rub=values["rub"],
                price_usd=values["usd"],
                price_eur=values["eur"],
                clear_price_rub=not entered.get("rub"),
                clear_price_usd=not entered.get("usd"),
                clear_price_eur=not entered.get("eur"),
            ),
        )
        if placement_outcome.ok:
            await manager.switch_to(CatalogSG.placement_card)
        return
    if mode == "bulk_placement":
        ids = _hex_ids(manager.dialog_data.get("placement_bulk_ids", []))
        values = {
            field: (Decimal(entered[field]) if entered.get(field) else None)
            for field in ("rub", "usd", "eur")
        }
        bulk_pl_outcome = await mutate(
            manager,
            CatalogService,
            lambda s: s.bulk_set_placement_prices(
                actor,
                tenant_id,
                ids,
                price_rub=values["rub"],
                price_usd=values["usd"],
                price_eur=values["eur"],
            ),
        )
        if bulk_pl_outcome.ok:
            manager.dialog_data["placement_bulk_ids"] = []
            await manager.switch_to(CatalogSG.placement_bulk)
        return
    if any(field not in entered for field in ("rub", "usd", "eur")):
        await notice_and_alert(manager, _("Введите все три цены (RUB, USD, EUR)."))
        return
    rub, usd, eur = (Decimal(entered[field]) for field in ("rub", "usd", "eur"))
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
    if mode == "bulk":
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
    product_id = _need_id(manager, "product_id")
    edit_outcome = await mutate(
        manager,
        CatalogService,
        lambda s: s.set_product_prices(
            actor, tenant_id, product_id, price_rub=rub, price_usd=usd, price_eur=eur
        ),
    )
    if edit_outcome.ok:
        await manager.switch_to(CatalogSG.product_card)


async def _cleanup_create(manager: DialogManager) -> None:
    """Drop catalog create-wizard drafts (navigation ids are kept)."""
    for key in (
        "new_name",
        "price_mode",
        "prices",
        "copy_ids",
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


def _prices_window(state: Any, prefix: str, back_widget: Any) -> Window:
    return Window(
        Format("{text}"),
        TextInput(
            id=f"{prefix}_vals",
            type_factory=_prices_factory,
            on_success=_prices_entered,
            on_error=_price_error,
        ),
        back_widget,
        state=state,
        getter=prices_getter,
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
    items = []
    for p in rows:
        override = any(
            getattr(p, f"price_override_{c}") is not None for c in ("rub", "usd", "eur")
        ) or bool(p.description_override_i18n)
        name = short(names.get(p.subcategory_id, "?"))
        items.append((p.id.hex, f"{_mark(p.is_active)}{'✏️' if override else ''} {name}"))
    return {
        "text": compose_heading(
            manager, _("Размещения товара"), *extra, *(() if rows else (_("Размещений пока нет."),))
        ),
        "items": items,
        "can_add": True,
        "btn_add": _("➕ Разместить"),
        "btn_bulk": _("Массовое редактирование"),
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
        "btn_prices": _("Цены (override)"),
        "btn_description": _("Описание (override)"),
        "btn_sort_order": _("Порядок: {order}").format(order=placement.sort_order),
        "btn_copy": _("Копировать в подкатегории"),
        "btn_toggle": _("Активность: вкл/выкл"),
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
        "text": compose(
            dialog_manager,
            _("Введите описание размещения («-» или пусто — сброс к описанию товара)."),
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
        "text": compose(
            dialog_manager,
            _("Порядок сортировки размещения"),
            _("Введите целое число от 0 до 1000000 (меньше — выше в списке):"),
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
        lines = [_("Ничего не скопировано: выбранные подкатегории уже содержат товар.")]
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
            _("Массовое редактирование: отметьте товары"),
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
        "btn_bulk_activate": _("Активировать выбранные"),
        "btn_bulk_deactivate": _("Деактивировать выбранные"),
        "btn_prices": _("Цены выбранных"),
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
        "btn_bulk_activate": _("Активировать выбранные"),
        "btn_bulk_deactivate": _("Деактивировать выбранные"),
        "btn_prices": _("Цены выбранных"),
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


# --- dialog assembly -----------------------------------------------------------------------


def catalog_dialog() -> Dialog:
    return Dialog(
        Window(
            Format("{text}"),
            Column(
                SwitchTo(
                    Format("{btn_sections}"),
                    id="cat_sections",
                    state=CatalogSG.sections,
                    when="can_sections",
                ),
                SwitchTo(
                    Format("{btn_categories}"),
                    id="cat_categories",
                    state=CatalogSG.categories,
                    when="can_sections",
                ),
                SwitchTo(
                    Format("{btn_subcategories}"),
                    id="cat_subcategories",
                    state=CatalogSG.subcategories,
                    when="can_sections",
                ),
                SwitchTo(
                    Format("{btn_products}"),
                    id="cat_products",
                    state=CatalogSG.products,
                    when="can_sections",
                ),
                Button(
                    Format("{btn_pending}"),
                    id="cat_pending",
                    on_click=on_open_pending,
                    when="can_sections",
                ),
            ),
            nav_menu_row(Cancel(Format("{btn_back}"), id="cat_back")),
            state=CatalogSG.main,
            parse_mode=ParseMode.HTML,
            getter=main_getter,
        ),
        Window(
            Format("{text}"),
            _list_widget("sec_item", on_section_item),
            Row(
                Button(Format("{btn_add}"), id="sec_add", on_click=on_section_add, when="can_add"),
            ),
            nav_menu_row(_back(CatalogSG.main, "sec_back")),
            state=CatalogSG.sections,
            parse_mode=ParseMode.HTML,
            getter=sections_getter,
        ),
        Window(
            Format("{text}"),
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
            getter=section_form_getter,
        ),
        Window(
            Format("{text}"),
            Column(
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
            Format("{text}"),
            _list_widget("cat_item", on_category_item),
            Row(
                Button(Format("{btn_add}"), id="cat_add", on_click=on_category_add, when="can_add"),
            ),
            nav_menu_row(_back(CatalogSG.main, "cat_back_list")),
            state=CatalogSG.categories,
            parse_mode=ParseMode.HTML,
            getter=categories_getter,
        ),
        Window(
            Format("{text}"),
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
            getter=category_form_getter,
        ),
        Window(
            Format("{text}"),
            Column(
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
                    when="can_edit",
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
            ),
            nav_menu_row(_back(CatalogSG.categories, "cat_card_back")),
            state=CatalogSG.category_card,
            parse_mode=ParseMode.HTML,
            getter=category_card_getter,
        ),
        Window(
            Format("{text}"),
            _list_widget("move_item", on_category_move),
            nav_menu_row(_back(CatalogSG.category_card, "move_back")),
            state=CatalogSG.category_move,
            parse_mode=ParseMode.HTML,
            getter=category_move_getter,
        ),
        Window(
            Format("{text}"),
            _list_widget("link_item", on_category_link),
            nav_menu_row(_back(CatalogSG.category_card, "links_back")),
            state=CatalogSG.category_links,
            parse_mode=ParseMode.HTML,
            getter=category_links_getter,
        ),
        Window(
            Format("{text}"),
            _list_widget("sub_item", on_subcategory_item),
            Row(
                Button(
                    Format("{btn_add}"), id="sub_add", on_click=on_subcategory_add, when="can_add"
                ),
            ),
            nav_menu_row(_back(CatalogSG.main, "sub_back")),
            state=CatalogSG.subcategories,
            parse_mode=ParseMode.HTML,
            getter=subcategories_getter,
        ),
        Window(
            Format("{text}"),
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
            getter=subcategory_form_getter,
        ),
        Window(
            Format("{text}"),
            Column(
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
            ),
            nav_menu_row(_back(CatalogSG.subcategories, "sub_card_back")),
            state=CatalogSG.subcategory_card,
            parse_mode=ParseMode.HTML,
            getter=subcategory_card_getter,
        ),
        Window(
            Format("{text}"),
            _list_widget("prod_item", on_product_item),
            Row(
                Button(
                    Format("{btn_add}"),
                    id="prod_add",
                    on_click=_open_prices("create", CatalogSG.product_name),
                    when="can_add",
                ),
                Button(Format("{btn_bulk}"), id="prod_bulk", on_click=on_open_bulk, when="can_add"),
            ),
            nav_menu_row(_back(CatalogSG.main, "prod_back")),
            state=CatalogSG.products,
            parse_mode=ParseMode.HTML,
            getter=products_getter,
        ),
        Window(
            Format("{text}"),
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
            getter=product_name_getter,
        ),
        _prices_window(
            CatalogSG.product_create_prices,
            "cp",
            wizard_nav_row(
                wizard_back(CatalogSG.product_name),
                list_state=CatalogSG.products,
                cleanup=_cleanup_create,
            ),
        ),
        Window(
            Format("{text}"),
            Column(
                SwitchTo(
                    Format("{btn_rename}"),
                    id="pc_rename",
                    state=CatalogSG.product_rename,
                    when="can_edit",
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
                    on_click=_open_prices("edit", CatalogSG.product_prices),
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
            Format("{text}"),
            TextInput(
                id="pc_new_name",
                type_factory=str,
                on_success=on_product_rename,
                on_error=_name_input,
            ),
            nav_menu_row(_back(CatalogSG.product_card, "pc_rename_back")),
            state=CatalogSG.product_rename,
            getter=product_name_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(
                id="pc_desc_input",
                type_factory=str,
                on_success=on_product_description,
                on_error=_name_input,
            ),
            nav_menu_row(_back(CatalogSG.product_card, "pc_desc_back")),
            state=CatalogSG.product_description,
            getter=description_getter,
        ),
        _prices_window(
            CatalogSG.product_prices, "pp", nav_menu_row(_back(CatalogSG.product_card, "pp_back"))
        ),
        Window(
            Format("{text}"),
            MessageInput(on_product_media, content_types=ContentType.PHOTO),
            nav_menu_row(_back(CatalogSG.product_card, "media_back")),
            state=CatalogSG.product_media,
            getter=product_media_getter,
        ),
        Window(
            Format("{text}"),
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
            nav_menu_row(_back(CatalogSG.product_card, "pl_back")),
            state=CatalogSG.placements,
            parse_mode=ParseMode.HTML,
            getter=placements_getter,
        ),
        Window(
            Format("{text}"),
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
            Format("{text}"),
            Column(
                Button(
                    Format("{btn_prices}"),
                    id="plc_prices",
                    on_click=_open_prices("placement", CatalogSG.placement_prices),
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
            ),
            nav_menu_row(_back(CatalogSG.placements, "plc_back")),
            state=CatalogSG.placement_card,
            parse_mode=ParseMode.HTML,
            getter=placement_card_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(
                id="po_vals",
                type_factory=_override_prices_factory,
                on_success=_prices_entered,
                on_error=_price_error,
            ),
            nav_menu_row(_back(CatalogSG.placement_card, "po_back")),
            state=CatalogSG.placement_prices,
            getter=prices_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(
                id="plc_desc_input",
                type_factory=str,
                on_success=on_placement_description,
                on_error=_name_input,
            ),
            nav_menu_row(_back(CatalogSG.placement_card, "plc_desc_back")),
            state=CatalogSG.placement_description,
            getter=placement_description_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(
                id="plc_sort_input",
                type_factory=str,
                on_success=on_placement_sort_order,
                on_error=_name_input,
            ),
            nav_menu_row(_back(CatalogSG.placement_card, "plc_sort_back")),
            state=CatalogSG.placement_sort_order,
            getter=placement_sort_getter,
        ),
        Window(
            Format("{text}"),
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
            Format("{text}"),
            _list_widget("bulk_item", on_bulk_toggle),
            Column(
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
                    on_click=_open_prices("bulk", CatalogSG.bulk_prices),
                    when="can_bulk",
                ),
            ),
            nav_menu_row(_back(CatalogSG.products, "bulk_back")),
            state=CatalogSG.bulk,
            parse_mode=ParseMode.HTML,
            getter=bulk_getter,
        ),
        _prices_window(CatalogSG.bulk_prices, "bp", nav_menu_row(_back(CatalogSG.bulk, "bp_back"))),
        Window(
            Format("{text}"),
            _list_widget("plbulk_item", on_placement_bulk_toggle),
            Column(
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
                    on_click=_open_prices("bulk_placement", CatalogSG.placement_bulk_prices),
                    when="can_bulk",
                ),
            ),
            nav_menu_row(_back(CatalogSG.placements, "plbulk_back")),
            state=CatalogSG.placement_bulk,
            parse_mode=ParseMode.HTML,
            getter=placement_bulk_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(
                id="pb_vals",
                type_factory=_override_prices_factory,
                on_success=_prices_entered,
                on_error=_price_error,
            ),
            nav_menu_row(_back(CatalogSG.placement_bulk, "pb_back")),
            state=CatalogSG.placement_bulk_prices,
            getter=prices_getter,
        ),
        getter=nav_texts_getter,
    )


_log = structlog.get_logger(__name__)
