"""Storefront read service of the client bot (milestone III, task-07, R-III.1/R-III.4).

Read-only: no permissions (customer-facing), no writes, the caller owns the session.
Every read is tenant-scoped in SQL and sees only live rows (``is_active AND NOT
is_deleted``). The storefront gate lives here: an inactive/deleted tenant or a closed
store (``tenant_settings.is_store_open=False``) hides the whole catalog. Effective
placement price/description = override if set, else the product base value; texts are
always resolved through :func:`get_localized` (client language -> shop default ->
first available). Prices are returned in the shop currency
(``tenant_settings.currency``). Availability: finite products count live published
``AVAILABLE`` units; an unlimited product is purchasable iff at least one such unit
exists (the delivery mechanics themselves are task-08).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.i18n import DEFAULT_LOCALE
from app.modules.catalog.models import (
    Category,
    CategorySubcategory,
    Product,
    ProductItem,
    ProductPlacement,
    Section,
    Subcategory,
)
from app.modules.iam.models import Language, Tenant, TenantSettings
from app.shared_kernel.domain.localization import get_localized
from app.shared_kernel.domain.tenant import TenantScope

__all__ = [
    "PER_PAGE",
    "CatalogEntry",
    "CatalogPage",
    "ProductCard",
    "ProductEntry",
    "StoreContext",
    "StorefrontService",
    "effective_description",
    "effective_price",
]

#: Storefront page size (one inline button per row).
PER_PAGE = 8


@dataclass(frozen=True, slots=True)
class StoreContext:
    """Shop currency + resolved default content language of an open store."""

    currency: str
    default_language: str


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """Localized list row of a section / category / subcategory."""

    id: UUID
    name: str


@dataclass(frozen=True, slots=True)
class ProductEntry:
    """Localized product row inside a subcategory (price in the shop currency)."""

    placement_id: UUID
    product_id: UUID
    name: str
    price: Decimal

    @property
    def id(self) -> UUID:
        """Navigation id of the row: the placement (the card screen key)."""
        return self.placement_id


@dataclass(frozen=True, slots=True)
class CatalogPage:
    """Server-clamped 1-based page; ``entries`` are CatalogEntry/ProductEntry rows."""

    entries: tuple[Any, ...]
    page: int
    pages: int
    total: int


@dataclass(frozen=True, slots=True)
class ProductCard:
    """Effective product card of one placement (override ?? base resolved)."""

    placement_id: UUID
    product_id: UUID
    subcategory_id: UUID
    name: str
    description: str
    price: Decimal
    currency: str
    is_unlimited: bool
    available: int
    media_key: str | None


def effective_price(placement: Any, product: Any, currency: str) -> Decimal:
    """Override of the placement for ``currency`` if set, else the product base price."""
    suffix = currency.lower()
    override = getattr(placement, f"price_override_{suffix}")
    base = getattr(product, f"price_{suffix}")
    return cast(Decimal, override if override is not None else base)


def effective_description(placement: Any, product: Any, lang: str, default_lang: str) -> str:
    """Localized override if it yields a text, else the localized product description."""
    return get_localized(placement.description_override_i18n, lang, default_lang) or get_localized(
        product.description_i18n, lang, default_lang
    )


def _live(model: Any, tenant_id: UUID) -> tuple[Any, ...]:
    """Tenant scope + live-only filters of one catalog table (SQL side)."""
    return (
        model.tenant_id == tenant_id,
        model.is_active.is_(True),
        model.is_deleted.is_(False),
    )


class StorefrontService:
    """Tenant-scoped storefront reads; ``None`` means the gate is closed / not found."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def context(self, tenant_id: UUID) -> StoreContext | None:
        """Storefront gate + shop currency/default language; ``None`` hides the catalog.

        The tenant default language NULL falls back to the global ``Language.is_default``
        live row, then to ``DEFAULT_LOCALE`` (the ``language_resolver`` chain).
        """
        scope = TenantScope(tenant_id)
        row = (
            await self._session.execute(
                select(
                    Tenant.is_active,
                    Tenant.is_deleted,
                    TenantSettings.is_store_open,
                    TenantSettings.currency,
                    TenantSettings.default_language_code,
                )
                .join(TenantSettings, TenantSettings.tenant_id == Tenant.id)
                .where(Tenant.id == scope.tenant_id)
            )
        ).one_or_none()
        if row is None or not row.is_active or row.is_deleted or not row.is_store_open:
            return None
        default = row.default_language_code
        if default is None:
            default = await self._session.scalar(
                select(Language.code).where(
                    Language.is_default.is_(True),
                    Language.is_active.is_(True),
                    Language.is_deleted.is_(False),
                )
            )
        return StoreContext(currency=row.currency, default_language=default or DEFAULT_LOCALE)

    async def _paginate(
        self, stmt: Any, *, page: int, per_page: int
    ) -> tuple[list[Any], int, int, int]:
        """Count + server-side clamp of a forged page, then the ordered window."""
        total = int(
            await self._session.scalar(
                select(func.count()).select_from(stmt.order_by(None).subquery())
            )
            or 0
        )
        pages = max(1, math.ceil(total / per_page))
        current = min(max(1, page), pages)
        rows = list(
            (
                await self._session.execute(stmt.limit(per_page).offset((current - 1) * per_page))
            ).all()
        )
        return rows, current, pages, total

    async def list_sections(
        self, tenant_id: UUID, lang: str, *, page: int = 1, per_page: int = PER_PAGE
    ) -> CatalogPage | None:
        ctx = await self.context(tenant_id)
        if ctx is None:
            return None
        stmt = (
            select(Section.id, Section.name_i18n)
            .where(*_live(Section, tenant_id))
            .order_by(Section.sort_order, Section.created_at, Section.id)
        )
        rows, current, pages, total = await self._paginate(stmt, page=page, per_page=per_page)
        entries = tuple(
            CatalogEntry(id=r.id, name=get_localized(r.name_i18n, lang, ctx.default_language))
            for r in rows
        )
        return CatalogPage(entries=entries, page=current, pages=pages, total=total)

    async def list_categories(
        self,
        tenant_id: UUID,
        section_id: UUID,
        lang: str,
        *,
        page: int = 1,
        per_page: int = PER_PAGE,
    ) -> CatalogPage | None:
        ctx = await self.context(tenant_id)
        if ctx is None:
            return None
        # A dead/foreign parent hides the whole screen (``None`` -> «Недоступно.»),
        # an empty live section legitimately renders the empty list instead.
        parent = await self._session.scalar(
            select(Section.id).where(*_live(Section, tenant_id), Section.id == section_id)
        )
        if parent is None:
            return None
        stmt = (
            select(Category.id, Category.name_i18n)
            .join(Section, Section.id == Category.section_id)
            .where(
                *_live(Category, tenant_id),
                *_live(Section, tenant_id),
                Category.section_id == section_id,
            )
            .order_by(Category.sort_order, Category.created_at, Category.id)
        )
        rows, current, pages, total = await self._paginate(stmt, page=page, per_page=per_page)
        entries = tuple(
            CatalogEntry(id=r.id, name=get_localized(r.name_i18n, lang, ctx.default_language))
            for r in rows
        )
        return CatalogPage(entries=entries, page=current, pages=pages, total=total)

    async def list_subcategories(
        self,
        tenant_id: UUID,
        category_id: UUID,
        lang: str,
        *,
        page: int = 1,
        per_page: int = PER_PAGE,
    ) -> CatalogPage | None:
        ctx = await self.context(tenant_id)
        if ctx is None:
            return None
        parent = await self._session.scalar(
            select(Category.id).where(*_live(Category, tenant_id), Category.id == category_id)
        )
        if parent is None:
            return None
        stmt = (
            select(Subcategory.id, Subcategory.name_i18n)
            .join(CategorySubcategory, CategorySubcategory.subcategory_id == Subcategory.id)
            .join(Category, Category.id == CategorySubcategory.category_id)
            .where(
                *_live(Subcategory, tenant_id),
                *_live(Category, tenant_id),
                CategorySubcategory.tenant_id == tenant_id,
                CategorySubcategory.category_id == category_id,
            )
            .order_by(Subcategory.sort_order, Subcategory.created_at, Subcategory.id)
        )
        rows, current, pages, total = await self._paginate(stmt, page=page, per_page=per_page)
        entries = tuple(
            CatalogEntry(id=r.id, name=get_localized(r.name_i18n, lang, ctx.default_language))
            for r in rows
        )
        return CatalogPage(entries=entries, page=current, pages=pages, total=total)

    async def list_products(
        self,
        tenant_id: UUID,
        subcategory_id: UUID,
        lang: str,
        *,
        page: int = 1,
        per_page: int = PER_PAGE,
    ) -> CatalogPage | None:
        ctx = await self.context(tenant_id)
        if ctx is None:
            return None
        parent = await self._session.scalar(
            select(Subcategory.id).where(
                *_live(Subcategory, tenant_id), Subcategory.id == subcategory_id
            )
        )
        if parent is None:
            return None
        stmt = (
            select(
                ProductPlacement.id.label("placement_id"),
                Product.id.label("product_id"),
                Product.name_i18n,
                Product.price_rub,
                Product.price_usd,
                Product.price_eur,
                ProductPlacement.price_override_rub,
                ProductPlacement.price_override_usd,
                ProductPlacement.price_override_eur,
            )
            .join(Product, Product.id == ProductPlacement.product_id)
            .join(Subcategory, Subcategory.id == ProductPlacement.subcategory_id)
            .where(
                *_live(ProductPlacement, tenant_id),
                *_live(Product, tenant_id),
                *_live(Subcategory, tenant_id),
                ProductPlacement.subcategory_id == subcategory_id,
            )
            .order_by(ProductPlacement.sort_order, ProductPlacement.created_at, ProductPlacement.id)
        )
        rows, current, pages, total = await self._paginate(stmt, page=page, per_page=per_page)
        entries = tuple(
            ProductEntry(
                placement_id=r.placement_id,
                product_id=r.product_id,
                name=get_localized(r.name_i18n, lang, ctx.default_language),
                price=effective_price(r, r, ctx.currency),
            )
            for r in rows
        )
        return CatalogPage(entries=entries, page=current, pages=pages, total=total)

    async def get_card(self, tenant_id: UUID, placement_id: UUID, lang: str) -> ProductCard | None:
        """Effective card of a live placement; availability counts live published units."""
        ctx = await self.context(tenant_id)
        if ctx is None:
            return None
        row = (
            await self._session.execute(
                select(
                    ProductPlacement.id.label("placement_id"),
                    Product.id.label("product_id"),
                    ProductPlacement.subcategory_id,
                    Product.name_i18n,
                    Product.description_i18n,
                    ProductPlacement.description_override_i18n,
                    Product.price_rub,
                    Product.price_usd,
                    Product.price_eur,
                    ProductPlacement.price_override_rub,
                    ProductPlacement.price_override_usd,
                    ProductPlacement.price_override_eur,
                    Product.is_unlimited,
                    Product.media,
                )
                .join(Product, Product.id == ProductPlacement.product_id)
                .join(Subcategory, Subcategory.id == ProductPlacement.subcategory_id)
                .where(
                    ProductPlacement.id == placement_id,
                    *_live(ProductPlacement, tenant_id),
                    *_live(Product, tenant_id),
                    *_live(Subcategory, tenant_id),
                )
            )
        ).one_or_none()
        if row is None:
            return None
        available = int(
            await self._session.scalar(
                select(func.count())
                .select_from(ProductItem)
                .where(
                    *_live(ProductItem, tenant_id),
                    ProductItem.product_id == row.product_id,
                    ProductItem.is_published.is_(True),
                    ProductItem.status == "AVAILABLE",
                )
            )
            or 0
        )
        media = row.media if isinstance(row.media, dict) else {}
        key = media.get("card_photo")
        return ProductCard(
            placement_id=row.placement_id,
            product_id=row.product_id,
            subcategory_id=row.subcategory_id,
            name=get_localized(row.name_i18n, lang, ctx.default_language),
            description=effective_description(row, row, lang, ctx.default_language),
            price=effective_price(row, row, ctx.currency),
            currency=ctx.currency,
            is_unlimited=bool(row.is_unlimited),
            available=available,
            media_key=key if isinstance(key, str) and key else None,
        )

    async def get_card_by_product(
        self, tenant_id: UUID, product_id: UUID, lang: str
    ) -> ProductCard | None:
        """Card of the FIRST live placement of a product (task-10 ``sf:mp:`` entry).

        The placement is resolved at press time in the ``list_products`` order
        (sort_order, created_at, id); no live placement -> ``None`` («Недоступно»).
        """
        ctx = await self.context(tenant_id)
        if ctx is None:
            return None
        placement_id = await self._session.scalar(
            select(ProductPlacement.id)
            .join(Product, Product.id == ProductPlacement.product_id)
            .join(Subcategory, Subcategory.id == ProductPlacement.subcategory_id)
            .where(
                *_live(ProductPlacement, tenant_id),
                *_live(Product, tenant_id),
                *_live(Subcategory, tenant_id),
                ProductPlacement.product_id == product_id,
            )
            .order_by(ProductPlacement.sort_order, ProductPlacement.created_at, ProductPlacement.id)
            .limit(1)
        )
        if placement_id is None:
            return None
        return await self.get_card(tenant_id, placement_id, lang)
