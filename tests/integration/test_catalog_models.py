"""Catalog tables against the migrated test database (milestone III, task-04).

Pattern of ``tests/integration/test_iam_models.py``: savepoint-session behaviour tests,
migration ring on a scratch database and the ``model_check`` schema comparison
(Alembic autogenerate compares neither CHECK constraints nor partial-index WHERE).
The copied model list includes the FK targets (Tenant, TenantSettings + Language,
SystemSettings) so the new columns of existing tables are verified here too.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import cast

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import MetaData, Table, create_engine, select, text
from sqlalchemy.exc import IntegrityError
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
from app.modules.catalog.repository import (
    CategorySubcategoryRepository,
    ProductItemRepository,
    ProductPlacementRepository,
    SectionRepository,
)
from app.modules.iam.models import Language, Tenant, TenantSettings, User
from app.modules.system.models import SINGLETON_ID, SystemSettings
from app.shared_kernel.domain.exceptions import EntityNotFoundError, TenantIsolationError
from app.shared_kernel.domain.tenant import TenantScope
from tests.integration.conftest import Query
from tests.integration.conftest import run_alembic as _alembic

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.4", "S-III.4")]

MODEL_CHECK_SCHEMA = "model_check"
CATALOG_ONLY_TABLES = (
    "sections",
    "categories",
    "subcategories",
    "category_subcategories",
    "products",
    "product_placements",
    "product_items",
)
#: model_check also copies the FK targets and the tables that gained new columns.
CATALOG_TABLES = (
    *CATALOG_ONLY_TABLES,
    "tenants",
    "tenant_settings",
    "languages",
    "system_settings",
    "users",
)
CATALOG_MODELS = (
    Section,
    Category,
    Subcategory,
    CategorySubcategory,
    Product,
    ProductPlacement,
    ProductItem,
    Tenant,
    TenantSettings,
    Language,
    SystemSettings,
    User,
)
PURCHASE_INDEX = "ix_product_items_purchase_pick"


async def _tenant(session: AsyncSession) -> Tenant:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid.uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    return tenant


async def _section(session: AsyncSession, tenant: Tenant) -> Section:
    section = Section(tenant_id=tenant.id, name_i18n={"ru": "Раздел"})
    session.add(section)
    await session.flush()
    return section


async def _category(session: AsyncSession, tenant: Tenant, section: Section) -> Category:
    category = Category(tenant_id=tenant.id, section_id=section.id, name_i18n={"ru": "Категория"})
    session.add(category)
    await session.flush()
    return category


async def _subcategory(session: AsyncSession, tenant: Tenant) -> Subcategory:
    subcategory = Subcategory(tenant_id=tenant.id, name_i18n={"ru": "Подкатегория"})
    session.add(subcategory)
    await session.flush()
    return subcategory


async def _product(session: AsyncSession, tenant: Tenant) -> Product:
    product = Product(
        tenant_id=tenant.id,
        name_i18n={"ru": "Товар"},
        price_rub=Decimal("100.00"),
        price_usd=Decimal("1.10"),
        price_eur=Decimal("1.00"),
    )
    session.add(product)
    await session.flush()
    return product


async def _item(
    session: AsyncSession,
    tenant: Tenant,
    product: Product,
    *,
    is_fixed: bool = False,
    is_published: bool = True,
    status: str = "AVAILABLE",
    created_at: datetime | None = None,
) -> ProductItem:
    item = ProductItem(
        tenant_id=tenant.id,
        product_id=product.id,
        media_type="photo",
        media=[{"file_id": "abc"}],
        is_fixed=is_fixed,
        is_published=is_published,
        status=status,
    )
    if created_at is not None:
        item.created_at = created_at
    session.add(item)
    await session.flush()
    return item


# --- defaults: Python default= (ORM insert) == server_default (raw insert) ---------------


async def test_catalog_defaults(session: AsyncSession) -> None:
    """ORM rows are created WITHOUT explicit localized texts: only then the
    comparison of Python ``default=`` (ORM insert) vs ``server_default`` (raw insert)
    is meaningful."""
    tenant = await _tenant(session)
    raw_tenant = await _tenant(session)
    section = Section(tenant_id=tenant.id)
    session.add(section)
    await session.flush()
    category = Category(tenant_id=tenant.id, section_id=section.id)
    subcategory = Subcategory(tenant_id=tenant.id)
    session.add_all([category, subcategory])
    await session.flush()
    product = Product(
        tenant_id=tenant.id,
        price_rub=Decimal("100.00"),
        price_usd=Decimal("1.10"),
        price_eur=Decimal("1.00"),
    )
    session.add(product)
    await session.flush()
    session.add(
        ProductPlacement(tenant_id=tenant.id, product_id=product.id, subcategory_id=subcategory.id)
    )
    session.add(
        ProductItem(
            tenant_id=tenant.id,
            product_id=product.id,
            media_type="photo",
            media=[{"file_id": "abc"}],
            is_published=True,
            status="AVAILABLE",
        )
    )
    await session.flush()

    await session.execute(
        text("INSERT INTO sections (id, tenant_id) VALUES (gen_random_uuid(), :t)"),
        {"t": raw_tenant.id},
    )
    await session.execute(
        text(
            "INSERT INTO categories (id, tenant_id, section_id) "
            "SELECT gen_random_uuid(), :t, id FROM sections WHERE tenant_id = :t"
        ),
        {"t": raw_tenant.id},
    )
    await session.execute(
        text("INSERT INTO subcategories (id, tenant_id) VALUES (gen_random_uuid(), :t)"),
        {"t": raw_tenant.id},
    )
    await session.execute(
        text(
            "INSERT INTO products (id, tenant_id, price_rub, price_usd, price_eur) "
            "VALUES (gen_random_uuid(), :t, 100.00, 1.10, 1.00)"
        ),
        {"t": raw_tenant.id},
    )
    await session.execute(
        text(
            "INSERT INTO product_placements (id, tenant_id, product_id, subcategory_id) "
            "SELECT gen_random_uuid(), :t, p.id, s.id FROM products p, subcategories s "
            "WHERE p.tenant_id = :t AND s.tenant_id = :t"
        ),
        {"t": raw_tenant.id},
    )
    await session.execute(
        text(
            "INSERT INTO product_items (id, tenant_id, product_id, media_type, media, "
            "is_published, status) SELECT gen_random_uuid(), :t, id, 'photo', "
            "'[{\"file_id\": \"abc\"}]'::jsonb, true, 'AVAILABLE' "
            "FROM products WHERE tenant_id = :t"
        ),
        {"t": raw_tenant.id},
    )

    async def rows(sql: str, tenant_id: uuid.UUID) -> list[tuple[object, ...]]:
        result = await session.execute(text(sql), {"t": tenant_id})
        return [tuple(row) for row in result]

    for table, columns, expected in (
        (
            "sections",
            "name_i18n, sort_order, is_active, is_deleted",
            ({}, 0, True, False),
        ),
        (
            "categories",
            "name_i18n, sort_order, is_active, is_deleted",
            ({}, 0, True, False),
        ),
        (
            "subcategories",
            "name_i18n, sort_order, is_active, is_deleted",
            ({}, 0, True, False),
        ),
        (
            "products",
            "name_i18n, media, is_unlimited, description_i18n, is_active, is_deleted",
            ({}, {}, False, None, True, False),
        ),
        (
            "product_placements",
            "sort_order, price_override_rub, price_override_usd, price_override_eur, "
            "description_override_i18n, is_active, is_deleted",
            (0, None, None, None, None, True, False),
        ),
        (
            "product_items",
            "is_fixed, description, is_active, is_deleted",
            (False, None, True, False),
        ),
    ):
        sql = f"SELECT {columns} FROM {table} WHERE tenant_id = :t"  # noqa: S608
        assert await rows(sql, tenant.id) == [expected], table
        assert await rows(sql, raw_tenant.id) == [expected], table


async def test_new_columns_defaults(session: AsyncSession) -> None:
    """tenants.requires_moderation / tenant_settings.currency / global flag."""
    orm_tenant = await _tenant(session)
    session.add(TenantSettings(tenant_id=orm_tenant.id))
    raw_tenant = await _tenant(session)
    await session.execute(
        text("INSERT INTO tenants (id, name, slug) VALUES (gen_random_uuid(), 'Raw', :s)"),
        {"s": f"raw-{uuid.uuid4().hex[:8]}"},
    )
    await session.execute(
        text(
            "INSERT INTO tenant_settings (id, tenant_id) SELECT gen_random_uuid(), id "
            "FROM tenants WHERE id <> :orm"
        ),
        {"orm": orm_tenant.id},
    )
    sql = (
        "SELECT t.requires_moderation, ts.currency FROM tenants t "
        "JOIN tenant_settings ts ON ts.tenant_id = t.id WHERE t.id = :t"
    )
    orm_row = (await session.execute(text(sql), {"t": orm_tenant.id})).one()
    raw_row = (await session.execute(text(sql), {"t": raw_tenant.id})).one()
    assert tuple(orm_row) == tuple(raw_row) == (False, "RUB")

    await session.execute(text("DELETE FROM system_settings"))
    await session.execute(
        text("INSERT INTO system_settings (id) VALUES (:id)"), {"id": SINGLETON_ID}
    )
    raw_flag = (
        await session.execute(text("SELECT global_requires_moderation FROM system_settings"))
    ).scalar_one()
    await session.execute(text("DELETE FROM system_settings"))
    session.add(SystemSettings(id=SINGLETON_ID))
    await session.flush()
    orm_flag = (
        await session.execute(text("SELECT global_requires_moderation FROM system_settings"))
    ).scalar_one()
    assert orm_flag is False and raw_flag is False


# --- CHECK / UNIQUE / FK behaviour --------------------------------------------------------


@pytest.mark.parametrize("currency", ["rub", "GBP", ""])
async def test_tenant_settings_currency_check(session: AsyncSession, currency: str) -> None:
    tenant = await _tenant(session)
    with pytest.raises(IntegrityError, match="ck_tenant_settings_currency"):
        async with session.begin_nested():
            session.add(TenantSettings(tenant_id=tenant.id, currency=currency))
            await session.flush()


@pytest.mark.parametrize("price_column", ["price_rub", "price_usd", "price_eur"])
async def test_product_price_non_negative(session: AsyncSession, price_column: str) -> None:
    tenant = await _tenant(session)
    prices = {"price_rub": Decimal("1"), "price_usd": Decimal("1"), "price_eur": Decimal("1")}
    prices[price_column] = Decimal("-0.01")
    with pytest.raises(IntegrityError, match=f"ck_products_{price_column}_non_negative"):
        async with session.begin_nested():
            session.add(Product(tenant_id=tenant.id, **prices))
            await session.flush()


@pytest.mark.parametrize(
    ("overrides", "constraint"),
    [
        ({"media_type": "text"}, "ck_product_items_media_type"),
        ({"status": "RESERVED"}, "ck_product_items_status"),
        ({"media": {}}, "ck_product_items_media_non_empty"),
        ({"media": []}, "ck_product_items_media_non_empty"),
    ],
)
async def test_product_item_checks(
    session: AsyncSession, overrides: dict[str, object], constraint: str
) -> None:
    tenant = await _tenant(session)
    product = await _product(session, tenant)
    values: dict[str, object] = {
        "tenant_id": tenant.id,
        "product_id": product.id,
        "media_type": "photo",
        "media": [{"file_id": "abc"}],
        "is_published": True,
        "status": "AVAILABLE",
    }
    values.update(overrides)
    with pytest.raises(IntegrityError, match=constraint):
        async with session.begin_nested():
            session.add(ProductItem(**values))
            await session.flush()


@pytest.mark.parametrize("media_literal", ["null", '""', "0", "false"])
async def test_product_item_media_scalar_rejected(
    session: AsyncSession, media_literal: str
) -> None:
    """jsonb scalars are not media: the strengthened CHECK rejects them."""
    tenant = await _tenant(session)
    product = await _product(session, tenant)
    with pytest.raises(IntegrityError, match="ck_product_items_media_non_empty"):
        async with session.begin_nested():
            await session.execute(
                text(
                    "INSERT INTO product_items (id, tenant_id, product_id, media_type, "
                    "media, is_published, status) VALUES (gen_random_uuid(), :t, :p, "
                    "'photo', CAST(:m AS jsonb), true, 'AVAILABLE')"
                ),
                {"t": tenant.id, "p": product.id, "m": media_literal},
            )


async def test_product_item_media_object_and_array_accepted(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    product = await _product(session, tenant)
    for media in ({"file_id": "abc"}, [{"file_id": "abc"}]):
        session.add(
            ProductItem(
                tenant_id=tenant.id,
                product_id=product.id,
                media_type="photo",
                media=media,
                is_published=True,
                status="AVAILABLE",
            )
        )
        await session.flush()


async def test_placement_unique(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    product = await _product(session, tenant)
    subcategory = await _subcategory(session, tenant)
    session.add(
        ProductPlacement(tenant_id=tenant.id, product_id=product.id, subcategory_id=subcategory.id)
    )
    await session.flush()
    with pytest.raises(IntegrityError, match="uq_product_placements_product_id_subcategory_id"):
        async with session.begin_nested():
            session.add(
                ProductPlacement(
                    tenant_id=tenant.id, product_id=product.id, subcategory_id=subcategory.id
                )
            )
            await session.flush()


async def test_placement_unique_survives_soft_delete(session: AsyncSession) -> None:
    """UNIQUE(product_id, subcategory_id) spans tombstones: re-placing the same pair
    is ``restore`` of the soft-deleted row, never a second INSERT."""
    tenant = await _tenant(session)
    product = await _product(session, tenant)
    subcategory = await _subcategory(session, tenant)
    repo = ProductPlacementRepository(session)
    placement = ProductPlacement(
        tenant_id=tenant.id, product_id=product.id, subcategory_id=subcategory.id
    )
    await repo.create(placement)
    await repo.soft_delete(placement)
    assert placement.is_deleted is True
    with pytest.raises(IntegrityError, match="uq_product_placements_product_id_subcategory_id"):
        async with session.begin_nested():
            session.add(
                ProductPlacement(
                    tenant_id=tenant.id, product_id=product.id, subcategory_id=subcategory.id
                )
            )
            await session.flush()
    await repo.restore(placement)
    assert placement.is_deleted is False
    # restore intentionally leaves is_active untouched (BaseRepository.restore):
    # re-activation is an explicit service decision, not a side effect.
    assert placement.is_active is False
    placement.is_active = True
    await session.flush()
    assert placement.is_active is True
    page = await repo.list_for_tenant(TenantScope(tenant_id=tenant.id))
    assert [row.id for row in page.rows] == [placement.id]


async def test_category_subcategory_pk(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    section = await _section(session, tenant)
    category = await _category(session, tenant, section)
    subcategory = await _subcategory(session, tenant)
    session.add(
        CategorySubcategory(
            category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant.id
        )
    )
    await session.flush()
    with pytest.raises(IntegrityError, match="pk_category_subcategories"):
        async with session.begin_nested():
            session.add(
                CategorySubcategory(
                    category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant.id
                )
            )
            await session.flush()


async def test_reference_fks_restrict(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    section = await _section(session, tenant)
    category = await _category(session, tenant, section)
    subcategory = await _subcategory(session, tenant)
    product = await _product(session, tenant)
    session.add(
        ProductPlacement(tenant_id=tenant.id, product_id=product.id, subcategory_id=subcategory.id)
    )
    await _item(session, tenant, product)
    session.expunge_all()
    for table, row_id, constraint in (
        ("sections", section.id, "fk_categories_section_id_sections"),
        (
            "subcategories",
            subcategory.id,
            "fk_product_placements_subcategory_id_subcategories",
        ),
        ("products", product.id, "fk_product_items_product_id_products"),
    ):
        with pytest.raises(IntegrityError, match=constraint):
            async with session.begin_nested():
                await session.execute(
                    text(f"DELETE FROM {table} WHERE id = :id"),  # noqa: S608
                    {"id": row_id},
                )
    assert category.id is not None


async def test_pure_links_cascade(session: AsyncSession) -> None:
    tenant = await _tenant(session)
    section = await _section(session, tenant)
    category = await _category(session, tenant, section)
    subcategory = await _subcategory(session, tenant)
    product = await _product(session, tenant)
    session.add_all(
        [
            CategorySubcategory(
                category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant.id
            ),
            ProductPlacement(
                tenant_id=tenant.id, product_id=product.id, subcategory_id=subcategory.id
            ),
        ]
    )
    await session.flush()
    category_id, product_id = category.id, product.id
    session.expunge_all()
    await session.execute(text("DELETE FROM categories WHERE id = :id"), {"id": category_id})
    await session.execute(text("DELETE FROM products WHERE id = :id"), {"id": product_id})
    for table, column, row_id in (
        ("category_subcategories", "category_id", category_id),
        ("product_placements", "product_id", product_id),
    ):
        count = (
            await session.execute(
                text(f"SELECT count(*) FROM {table} WHERE {column} = :id"),  # noqa: S608
                {"id": row_id},
            )
        ).scalar_one()
        assert count == 0, table


# --- purchase-pick selection ---------------------------------------------------------------


async def test_purchase_pick_order(session: AsyncSession) -> None:
    """ORDER BY is_fixed DESC, created_at ASC over AVAILABLE published live rows."""
    tenant = await _tenant(session)
    product = await _product(session, tenant)
    now = datetime.now(UTC)
    fixed = await _item(
        session, tenant, product, is_fixed=True, created_at=now - timedelta(hours=3)
    )
    old = await _item(session, tenant, product, created_at=now - timedelta(hours=2))
    new = await _item(session, tenant, product, created_at=now - timedelta(hours=1))
    await _item(session, tenant, product, status="SOLD")
    await _item(session, tenant, product, is_published=False)
    deleted = await _item(session, tenant, product)
    await ProductItemRepository(session).soft_delete(deleted)
    rows = (
        (
            await session.execute(
                select(ProductItem.id)
                .where(
                    ProductItem.product_id == product.id,
                    ProductItem.status == "AVAILABLE",
                    ProductItem.is_published.is_(True),
                    ProductItem.is_deleted.is_(False),
                )
                .order_by(ProductItem.is_fixed.desc(), ProductItem.created_at.asc())
            )
        )
        .scalars()
        .all()
    )
    assert list(rows) == [fixed.id, old.id, new.id]


# --- scoped repositories --------------------------------------------------------------------


async def test_section_repository_scoped(session: AsyncSession) -> None:
    tenant, foreign = await _tenant(session), await _tenant(session)
    first = await _section(session, tenant)
    second = await _section(session, tenant)
    await _section(session, foreign)
    repo = SectionRepository(session)
    page = await repo.list_for_tenant(TenantScope(tenant_id=tenant.id))
    assert {row.id for row in page.rows} == {first.id, second.id}
    assert page.truncated is False
    page = await repo.list_for_tenant(TenantScope(tenant_id=tenant.id), limit=1)
    assert len(page.rows) == 1 and page.truncated is True
    page = await repo.list_for_tenant(TenantScope(tenant_id=tenant.id), limit=500)
    assert page.limit == 100  # MAX_SCOPED_LIMIT cap
    empty = await repo.list_for_tenant(TenantScope(tenant_id=uuid.uuid4()))
    assert list(empty.rows) == []


async def test_category_subcategory_repository_scoped(session: AsyncSession) -> None:
    tenant, foreign = await _tenant(session), await _tenant(session)
    section = await _section(session, tenant)
    category = await _category(session, tenant, section)
    subcategory = await _subcategory(session, tenant)
    repo = CategorySubcategoryRepository(session)
    scope = TenantScope(tenant_id=tenant.id)
    await repo.link(
        CategorySubcategory(
            category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant.id
        ),
        scope=scope,
    )
    assert list(await repo.subcategory_ids(category.id, scope=scope)) == [subcategory.id]
    assert list(await repo.category_ids(subcategory.id, scope=scope)) == [category.id]
    foreign_scope = TenantScope(tenant_id=foreign.id)
    assert list(await repo.subcategory_ids(category.id, scope=foreign_scope)) == []
    assert await repo.unlink(category.id, subcategory.id, scope=foreign_scope) is False
    assert await repo.unlink(category.id, subcategory.id, scope=scope) is True
    assert list(await repo.subcategory_ids(category.id, scope=scope)) == []


async def test_category_subcategory_link_cross_tenant_rejected(session: AsyncSession) -> None:
    """All three mismatch combinations (link / category / subcategory) are refused."""
    tenant, foreign = await _tenant(session), await _tenant(session)
    section = await _section(session, tenant)
    category = await _category(session, tenant, section)
    subcategory = await _subcategory(session, tenant)
    foreign_section = await _section(session, foreign)
    foreign_category = await _category(session, foreign, foreign_section)
    foreign_subcategory = await _subcategory(session, foreign)
    repo = CategorySubcategoryRepository(session)
    scope = TenantScope(tenant_id=tenant.id)
    cases = (
        CategorySubcategory(
            category_id=category.id, subcategory_id=subcategory.id, tenant_id=foreign.id
        ),
        CategorySubcategory(
            category_id=foreign_category.id, subcategory_id=subcategory.id, tenant_id=tenant.id
        ),
        CategorySubcategory(
            category_id=category.id, subcategory_id=foreign_subcategory.id, tenant_id=tenant.id
        ),
    )
    for link in cases:
        with pytest.raises(TenantIsolationError) as caught:
            await repo.link(link, scope=scope)
        assert caught.value.code == "tenant_mismatch"
    assert list(await repo.subcategory_ids(category.id, scope=scope)) == []


async def test_category_subcategory_link_tombstone_parent_rejected(
    session: AsyncSession,
) -> None:
    """A soft-deleted category or subcategory cannot gain new links."""
    tenant = await _tenant(session)
    section = await _section(session, tenant)
    category = await _category(session, tenant, section)
    subcategory = await _subcategory(session, tenant)
    repo = CategorySubcategoryRepository(session)
    scope = TenantScope(tenant_id=tenant.id)
    link = CategorySubcategory(
        category_id=category.id, subcategory_id=subcategory.id, tenant_id=tenant.id
    )
    await session.execute(
        text("UPDATE categories SET is_deleted = true WHERE id = :id"), {"id": category.id}
    )
    with pytest.raises(EntityNotFoundError):
        await repo.link(link, scope=scope)
    await session.execute(
        text("UPDATE categories SET is_deleted = false WHERE id = :id"), {"id": category.id}
    )
    await session.execute(
        text("UPDATE subcategories SET is_deleted = true WHERE id = :id"),
        {"id": subcategory.id},
    )
    with pytest.raises(EntityNotFoundError):
        await repo.link(link, scope=scope)


# --- scratch database: migration ring and model/schema diff --------------------------------


def _has_column(query: Query, table: str, column: str) -> bool:
    return query(
        "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "  # noqa: S608
        f"AND table_name = '{table}' AND column_name = '{column}'"
    ) == [(1,)]


def test_catalog_migration_ring(scratch_db: tuple[str, Query]) -> None:
    url, query = scratch_db
    _alembic(url, command.upgrade, "head")
    regclasses = ", ".join(f"to_regclass('public.{name}')" for name in CATALOG_ONLY_TABLES)
    present = query(f"SELECT {regclasses}")  # noqa: S608
    assert all(value is not None for value in present[0])
    assert _has_column(query, "tenants", "requires_moderation")
    assert _has_column(query, "system_settings", "global_requires_moderation")
    assert _has_column(query, "tenant_settings", "currency")

    _alembic(url, command.downgrade, "20261212_1210")
    gone = query(f"SELECT {regclasses}")  # noqa: S608
    assert gone == [(None,) * len(CATALOG_ONLY_TABLES)]
    assert not _has_column(query, "tenants", "requires_moderation")
    assert not _has_column(query, "system_settings", "global_requires_moderation")
    assert not _has_column(query, "tenant_settings", "currency")

    _alembic(url, command.upgrade, "head")
    present = query(f"SELECT {regclasses}")  # noqa: S608
    assert all(value is not None for value in present[0])


def test_catalog_models_match_migrations(migrated_scratch_db: tuple[str, Query]) -> None:
    """Autogenerate reports no diff; CHECK constraints and every index definition
    (including the partial purchase-pick WHERE) are compared for exact equality
    between the migrated ``public`` schema and ``model_check`` built from the models.
    """
    from app.core.migrations_support import import_all_models, include_name, include_object
    from app.shared_kernel.infrastructure.database import Base

    import_all_models()
    url, _ = migrated_scratch_db
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            context = MigrationContext.configure(
                connection,
                opts={
                    "compare_type": True,
                    "compare_server_default": True,
                    "include_schemas": True,
                    "include_name": include_name,
                    "include_object": include_object,
                    "target_metadata": Base.metadata,
                },
            )
            diff = compare_metadata(context, Base.metadata)
    finally:
        engine.dispose()
    assert diff == []

    _, query = migrated_scratch_db
    model_metadata = MetaData(naming_convention=Base.metadata.naming_convention)
    for model in CATALOG_MODELS:
        # FKs between the copied tables follow them into ``model_check``.
        cast(Table, model.__table__).to_metadata(model_metadata, schema=MODEL_CHECK_SCHEMA)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {MODEL_CHECK_SCHEMA}"))
            model_metadata.create_all(connection)
    finally:
        engine.dispose()

    def catalog(schema: str) -> tuple[dict[str, str], dict[str, str]]:
        tables = ", ".join(f"'{schema}.{name}'::regclass" for name in CATALOG_TABLES)
        checks = query(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "  # noqa: S608
            f"WHERE contype = 'c' AND conrelid IN ({tables})"
        )
        indexes = query(
            "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i "  # noqa: S608
            f"JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid IN ({tables})"
        )
        return (
            {str(r[0]): str(r[1]) for r in checks},
            {str(r[0]): str(r[1]).replace(f" ON {schema}.", " ON ") for r in indexes},
        )

    migrated_checks, migrated_indexes = catalog("public")
    model_checks, model_indexes = catalog(MODEL_CHECK_SCHEMA)
    assert set(migrated_checks) == {
        "ck_products_price_rub_non_negative",
        "ck_products_price_usd_non_negative",
        "ck_products_price_eur_non_negative",
        "ck_product_items_media_type",
        "ck_product_items_media_non_empty",
        "ck_product_items_status",
        "ck_tenants_slug_format",
        "ck_tenant_settings_currency",
        "ck_languages_code_format",
        "ck_languages_default_is_live",
        "ck_system_settings_singleton",
        "ck_system_settings_iam_cache_ttl_positive",
        "ck_system_settings_user_activity_retention_range",
        "ck_system_settings_audit_logs_retention_range",
        "ck_system_settings_file_logs_retention_range",
        "ck_users_telegram_user_id_positive",
    }
    assert migrated_checks == model_checks
    assert PURCHASE_INDEX in migrated_indexes
    assert "(product_id, is_fixed DESC, created_at)" in migrated_indexes[PURCHASE_INDEX]
    assert "WHERE" in migrated_indexes[PURCHASE_INDEX]
    assert migrated_indexes == model_indexes

    def constraints(schema: str) -> dict[str, str]:
        tables = ", ".join(f"'{schema}.{name}'::regclass" for name in CATALOG_TABLES)
        rows = query(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "  # noqa: S608
            f"WHERE contype IN ('u', 'f', 'p') AND conrelid IN ({tables})"
        )
        return {str(r[0]): str(r[1]).replace(f"{schema}.", "") for r in rows}

    migrated_constraints = constraints("public")
    assert migrated_constraints["pk_category_subcategories"] == (
        "PRIMARY KEY (category_id, subcategory_id)"
    )
    assert migrated_constraints == constraints(MODEL_CHECK_SCHEMA)
