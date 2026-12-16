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
    products = State()
    product_name = State()
    product_create_prices = State()
    product_card = State()
    product_rename = State()
    product_description = State()
    product_prices = State()
    product_media = State()
    placements = State()
    placement_pick = State()
    placement_card = State()
    placement_prices = State()
    placement_description = State()
    placement_sort_order = State()
    placement_copy = State()
    placement_bulk = State()
    placement_bulk_prices = State()
    bulk = State()
    bulk_prices = State()


class ItemsSG(StatesGroup):
    list = State()
    upload = State()
    pending = State()
    card = State()
    description = State()
