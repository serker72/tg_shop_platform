"""States of the catalog admin dialogs (task-05)."""

from __future__ import annotations

from aiogram.fsm.state import State, StatesGroup

__all__ = ["CatalogSG", "ItemsSG"]


class CatalogSG(StatesGroup):
    main = State()
    sections = State()
    section_form = State()
    section_card = State()
    categories = State()
    category_form = State()
    category_card = State()
    category_move = State()
    category_links = State()
    subcategories = State()
    subcategory_form = State()
    subcategory_card = State()
    #: task-01g: the card photo of a subcategory (Telegram photo or a direct URL).
    subcategory_media = State()
    #: task-01g: multiselect of subcategories for a new placement (atomic batch).
    placement_subcategories = State()
    products = State()
    #: task-01i: окно сортировки «↕️ Порядок» списка позиций - одно окно (строки с
    #: ⬆️/⬇️, ручная пагинация, черновик в dialog_data, один batch на «Сохранить»).
    products_sort = State()
    #: task-01b п.5: «🩺 Диагностика» каталога магазина (с карточки магазина).
    diagnostics = State()
    product_name = State()
    product_create_prices = State()
    product_card = State()
    #: task-01b п.5: «🩺 Проверить видимость» позиции (из карточки позиции).
    product_diagnostics = State()
    product_rename = State()
    product_description = State()
    product_prices = State()
    #: Currency choice before the one-price input (fix-wave III, task 2).
    product_price_currency = State()
    product_media = State()
    placements = State()
    placement_pick = State()
    placement_card = State()
    #: Currency choice before the one override price (fix-wave III, task 2).
    placement_price_currency = State()
    placement_prices = State()
    placement_description = State()
    placement_sort_order = State()
    placement_copy = State()
    placement_bulk = State()
    #: Currency choice before the one-price bulk override input (fix-wave III, task 2).
    placement_bulk_prices_currency = State()
    placement_bulk_prices = State()
    bulk = State()
    #: Currency choice before the one-price bulk input (fix-wave III, task 2).
    bulk_prices_currency = State()
    bulk_prices = State()
    # task 3: the windows of the soft-deleted records (restore, no permanent deletion)
    sections_deleted = State()
    categories_deleted = State()
    subcategories_deleted = State()
    products_deleted = State()


class ItemsSG(StatesGroup):
    list = State()
    upload = State()
    pending = State()
    card = State()
    description = State()
    #: task-01b: «Проданные» единицы позиции — только просмотр.
    sold = State()
