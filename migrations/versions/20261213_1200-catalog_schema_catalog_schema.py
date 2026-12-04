"""catalog_schema

Catalog tables (milestone III, task-04): sections, categories, subcategories,
category_subcategories (M2M), products, product_placements, product_items.
JSONB i18n fields, Numeric(12,2) prices with CHECK >= 0, media-only items with
the partial purchase-pick index. Literals are frozen (no app imports).

Revision ID: catalog_schema
Revises: 20261212_1210
Create Date: 2026-12-13 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "catalog_schema"
down_revision: str | None = "20261214_1200"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _business_columns() -> list[sa.Column[object]]:
    """``id`` + timestamps + soft-delete flags of ``BusinessEntity``."""
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.false(), nullable=False),
    ]


def _tenant_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["tenant_id"],
        ["tenants.id"],
        name=op.f(f"fk_{table}_tenant_id_tenants"),
        ondelete="CASCADE",
    )


def _tenant_column() -> sa.Column[object]:
    return sa.Column("tenant_id", sa.Uuid(), nullable=False)


def _name_i18n() -> sa.Column[object]:
    return sa.Column(
        "name_i18n",
        postgresql.JSONB(astext_type=sa.Text()),
        server_default=sa.text("'{}'::jsonb"),
        nullable=False,
    )


def _sort_order() -> sa.Column[object]:
    return sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False)


def upgrade() -> None:
    """Create the seven catalog tables and their indexes."""
    op.create_table(
        "sections",
        *_business_columns(),
        _tenant_column(),
        _name_i18n(),
        _sort_order(),
        _tenant_fk("sections"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sections")),
    )
    op.create_index(op.f("ix_sections_is_deleted"), "sections", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_sections_tenant_id"), "sections", ["tenant_id"], unique=False)

    op.create_table(
        "categories",
        *_business_columns(),
        _tenant_column(),
        sa.Column("section_id", sa.Uuid(), nullable=False),
        _name_i18n(),
        _sort_order(),
        _tenant_fk("categories"),
        sa.ForeignKeyConstraint(
            ["section_id"],
            ["sections.id"],
            name=op.f("fk_categories_section_id_sections"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_categories")),
    )
    op.create_index(op.f("ix_categories_is_deleted"), "categories", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_categories_tenant_id"), "categories", ["tenant_id"], unique=False)
    op.create_index(op.f("ix_categories_section_id"), "categories", ["section_id"], unique=False)

    op.create_table(
        "subcategories",
        *_business_columns(),
        _tenant_column(),
        _name_i18n(),
        _sort_order(),
        _tenant_fk("subcategories"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_subcategories")),
    )
    op.create_index(
        op.f("ix_subcategories_is_deleted"), "subcategories", ["is_deleted"], unique=False
    )
    op.create_index(
        op.f("ix_subcategories_tenant_id"), "subcategories", ["tenant_id"], unique=False
    )

    op.create_table(
        "category_subcategories",
        sa.Column("category_id", sa.Uuid(), nullable=False),
        sa.Column("subcategory_id", sa.Uuid(), nullable=False),
        _tenant_column(),
        _tenant_fk("category_subcategories"),
        sa.ForeignKeyConstraint(
            ["category_id"],
            ["categories.id"],
            name=op.f("fk_category_subcategories_category_id_categories"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["subcategory_id"],
            ["subcategories.id"],
            name=op.f("fk_category_subcategories_subcategory_id_subcategories"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "category_id", "subcategory_id", name=op.f("pk_category_subcategories")
        ),
    )
    op.create_index(
        op.f("ix_category_subcategories_subcategory_id"),
        "category_subcategories",
        ["subcategory_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_category_subcategories_tenant_id"),
        "category_subcategories",
        ["tenant_id"],
        unique=False,
    )

    op.create_table(
        "products",
        *_business_columns(),
        _tenant_column(),
        _name_i18n(),
        sa.Column("description_i18n", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "media",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("price_rub", sa.Numeric(12, 2), nullable=False),
        sa.Column("price_usd", sa.Numeric(12, 2), nullable=False),
        sa.Column("price_eur", sa.Numeric(12, 2), nullable=False),
        sa.Column("is_unlimited", sa.Boolean(), server_default=sa.false(), nullable=False),
        _tenant_fk("products"),
        sa.CheckConstraint("price_rub >= 0", name=op.f("ck_products_price_rub_non_negative")),
        sa.CheckConstraint("price_usd >= 0", name=op.f("ck_products_price_usd_non_negative")),
        sa.CheckConstraint("price_eur >= 0", name=op.f("ck_products_price_eur_non_negative")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_products")),
    )
    op.create_index(op.f("ix_products_is_deleted"), "products", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_products_tenant_id"), "products", ["tenant_id"], unique=False)

    op.create_table(
        "product_placements",
        *_business_columns(),
        _tenant_column(),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("subcategory_id", sa.Uuid(), nullable=False),
        _sort_order(),
        sa.Column("price_override_rub", sa.Numeric(12, 2), nullable=True),
        sa.Column("price_override_usd", sa.Numeric(12, 2), nullable=True),
        sa.Column("price_override_eur", sa.Numeric(12, 2), nullable=True),
        sa.Column(
            "description_override_i18n", postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
        _tenant_fk("product_placements"),
        sa.ForeignKeyConstraint(
            ["product_id"],
            ["products.id"],
            name=op.f("fk_product_placements_product_id_products"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["subcategory_id"],
            ["subcategories.id"],
            name=op.f("fk_product_placements_subcategory_id_subcategories"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_product_placements")),
        sa.UniqueConstraint(
            "product_id",
            "subcategory_id",
            name=op.f("uq_product_placements_product_id_subcategory_id"),
        ),
    )
    op.create_index(
        op.f("ix_product_placements_is_deleted"), "product_placements", ["is_deleted"], unique=False
    )
    op.create_index(
        op.f("ix_product_placements_tenant_id"), "product_placements", ["tenant_id"], unique=False
    )
    op.create_index(
        op.f("ix_product_placements_subcategory_id"),
        "product_placements",
        ["subcategory_id"],
        unique=False,
    )

    op.create_table(
        "product_items",
        *_business_columns(),
        _tenant_column(),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("media_type", sa.Text(), nullable=False),
        sa.Column("media", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("is_fixed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("is_published", sa.Boolean(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        _tenant_fk("product_items"),
        sa.ForeignKeyConstraint(
            ["product_id"],
            ["products.id"],
            name=op.f("fk_product_items_product_id_products"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "media_type IN ('photo', 'video', 'media_group', 'mixed')",
            name=op.f("ck_product_items_media_type"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(media) IN ('object', 'array') "
            "AND media <> '{}'::jsonb AND media <> '[]'::jsonb",
            name=op.f("ck_product_items_media_non_empty"),
        ),
        sa.CheckConstraint(
            "status IN ('AVAILABLE', 'SOLD', 'ARCHIVED')", name=op.f("ck_product_items_status")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_product_items")),
    )
    op.create_index(
        op.f("ix_product_items_is_deleted"), "product_items", ["is_deleted"], unique=False
    )
    op.create_index(
        op.f("ix_product_items_tenant_id"), "product_items", ["tenant_id"], unique=False
    )
    op.create_index(
        op.f("ix_product_items_product_id"), "product_items", ["product_id"], unique=False
    )
    op.create_index(
        "ix_product_items_purchase_pick",
        "product_items",
        ["product_id", sa.text("is_fixed DESC"), "created_at"],
        unique=False,
        postgresql_where=sa.text("status = 'AVAILABLE' AND is_published AND NOT is_deleted"),
    )


def downgrade() -> None:
    """Drop the catalog tables in reverse FK order (indexes go with their tables).

    Irreversible data loss: the whole catalog of every shop (sections, categories,
    subcategories, links, products, placements and stock items including SOLD history)
    is dropped; a later upgrade restores empty tables only.
    """
    op.drop_table("product_items")
    op.drop_table("product_placements")
    op.drop_table("products")
    op.drop_table("category_subcategories")
    op.drop_table("subcategories")
    op.drop_table("categories")
    op.drop_table("sections")
