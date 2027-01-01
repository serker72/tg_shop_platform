"""Диагностика каталога Master Bot (task-01b п.5).

Read-only срезы видимости позиций на витрине: предикаты ``_has_units``, ``_live`` и
``_priced`` переиспользуются из :mod:`service_storefront` (единый источник правил
видимости). Сервис только читает и требует ``products.view`` на магазин.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from sqlalchemy import and_, exists, func, literal, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.i18n import DEFAULT_LOCALE
from app.modules.catalog.models import (
    Category,
    CategorySubcategory,
    Product,
    ProductPlacement,
    Section,
    Subcategory,
)
from app.modules.catalog.service_storefront import _has_units, _live, _priced
from app.modules.iam.models import Language, Tenant, TenantSettings
from app.modules.iam.permissions import PRODUCTS_VIEW
from app.modules.iam.service import PermissionService
from app.shared_kernel.domain.exceptions import EntityNotFoundError, ValidationError
from app.shared_kernel.domain.localization import get_localized
from app.shared_kernel.presentation.tg.pagination import clamp_page, total_pages

__all__ = [
    "ProductDiagnostic",
    "ShopDiagnostics",
    "CatalogDiagnosticsService",
    "ISSUE_INACTIVE",
    "ISSUE_SHOP_CLOSED",
    "ISSUE_NO_PRICE",
    "ISSUE_NO_PLACEMENT",
    "ISSUE_NO_AVAILABLE",
]

ISSUE_INACTIVE = "inactive"
ISSUE_SHOP_CLOSED = "shop_closed"
ISSUE_NO_PRICE = "no_price"
ISSUE_NO_PLACEMENT = "no_placement"
ISSUE_NO_AVAILABLE = "no_available"

DEFAULT_DIAG_PAGE_SIZE: Final = 8

_PRICE_COLUMNS: Final[dict[str, Any]] = {
    "RUB": Product.price_rub,
    "USD": Product.price_usd,
    "EUR": Product.price_eur,
}


def _base_price_column(currency: str) -> Any:
    column = _PRICE_COLUMNS.get(currency.upper())
    if column is None:
        raise ValidationError("Unknown shop currency", code="unknown_shop_currency")
    return column


@dataclass(frozen=True, slots=True)
class ProductDiagnostic:
    """Причины невидимости одной позиции; ``visible`` - итог витрины."""

    product_id: UUID
    name: str
    sort_order: int
    is_active: bool
    shop_open: bool
    has_price: bool
    has_placement: bool
    has_available: bool
    storefront_visible: bool = True

    @property
    def visible(self) -> bool:
        return (
            self.shop_open
            and self.is_active
            and self.has_price
            and self.has_placement
            and self.has_available
            and self.storefront_visible
        )

    @property
    def issues(self) -> tuple[str, ...]:
        found: list[str] = []
        if not self.is_active:
            found.append(ISSUE_INACTIVE)
        if not self.shop_open:
            found.append(ISSUE_SHOP_CLOSED)
        if not self.has_price:
            found.append(ISSUE_NO_PRICE)
        if not self.has_placement:
            found.append(ISSUE_NO_PLACEMENT)
        if not self.has_available:
            found.append(ISSUE_NO_AVAILABLE)
        return tuple(found)


@dataclass(frozen=True, slots=True)
class ShopDiagnostics:
    """Сводка магазина: ``shop_open``, агрегатные счётчики и текущая страница проблем."""

    shop_open: bool
    products: tuple[ProductDiagnostic, ...]
    total_problems: int | None = None
    no_price_count: int | None = None
    no_placement_count: int | None = None
    no_available_count: int | None = None
    page: int = 0
    page_size: int = DEFAULT_DIAG_PAGE_SIZE

    @property
    def problems(self) -> tuple[ProductDiagnostic, ...]:
        return tuple(p for p in self.products if p.issues)

    @property
    def problem_total(self) -> int:
        return self.total_problems if self.total_problems is not None else len(self.problems)

    @property
    def no_price_total(self) -> int:
        if self.no_price_count is not None:
            return self.no_price_count
        return sum(1 for p in self.problems if not p.has_price)

    @property
    def no_placement_total(self) -> int:
        if self.no_placement_count is not None:
            return self.no_placement_count
        return sum(1 for p in self.problems if not p.has_placement)

    @property
    def no_available_total(self) -> int:
        if self.no_available_count is not None:
            return self.no_available_count
        return sum(1 for p in self.problems if not p.has_available)


def _price_predicate(tenant_id: UUID, currency: str) -> Any:
    """Цена в валюте магазина: базовая цена или override живого достижимого размещения."""
    base_col = _base_price_column(currency)
    base = base_col.is_not(None)
    priced_placement = exists(
        select(ProductPlacement.id)
        .join(Subcategory, Subcategory.id == ProductPlacement.subcategory_id)
        .join(CategorySubcategory, CategorySubcategory.subcategory_id == Subcategory.id)
        .join(Category, Category.id == CategorySubcategory.category_id)
        .join(Section, Section.id == Category.section_id)
        .where(
            ProductPlacement.product_id == Product.id,
            CategorySubcategory.tenant_id == tenant_id,
            *_live(ProductPlacement, tenant_id),
            *_live(Subcategory, tenant_id),
            *_live(Category, tenant_id),
            *_live(Section, tenant_id),
            _priced(ProductPlacement, Product, currency),
        )
        .correlate(Product)
    )
    return or_(base, priced_placement)


def _placement_predicate(tenant_id: UUID) -> Any:
    """Живое размещение и живая цепочка раздел -> категория -> подкатегория."""
    return exists(
        select(ProductPlacement.id)
        .join(Subcategory, Subcategory.id == ProductPlacement.subcategory_id)
        .join(CategorySubcategory, CategorySubcategory.subcategory_id == Subcategory.id)
        .join(Category, Category.id == CategorySubcategory.category_id)
        .join(Section, Section.id == Category.section_id)
        .where(
            ProductPlacement.product_id == Product.id,
            CategorySubcategory.tenant_id == tenant_id,
            *_live(ProductPlacement, tenant_id),
            *_live(Subcategory, tenant_id),
            *_live(Category, tenant_id),
            *_live(Section, tenant_id),
        )
        .correlate(Product)
    )


def _visible_predicate(tenant_id: UUID, currency: str) -> Any:
    """Коррелированный к внешнему ``Product`` предикат видимости на витрине.

    Повторяет правила ``_visible_placements`` из :mod:`service_storefront`, но без
    внутреннего ``JOIN products`` (он затеняет внешний ``Product`` и ломает
    ``correlate(Product)``). ``_has_units`` вынесен на уровень ``Product``, чтобы
    подзапрос ``product_items`` не тянул ``products`` в собственный ``FROM``.
    """
    _base_price_column(currency)
    placement_exists = exists(
        select(ProductPlacement.id)
        .join(Subcategory, Subcategory.id == ProductPlacement.subcategory_id)
        .where(
            ProductPlacement.product_id == Product.id,
            *_live(ProductPlacement, tenant_id),
            *_live(Subcategory, tenant_id),
            _priced(ProductPlacement, Product, currency),
        )
        .correlate(Product)
    )
    return and_(*_live(Product, tenant_id), _has_units(tenant_id), placement_exists)


class CatalogDiagnosticsService:
    """Read-only диагностика витрины для Master Bot."""

    def __init__(self, session: AsyncSession, permissions: PermissionService) -> None:
        self.session = session
        self.permissions = permissions

    async def _require(self, actor: int, tenant_id: UUID) -> tuple[bool, str, str]:
        await self.permissions.require(actor, PRODUCTS_VIEW, tenant_id)
        row = (
            await self.session.execute(
                select(
                    Tenant.is_active,
                    Tenant.is_deleted,
                    TenantSettings.is_store_open,
                    TenantSettings.currency,
                    TenantSettings.default_language_code,
                )
                .outerjoin(TenantSettings, TenantSettings.tenant_id == Tenant.id)
                .where(Tenant.id == tenant_id)
            )
        ).one_or_none()
        if row is None or row.is_deleted:
            raise EntityNotFoundError("Tenant not found", code="tenant_not_found")
        shop_open = bool(row.is_active and row.is_store_open)
        currency = (row.currency or "RUB").upper()
        _base_price_column(currency)
        lang = row.default_language_code
        if lang is None:
            lang = await self.session.scalar(
                select(Language.code).where(
                    Language.is_default.is_(True),
                    Language.is_active.is_(True),
                    Language.is_deleted.is_(False),
                )
            )
        return shop_open, currency, lang or DEFAULT_LOCALE

    def _product_columns(self, tenant_id: UUID, currency: str) -> tuple[Any, ...]:
        return (
            Product.id.label("id"),
            Product.name_i18n.label("name_i18n"),
            Product.sort_order.label("sort_order"),
            Product.is_active.label("is_active"),
            _price_predicate(tenant_id, currency).label("has_price"),
            _placement_predicate(tenant_id).label("has_placement"),
            _has_units(tenant_id).label("has_available"),
            _visible_predicate(tenant_id, currency).label("storefront_visible"),
        )

    @staticmethod
    def _row_to_diagnostic(row: Any, *, shop_open: bool, lang: str) -> ProductDiagnostic:
        return ProductDiagnostic(
            product_id=row.id,
            name=get_localized(row.name_i18n, lang, lang),
            sort_order=row.sort_order,
            is_active=row.is_active,
            shop_open=shop_open,
            has_price=bool(row.has_price),
            has_placement=bool(row.has_placement),
            has_available=bool(row.has_available),
            storefront_visible=bool(row.storefront_visible),
        )

    async def shop_diagnostics(
        self,
        actor: int,
        tenant_id: UUID,
        *,
        page: int = 0,
        page_size: int = DEFAULT_DIAG_PAGE_SIZE,
    ) -> ShopDiagnostics:
        shop_open, currency, lang = await self._require(actor, tenant_id)
        has_price_expr = _price_predicate(tenant_id, currency)
        has_placement_expr = _placement_predicate(tenant_id)
        has_available_expr = _has_units(tenant_id)
        base_filter = (Product.tenant_id == tenant_id, Product.is_deleted.is_(False))
        counts_sub = (
            select(
                Product.is_active.label("is_active"),
                has_price_expr.label("has_price"),
                has_placement_expr.label("has_placement"),
                has_available_expr.label("has_available"),
            )
            .where(*base_filter)
            .subquery()
        )
        sub_problem_expr = (
            literal(True)
            if not shop_open
            else or_(
                counts_sub.c.is_active.is_(False),
                counts_sub.c.has_price.is_(False),
                counts_sub.c.has_placement.is_(False),
                counts_sub.c.has_available.is_(False),
            )
        )
        counts_stmt = select(
            func.count().filter(sub_problem_expr).label("total_problems"),
            func.count().filter(counts_sub.c.has_price.is_(False)).label("no_price"),
            func.count().filter(counts_sub.c.has_placement.is_(False)).label("no_placement"),
            func.count().filter(counts_sub.c.has_available.is_(False)).label("no_available"),
        ).select_from(counts_sub)
        counts = (await self.session.execute(counts_stmt)).one()
        total_problems = int(counts.total_problems or 0)
        no_price_count = int(counts.no_price or 0)
        no_placement_count = int(counts.no_placement or 0)
        no_available_count = int(counts.no_available or 0)
        effective_page_size = max(1, page_size)
        page_no = clamp_page(page, total_pages(total_problems, effective_page_size))
        if total_problems == 0:
            return ShopDiagnostics(
                shop_open=shop_open,
                products=(),
                total_problems=0,
                no_price_count=no_price_count,
                no_placement_count=no_placement_count,
                no_available_count=no_available_count,
                page=0,
                page_size=effective_page_size,
            )
        problem_expr = (
            literal(True)
            if not shop_open
            else or_(
                Product.is_active.is_(False),
                not_(has_price_expr),
                not_(has_placement_expr),
                not_(has_available_expr),
            )
        )
        stmt = (
            select(*self._product_columns(tenant_id, currency))
            .where(*base_filter, problem_expr)
            .order_by(Product.sort_order, Product.id)
            .limit(effective_page_size)
            .offset(page_no * effective_page_size)
        )
        rows = (await self.session.execute(stmt)).all()
        products = tuple(
            self._row_to_diagnostic(row, shop_open=shop_open, lang=lang) for row in rows
        )
        return ShopDiagnostics(
            shop_open=shop_open,
            products=products,
            total_problems=total_problems,
            no_price_count=no_price_count,
            no_placement_count=no_placement_count,
            no_available_count=no_available_count,
            page=page_no,
            page_size=effective_page_size,
        )

    async def product_visibility(
        self, actor: int, tenant_id: UUID, product_id: UUID
    ) -> ProductDiagnostic:
        shop_open, currency, lang = await self._require(actor, tenant_id)
        stmt = select(*self._product_columns(tenant_id, currency)).where(
            Product.tenant_id == tenant_id,
            Product.id == product_id,
            Product.is_deleted.is_(False),
        )
        row = (await self.session.execute(stmt)).one_or_none()
        if row is None:
            raise EntityNotFoundError("Product not found", code="product_not_found")
        return self._row_to_diagnostic(row, shop_open=shop_open, lang=lang)
