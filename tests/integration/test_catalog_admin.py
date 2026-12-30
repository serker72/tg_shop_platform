"""Integration tests of the catalog admin service against PostgreSQL (task-05).

CRUD, i18n default-key writes, copy placement (no product duplication), the restore
contract, category move, bulk operations (atomic + audited) and tenant isolation.
Permissions are a recording stub here (the real PermissionService is covered by its own
tests); the stub asserts the requested slugs and can deny them.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.models import (
    CategorySubcategory,
    Product,
    ProductItem,
    ProductPlacement,
)
from app.modules.catalog.repository import ProductPlacementRepository
from app.modules.catalog.service import (
    INVALID_SORT_ORDER,
    PLACEMENT_SORT_ORDER_MAX,
    CatalogService,
    PlacementCopyResult,
)
from app.modules.catalog.service_storefront import StorefrontService
from app.modules.iam.models import Tenant, TenantSettings, User
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.models import AuditLog
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.1", "R-III.4", "S-III.4")]

ACTOR = 900


class RecordingPermissions:
    def __init__(self) -> None:
        self.calls: list[tuple[str, UUID | None]] = []
        self.deny: set[str] = set()

    async def require(self, actor: int, slug: str, tenant_id: UUID | None = None) -> None:
        self.calls.append((slug, tenant_id))
        if slug in self.deny:
            raise PermissionDeniedError(slug, code="permission_denied")


def make_service(session: AsyncSession) -> tuple[CatalogService, RecordingPermissions]:
    permissions = RecordingPermissions()
    service = CatalogService(
        session, permissions=permissions, audit=SqlAuditLogger(), storage=AsyncMock()
    )
    return service, permissions


async def make_tenant(session: AsyncSession, *, language: str | None = None) -> UUID:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, default_language_code=language))
    await session.flush()
    return tenant.id


async def audit_count(session: AsyncSession, action: str, entity_type: str) -> int:
    stmt = (
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == action, AuditLog.entity_type == entity_type)
    )
    return int(await session.scalar(stmt) or 0)


async def test_crud_and_i18n_default_key(session: AsyncSession) -> None:
    service, permissions = make_service(session)
    tenant_id = await make_tenant(session, language="en")
    section = await service.create_section(ACTOR, tenant_id, name="Section")
    assert section.name_i18n == {"en": "Section"}
    category = await service.create_category(
        ACTOR, tenant_id, section_id=section.id, name="Category"
    )
    subcategory = await service.create_subcategory(ACTOR, tenant_id, name="Subcategory")
    await service.toggle_category_link(ACTOR, tenant_id, category.id, subcategory.id, linked=True)
    assert list(await service.category_subcategory_ids(ACTOR, tenant_id, category.id)) == [
        subcategory.id
    ]
    renamed = await service.rename_section(ACTOR, tenant_id, section.id, name="Renamed")
    assert renamed.name_i18n == {"en": "Renamed"}
    await service.toggle_category_link(ACTOR, tenant_id, category.id, subcategory.id, linked=False)
    await service.delete_category(ACTOR, tenant_id, category.id)
    await service.delete_subcategory(ACTOR, tenant_id, subcategory.id)
    await service.delete_section(ACTOR, tenant_id, section.id)
    assert (await service.list_sections(ACTOR, tenant_id)).rows == []
    assert ("products.create", tenant_id) in permissions.calls
    assert ("products.delete", tenant_id) in permissions.calls
    assert await audit_count(session, "product_change", "section") >= 3


async def test_i18n_global_default_language(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session, language=None)
    section = await service.create_section(ACTOR, tenant_id, name="Раздел")
    # NULL tenant default -> global Language.is_default (seeded 'ru')
    assert section.name_i18n == {"ru": "Раздел"}


async def test_move_category_between_sections(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    first = await service.create_section(ACTOR, tenant_id, name="One")
    second = await service.create_section(ACTOR, tenant_id, name="Two")
    category = await service.create_category(ACTOR, tenant_id, section_id=first.id, name="Cat")
    moved = await service.move_category(ACTOR, tenant_id, category.id, section_id=second.id)
    assert moved.section_id == second.id
    assert [
        c.id for c in (await service.list_categories(ACTOR, tenant_id, section_id=first.id)).rows
    ] == []


async def test_move_category_to_the_same_section_is_a_noop(session: AsyncSession) -> None:
    """task-01f: a move into the current section changes nothing (no audit, ``_noop``)."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    section = await service.create_section(ACTOR, tenant_id, name="Only")
    category = await service.create_category(ACTOR, tenant_id, section_id=section.id, name="Cat")
    moved = await service.move_category(ACTOR, tenant_id, category.id, section_id=section.id)
    assert moved.section_id == section.id
    assert service._noop is True


async def test_move_category_to_a_missing_section_is_refused(session: AsyncSession) -> None:
    """task-01f: a missing target section -> ``section_not_found``; the category stays."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    section = await service.create_section(ACTOR, tenant_id, name="Only")
    category = await service.create_category(ACTOR, tenant_id, section_id=section.id, name="Cat")
    with pytest.raises(EntityNotFoundError) as caught:
        await service.move_category(ACTOR, tenant_id, category.id, section_id=uuid4())
    assert caught.value.code == "section_not_found"
    assert category.section_id == section.id


async def test_move_category_to_a_foreign_section_is_refused(session: AsyncSession) -> None:
    """task-01f: a section of another tenant is ``section_not_found`` (tenant scope)."""
    service, _ = make_service(session)
    tenant_a = await make_tenant(session)
    tenant_b = await make_tenant(session)
    own = await service.create_section(ACTOR, tenant_a, name="Own")
    foreign = await service.create_section(ACTOR, tenant_b, name="Foreign")
    category = await service.create_category(ACTOR, tenant_a, section_id=own.id, name="Cat")
    with pytest.raises(EntityNotFoundError) as caught:
        await service.move_category(ACTOR, tenant_a, category.id, section_id=foreign.id)
    assert caught.value.code == "section_not_found"
    assert category.section_id == own.id


async def test_zero_price_is_refused(session: AsyncSession) -> None:
    """Fix-wave (A2/B2): admin validation refuses zero prices (product and override);
    the DB CHECK >= 0 stays untouched (no migration)."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    # A refused creation rolls its transaction back (the shop currency is read FOR SHARE
    # inside it) - the fixture tenant has to survive that.
    await session.commit()
    with pytest.raises(ValidationError):
        await service.create_product(
            ACTOR,
            tenant_id,
            name="P",
            price_rub=Decimal("0"),
        )
    with pytest.raises(ValidationError):
        await service.create_product(
            ACTOR,
            tenant_id,
            name="P",
            price_rub=Decimal("1"),
            price_usd=Decimal("0.00"),  # a zero price in any column is still refused
        )
    product = await service.create_product(
        ACTOR,
        tenant_id,
        name="P",
        price_rub=Decimal("10"),
    )
    subcategory = await service.create_subcategory(ACTOR, tenant_id, name="S")
    placement = await service.create_placement(ACTOR, tenant_id, product.id, subcategory.id)
    with pytest.raises(ValidationError):
        await service.update_placement(ACTOR, tenant_id, placement.id, price_rub=Decimal("0"))
    assert await session.scalar(select(func.count()).select_from(Product)) == 1


async def test_copy_placement_and_restore_contract(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    product = await service.create_product(
        ACTOR,
        tenant_id,
        name="Product",
        price_rub=Decimal("10"),
    )
    source_sc = await service.create_subcategory(ACTOR, tenant_id, name="Source")
    target_sc = await service.create_subcategory(ACTOR, tenant_id, name="Target")
    placement = await service.create_placement(ACTOR, tenant_id, product.id, source_sc.id)
    await service.update_placement(
        ACTOR, tenant_id, placement.id, price_rub=Decimal("5"), description="Override"
    )
    copied = await service.copy_placement(ACTOR, tenant_id, placement.id, [target_sc.id])
    assert copied == PlacementCopyResult(copied=1, skipped=0)
    products = (await service.list_products(ACTOR, tenant_id)).rows
    assert len(products) == 1  # the product is never duplicated
    placements = (await service.list_placements(ACTOR, tenant_id, product.id)).rows
    assert len(placements) == 2
    target = next(p for p in placements if p.subcategory_id == target_sc.id)
    assert target.price_override_rub == Decimal("5.00")
    assert target.description_override_i18n == {"ru": "Override"}
    # copy again: live pair skipped (noop)
    assert await service.copy_placement(
        ACTOR, tenant_id, placement.id, [target_sc.id]
    ) == PlacementCopyResult(copied=0, skipped=1)
    # restore contract: soft-delete then re-place restores the tombstone, active again
    repo = ProductPlacementRepository(session)
    await repo.soft_delete(target)
    restored = await service.create_placement(ACTOR, tenant_id, product.id, target_sc.id)
    assert restored.id == target.id
    assert restored.is_deleted is False
    assert restored.is_active is True


async def test_bulk_operations_atomic_and_audited(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    ids = []
    for name in ("P1", "P2"):
        product = await service.create_product(
            ACTOR,
            tenant_id,
            name=name,
            price_rub=Decimal("1"),
        )
        ids.append(product.id)
    before = await audit_count(session, "price_change", "product")
    changed = await service.bulk_set_product_prices(
        ACTOR,
        tenant_id,
        ids,
        price_rub=Decimal("9"),
        price_usd=Decimal("9"),
        price_eur=Decimal("9"),
    )
    assert changed == 2
    assert await audit_count(session, "price_change", "product") == before + 2
    rows = (await session.scalars(select(Product).where(Product.id.in_(ids)))).all()
    assert all(p.price_rub == Decimal("9.00") for p in rows)
    assert await service.bulk_set_products_active(ACTOR, tenant_id, ids, flag=False) == 2
    rows = (await session.scalars(select(Product).where(Product.id.in_(ids)))).all()
    assert all(p.is_active is False for p in rows)


async def test_tenant_isolation(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_a = await make_tenant(session)
    tenant_b = await make_tenant(session)
    product = await service.create_product(
        ACTOR,
        tenant_b,
        name="Foreign",
        price_rub=Decimal("1"),
    )
    with pytest.raises(EntityNotFoundError) as caught:
        await service.get_product(ACTOR, tenant_a, product.id)
    assert caught.value.code == "product_not_found"
    assert (await service.list_products(ACTOR, tenant_a)).rows == []
    with pytest.raises(EntityNotFoundError):
        await service.delete_product(ACTOR, tenant_a, product.id)


async def test_denied_permission_creates_nothing(session: AsyncSession) -> None:
    service, permissions = make_service(session)
    tenant_id = await make_tenant(session)
    permissions.deny.add("products.create")
    with pytest.raises(PermissionDeniedError):
        await service.create_section(ACTOR, tenant_id, name="Denied")
    assert (await service.list_sections(ACTOR, tenant_id)).rows == []


async def test_delete_section_with_categories_blocked(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    section = await service.create_section(ACTOR, tenant_id, name="Section")
    await service.create_category(ACTOR, tenant_id, section_id=section.id, name="Cat")
    from app.shared_kernel.domain.exceptions import DomainError

    with pytest.raises(DomainError) as caught:
        await service.delete_section(ACTOR, tenant_id, section.id)
    assert caught.value.code == "section_not_empty"


async def test_placement_unique_survives_soft_delete_at_db_level(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    product = await service.create_product(
        ACTOR,
        tenant_id,
        name="Product",
        price_rub=Decimal("1"),
    )
    subcategory = await service.create_subcategory(ACTOR, tenant_id, name="Sub")
    placement = await service.create_placement(ACTOR, tenant_id, product.id, subcategory.id)
    await service.delete_placement(ACTOR, tenant_id, placement.id)
    count = await session.scalar(
        select(func.count())
        .select_from(ProductPlacement)
        .where(
            ProductPlacement.product_id == product.id,
            ProductPlacement.subcategory_id == subcategory.id,
        )
    )
    assert count == 1  # tombstone keeps the UNIQUE slot
    restored = await service.create_placement(ACTOR, tenant_id, product.id, subcategory.id)
    assert restored.id == placement.id


async def _product_with_placement(
    service: CatalogService, tenant_id: UUID, name: str = "P"
) -> tuple[UUID, UUID, UUID]:
    product = await service.create_product(
        ACTOR,
        tenant_id,
        name=name,
        price_rub=Decimal("10"),
    )
    sc = await service.create_subcategory(ACTOR, tenant_id, name=f"S-{name}")
    placement = await service.create_placement(ACTOR, tenant_id, product.id, sc.id)
    return product.id, sc.id, placement.id


async def test_cross_tenant_copy_rejected(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_a = await make_tenant(session)
    tenant_b = await make_tenant(session)
    _, sc_b, placement_b = await _product_with_placement(service, tenant_b, "B")
    with pytest.raises(EntityNotFoundError) as caught:
        await service.copy_placement(ACTOR, tenant_a, placement_b, [sc_b])
    assert caught.value.code == "placement_not_found"


async def test_bulk_batch_with_foreign_id_is_atomic(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    product, _, _ = await _product_with_placement(service, tenant_id, "Own")
    foreign = uuid4()
    with pytest.raises(EntityNotFoundError):
        await service.bulk_set_product_prices(
            ACTOR,
            tenant_id,
            [product, foreign],
            price_rub=Decimal("99"),
            price_usd=Decimal("9"),
            price_eur=Decimal("9"),
        )
    row = (await session.scalars(select(Product).where(Product.id == product))).one()
    assert row.price_rub == Decimal("10.00")  # unchanged: batch aborted before commit


async def test_partial_clear_and_description_key_preserved(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session, language="ru")
    _, _, placement_id = await _product_with_placement(service, tenant_id)
    await service.update_placement(
        ACTOR,
        tenant_id,
        placement_id,
        price_rub=Decimal("5"),
        price_usd=Decimal("2"),
        price_eur=Decimal("3"),
    )
    placement = await service.get_placement(ACTOR, tenant_id, placement_id)
    placement.description_override_i18n = {"ru": "Старое", "en": "Old"}
    await session.flush()
    await service.update_placement(
        ACTOR,
        tenant_id,
        placement_id,
        price_rub=Decimal("9"),
        clear_price_usd=True,
        description="",
    )
    placement = await service.get_placement(ACTOR, tenant_id, placement_id)
    assert placement.price_override_rub == Decimal("9.00")
    assert placement.price_override_usd is None
    assert placement.price_override_eur == Decimal("3.00")
    assert placement.description_override_i18n == {"en": "Old"}


async def test_delete_subcategory_keeps_m2m_links(session: AsyncSession) -> None:
    """Task 3: soft delete keeps the CategorySubcategory links; they return with the restore."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    section = await service.create_section(ACTOR, tenant_id, name="Sec")
    category = await service.create_category(ACTOR, tenant_id, section_id=section.id, name="Cat")
    subcategory = await service.create_subcategory(ACTOR, tenant_id, name="Sub")
    await service.toggle_category_link(ACTOR, tenant_id, category.id, subcategory.id, linked=True)
    await service.delete_subcategory(ACTOR, tenant_id, subcategory.id)
    # the physical link row survives the soft delete of the subcategory
    linked = await session.scalar(
        select(func.count())
        .select_from(CategorySubcategory)
        .where(
            CategorySubcategory.category_id == category.id,
            CategorySubcategory.subcategory_id == subcategory.id,
        )
    )
    assert linked == 1
    await service.restore_subcategory(ACTOR, tenant_id, subcategory.id)
    assert list(await service.category_subcategory_ids(ACTOR, tenant_id, category.id)) == [
        subcategory.id
    ]


async def test_delete_category_blocked_by_active_links(session: AsyncSession) -> None:
    """Task 3: an active linked subcategory OR an active placement in a linked subcategory
    refuses the deletion (``category_in_use``); without them the category is soft deleted."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    section = await service.create_section(ACTOR, tenant_id, name="Sec")
    category = await service.create_category(ACTOR, tenant_id, section_id=section.id, name="Cat")
    product_id, subcategory_id, placement_id = await _product_with_placement(service, tenant_id)
    await service.toggle_category_link(ACTOR, tenant_id, category.id, subcategory_id, linked=True)
    # an active placement in a linked subcategory (ids are read before the rollback expires
    # the ORM objects: ``_transaction`` rolls the session back on a DomainError)
    category_id, subcategory_id_live = category.id, subcategory_id
    with pytest.raises(DomainError) as caught:
        await service.delete_category(ACTOR, tenant_id, category_id)
    assert caught.value.code == "category_in_use"
    category_row = await service.categories.get_by_id(category_id)
    assert category_row is not None and category_row.is_deleted is False
    await service.delete_placement(ACTOR, tenant_id, placement_id)
    # the subcategory itself is still an active link
    with pytest.raises(DomainError) as caught:
        await service.delete_category(ACTOR, tenant_id, category_id)
    assert caught.value.code == "category_in_use"
    await service.toggle_category_link(
        ACTOR, tenant_id, category_id, subcategory_id_live, linked=False
    )
    await service.delete_category(ACTOR, tenant_id, category_id)
    assert (await service.list_categories(ACTOR, tenant_id)).rows == []
    # the deleted category keeps its own section link and comes back with the restore
    await service.restore_category(ACTOR, tenant_id, category_id)
    assert [row.id for row in (await service.list_categories(ACTOR, tenant_id)).rows] == [
        category_id
    ]


async def test_delete_product_blocked_by_active_placement(session: AsyncSession) -> None:
    """Task 3: an active placement refuses ``delete_product`` (``product_in_use``); the
    product is deleted once the placement is gone."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    product_id, _, placement_id = await _product_with_placement(service, tenant_id)
    with pytest.raises(DomainError) as caught:
        await service.delete_product(ACTOR, tenant_id, product_id)
    assert caught.value.code == "product_in_use"
    assert (await service.get_product(ACTOR, tenant_id, product_id)).is_deleted is False
    await service.delete_placement(ACTOR, tenant_id, placement_id)
    await service.delete_product(ACTOR, tenant_id, product_id)
    assert (await service.list_products(ACTOR, tenant_id)).rows == []


async def test_delete_subcategory_blocked_by_active_placement(session: AsyncSession) -> None:
    """Task 3: an active placement refuses ``delete_subcategory`` (``subcategory_in_use``)."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    _, subcategory_id, placement_id = await _product_with_placement(service, tenant_id)
    with pytest.raises(DomainError) as caught:
        await service.delete_subcategory(ACTOR, tenant_id, subcategory_id)
    assert caught.value.code == "subcategory_in_use"
    await service.delete_placement(ACTOR, tenant_id, placement_id)
    await service.delete_subcategory(ACTOR, tenant_id, subcategory_id)
    assert (await service.list_subcategories(ACTOR, tenant_id)).rows == []


async def test_bulk_placement_prices_and_restore_reset(session: AsyncSession) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    product, sc, placement_id = await _product_with_placement(service, tenant_id)
    sc2 = await service.create_subcategory(ACTOR, tenant_id, name="S2")
    placement2 = await service.create_placement(ACTOR, tenant_id, product, sc2.id)
    changed = await service.bulk_set_placement_prices(
        ACTOR,
        tenant_id,
        [placement_id, placement2.id],
        price_rub=Decimal("7"),
        price_usd=None,
        price_eur=None,
    )
    assert changed == 2
    assert await audit_count(session, "price_change", "product_placement") >= 2
    # restore resets overrides to a clean slate
    await service.update_placement(ACTOR, tenant_id, placement_id, price_rub=Decimal("5"))
    repo = ProductPlacementRepository(session)
    placement = await service.get_placement(ACTOR, tenant_id, placement_id)
    await repo.soft_delete(placement)
    restored = await service.create_placement(ACTOR, tenant_id, product, sc)
    assert restored.id == placement_id
    assert restored.price_override_rub is None
    assert restored.is_active is True


async def test_bulk_mid_batch_rollback(
    session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    ids = []
    for name in ("P1", "P2"):
        product = await service.create_product(
            ACTOR,
            tenant_id,
            name=name,
            price_rub=Decimal("1"),
        )
        ids.append(product.id)
    before = await audit_count(session, "price_change", "product")

    async def boom(*args: object, **kwargs: object) -> None:
        raise SQLAlchemyError("injected mid-batch failure")

    monkeypatch.setattr(session, "flush", boom)
    with pytest.raises(DomainError) as caught:
        await service.bulk_set_product_prices(
            ACTOR,
            tenant_id,
            ids,
            price_rub=Decimal("9"),
            price_usd=Decimal("9"),
            price_eur=Decimal("9"),
        )
    assert caught.value.code == "catalog_save_failed"
    monkeypatch.undo()
    # full rollback: no partial audit, no partial price change
    assert await audit_count(session, "price_change", "product") == before
    rows = (await session.scalars(select(Product).where(Product.id.in_(ids)))).all()
    assert all(p.price_rub == Decimal("1.00") for p in rows)


async def test_inactive_shop_catalog_is_editable(session: AsyncSession) -> None:
    """Intentional: admins may edit an INACTIVE shop's catalog (showcase gated in task-07)."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    tenant = (await session.scalars(select(Tenant).where(Tenant.id == tenant_id))).one()
    tenant.is_active = False
    await session.flush()
    section = await service.create_section(ACTOR, tenant_id, name="Inactive")
    assert section.name_i18n == {"ru": "Inactive"}
    product = await service.create_product(
        ACTOR,
        tenant_id,
        name="P",
        price_rub=Decimal("1"),
    )
    assert product.id is not None


async def test_update_placement_sort_order_is_saved_and_audited(session: AsyncSession) -> None:
    """BF1 (D5): ``sort_order`` is validated, stored and audited in the placement payload."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    product = await service.create_product(
        ACTOR,
        tenant_id,
        name="Product",
        price_rub=Decimal("10"),
    )
    subcategory = await service.create_subcategory(ACTOR, tenant_id, name="Sub")
    placement = await service.create_placement(ACTOR, tenant_id, product.id, subcategory.id)
    assert placement.sort_order == 0

    await service.update_placement(
        ACTOR, tenant_id, placement.id, sort_order=PLACEMENT_SORT_ORDER_MAX
    )
    stored = await service.get_placement(ACTOR, tenant_id, placement.id)
    assert stored.sort_order == PLACEMENT_SORT_ORDER_MAX
    row = (
        await session.scalars(
            select(AuditLog)
            .where(AuditLog.entity_id == placement.id, AuditLog.action == "product_change")
            .order_by(AuditLog.created_at.desc())
        )
    ).first()
    assert row is not None and row.payload is not None
    assert row.payload["sort_order"] == PLACEMENT_SORT_ORDER_MAX

    with pytest.raises(ValidationError) as caught:
        await service.update_placement(ACTOR, tenant_id, placement.id, sort_order=-1)
    assert caught.value.code == INVALID_SORT_ORDER
    assert (await service.get_placement(ACTOR, tenant_id, placement.id)).sort_order == (
        PLACEMENT_SORT_ORDER_MAX
    )

    # the copy carries the sort order; a repeated copy reports the skipped live pair
    other = await service.create_subcategory(ACTOR, tenant_id, name="Other")
    assert await service.copy_placement(ACTOR, tenant_id, placement.id, [other.id]) == (
        PlacementCopyResult(copied=1, skipped=0)
    )
    placements = (await service.list_placements(ACTOR, tenant_id, product.id)).rows
    assert next(p for p in placements if p.subcategory_id == other.id).sort_order == (
        PLACEMENT_SORT_ORDER_MAX
    )
    assert await service.copy_placement(ACTOR, tenant_id, placement.id, [other.id, other.id]) == (
        PlacementCopyResult(copied=0, skipped=1)
    )


# --- task 3 fix-wave: soft delete / restore edge cases (not run by `make test-unit-dev`) -------


async def test_delete_product_blocked_only_by_items_on_sale(session: AsyncSession) -> None:
    """An AVAILABLE unit blocks ``delete_product`` (``product_in_use``); a SOLD unit is history
    and does not block it."""
    from sqlalchemy import update

    from app.modules.catalog.models import ProductItem
    from app.modules.catalog.service_items import CatalogItemsService

    service, _ = make_service(session)
    items = CatalogItemsService(
        session, permissions=RecordingPermissions(), audit=SqlAuditLogger(), storage=AsyncMock()
    )
    tenant_id = await make_tenant(session)
    # upload_item resolves the actor's users.id (no silent create) - as in test_catalog_items.
    if (
        await session.scalars(select(User.id).where(User.telegram_user_id == ACTOR))
    ).one_or_none() is None:
        session.add(User(telegram_user_id=ACTOR))
        await session.flush()
    product = await service.create_product(ACTOR, tenant_id, name="P", price_rub=Decimal("10"))
    item = await items.upload_item(ACTOR, tenant_id, product.id, files=[(b"x", "photo")])
    # the ids are read before the refused delete rolls the session back and expires the objects
    product_id, item_id = product.id, item.id
    with pytest.raises(DomainError) as caught:
        await service.delete_product(ACTOR, tenant_id, product_id)
    assert caught.value.code == "product_in_use"
    await session.execute(
        update(ProductItem).where(ProductItem.id == item_id).values(status="SOLD")
    )
    await session.commit()
    await service.delete_product(ACTOR, tenant_id, product_id)
    # the live read hides tombstones: the product is gone from the catalog
    with pytest.raises(DomainError) as gone:
        await service.get_product(ACTOR, tenant_id, product_id)
    assert gone.value.code == "product_not_found"
    tombstone = await service.products.get_by_id(product_id, include_deleted=True)
    assert tombstone is not None and tombstone.is_deleted is True


async def test_list_deleted_ignores_live_rows_beyond_the_cap(session: AsyncSession) -> None:
    """``list_deleted_*`` filters tombstones in SQL: 100+ live rows do not push the single
    tombstone out of the window and do not lie about ``truncated``."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    victim = await service.create_section(ACTOR, tenant_id, name="Victim")
    for index in range(101):
        await service.create_section(ACTOR, tenant_id, name=f"Live {index}")
    await service.delete_section(ACTOR, tenant_id, victim.id)
    page = await service.list_deleted_sections(ACTOR, tenant_id)
    assert [row.id for row in page.rows] == [victim.id]
    assert page.truncated is False


async def test_restore_category_under_deleted_section_is_allowed(session: AsyncSession) -> None:
    """A category is restored while its section is still deleted (decision: no skip); after the
    section is restored the category is back in the section list."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    section = await service.create_section(ACTOR, tenant_id, name="Sec")
    category = await service.create_category(ACTOR, tenant_id, section_id=section.id, name="Cat")
    await service.delete_category(ACTOR, tenant_id, category.id)
    await service.delete_section(ACTOR, tenant_id, section.id)
    await service.restore_category(ACTOR, tenant_id, category.id)
    restored = await service.categories.get_by_id(category.id, include_deleted=True)
    assert restored is not None
    assert restored.is_deleted is False and restored.is_active is False
    await service.restore_section(ACTOR, tenant_id, section.id)
    assert [
        row.id
        for row in (await service.list_categories(ACTOR, tenant_id, section_id=section.id)).rows
    ] == [category.id]


async def test_reorder_products_follows_the_given_order_and_lists_it(
    session: AsyncSession,
) -> None:
    """``reorder_products`` writes ``products.sort_order`` by the given ``product_ids``
    without touching ``product_placements.sort_order`` (BF1), and ``list_products`` follows it."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    ids = []
    for name in ("A", "B", "C"):
        product, _, _ = await _product_with_placement(service, tenant_id, name)
        ids.append(product)
    listed = [p.id for p in (await service.list_products(ACTOR, tenant_id)).rows]
    assert set(listed) == set(ids)  # before the manual order: created_at/id (same timestamp here)

    changed = await service.reorder_products(ACTOR, tenant_id, [ids[2], ids[0], ids[1]])
    assert changed == 3

    product_rows = (
        await session.execute(select(Product).where(Product.tenant_id == tenant_id))
    ).scalars()
    assert {r.id: r.sort_order for r in product_rows} == {ids[2]: 0, ids[0]: 1, ids[1]: 2}
    # BF1 invariant: product_placements.sort_order is untouched by reorder_products.
    placement_rows = (
        await session.execute(
            select(ProductPlacement).where(ProductPlacement.tenant_id == tenant_id)
        )
    ).scalars()
    assert {r.product_id: r.sort_order for r in placement_rows} == {
        ids[0]: 0,
        ids[1]: 0,
        ids[2]: 0,
    }
    listed = [p.id for p in (await service.list_products(ACTOR, tenant_id)).rows]
    assert listed == [ids[2], ids[0], ids[1]]

    # a foreign product id is refused on the server, nothing is reordered
    with pytest.raises(EntityNotFoundError):
        await service.reorder_products(ACTOR, tenant_id, [ids[0], uuid4()])
    product_rows = (
        await session.execute(select(Product).where(Product.tenant_id == tenant_id))
    ).scalars()
    assert {r.id: r.sort_order for r in product_rows} == {ids[2]: 0, ids[0]: 1, ids[1]: 2}


async def test_reorder_products_moves_unplaced_position_and_persists(
    session: AsyncSession,
) -> None:
    """Unplaced position (0 rows in ``product_placements``) moves via ``reorder_products``
    and stays at the new index when ``list_products`` reloads from the DB."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session)
    placed_a, _, _ = await _product_with_placement(service, tenant_id, "Placed-A")
    placed_b, _, _ = await _product_with_placement(service, tenant_id, "Placed-B")
    unplaced = await service.create_product(
        ACTOR, tenant_id, name="Unplaced", price_rub=Decimal("10")
    )

    changed = await service.reorder_products(ACTOR, tenant_id, [unplaced.id, placed_a, placed_b])
    assert changed == 3
    session.expire_all()
    listed = [p.id for p in (await service.list_products(ACTOR, tenant_id)).rows]
    assert listed == [unplaced.id, placed_a, placed_b]
    placements_for_unplaced = (
        await session.execute(
            select(ProductPlacement).where(ProductPlacement.product_id == unplaced.id)
        )
    ).scalars()
    assert list(placements_for_unplaced) == []


async def test_storefront_order_keeps_placement_sort_order_after_reorder_products(
    session: AsyncSession,
) -> None:
    """BF1 invariant: storefront subcategory order stays driven by
    ``product_placements.sort_order`` even after ``reorder_products`` changes
    ``products.sort_order``."""
    service, _ = make_service(session)
    tenant_id = await make_tenant(session, language="ru")
    settings_row = (
        await session.execute(select(TenantSettings).where(TenantSettings.tenant_id == tenant_id))
    ).scalar_one()
    settings_row.is_store_open = True
    sc = await service.create_subcategory(ACTOR, tenant_id, name="Sub")
    prod_a = await service.create_product(ACTOR, tenant_id, name="A", price_rub=Decimal("10"))
    prod_b = await service.create_product(ACTOR, tenant_id, name="B", price_rub=Decimal("10"))
    pl_a = await service.create_placement(ACTOR, tenant_id, prod_a.id, sc.id)
    pl_b = await service.create_placement(ACTOR, tenant_id, prod_b.id, sc.id)
    for pid in (prod_a.id, prod_b.id):
        session.add(
            ProductItem(
                tenant_id=tenant_id,
                product_id=pid,
                media_type="photo",
                media={"files": [{"key": f"catalog/items/{uuid4().hex}.jpg", "kind": "photo"}]},
                is_published=True,
                status="AVAILABLE",
            )
        )
    await session.flush()

    await service.update_placement(ACTOR, tenant_id, pl_a.id, sort_order=10)
    await service.update_placement(ACTOR, tenant_id, pl_b.id, sort_order=5)
    await service.reorder_products(ACTOR, tenant_id, [prod_a.id, prod_b.id])

    catalog_order = [p.id for p in (await service.list_products(ACTOR, tenant_id)).rows]
    assert catalog_order == [prod_a.id, prod_b.id]

    storefront = StorefrontService(session)
    page = await storefront.list_products(tenant_id, sc.id, "ru")
    assert page is not None
    assert [entry.product_id for entry in page.entries] == [prod_b.id, prod_a.id]
