"""Storefront read service of the client bot (milestone III, task-07, R-III.1/R-III.4).

Read-only: no permissions (customer-facing), no writes, the caller owns the session.
Every read is tenant-scoped in SQL and sees only live rows (``is_active AND NOT
is_deleted``). The storefront gate lives here: an inactive/deleted tenant or a closed
store (``tenant_settings.is_store_open=False``) hides the whole catalog. Effective
placement price/description = override if set, else the product base value; texts are
always resolved through :func:`get_localized` (client language -> shop default ->
first available). Prices are returned in the shop currency
(``tenant_settings.currency``). Availability (fix-wave III task 3): a product is
visible iff it has at least one live published ``AVAILABLE`` unit of its shop — the
same predicate on every level; an unlimited product is no exception (it stays visible
after purchases because its unit is not moved to SOLD). A product without such a
unit is hidden from the lists together with its empty ancestors (subcategory,
category, section) and its card is not opened; the master-bot catalog lists are not
affected.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast
from uuid import UUID

from sqlalchemy import exists, func, select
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
from app.shared_kernel.domain.catalog_query import CatalogQuery
from app.shared_kernel.domain.localization import get_localized
from app.shared_kernel.domain.media_fetch import escape_like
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


def _card_photo(media: Any) -> str | None:
    """``{"card_photo": key}`` -> the key, ``None`` when not set (task-01g)."""
    if isinstance(media, dict):
        key = media.get("card_photo")
        return key if isinstance(key, str) and key else None
    return None


@dataclass(frozen=True, slots=True)
class CatalogEntry:
    """Localized list row of a section / category / subcategory (``media_key`` - task-01g
    photo of a subcategory, ``None`` for sections/categories)."""

    id: UUID
    name: str
    media_key: str | None = None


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
    #: task-01g (review B1): the card photo of the subcategory whose products are listed.
    media_key: str | None = None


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


def _live_unit(tenant_id: UUID) -> tuple[Any, ...]:
    """A purchasable unit: live, published, ``AVAILABLE`` and of the product's shop."""
    return (
        ProductItem.tenant_id == tenant_id,
        ProductItem.is_active.is_(True),
        ProductItem.is_deleted.is_(False),
        ProductItem.is_published.is_(True),
        ProductItem.status == "AVAILABLE",
    )


def _has_units(tenant_id: UUID) -> Any:
    """The storefront availability predicate: the product owns a purchasable unit.

    Correlated to ``Product`` of the enclosing statement; ``EXISTS`` never
    duplicates the enclosing row (no JOIN fan-out).
    """
    return exists(
        select(ProductItem.id).where(ProductItem.product_id == Product.id, *_live_unit(tenant_id))
    )


def _priced(placement: Any, product: Any, currency: str) -> Any:
    """Effective price in the shop currency (override ?? base) is set."""
    suffix = currency.lower()
    return func.coalesce(
        getattr(placement, f"price_override_{suffix}"), getattr(product, f"price_{suffix}")
    ).is_not(None)


def _search_conditions(query: CatalogQuery, currency: str) -> list[Any]:
    """task-01h: the storefront search predicate (the ONE source for the search and the
    filtered catalog tree). Text: case-insensitive substring over the VALUES of the
    localized name/description (``catalog_search_text`` - an IMMUTABLE helper covered by the
    GIN trigram index of migration ``20260103_1200_storefront_search_trgm``; a JSON key such
    as ``"ru"`` never matches). Price: inclusive range in ``currency`` = placement override,
    else the product base price. The criteria are ANDed."""
    conditions: list[Any] = []
    if query.text:
        pattern = f"%{escape_like(query.text)}%"
        conditions.append(
            func.catalog_search_text(Product.name_i18n, Product.description_i18n).ilike(
                pattern, escape="\\"
            )
        )
    if query.has_price:
        suffix = currency.lower()
        price = func.coalesce(
            getattr(ProductPlacement, f"price_override_{suffix}"),
            getattr(Product, f"price_{suffix}"),
        )
        if query.price_min is not None:
            conditions.append(price >= query.price_min)
        if query.price_max is not None:
            conditions.append(price <= query.price_max)
    return conditions


def _visible_placements(tenant_id: UUID, currency: str, query: CatalogQuery | None = None) -> Any:
    """SELECT of the placements visible in the storefront: live chain placement ->
    product -> subcategory plus the availability predicate (and, with ``query``, the
    task-01h search filter). Callers tie the placement to its ancestor (an ``EXISTS``
    over this select hides empty ancestors - a branch without a matching product is
    hidden under an active filter)."""
    stmt = (
        select(ProductPlacement.id)
        .join(Product, Product.id == ProductPlacement.product_id)
        .join(Subcategory, Subcategory.id == ProductPlacement.subcategory_id)
        .where(
            *_live(ProductPlacement, tenant_id),
            *_live(Product, tenant_id),
            *_live(Subcategory, tenant_id),
            _has_units(tenant_id),
            _priced(ProductPlacement, Product, currency),
        )
    )
    if query is not None:
        stmt = stmt.where(*_search_conditions(query, currency))
    return stmt


def _has_visible_placement(
    tenant_id: UUID, currency: str, ancestor: Any, link: Any, query: CatalogQuery | None = None
) -> Any:
    """``EXISTS`` of a visible placement under ``ancestor`` (correlated to it)."""
    return exists(_visible_placements(tenant_id, currency, query).where(link).correlate(ancestor))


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
        self,
        tenant_id: UUID,
        lang: str,
        *,
        page: int = 1,
        per_page: int = PER_PAGE,
        query: CatalogQuery | None = None,
    ) -> CatalogPage | None:
        ctx = await self.context(tenant_id)
        if ctx is None:
            return None
        stmt = (
            select(Section.id, Section.name_i18n)
            .where(
                *_live(Section, tenant_id),
                # fix-wave III task 3: a section without a visible product is hidden.
                _has_visible_placement(
                    tenant_id,
                    ctx.currency,
                    Section,
                    exists(
                        select(Category.id)
                        .join(
                            CategorySubcategory,
                            CategorySubcategory.subcategory_id == ProductPlacement.subcategory_id,
                        )
                        .where(
                            *_live(Category, tenant_id),
                            CategorySubcategory.tenant_id == tenant_id,
                            CategorySubcategory.category_id == Category.id,
                            Category.section_id == Section.id,
                        )
                        # the ancestor IS correlated too: without it ``sections`` lands in
                        # the inner FROM and the predicate stops depending on the outer row
                        .correlate(ProductPlacement, Section)
                    ),
                    query=query,
                ),
            )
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
        query: CatalogQuery | None = None,
    ) -> CatalogPage | None:
        ctx = await self.context(tenant_id)
        if ctx is None:
            return None
        # A dead/foreign/hidden parent (no visible product below it) hides the whole
        # screen (``None`` -> «Недоступно.»): a section always has a category to show.
        visible_section = _has_visible_placement(
            tenant_id,
            ctx.currency,
            Section,
            exists(
                select(Category.id)
                .join(
                    CategorySubcategory,
                    CategorySubcategory.subcategory_id == ProductPlacement.subcategory_id,
                )
                .where(
                    *_live(Category, tenant_id),
                    CategorySubcategory.tenant_id == tenant_id,
                    CategorySubcategory.category_id == Category.id,
                    Category.section_id == Section.id,
                )
                .correlate(ProductPlacement, Section)
            ),
            query=query,
        )
        parent = await self._session.scalar(
            select(Section.id).where(
                *_live(Section, tenant_id), Section.id == section_id, visible_section
            )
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
                # fix-wave III task 3: a category without a visible product is hidden.
                _has_visible_placement(
                    tenant_id,
                    ctx.currency,
                    Category,
                    exists(
                        select(CategorySubcategory.category_id).where(
                            CategorySubcategory.tenant_id == tenant_id,
                            CategorySubcategory.subcategory_id == ProductPlacement.subcategory_id,
                            CategorySubcategory.category_id == Category.id,
                        )
                    ).correlate(ProductPlacement, Category),
                    query=query,
                ),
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
        query: CatalogQuery | None = None,
    ) -> CatalogPage | None:
        ctx = await self.context(tenant_id)
        if ctx is None:
            return None
        visible_category = _has_visible_placement(
            tenant_id,
            ctx.currency,
            Category,
            exists(
                select(CategorySubcategory.category_id).where(
                    CategorySubcategory.tenant_id == tenant_id,
                    CategorySubcategory.subcategory_id == ProductPlacement.subcategory_id,
                    CategorySubcategory.category_id == Category.id,
                )
            ).correlate(ProductPlacement, Category),
            query=query,
        )
        parent = await self._session.scalar(
            select(Category.id).where(
                *_live(Category, tenant_id), Category.id == category_id, visible_category
            )
        )
        if parent is None:
            return None
        stmt = (
            select(Subcategory.id, Subcategory.name_i18n, Subcategory.media)
            .join(CategorySubcategory, CategorySubcategory.subcategory_id == Subcategory.id)
            .join(Category, Category.id == CategorySubcategory.category_id)
            .where(
                *_live(Subcategory, tenant_id),
                *_live(Category, tenant_id),
                CategorySubcategory.tenant_id == tenant_id,
                CategorySubcategory.category_id == category_id,
                # fix-wave III task 3: a subcategory without a visible product is hidden
                # (shown once under each of its categories, the EXISTS cannot duplicate).
                _has_visible_placement(
                    tenant_id,
                    ctx.currency,
                    Subcategory,
                    ProductPlacement.subcategory_id == Subcategory.id,
                ),
            )
            .order_by(Subcategory.sort_order, Subcategory.created_at, Subcategory.id)
        )
        rows, current, pages, total = await self._paginate(stmt, page=page, per_page=per_page)
        entries = tuple(
            CatalogEntry(
                id=r.id,
                name=get_localized(r.name_i18n, lang, ctx.default_language),
                media_key=_card_photo(r.media),
            )
            for r in rows
        )
        return CatalogPage(entries=entries, page=current, pages=pages, total=total)

    async def _subcategory(self, subcategory_id: UUID, tenant_id: UUID) -> Any:
        """The visible subcategory row (for its card photo, review B1)."""
        row = await self._session.execute(
            select(Subcategory).where(
                Subcategory.id == subcategory_id,
                Subcategory.tenant_id == tenant_id,
                Subcategory.is_active.is_(True),
                Subcategory.is_deleted.is_(False),
            )
        )
        return row.scalar_one_or_none()

    async def list_products(
        self,
        tenant_id: UUID,
        subcategory_id: UUID,
        lang: str,
        *,
        page: int = 1,
        per_page: int = PER_PAGE,
        query: CatalogQuery | None = None,
    ) -> CatalogPage | None:
        ctx = await self.context(tenant_id)
        if ctx is None:
            return None
        visible_subcategory = _has_visible_placement(
            tenant_id,
            ctx.currency,
            Subcategory,
            ProductPlacement.subcategory_id == Subcategory.id,
            query=query,
        )
        parent = await self._session.scalar(
            select(Subcategory.id).where(
                *_live(Subcategory, tenant_id),
                Subcategory.id == subcategory_id,
                visible_subcategory,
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
                # fix-wave III task 3: a product without a purchasable unit is hidden.
                _has_units(tenant_id),
                _priced(ProductPlacement, Product, ctx.currency),
                # task-01h: only the positions matching the active search filter
                *(_search_conditions(query, ctx.currency) if query is not None else []),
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
        sc = await self._subcategory(subcategory_id, tenant_id)
        return CatalogPage(
            entries=entries,
            page=current,
            pages=pages,
            total=total,
            media_key=_card_photo(sc.media) if sc is not None else None,
        )

    async def get_card(self, tenant_id: UUID, placement_id: UUID, lang: str) -> ProductCard | None:
        """Effective card of a live placement with a purchasable unit; ``None`` hides it.

        Availability counts live published units (the same predicate as the lists).
        """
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
                    _has_units(tenant_id),
                    _priced(ProductPlacement, Product, ctx.currency),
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
            or 0,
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
        (sort_order, created_at, id) among the visible ones; none -> ``None``
        («Недоступно»).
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
                _has_units(tenant_id),
                _priced(ProductPlacement, Product, ctx.currency),
            )
            .order_by(ProductPlacement.sort_order, ProductPlacement.created_at, ProductPlacement.id)
            .limit(1)
        )
        if placement_id is None:
            return None
        return await self.get_card(tenant_id, placement_id, lang)
