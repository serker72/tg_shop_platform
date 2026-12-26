"""Catalog repositories (milestone III, task-04). They never commit: the caller owns
the transaction. Hard DELETE of business entities is forbidden - only ``soft_delete``.

Every business entity gets a scoped :class:`BaseRepository` descendant: the tenant
filter is pushed into SQL through the physical ``tenant_id`` column
(``tenant_column="tenant_id"``), pages are capped by ``MAX_SCOPED_LIMIT`` and report
``truncated``. ``category_subcategories`` is a pure M2M link (the ``RolePermission``
pattern: no ``BusinessEntity``, no timestamps), so it gets a plain link repository -
``BaseRepository`` is not applicable to it.
"""

from __future__ import annotations

import uuid
import uuid as uuid_lib
from collections.abc import Sequence
from operator import attrgetter
from typing import Any, cast

from sqlalchemy import Text, delete, func, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import (
    Category,
    CategorySubcategory,
    Product,
    ProductItem,
    ProductPlacement,
    Section,
    Subcategory,
)
from app.shared_kernel.domain.base_entity import BusinessEntity
from app.shared_kernel.domain.exceptions import EntityNotFoundError
from app.shared_kernel.domain.media_fetch import escape_like
from app.shared_kernel.domain.tenant import TenantScope
from app.shared_kernel.infrastructure.base_repository import (
    MAX_SCOPED_LIMIT,
    BaseRepository,
    ScopedPage,
)

__all__ = [
    "CategoryRepository",
    "CategorySubcategoryRepository",
    "ProductItemRepository",
    "ProductPlacementRepository",
    "ProductRepository",
    "SectionRepository",
    "SubcategoryRepository",
]

#: Post-read tenant verification accessor (every catalog business table has the column).
_TENANT_OF = attrgetter("tenant_id")


class _ScopedCatalogRepository[T: BusinessEntity](BaseRepository[T]):
    """Tenant-scoped reads over the physical ``tenant_id`` column."""

    async def list_for_tenant(
        self,
        scope: TenantScope,
        *,
        limit: int | None = None,
        offset: int = 0,
        include_deleted: bool = False,
        only_deleted: bool = False,
    ) -> ScopedPage[T]:
        """Page of the caller's tenant rows; foreign rows never enter the window.

        ``only_deleted=True`` - the tombstones only (the «Удалённые» windows, task 3).
        """
        if only_deleted:
            return await self.list_deleted(scope, limit=limit, offset=offset)
        page = await self.list(
            include_deleted=include_deleted,
            limit=limit,
            offset=offset,
            scope=scope,
            tenant_of=lambda row: cast(uuid.UUID, _TENANT_OF(row)),
            tenant_column="tenant_id",
        )
        return cast(ScopedPage[T], page)

    async def list_deleted(
        self,
        scope: TenantScope,
        *conditions: Any,
        limit: int | None = None,
        offset: int = 0,
    ) -> ScopedPage[T]:
        """Tombstones of the tenant (``is_deleted IS true``) - the filter is in SQL, BEFORE the
        page window, so ``truncated`` is honest (``list_filtered`` pattern)."""
        cap = min(limit or MAX_SCOPED_LIMIT, MAX_SCOPED_LIMIT)
        stmt = (
            select(self._model)
            .where(
                cast(Any, self._model).tenant_id == scope.tenant_id,
                self._model.is_deleted.is_(True),
                *conditions,
            )
            .order_by(self._model.created_at, self._model.id)
            .limit(cap + 1)
            .offset(offset)
        )
        rows = list((await self._session.scalars(stmt)).all())
        for row in rows[:cap]:
            scope.ensure_owns(cast(uuid.UUID, _TENANT_OF(row)))
        return ScopedPage(rows=rows[:cap], truncated=len(rows) > cap, limit=cap)

    async def list_filtered(
        self, scope: TenantScope, *conditions: Any, limit: int = MAX_SCOPED_LIMIT
    ) -> ScopedPage[T]:
        """Tenant-scoped page with extra SQL filters applied BEFORE the window.

        Filtering after pagination would hide matching rows beyond the cap and silently
        drop them; here the tenant + conditions are in the WHERE, so ``truncated`` is
        honest (one extra row is fetched to detect it).
        """
        cap = min(limit, MAX_SCOPED_LIMIT)
        stmt = (
            self._base_stmt()
            .where(cast(Any, self._model).tenant_id == scope.tenant_id, *conditions)
            .order_by(self._model.created_at, self._model.id)
            .limit(cap + 1)
        )
        rows = list((await self._session.scalars(stmt)).all())
        # Defense-in-depth: re-verify each row's tenant post-read (BaseRepository.list pattern).
        for row in rows[:cap]:
            scope.ensure_owns(cast(uuid.UUID, _TENANT_OF(row)))
        return ScopedPage(rows=rows[:cap], truncated=len(rows) > cap, limit=cap)

    async def count_filtered(self, scope: TenantScope, *conditions: Any) -> int:
        """``COUNT(*)`` of the tenant's alive rows matching ``conditions`` (same WHERE as
        :meth:`list_filtered`, no window - an indicator must not be capped)."""
        model = cast(Any, self._model)
        stmt = (
            select(func.count())
            .select_from(model)
            .where(model.tenant_id == scope.tenant_id, model.is_deleted.is_(False), *conditions)
        )
        return int(await self._session.scalar(stmt) or 0)

    async def stock_by_products(
        self,
        scope: TenantScope,
        product_ids: Sequence[uuid.UUID],
        *,
        uploaded_by: uuid.UUID | None = None,
    ) -> dict[uuid.UUID, tuple[int, int]]:
        """Stock counters per product (fix-wave III, task 5): ``{product_id: (available, total)}``
        where ``available`` counts AVAILABLE units and ``total`` every not deleted unit of
        the tenant. ONE ``GROUP BY`` query over all products (no N+1); soft-deleted units
        are never counted. ``uploaded_by`` narrows the counters to one author's units
        (the ``stock.view_own`` mode)."""
        if not product_ids:
            return {}
        conditions: list[Any] = [ProductItem.product_id.in_(product_ids)]
        if uploaded_by is not None:
            conditions.append(ProductItem.uploaded_by == uploaded_by)
        stmt = (
            select(
                ProductItem.product_id,
                func.count(),
                func.count().filter(ProductItem.status == "AVAILABLE"),
            )
            .where(
                ProductItem.tenant_id == scope.tenant_id,
                ProductItem.is_deleted.is_(False),
                *conditions,
            )
            .group_by(ProductItem.product_id)
        )
        return {
            product_id: (int(available), int(total))
            for product_id, total, available in (await self._session.execute(stmt)).all()
        }

    async def list_by_ids(self, scope: TenantScope, ids: Sequence[uuid.UUID]) -> Sequence[T]:
        """Batch fetch of the caller's tenant rows by id (IN query, no N+1)."""
        if not ids:
            return []
        stmt = self._base_stmt().where(
            cast(Any, self._model).tenant_id == scope.tenant_id,
            self._model.id.in_(ids),
        )
        return (await self._session.scalars(stmt)).all()


class SectionRepository(_ScopedCatalogRepository[Section]):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, Section)

    async def search_for_tenant(
        self,
        scope: TenantScope,
        *,
        query: str | None,
        limit: int,
        offset: int,
        exclude_id: uuid_lib.UUID | None = None,
    ) -> ScopedPage[Section]:
        """task-01f: server-side page of sections filtered by a case-insensitive substring of
        any localized name (``text(name_i18n)`` ILIKE), ordered ``created_at, id``. ``truncated``
        reports whether a next page exists."""
        stmt = (
            select(Section)
            .where(Section.tenant_id == scope.tenant_id, Section.is_deleted.is_(False))
            .order_by(Section.created_at, Section.id)
            .limit(limit)
            .offset(offset)
        )
        if query:
            stmt = stmt.where(
                sa_cast(Section.name_i18n, Text).ilike(f"%{escape_like(query)}%", escape="\\")
            )
        if exclude_id is not None:
            stmt = stmt.where(Section.id != exclude_id)
        rows = list((await self._session.execute(stmt)).scalars().all())
        has_next = False
        if len(rows) == limit:
            nxt = (
                select(func.count())
                .select_from(Section)
                .where(Section.tenant_id == scope.tenant_id, Section.is_deleted.is_(False))
                .offset(offset + limit)
                .limit(1)
            )
            if query:
                nxt = nxt.where(
                    sa_cast(Section.name_i18n, Text).ilike(f"%{escape_like(query)}%", escape="\\")
                )
            if exclude_id is not None:
                nxt = nxt.where(Section.id != exclude_id)
            has_next = bool((await self._session.execute(nxt)).scalar_one())
        for row in rows:
            scope.ensure_owns(row.id)
        return ScopedPage(rows=rows, truncated=has_next, limit=limit)


class CategoryRepository(_ScopedCatalogRepository[Category]):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, Category)

    async def list_for_section(
        self, scope: TenantScope, section_id: uuid.UUID, *, limit: int = MAX_SCOPED_LIMIT
    ) -> ScopedPage[Category]:
        return await self.list_filtered(scope, Category.section_id == section_id, limit=limit)


class SubcategoryRepository(_ScopedCatalogRepository[Subcategory]):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, Subcategory)

    async def search_for_tenant(
        self,
        scope: TenantScope,
        *,
        query: str | None = None,
        limit: int,
        offset: int,
        exclude_product_id: uuid_lib.UUID | None = None,
    ) -> ScopedPage[Subcategory]:
        """task-01g: server-side page of subcategories (``created_at, id``), optional
        case-insensitive substring over ``name_i18n``; ``exclude_product_id`` drops the
        subcategories the product is already placed into. ``truncated`` = a next page exists."""
        stmt = (
            select(Subcategory)
            .where(Subcategory.tenant_id == scope.tenant_id, Subcategory.is_deleted.is_(False))
            .order_by(Subcategory.sort_order, Subcategory.created_at, Subcategory.id)
            .limit(limit)
            .offset(offset)
        )
        if query:
            stmt = stmt.where(
                sa_cast(Subcategory.name_i18n, Text).ilike(f"%{escape_like(query)}%", escape="\\")
            )
        if exclude_product_id is not None:
            stmt = stmt.where(
                Subcategory.id.not_in(
                    select(ProductPlacement.subcategory_id).where(
                        ProductPlacement.product_id == exclude_product_id,
                        ProductPlacement.is_deleted.is_(False),
                    )
                )
            )
        rows = list((await self._session.execute(stmt)).scalars().all())
        has_next = False
        if len(rows) == limit:
            nxt = (
                select(func.count())
                .select_from(Subcategory)
                .where(Subcategory.tenant_id == scope.tenant_id, Subcategory.is_deleted.is_(False))
                .offset(offset + limit)
                .limit(1)
            )
            if query:
                nxt = nxt.where(
                    sa_cast(Subcategory.name_i18n, Text).ilike(
                        f"%{escape_like(query)}%", escape="\\"
                    )
                )
            if exclude_product_id is not None:
                nxt = nxt.where(
                    Subcategory.id.not_in(
                        select(ProductPlacement.subcategory_id).where(
                            ProductPlacement.product_id == exclude_product_id,
                            ProductPlacement.is_deleted.is_(False),
                        )
                    )
                )
            has_next = bool((await self._session.execute(nxt)).scalar_one())
        for row in rows:
            scope.ensure_owns(row.id)
        return ScopedPage(rows=rows, truncated=has_next, limit=limit)


class ProductRepository(_ScopedCatalogRepository[Product]):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, Product)


class ProductPlacementRepository(_ScopedCatalogRepository[ProductPlacement]):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, ProductPlacement)

    async def list_for_product(
        self, scope: TenantScope, product_id: uuid.UUID, *, limit: int = MAX_SCOPED_LIMIT
    ) -> ScopedPage[ProductPlacement]:
        return await self.list_filtered(
            scope, ProductPlacement.product_id == product_id, limit=limit
        )

    async def get_pair_any(
        self, product_id: uuid.UUID, subcategory_id: uuid.UUID
    ) -> ProductPlacement | None:
        """The pair's row INCLUDING tombstones: UNIQUE survives soft-delete, so the
        restore-vs-insert decision needs the deleted row too (task-05 restore contract)."""
        stmt = select(ProductPlacement).where(
            ProductPlacement.product_id == product_id,
            ProductPlacement.subcategory_id == subcategory_id,
        )
        return (await self._session.scalars(stmt)).one_or_none()


class ProductItemRepository(_ScopedCatalogRepository[ProductItem]):
    def __init__(self, session: AsyncSession) -> None:
        super().__init__(session, ProductItem)

    async def get_locked(self, item_id: uuid.UUID) -> ProductItem | None:
        """``SELECT ... FOR UPDATE`` with ``populate_existing`` so a concurrent purchase
        (task-08) cannot flip the row to SOLD between the check and the mutation."""
        stmt = (
            select(ProductItem)
            .where(ProductItem.id == item_id, ProductItem.is_deleted.is_(False))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return await self._session.scalar(stmt)


class CategorySubcategoryRepository:
    """Category <-> subcategory links: inserted and physically deleted (association
    rows carry no history; the ``RolePermission`` precedent). Every read and unlink is
    filtered by the caller's tenant in SQL."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def link(self, link: CategorySubcategory, *, scope: TenantScope) -> CategorySubcategory:
        """Create a category <-> subcategory link of the caller's tenant.

        Both parents must belong to the caller's tenant and be alive: a cross-tenant
        link is refused with :class:`TenantIsolationError` (the FKs cannot see a tenant
        mismatch), missing or soft-deleted parents raise ``EntityNotFoundError``.
        """
        scope.ensure_owns(link.tenant_id)
        row = (
            await self._session.execute(
                select(Category.tenant_id, Subcategory.tenant_id).where(
                    Category.id == link.category_id,
                    Category.is_deleted.is_(False),
                    Subcategory.id == link.subcategory_id,
                    Subcategory.is_deleted.is_(False),
                )
            )
        ).one_or_none()
        if row is None:
            raise EntityNotFoundError("category or subcategory not found", code="entity_not_found")
        scope.ensure_owns(row[0])
        scope.ensure_owns(row[1])
        self._session.add(link)
        await self._session.flush()
        return link

    async def unlink(
        self, category_id: uuid.UUID, subcategory_id: uuid.UUID, *, scope: TenantScope
    ) -> bool:
        """Remove one link of the caller's tenant; ``False`` when no row matched."""
        result = await self._session.execute(
            delete(CategorySubcategory).where(
                CategorySubcategory.category_id == category_id,
                CategorySubcategory.subcategory_id == subcategory_id,
                CategorySubcategory.tenant_id == scope.tenant_id,
            )
        )
        return bool(cast(Any, result).rowcount > 0)

    async def subcategory_ids(
        self, category_id: uuid.UUID, *, scope: TenantScope
    ) -> Sequence[uuid.UUID]:
        stmt = (
            select(CategorySubcategory.subcategory_id)
            .where(
                CategorySubcategory.category_id == category_id,
                CategorySubcategory.tenant_id == scope.tenant_id,
            )
            .order_by(CategorySubcategory.subcategory_id)
        )
        return (await self._session.scalars(stmt)).all()

    async def category_ids(
        self, subcategory_id: uuid.UUID, *, scope: TenantScope
    ) -> Sequence[uuid.UUID]:
        stmt = (
            select(CategorySubcategory.category_id)
            .where(
                CategorySubcategory.subcategory_id == subcategory_id,
                CategorySubcategory.tenant_id == scope.tenant_id,
            )
            .order_by(CategorySubcategory.category_id)
        )
        return (await self._session.scalars(stmt)).all()
