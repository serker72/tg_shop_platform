"""Шапка выбранного магазина во всех окнах CatalogSG и ItemsSG."""

from types import SimpleNamespace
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
        placement = _placement(tenant_id, self.product.id, next(iter(self.subcategories)))
        self.placements[placement.id] = placement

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


PRODUCT = ("Товары", ".*Том 1.*")
PLACEMENTS = (*PRODUCT, "Размещения")
PLACEMENT = (*PLACEMENTS, ".*Романы.*")
BULK = "Массовое редактирование"
ITEMS = (*PRODUCT, "Единицы")
QUEUE = ("Очередь одобрения",)
CATEGORY = ("Категории", ".*Проза.*")
ADD = "➕ Добавить"
ROUTES = {
    "main": (),
    "sections": ("Разделы",),
    "section_form": ("Разделы", ADD),
    "section_card": ("Разделы", ".*Книги.*"),
    "categories": ("Категории",),
    "category_form": (*CATEGORY, "Переименовать"),
    "category_card": CATEGORY,
    "category_move": (*CATEGORY, "Перенести в раздел"),
    "category_links": (*CATEGORY, "Подкатегории (M2M)"),
    "subcategories": ("Подкатегории",),
    "subcategory_form": ("Подкатегории", ADD),
    "subcategory_card": ("Подкатегории", ".*Романы.*"),
    "products": ("Товары",),
    "product_name": ("Товары", ADD),
    "product_create_prices": ("Товары", ADD, "Новый товар"),
    "product_card": PRODUCT,
    "product_rename": (*PRODUCT, "Переименовать"),
    "product_description": (*PRODUCT, "Описание"),
    "product_price_currency": (*PRODUCT, "Цены"),
    "product_prices": (*PRODUCT, "Цены", ".*RUB.*"),
    "product_media": (*PRODUCT, "Медиа карточки"),
    "placements": PLACEMENTS,
    "placement_pick": (*PLACEMENTS, "➕ Разместить"),
    "placement_card": PLACEMENT,
    "placement_price_currency": (*PLACEMENT, "Цены (override)"),
    "placement_prices": (*PLACEMENT, "Цены (override)", ".*USD.*"),
    "placement_description": (*PLACEMENT, "Описание (override)"),
    "placement_sort_order": (*PLACEMENT, "Порядок: 0"),
    "placement_copy": (*PLACEMENT, "Копировать в подкатегории"),
    "placement_bulk": (*PLACEMENTS, BULK),
    "placement_bulk_prices_currency": (*PLACEMENTS, BULK, ".*Романы.*", "Цены выбранных"),
    "placement_bulk_prices": (*PLACEMENTS, BULK, ".*Романы.*", "Цены выбранных", ".*USD.*"),
    "bulk": ("Товары", BULK),
    "bulk_prices_currency": ("Товары", BULK, ".*Том 1.*", "Цены выбранных"),
    "bulk_prices": ("Товары", BULK, ".*Том 1.*", "Цены выбранных", ".*USD.*"),
    "list": ITEMS,
    "upload": (*ITEMS, "➕ Загрузить"),
    "pending": QUEUE,
    "pending_card": (*QUEUE, ".*photo.*"),
    "card": (*ITEMS, ".*photo.*"),
    "description": (*ITEMS, ".*photo.*", "Описание"),
}


@pytest.mark.parametrize("route", ROUTES.values(), ids=ROUTES.keys())
async def test_catalog_shop_heading(catalog_env: Env, route: tuple[str, ...]) -> None:
    for step in route:
        if step == "Новый товар":
            await catalog_env.send(step)
        else:
            await catalog_env.press(step, regex=step.startswith(".*"))
    catalog_env.assert_html_heading("<b>Магазин: Лавка &lt;А&gt; &amp; Б</b>")
