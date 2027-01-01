"""Диагностика каталога Master Bot (task-01b п.5): оба экрана «🩺» и реальный сервис."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.core.i18n import DEFAULT_LOCALE
from app.entrypoints.master_bot.middlewares import SNAPSHOT_KEY
from app.modules.catalog.models import Product
from app.modules.catalog.presentation.tg_master import catalog as catalog_ui
from app.modules.catalog.presentation.tg_master.states import CatalogSG
from app.modules.catalog.service_diagnostics import (
    ISSUE_INACTIVE,
    ISSUE_NO_AVAILABLE,
    ISSUE_NO_PLACEMENT,
    ISSUE_NO_PRICE,
    ISSUE_SHOP_CLOSED,
    CatalogDiagnosticsService,
    ProductDiagnostic,
    ShopDiagnostics,
    _base_price_column,
    _placement_predicate,
    _price_predicate,
    _visible_predicate,
)
from app.modules.iam.permissions import PRODUCTS_VIEW
from app.shared_kernel.domain.exceptions import (
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from app.shared_kernel.presentation.tg.pagination import clamp_page, page_slice, total_pages
from app.shared_kernel.presentation.tg_master.common import CONTAINER_NAME
from tests.unit._master_bot_env import Env, FakeContainer, _tenant
from tests.unit.test_dialog_catalog import FakeCatalog, _open_catalog, _product, _snapshot

pytestmark = pytest.mark.req("R-III.1")


def _diag(
    product_id: UUID,
    name: str = "Позиция",
    *,
    sort_order: int = 0,
    is_active: bool = True,
    shop_open: bool = True,
    has_price: bool = True,
    has_placement: bool = True,
    has_available: bool = True,
    storefront_visible: bool | None = None,
) -> ProductDiagnostic:
    visible = (
        storefront_visible
        if storefront_visible is not None
        else (shop_open and is_active and has_price and has_placement and has_available)
    )
    return ProductDiagnostic(
        product_id=product_id,
        name=name,
        sort_order=sort_order,
        is_active=is_active,
        shop_open=shop_open,
        has_price=has_price,
        has_placement=has_placement,
        has_available=has_available,
        storefront_visible=visible,
    )


class FakeDiagnostics:
    def __init__(self, shop_open: bool = True, products: list[ProductDiagnostic] | None = None):
        self.shop = ShopDiagnostics(shop_open=shop_open, products=tuple(products or []))
        self.denied = False
        self.error: Exception | None = None

    async def shop_diagnostics(
        self,
        actor: int,
        tenant_id: UUID,
        *,
        page: int = 0,
        page_size: int = 8,
    ) -> ShopDiagnostics:
        if self.error is not None:
            raise self.error
        if self.denied:
            raise PermissionDeniedError()
        problems = self.shop.problems
        total = len(problems)
        page_no = clamp_page(page, total_pages(total, page_size))
        return ShopDiagnostics(
            shop_open=self.shop.shop_open,
            products=tuple(page_slice(problems, page_no, page_size)),
            total_problems=total,
            no_price_count=sum(1 for p in problems if not p.has_price),
            no_placement_count=sum(1 for p in problems if not p.has_placement),
            no_available_count=sum(1 for p in problems if not p.has_available),
            page=page_no,
            page_size=page_size,
        )

    async def product_visibility(
        self, actor: int, tenant_id: UUID, product_id: UUID
    ) -> ProductDiagnostic:
        if self.error is not None:
            raise self.error
        if self.denied:
            raise PermissionDeniedError()
        for product in self.shop.products:
            if product.product_id == product_id:
                return product
        raise EntityNotFoundError("Product not found", code="product_not_found")


def _env(
    tenant: SimpleNamespace,
    diagnostics: FakeDiagnostics,
    *,
    with_catalog: bool = True,
    with_manage: bool = True,
    extra_perms: dict[str, frozenset[str]] | None = None,
) -> tuple[Env, FakeCatalog]:
    catalog = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Том 1")
    catalog.products[product.id] = product
    snap = _snapshot(tenant)
    perms: dict[str, frozenset[str]] = {}
    if with_manage:
        perms["tenants.manage"] = frozenset({"admin"})
    if with_catalog:
        perms[PRODUCTS_VIEW] = frozenset({"admin"})
    if extra_perms:
        perms.update(extra_perms)
    snap = type(snap)(
        user_id=snap.user_id,
        role_permissions=perms,
        tenants=snap.tenants,
    )
    env = Env(
        snap,
        tenants=[tenant],
        catalog_service=catalog,
        diagnostics_service=diagnostics,
    )
    if not diagnostics.shop.products:
        diagnostics.shop = ShopDiagnostics(
            shop_open=diagnostics.shop.shop_open,
            products=(_diag(product.id, "Том 1"),),
        )
    return env, catalog


async def _open_card(env: Env, tenant: SimpleNamespace) -> None:
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    await env.press(f".*{tenant.name}.*", regex=True)


async def _open_product_card(env: Env, tenant: SimpleNamespace) -> None:
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Том 1.*", regex=True)


async def test_shop_diagnostics_healthy_shop_message_and_heading() -> None:
    tenant = _tenant("Лавка <А> & Б", "shop-1")
    diagnostics = FakeDiagnostics(True, [])
    env, _ = _env(tenant, diagnostics)
    await _open_card(env, tenant)
    await env.press("Диагностика")
    text = env.text()
    lines = text.split("\n")
    assert lines[0] == "<b>Магазин: Лавка &lt;А&gt; &amp; Б</b>"
    assert lines[1] == "<b>Диагностика каталога</b>"
    assert lines[2] == ""
    assert lines[3] == "Магазин: ✅ открыт и активен"
    assert "Проблемных позиций: 0" in text
    assert "- нет цены: 0" in text
    assert "- нет размещения: 0" in text
    assert "- нет AVAILABLE: 0" in text
    assert lines[-1] == "Проблем нет — каталог готов к показу."
    assert lines[-2] != ""
    assert not any("Далее" in label for label in env.buttons())


async def test_shop_diagnostics_closed_shop_without_product_issues() -> None:
    tenant = _tenant("Shop", "shop-1")
    diagnostics = FakeDiagnostics(False, [])
    env, _ = _env(tenant, diagnostics)
    await _open_card(env, tenant)
    await env.press("Диагностика")
    text = env.text()
    assert "Магазин: ❌ закрыт или неактивен" in text
    assert "Проблемных позиций: 0" in text
    assert "Проблем нет, но магазин закрыт — каталог не готов к показу." in text


async def test_shop_diagnostics_25_long_names_paginate_8_8_8_1_under_limit() -> None:
    tenant = _tenant("Shop", "shop-1")
    products = [
        _diag(
            _product(tenant.id, f"P{i}").id,
            f"Позиция-{i:02d}-" + "Д" * 130,
            sort_order=i,
            is_active=(i != 0),
            has_price=(i % 2 == 0),
            has_placement=(i % 3 == 0),
            has_available=(i % 5 == 0),
        )
        for i in range(25)
    ]
    expected_no_price = sum(1 for p in products if not p.has_price)
    expected_no_placement = sum(1 for p in products if not p.has_placement)
    expected_no_available = sum(1 for p in products if not p.has_available)
    diagnostics = FakeDiagnostics(True, products)
    env, _ = _env(tenant, diagnostics)
    await _open_card(env, tenant)
    await env.press("Диагностика")

    expected = ["Записи 1–8 из 25", "Записи 9–16 из 25", "Записи 17–24 из 25", "Записи 25–25 из 25"]
    per_page_names: list[set[str]] = []
    for index, label in enumerate(expected):
        text = env.text()
        assert len(text) < 4096
        assert label in text
        assert "Проблемных позиций: 25" in text
        assert f"- нет цены: {expected_no_price}" in text
        assert f"- нет размещения: {expected_no_placement}" in text
        assert f"- нет AVAILABLE: {expected_no_available}" in text
        assert "…" in text
        if index == 0:
            assert "позиция неактивна" in text
            assert "нет цены" in text
            assert "нет размещения" in text
            assert "нет AVAILABLE" in text
        page_names = {f"Позиция-{i:02d}-" for i in range(25) if f"Позиция-{i:02d}-" in text}
        per_page_names.append(page_names)
        if index < len(expected) - 1:
            await env.press("Далее")
    assert [len(s) for s in per_page_names] == [8, 8, 8, 1]
    for i, left in enumerate(per_page_names):
        for right in per_page_names[i + 1 :]:
            assert left.isdisjoint(right)
    assert set().union(*per_page_names) == {f"Позиция-{i:02d}-" for i in range(25)}
    assert "Далее" not in env.buttons()


def _direct_manager(
    env: Env,
    tenant: SimpleNamespace,
    *,
    dialog_data: dict[str, Any] | None = None,
    product_id: UUID | None = None,
    diagnostics: Any | None = None,
    catalog: Any | None = None,
) -> Any:
    from app.modules.catalog.service import CatalogService
    from app.modules.catalog.service_diagnostics import CatalogDiagnosticsService
    from app.modules.catalog.service_items import CatalogItemsService
    from app.modules.iam.presentation.tg_master.queries import IamAdminQueries

    data: dict[str, Any] = dict(dialog_data or {})
    if product_id is not None:
        data["product_id"] = str(product_id)
    deps: dict[type[Any], Any] = {IamAdminQueries: env.queries}
    if diagnostics is not None:
        deps[CatalogDiagnosticsService] = diagnostics
    if catalog is not None:
        deps[CatalogService] = catalog

        class _NoStock:
            async def product_stock(
                self, actor: int, tenant_id: UUID, pid: UUID
            ) -> SimpleNamespace:
                return SimpleNamespace(available=0, total=0)

        deps[CatalogItemsService] = _NoStock()
    return SimpleNamespace(
        event=SimpleNamespace(from_user=SimpleNamespace(id=501)),
        dialog_data=data,
        start_data={"tenant_id": str(tenant.id)},
        middleware_data={
            "event_from_user": SimpleNamespace(id=501),
            SNAPSHOT_KEY: env.snapshot,
            CONTAINER_NAME: FakeContainer(deps),
        },
        current_context=lambda: SimpleNamespace(
            dialog_data=data,
            start_data={"tenant_id": str(tenant.id)},
        ),
    )


async def test_shop_diagnostics_html_escape_emoji_and_long_tenant_name() -> None:
    long_name = '"' * 80 + "<shop>&🚀"
    tenant = _tenant(long_name, "shop-long")
    product = _product(tenant.id, "P")
    emoji_name = '🚀<script>&"Товар" ' + "🔥" * 50
    diagnostics = FakeDiagnostics(
        True,
        [_diag(product.id, emoji_name, has_price=False)],
    )
    env, _ = _env(tenant, diagnostics)
    await env.start()
    await env.press(".*Магазины.*", regex=True)
    if "Диагностика" not in env.buttons():
        await env.press('.*""".*', regex=True)
    await env.press("Диагностика")
    text = env.text()
    assert len(text) < 4096
    assert "<script>" not in text
    assert "&lt;script&gt;" in text
    assert "🚀" in text
    assert "…" in text


async def test_shop_diagnostics_clamps_out_of_range_page() -> None:
    tenant = _tenant("Shop", "shop-1")
    products = [_diag(_product(tenant.id, f"P{i}").id, f"P{i}", has_price=False) for i in range(10)]
    diagnostics = FakeDiagnostics(True, products)
    env, _ = _env(tenant, diagnostics)
    manager = _direct_manager(env, tenant, dialog_data={"diag_page": 99}, diagnostics=diagnostics)
    data = await catalog_ui.diagnostics_getter(manager)
    assert data["page_info"] == "Записи 9–10 из 10"
    assert manager.dialog_data["diag_page"] == 1
    manager.dialog_data["diag_page"] = -5
    data = await catalog_ui.diagnostics_getter(manager)
    assert data["page_info"] == "Записи 1–8 из 10"
    assert manager.dialog_data["diag_page"] == 0


async def test_product_visibility_visible_hides_hint_block() -> None:
    tenant = _tenant("Лавка <А> & Б", "shop-1")
    diagnostics = FakeDiagnostics(True, [])
    env, _ = _env(tenant, diagnostics)
    await _open_product_card(env, tenant)
    await env.press("Проверить видимость")
    text = env.text()
    lines = text.split("\n")
    assert lines[0] == "<b>Магазин: Лавка &lt;А&gt; &amp; Б</b>"
    assert lines[1] == "<b>Позиция: Том 1</b>"
    assert "✅ видна на витрине" in text
    assert "Чтобы показать позицию на витрине:" not in text
    assert "- включите активность позиции" not in text


@pytest.mark.parametrize(
    ("kwargs", "expected_hint", "issue"),
    [
        ({"is_active": False}, "включите активность позиции", ISSUE_INACTIVE),
        ({"has_price": False}, "укажите цену позиции в валюте магазина", ISSUE_NO_PRICE),
        (
            {"has_placement": False},
            "добавьте активное размещение (раздел → категория → подкатегория)",
            ISSUE_NO_PLACEMENT,
        ),
        (
            {"has_available": False},
            "добавьте хотя бы 1 товар в статусе AVAILABLE",
            ISSUE_NO_AVAILABLE,
        ),
    ],
)
async def test_product_visibility_broken_condition_shows_only_actual_hint(
    kwargs: dict[str, Any], expected_hint: str, issue: str
) -> None:
    tenant = _tenant("Shop", "shop-1")
    diagnostics = FakeDiagnostics(True, [])
    env, catalog = _env(tenant, diagnostics)
    product_id = next(iter(catalog.products))
    diagnostics.shop = ShopDiagnostics(
        shop_open=True, products=(_diag(product_id, "Том 1", **kwargs),)
    )
    await _open_product_card(env, tenant)
    await env.press("Проверить видимость")
    text = env.text()
    assert "❌ скрыта на витрине" in text
    assert "Чтобы показать позицию на витрине:" in text
    assert expected_hint in text
    assert issue in diagnostics.shop.products[0].issues
    hints = [line for line in text.split("\n") if line.startswith("- ")]
    assert hints == [f"- {expected_hint}"]


async def test_product_visibility_hidden_with_all_four_checks_green_shows_hint() -> None:
    """F8: исключаем тупик «скрыта на витрине» + 4 ✅ без подсказки."""
    tenant = _tenant("Shop", "shop-1")
    diagnostics = FakeDiagnostics(True, [])
    env, catalog = _env(tenant, diagnostics)
    product_id = next(iter(catalog.products))
    diagnostics.shop = ShopDiagnostics(
        shop_open=True,
        products=(_diag(product_id, "Том 1", storefront_visible=False),),
    )
    await _open_product_card(env, tenant)
    await env.press("Проверить видимость")
    text = env.text()
    assert "❌ скрыта на витрине" in text
    assert "Чтобы показать позицию на витрине:" in text
    assert "задайте базовую цену или цену в активном размещении" in text


async def test_product_visibility_closed_shop_adds_shop_hint() -> None:
    tenant = _tenant("Shop", "shop-1")
    diagnostics = FakeDiagnostics(False, [])
    env, catalog = _env(tenant, diagnostics)
    product_id = next(iter(catalog.products))
    diagnostics.shop = ShopDiagnostics(
        shop_open=False, products=(_diag(product_id, "Том 1", shop_open=False),)
    )
    await _open_product_card(env, tenant)
    await env.press("Проверить видимость")
    text = env.text()
    assert "откройте магазин и включите его" in text
    assert ISSUE_SHOP_CLOSED in diagnostics.shop.products[0].issues


async def test_diagnostics_access_denied_renders_denied_without_keyerror() -> None:
    tenant = _tenant("Shop", "shop-1")
    diagnostics = FakeDiagnostics(True, [])
    diagnostics.denied = True
    env, _ = _env(tenant, diagnostics)
    await _open_card(env, tenant)
    await env.press("Диагностика")
    assert "Нет доступа" in env.text()


async def test_product_visibility_denied_and_not_found_branches() -> None:
    tenant = _tenant("Shop", "shop-1")
    diagnostics = FakeDiagnostics(True, [])
    env, _ = _env(tenant, diagnostics)
    await _open_product_card(env, tenant)
    diagnostics.denied = True
    await env.press("Проверить видимость")
    assert "Нет доступа." in env.text()

    diagnostics.denied = False
    diagnostics.error = EntityNotFoundError("Product not found", code="product_not_found")
    manager = _direct_manager(env, tenant, product_id=uuid4(), diagnostics=diagnostics)
    data = await catalog_ui.product_visibility_getter(manager)
    assert data["text"] == "Позиция не найдена."

    diagnostics.error = EntityNotFoundError("Tenant not found", code="tenant_not_found")
    data = await catalog_ui.diagnostics_getter(manager)
    assert data["text"] == "Магазин не найден."

    # Forged / invalid product_id must fail closed without crashing.
    diagnostics.error = None
    manager.dialog_data["product_id"] = "not-a-uuid"
    data = await catalog_ui.product_visibility_getter(manager)
    assert data["text"] == "Нет доступа."


def _find_widget(root: Any, widget_id: str) -> Any:
    if getattr(root, "widget_id", None) == widget_id:
        return root
    for child in getattr(root, "buttons", ()) or ():
        found = _find_widget(child, widget_id)
        if found is not None:
            return found
    return None


async def test_product_card_hides_visibility_button_on_denied_branch() -> None:
    tenant = _tenant("Shop", "shop-1")
    diagnostics = FakeDiagnostics(True, [])
    env, catalog = _env(tenant, diagnostics)
    product_id = next(iter(catalog.products))
    manager_ok = _direct_manager(
        env, tenant, product_id=product_id, diagnostics=diagnostics, catalog=catalog
    )
    data_ok = await catalog_ui.product_card_getter(manager_ok)
    assert data_ok["can_view"] is True
    window = cast(Any, catalog_ui.catalog_dialog().windows[CatalogSG.product_card])
    btn = _find_widget(window.keyboard, "pc_visibility")
    assert btn is not None
    assert btn.is_(data_ok, manager_ok) is True

    catalog.products.clear()
    manager = _direct_manager(
        env, tenant, product_id=product_id, diagnostics=diagnostics, catalog=catalog
    )
    data = await catalog_ui.product_card_getter(manager)
    assert data["can_edit"] is False
    assert data["can_view"] is False
    assert btn.is_(data, manager) is False


async def test_card_diagnostics_button_hidden_without_catalog_view() -> None:
    tenant = _tenant("Shop", "shop-1")
    diagnostics = FakeDiagnostics(True, [])
    env, _ = _env(
        tenant,
        diagnostics,
        with_catalog=False,
        with_manage=False,
        extra_perms={"shop.settings": frozenset({"admin"})},
    )
    await _open_card(env, tenant)
    assert "🩺 Диагностика" not in env.buttons()


async def test_card_diagnostics_visible_without_manage_for_only_products_view_role() -> None:
    """A1: роль только с ``products.view`` видит «🩺 Диагностика» на карточке без «⚙️ Управление»."""
    tenant = _tenant("Shop", "shop-1")
    diagnostics = FakeDiagnostics(True, [])
    env, _ = _env(tenant, diagnostics, with_catalog=True, with_manage=False)
    await _open_card(env, tenant)
    assert "🩺 Диагностика" in env.buttons()
    assert "Управление" not in env.buttons()
    await env.press("Диагностика")
    assert "Диагностика каталога" in env.text()


# --- Реальный CatalogDiagnosticsService: компиляция SQL и логика с фейк-сессией ----------


def _compile_pg(stmt: Any) -> str:
    return str(stmt.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]


def test_visible_predicate_is_correlated_to_outer_product_without_shadow_join() -> None:
    """F1 + R1: внутри EXISTS нет JOIN products и нет декартова FROM product_items, products."""
    tid = uuid4()
    sql = _compile_pg(
        select(Product.id, _visible_predicate(tid, "RUB").label("vis")).where(
            Product.tenant_id == tid, Product.is_deleted.is_(False)
        )
    )
    assert "EXISTS (SELECT product_placements.id" in sql
    assert "EXISTS (SELECT product_items.id" in sql
    assert "JOIN products" not in sql
    assert "FROM product_items, products" not in sql
    assert ", products\n" not in sql
    assert sql.count("FROM products") == 1
    assert "product_items.product_id = products.id" in sql
    assert "product_placements.product_id = products.id" in sql
    assert "products.is_active IS true" in sql
    # Also assert every FROM clause inside EXISTS does not reference products as a table source.
    for part in sql.split("EXISTS (")[1:]:
        from_clause = part.split("FROM ", 1)[1].split("WHERE ", 1)[0]
        assert "products" not in from_clause, from_clause


def test_price_and_placement_predicates_filter_category_subcategories_by_tenant() -> None:
    """F6 + F8: category_subcategories фильтруется по tenant_id в обоих предикатах."""
    tid = uuid4()
    price_sql = _compile_pg(select(Product.id).where(_price_predicate(tid, "USD")))
    placement_sql = _compile_pg(select(Product.id).where(_placement_predicate(tid)))
    assert "category_subcategories.tenant_id =" in price_sql
    assert "products.price_usd IS NOT NULL" in price_sql
    assert "JOIN categories" in price_sql
    assert "JOIN sections" in price_sql
    assert "category_subcategories.tenant_id =" in placement_sql


def test_base_price_column_uses_explicit_mapping() -> None:
    assert _base_price_column("rub") is Product.price_rub
    assert _base_price_column("USD") is Product.price_usd
    assert _base_price_column("Eur") is Product.price_eur
    with pytest.raises(ValidationError) as exc_info:
        _base_price_column("GBP")
    assert exc_info.value.code == "unknown_shop_currency"


class _FakeResult:
    def __init__(self, row: Any = None, rows: list[Any] | None = None) -> None:
        self._row = row
        self._rows = rows or []

    def one_or_none(self) -> Any:
        return self._row

    def one(self) -> Any:
        return self._row

    def all(self) -> list[Any]:
        return list(self._rows)


class _FakePerms:
    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[tuple[int, str, UUID]] = []

    async def require(self, actor: int, slug: str, tenant_id: UUID) -> None:
        self.calls.append((actor, slug, tenant_id))
        if not self.allowed:
            raise PermissionDeniedError()


class _FakeSession:
    def __init__(self, results: list[_FakeResult], scalars: list[Any] | None = None) -> None:
        self._results = list(results)
        self._scalars = list(scalars or [])
        self.executed_sql: list[str] = []

    async def execute(self, stmt: Any) -> _FakeResult:
        self.executed_sql.append(_compile_pg(stmt))
        return self._results.pop(0)

    async def scalar(self, stmt: Any) -> Any:
        self.executed_sql.append(_compile_pg(stmt))
        return self._scalars.pop(0) if self._scalars else None


async def test_service_language_fallback_uses_global_default_then_default_locale() -> None:
    tid = uuid4()
    tenant_row = SimpleNamespace(
        is_active=True,
        is_deleted=False,
        is_store_open=True,
        currency="RUB",
        default_language_code=None,
    )
    perms = _FakePerms()
    session = _FakeSession([_FakeResult(tenant_row)], scalars=["en"])
    svc = CatalogDiagnosticsService(session, perms)  # type: ignore[arg-type]
    shop_open, currency, lang = await svc._require(1, tid)
    assert (shop_open, currency, lang) == (True, "RUB", "en")
    assert perms.calls == [(1, PRODUCTS_VIEW, tid)]

    session2 = _FakeSession([_FakeResult(tenant_row)], scalars=[None])
    svc2 = CatalogDiagnosticsService(session2, perms)  # type: ignore[arg-type]
    _, _, lang2 = await svc2._require(1, tid)
    assert lang2 == DEFAULT_LOCALE


async def test_service_shop_diagnostics_counts_includes_inactive_and_paginates_in_sql() -> None:
    tid = uuid4()
    pid = uuid4()
    tenant_row = SimpleNamespace(
        is_active=True,
        is_deleted=False,
        is_store_open=True,
        currency="RUB",
        default_language_code="ru",
    )
    counts_row = SimpleNamespace(total_problems=10, no_price=3, no_placement=2, no_available=5)
    product_row = SimpleNamespace(
        id=pid,
        name_i18n={"ru": "Скрытая"},
        sort_order=4,
        is_active=False,
        has_price=True,
        has_placement=True,
        has_available=True,
        storefront_visible=False,
    )
    session = _FakeSession(
        [_FakeResult(tenant_row), _FakeResult(counts_row), _FakeResult(rows=[product_row])]
    )
    svc = CatalogDiagnosticsService(session, _FakePerms())  # type: ignore[arg-type]
    res = await svc.shop_diagnostics(7, tid, page=99, page_size=8)
    assert res.page == 1
    assert res.problem_total == 10
    assert (res.no_price_total, res.no_placement_total, res.no_available_total) == (3, 2, 5)
    assert len(res.products) == 1
    assert ISSUE_INACTIVE in res.products[0].issues
    assert res.products[0].visible is False

    counts_sql = session.executed_sql[1]
    page_sql = session.executed_sql[2]
    assert "FILTER (WHERE" in counts_sql
    assert counts_sql.count("EXISTS (") == 3
    assert "FROM product_items, products" not in counts_sql
    assert "products.is_active IS true" not in counts_sql.split("WHERE")[-1]
    assert "LIMIT" in page_sql
    assert "OFFSET" in page_sql
    assert "ORDER BY products.sort_order, products.id" in page_sql


async def test_service_shop_diagnostics_zero_problems_skips_page_query() -> None:
    tid = uuid4()
    tenant_row = SimpleNamespace(
        is_active=True,
        is_deleted=False,
        is_store_open=True,
        currency="EUR",
        default_language_code="en",
    )
    counts_row = SimpleNamespace(total_problems=0, no_price=0, no_placement=0, no_available=0)
    session = _FakeSession([_FakeResult(tenant_row), _FakeResult(counts_row)])
    svc = CatalogDiagnosticsService(session, _FakePerms())  # type: ignore[arg-type]
    res = await svc.shop_diagnostics(7, tid)
    assert res.problem_total == 0
    assert res.products == ()
    assert len(session.executed_sql) == 2


async def test_service_errors_for_missing_tenant_and_product() -> None:
    tid = uuid4()
    session = _FakeSession([_FakeResult(None)])
    svc = CatalogDiagnosticsService(session, _FakePerms())  # type: ignore[arg-type]
    with pytest.raises(EntityNotFoundError) as exc1:
        await svc.shop_diagnostics(1, tid)
    assert exc1.value.code == "tenant_not_found"

    tenant_row = SimpleNamespace(
        is_active=True,
        is_deleted=False,
        is_store_open=True,
        currency="RUB",
        default_language_code="ru",
    )
    session2 = _FakeSession([_FakeResult(tenant_row), _FakeResult(None)])
    svc2 = CatalogDiagnosticsService(session2, _FakePerms())  # type: ignore[arg-type]
    with pytest.raises(EntityNotFoundError) as exc2:
        await svc2.product_visibility(1, tid, uuid4())
    assert exc2.value.code == "product_not_found"
