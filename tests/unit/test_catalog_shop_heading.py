"""Шапка выбранного магазина во всех окнах CatalogSG и ItemsSG."""

from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from tests.unit._master_bot_env import Env, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _open_catalog, _placement, _product, _row
from tests.unit.test_dialog_items import FakeItems, _env, _unit

pytestmark = pytest.mark.req("R-III.1")


class HeadingCatalog(FakeCatalog):
    def __init__(self, tenant_id: UUID) -> None:
        super().__init__(tenant_id)
        section = _row(tenant_id, name_i18n={"ru": "Книги"})
        self.sections[section.id] = section
        self.category = _row(tenant_id, section_id=section.id, name_i18n={"ru": "Проза"})
        for name in ("Романы", "Повести"):
            sub = _row(tenant_id, name_i18n={"ru": name})
            self.subcategories[sub.id] = sub
        self.product = _product(tenant_id, "Том 1")
        self.products[self.product.id] = self.product
        #: A product whose name needs HTML escaping and has no "Том 1" in it.
        self.escaped_product = _product(tenant_id, "Том <1> & Co")
        self.products[self.escaped_product.id] = self.escaped_product
        escaped_placement = _placement(
            tenant_id, self.escaped_product.id, next(iter(self.subcategories))
        )
        self.placements[escaped_placement.id] = escaped_placement
        placement = _placement(tenant_id, self.product.id, next(iter(self.subcategories)))
        self.placements[placement.id] = placement

    # task 3: the «Удалённые» windows read the tombstones (none in this scene)
    async def list_deleted_sections(self, actor: int, tenant_id: UUID) -> Any:
        return SimpleNamespace(rows=[], truncated=False)

    list_deleted_categories = list_deleted_sections
    list_deleted_subcategories = list_deleted_sections
    list_deleted_products = list_deleted_sections

    async def list_categories(
        self, actor: int, tenant_id: UUID, *, section_id: UUID | None = None
    ) -> SimpleNamespace:
        self._check(tenant_id)
        rows = [self.category] if section_id in (None, self.category.section_id) else []
        return SimpleNamespace(rows=rows, truncated=False)

    async def get_category(self, actor: int, tenant_id: UUID, category_id: UUID) -> SimpleNamespace:
        self._check(tenant_id)
        assert category_id == self.category.id
        return self.category

    async def category_subcategory_ids(
        self, actor: int, tenant_id: UUID, category_id: UUID
    ) -> list[UUID]:
        await self.get_category(actor, tenant_id, category_id)
        return []

    async def get_subcategory(
        self, actor: int, tenant_id: UUID, subcategory_id: UUID
    ) -> SimpleNamespace:
        self._check(tenant_id)
        return self._get(self.subcategories, subcategory_id, "subcategory_not_found")


@pytest.fixture
async def catalog_env() -> Env:
    tenant = _tenant("Лавка <А> & Б", "shop-1")
    catalog = HeadingCatalog(tenant.id)
    items = FakeItems(tenant.id)
    unit = _unit(tenant.id, catalog.product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_catalog(env, tenant)
    return env


@pytest.fixture
async def escaped_env() -> Env:
    """Shop with a product named so that the heading needs HTML escaping."""
    tenant = _tenant("Лавка <А> & Б", "shop-1")
    catalog = HeadingCatalog(tenant.id)
    catalog.products.pop(catalog.product.id)
    placement_ids = [
        p.id for p in catalog.placements.values() if p.product_id == catalog.product.id
    ]
    for pid in placement_ids:
        catalog.placements.pop(pid)
    items = FakeItems(tenant.id)
    unit = _unit(tenant.id, catalog.escaped_product.id)
    items.units[unit.id] = unit
    env = _env(tenant, catalog, items)
    await _open_catalog(env, tenant)
    return env


PRODUCT = ("Позиции", ".*Том 1.*")
PLACEMENTS = (*PRODUCT, "Размещения")
PLACEMENT = (*PLACEMENTS, ".*Романы.*")
BULK = "Массово"
ITEMS = (*PRODUCT, "Товары")
QUEUE = ("✅ Одобрения",)
CATEGORY = ("Категории", ".*Проза.*")
ADD = "➕ Добавить"
ROUTES = {
    "main": (),
    "sections": ("Разделы",),
    "section_form": ("Разделы", ADD),
    "section_card": ("Разделы", ".*Книги.*"),
    "categories": ("Категории",),
    "category_form": (*CATEGORY, "✏️ Имя"),
    "category_card": CATEGORY,
    "category_move": (*CATEGORY, "➡️ В раздел"),
    "category_links": (*CATEGORY, "🔗 Подкатегории"),
    "subcategories": ("Подкатегории",),
    "subcategory_form": ("Подкатегории", ADD),
    "subcategory_card": ("Подкатегории", ".*Романы.*"),
    "subcategory_media": ("Подкатегории", ".*Романы.*", "📷 Фото"),
    "products": ("Позиции",),
    "product_name": ("Позиции", ADD),
    "product_create_prices": ("Позиции", ADD, "Новый товар"),
    "product_card": PRODUCT,
    "product_diagnostics": (*PRODUCT, "🩺 Проверить видимость"),
    "product_rename": (*PRODUCT, "✏️ Имя"),
    "product_description": (*PRODUCT, "Описание"),
    "product_price_currency": (*PRODUCT, "Цены"),
    "product_prices": (*PRODUCT, "Цены", ".*RUB.*"),
    "product_media": (*PRODUCT, "🖼 Медиа"),
    "placements": PLACEMENTS,
    "placement_pick": (*PLACEMENTS, "➕ Разместить"),
    "placement_subcategories": (*PLACEMENTS, "📦 Разместить"),
    "placement_card": PLACEMENT,
    "placement_price_currency": (*PLACEMENT, "Цены"),
    "placement_prices": (*PLACEMENT, "Цены", ".*USD.*"),
    "placement_description": (*PLACEMENT, "Описание"),
    "placement_sort_order": (*PLACEMENT, "Порядок: 0"),
    "placement_copy": (*PLACEMENT, "📋 Копировать"),
    "placement_bulk": (*PLACEMENTS, BULK),
    "placement_bulk_prices_currency": (*PLACEMENTS, BULK, ".*Романы.*", "Цены выбранных"),
    "placement_bulk_prices": (*PLACEMENTS, BULK, ".*Романы.*", "Цены выбранных", ".*USD.*"),
    # task 3: the windows of the soft-deleted records (the shop heading stays)
    "sections_deleted": ("Разделы", "🗑 Удалённые"),
    "categories_deleted": ("Категории", "🗑 Удалённые"),
    "subcategories_deleted": ("Подкатегории", "🗑 Удалённые"),
    "products_deleted": ("Позиции", "🗑 Удалённые"),
    "bulk": ("Позиции", BULK),
    "bulk_prices_currency": ("Позиции", BULK, ".*Том 1.*", "Цены выбранных"),
    "bulk_prices": ("Позиции", BULK, ".*Том 1.*", "Цены выбранных", ".*USD.*"),
    "list": ITEMS,
    "upload": (*ITEMS, "➕ Загрузить"),
    "pending": QUEUE,
    "pending_card": (*QUEUE, ".*photo.*"),
    "card": (*ITEMS, ".*photo.*"),
    "description": (*ITEMS, ".*photo.*", "Описание"),
    # task-01b: the sort window and its item card; the view-only «Проданные» window
    "products_sort": ("Позиции", "↕️ Порядок"),
    "sold": (*ITEMS, ".*Проданные.*"),
}


@pytest.mark.parametrize("route", ROUTES.values(), ids=ROUTES.keys())
async def test_catalog_shop_heading(catalog_env: Env, route: tuple[str, ...]) -> None:
    for step in route:
        if step == "Новый товар":
            await catalog_env.send(step)
        else:
            await catalog_env.press(step, regex=step.startswith(".*"))
    catalog_env.assert_html_heading("<b>Магазин: Лавка &lt;А&gt; &amp; Б</b>")


#: Windows of ONE product / placement: right after the shop heading goes the product
#: context (the admin must see which product the prices / placements belong to).
PRODUCT_HEADING = "<b>Позиция: Том &lt;1&gt; &amp; Co</b>"
PRODUCT_ROUTES = (
    "product_card",
    "product_diagnostics",
    "product_rename",
    "product_description",
    "product_price_currency",
    "product_prices",
    "product_media",
    "placements",
    "placement_pick",
    "placement_card",
    "placement_price_currency",
    "placement_prices",
    "placement_description",
    "placement_sort_order",
    "placement_copy",
    "placement_bulk",
    "placement_bulk_prices_currency",
    "placement_bulk_prices",
    "list",
    "upload",
    "card",
    "description",
)
NO_PRODUCT_ROUTES = (
    "product_name",
    "product_create_prices",
    "bulk",
    "bulk_prices_currency",
    "bulk_prices",
)
#: Product button of the escaped product (instead of the "Том 1" one of ``ROUTES``).
_ESCAPED_PRODUCT = ".*& Co.*"


@pytest.mark.parametrize("route", PRODUCT_ROUTES)
async def test_product_windows_show_product_heading_after_shop_heading(
    escaped_env: Env, route: str
) -> None:
    route_steps = tuple(_ESCAPED_PRODUCT if step == ".*Том 1.*" else step for step in ROUTES[route])
    for step in route_steps:
        await escaped_env.press(step, regex=step.startswith(".*"))
    lines = escaped_env.text().split("\n")
    assert lines[0] == "<b>Магазин: Лавка &lt;А&gt; &amp; Б</b>"
    assert lines[1] == PRODUCT_HEADING  # directly after the shop heading, escaped


@pytest.mark.parametrize("route", NO_PRODUCT_ROUTES)
async def test_product_windows_without_product_context_have_no_product_heading(
    catalog_env: Env, route: str
) -> None:
    for step in ROUTES[route]:
        if step == "Новый товар":
            await catalog_env.send(step)
        else:
            await catalog_env.press(step, regex=step.startswith(".*"))
    assert "Позиция:" not in catalog_env.text()


# --- glossary: a catalog card is «Позиция», a stock unit is «Товар» ----------------------


async def test_product_card_heading_says_position(escaped_env: Env) -> None:
    """The product heading of a card window is ``Позиция: {name}`` (escaped)."""
    await escaped_env.press("Позиции")
    await escaped_env.press(_ESCAPED_PRODUCT, regex=True)
    assert escaped_env.text().split("\n")[1] == "<b>Позиция: Том &lt;1&gt; &amp; Co</b>"


async def test_product_card_items_button_says_goods_with_same_callback_id(
    catalog_env: Env,
) -> None:
    """The unit-list button of the card is «Товары»; its callback id stays ``pc_items``."""
    await catalog_env.press("Позиции")
    await catalog_env.press(".*Том 1.*", regex=True)
    assert "Товары" in catalog_env.buttons()
    assert "Единицы" not in catalog_env.buttons()
    assert "pc_items" in catalog_env._data("pc_items")
