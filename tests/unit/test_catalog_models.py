"""Unit tests of the catalog models (no database), milestone III task-04."""

from __future__ import annotations

from typing import cast

from sqlalchemy import CheckConstraint, ForeignKeyConstraint, Index, Table, UniqueConstraint
from sqlalchemy.engine.interfaces import ExecutionContext
from sqlalchemy.sql.schema import CallableColumnDefault

from app.modules.catalog.models import (
    PRODUCT_ITEM_STATUSES,
    PRODUCT_MEDIA_TYPES,
    Category,
    CategorySubcategory,
    Product,
    ProductItem,
    ProductPlacement,
    Section,
    Subcategory,
)
from app.shared_kernel.infrastructure.database import Base

SECTIONS = cast(Table, Section.__table__)
CATEGORIES = cast(Table, Category.__table__)
SUBCATEGORIES = cast(Table, Subcategory.__table__)
CATEGORY_SUBCATEGORIES = cast(Table, CategorySubcategory.__table__)
PRODUCTS = cast(Table, Product.__table__)
PLACEMENTS = cast(Table, ProductPlacement.__table__)
ITEMS = cast(Table, ProductItem.__table__)
CATALOG_TABLES = (
    SECTIONS,
    CATEGORIES,
    SUBCATEGORIES,
    CATEGORY_SUBCATEGORIES,
    PRODUCTS,
    PLACEMENTS,
    ITEMS,
)
BUSINESS_MODELS = (Section, Category, Subcategory, Product, ProductPlacement, ProductItem)


def _fks(table: Table) -> dict[str, tuple[list[str], str, str | None]]:
    return {
        str(fk.name): (list(fk.column_keys), fk.referred_table.name, fk.ondelete)
        for fk in table.constraints
        if isinstance(fk, ForeignKeyConstraint)
    }


def _indexes(table: Table) -> dict[str, tuple[list[str], bool]]:
    return {str(i.name): ([c.name for c in i.columns], bool(i.unique)) for i in table.indexes}


def _checks(table: Table) -> dict[str, str]:
    return {
        str(c.name): str(c.sqltext) for c in table.constraints if isinstance(c, CheckConstraint)
    }


def _uniques(table: Table) -> dict[str, list[str]]:
    return {
        str(c.name): [col.name for col in c.columns]
        for c in table.constraints
        if isinstance(c, UniqueConstraint)
    }


def _server_default(table: Table, name: str) -> str:
    default = table.c[name].server_default
    assert default is not None
    return str(getattr(default, "arg", None))


def test_constants() -> None:
    assert PRODUCT_MEDIA_TYPES == ("photo", "video", "media_group", "mixed")
    assert PRODUCT_ITEM_STATUSES == ("AVAILABLE", "SOLD", "ARCHIVED")


def test_checks() -> None:
    assert _checks(PRODUCTS) == {
        "ck_products_price_rub_non_negative": "price_rub >= 0",
        "ck_products_price_usd_non_negative": "price_usd >= 0",
        "ck_products_price_eur_non_negative": "price_eur >= 0",
    }
    assert _checks(ITEMS) == {
        "ck_product_items_media_type": "media_type IN ('photo', 'video', 'media_group', 'mixed')",
        "ck_product_items_media_non_empty": (
            "jsonb_typeof(media) IN ('object', 'array') "
            "AND media <> '{}'::jsonb AND media <> '[]'::jsonb"
        ),
        "ck_product_items_status": "status IN ('AVAILABLE', 'SOLD', 'ARCHIVED')",
    }
    for table in (SECTIONS, CATEGORIES, SUBCATEGORIES, CATEGORY_SUBCATEGORIES, PLACEMENTS):
        assert _checks(table) == {}, table.name


def test_uniques_and_m2m_primary_key() -> None:
    assert _uniques(PLACEMENTS) == {
        "uq_product_placements_product_id_subcategory_id": ["product_id", "subcategory_id"]
    }
    assert [c.name for c in CATEGORY_SUBCATEGORIES.primary_key.columns] == [
        "category_id",
        "subcategory_id",
    ]
    assert set(CATEGORY_SUBCATEGORIES.c.keys()) == {"category_id", "subcategory_id", "tenant_id"}
    for table in (SECTIONS, CATEGORIES, SUBCATEGORIES, PRODUCTS, ITEMS):
        assert _uniques(table) == {}, table.name


def test_foreign_keys() -> None:
    tenant_fk = (["tenant_id"], "tenants", "CASCADE")
    assert _fks(SECTIONS) == {"fk_sections_tenant_id_tenants": tenant_fk}
    assert _fks(SUBCATEGORIES) == {"fk_subcategories_tenant_id_tenants": tenant_fk}
    assert _fks(PRODUCTS) == {"fk_products_tenant_id_tenants": tenant_fk}
    assert _fks(CATEGORIES) == {
        "fk_categories_tenant_id_tenants": tenant_fk,
        "fk_categories_section_id_sections": (["section_id"], "sections", "RESTRICT"),
    }
    assert _fks(CATEGORY_SUBCATEGORIES) == {
        "fk_category_subcategories_tenant_id_tenants": tenant_fk,
        "fk_category_subcategories_category_id_categories": (
            ["category_id"],
            "categories",
            "CASCADE",
        ),
        "fk_category_subcategories_subcategory_id_subcategories": (
            ["subcategory_id"],
            "subcategories",
            "CASCADE",
        ),
    }
    assert _fks(PLACEMENTS) == {
        "fk_product_placements_tenant_id_tenants": tenant_fk,
        "fk_product_placements_product_id_products": (["product_id"], "products", "CASCADE"),
        "fk_product_placements_subcategory_id_subcategories": (
            ["subcategory_id"],
            "subcategories",
            "RESTRICT",
        ),
    }
    assert _fks(ITEMS) == {
        "fk_product_items_tenant_id_tenants": tenant_fk,
        "fk_product_items_product_id_products": (["product_id"], "products", "RESTRICT"),
        "fk_product_items_uploaded_by_users": (["uploaded_by"], "users", "SET NULL"),
    }


def test_indexes() -> None:
    assert _indexes(SECTIONS) == {
        "ix_sections_is_deleted": (["is_deleted"], False),
        "ix_sections_tenant_id": (["tenant_id"], False),
    }
    assert _indexes(CATEGORIES) == {
        "ix_categories_is_deleted": (["is_deleted"], False),
        "ix_categories_tenant_id": (["tenant_id"], False),
        "ix_categories_section_id": (["section_id"], False),
    }
    assert _indexes(SUBCATEGORIES) == {
        "ix_subcategories_is_deleted": (["is_deleted"], False),
        "ix_subcategories_tenant_id": (["tenant_id"], False),
    }
    assert _indexes(CATEGORY_SUBCATEGORIES) == {
        "ix_category_subcategories_subcategory_id": (["subcategory_id"], False),
        "ix_category_subcategories_tenant_id": (["tenant_id"], False),
    }
    assert _indexes(PRODUCTS) == {
        # task-01h: functional trigram index of the storefront search (expression, no columns)
        "ix_products_search_text_gin": ([], False),
        "ix_products_is_deleted": (["is_deleted"], False),
        "ix_products_tenant_id": (["tenant_id"], False),
    }
    assert _indexes(PLACEMENTS) == {
        "ix_product_placements_is_deleted": (["is_deleted"], False),
        "ix_product_placements_tenant_id": (["tenant_id"], False),
        "ix_product_placements_subcategory_id": (["subcategory_id"], False),
    }
    assert _indexes(ITEMS) == {
        "ix_product_items_is_deleted": (["is_deleted"], False),
        "ix_product_items_tenant_id": (["tenant_id"], False),
        "ix_product_items_product_id": (["product_id"], False),
        "ix_product_items_uploaded_by": (["uploaded_by"], False),
        "ix_product_items_purchase_pick": (["product_id", "created_at"], False),
    }


def test_purchase_pick_partial_index() -> None:
    index = next(i for i in ITEMS.indexes if i.name == "ix_product_items_purchase_pick")
    assert isinstance(index, Index)
    assert not index.unique
    where = index.dialect_options["postgresql"]["where"]
    assert str(where) == "status = 'AVAILABLE' AND is_published AND NOT is_deleted"
    expressions = [str(e) for e in index.expressions]
    assert expressions == ["product_items.product_id", "is_fixed DESC", "product_items.created_at"]


def test_every_catalog_foreign_key_is_indexed() -> None:
    """Catalog slice of the project-wide FK guard (tests/unit/test_iam_models.py)."""
    missing: list[tuple[str, str]] = []
    for table in CATALOG_TABLES:
        leading = {i.columns[0].name for i in table.indexes if i.columns}
        leading |= {
            next(iter(c.columns)).name
            for c in table.constraints
            if isinstance(c, UniqueConstraint) and c.columns
        }
        if table.primary_key.columns:
            leading.add(next(iter(table.primary_key.columns)).name)
        missing += [
            (table.name, fk.parent.name)
            for fk in table.foreign_keys
            if fk.parent.name not in leading
        ]
    assert missing == []


def test_nullable() -> None:
    def nullable(table: Table) -> set[str]:
        return {c.name for c in table.columns if c.nullable}

    assert nullable(SECTIONS) == set()
    assert nullable(CATEGORIES) == set()
    assert nullable(SUBCATEGORIES) == set()
    assert nullable(CATEGORY_SUBCATEGORIES) == set()
    # fix-wave III, task 2: a product is priced in the shop currency only (others NULL).
    assert nullable(PRODUCTS) == {
        "description_i18n",
        "price_rub",
        "price_usd",
        "price_eur",
    }
    assert nullable(PLACEMENTS) == {
        "price_override_rub",
        "price_override_usd",
        "price_override_eur",
        "description_override_i18n",
    }
    assert nullable(ITEMS) == {"description", "uploaded_by"}


def test_soft_delete_split() -> None:
    for table in (SECTIONS, CATEGORIES, SUBCATEGORIES, PRODUCTS, PLACEMENTS, ITEMS):
        assert {"is_deleted", "is_active"} <= set(table.c.keys()), table.name
    assert "is_deleted" not in CATEGORY_SUBCATEGORIES.c
    assert "is_active" not in CATEGORY_SUBCATEGORIES.c
    assert "created_at" not in CATEGORY_SUBCATEGORIES.c


def test_server_defaults_match_python_defaults() -> None:
    for table in (SECTIONS, CATEGORIES, SUBCATEGORIES, PLACEMENTS):
        assert getattr(table.c.sort_order.default, "arg", None) == 0, table.name
        assert _server_default(table, "sort_order") == "0", table.name
    for table, name in ((PRODUCTS, "is_unlimited"), (ITEMS, "is_fixed")):
        assert getattr(table.c[name].default, "arg", None) is False, name
        assert _server_default(table, name) == "false", name
    json_defaults: tuple[tuple[Table, tuple[str, ...]], ...] = (
        (SECTIONS, ("name_i18n",)),
        (CATEGORIES, ("name_i18n",)),
        (SUBCATEGORIES, ("name_i18n",)),
        (PRODUCTS, ("name_i18n", "media")),
    )
    for table, names in json_defaults:
        for name in names:
            assert _server_default(table, name) == "'{}'::jsonb"
            default = table.c[name].default
            assert isinstance(default, CallableColumnDefault)
            assert default.is_callable
            context = cast("ExecutionContext", None)  # the wrapper ignores the context
            first, second = default.arg(context), default.arg(context)
            assert first == {} == second
            assert first is not second
    # Explicit-choice columns: no Python default and no server default.
    for table, names in (
        (PRODUCTS, ("price_rub", "price_usd", "price_eur", "description_i18n")),
        (ITEMS, ("is_published", "status", "media", "media_type")),
        (
            PLACEMENTS,
            (
                "price_override_rub",
                "price_override_usd",
                "price_override_eur",
                "description_override_i18n",
            ),
        ),
    ):
        for name in names:
            assert table.c[name].default is None, (table.name, name)
            assert table.c[name].server_default is None, (table.name, name)


def test_text_columns_have_no_length() -> None:
    for table, names in ((ITEMS, ("description", "media_type", "status")),):
        for name in names:
            assert getattr(table.c[name].type, "length", None) is None


def test_price_columns_are_numeric_12_2() -> None:
    for table, names in (
        (PRODUCTS, ("price_rub", "price_usd", "price_eur")),
        (PLACEMENTS, ("price_override_rub", "price_override_usd", "price_override_eur")),
    ):
        for name in names:
            assert getattr(table.c[name].type, "precision", None) == 12, (table.name, name)
            assert getattr(table.c[name].type, "scale", None) == 2, (table.name, name)


def test_eager_defaults() -> None:
    for model in BUSINESS_MODELS:
        assert model.__mapper__.eager_defaults is True, model
        assert {"created_at", "updated_at", "id"} <= set(model.__table__.c.keys())


def test_registered_in_metadata() -> None:
    assert {t.name for t in CATALOG_TABLES} <= set(Base.metadata.tables)
