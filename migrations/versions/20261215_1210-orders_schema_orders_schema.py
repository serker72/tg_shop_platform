"""orders_schema

Order tables (milestone III, task-08): orders (instant PAID purchase of N units
of one product, price snapshot Numeric(12,2)) and order_items (order <-> unit
links; partial UNIQUE (product_item_id) WHERE NOT is_unlimited - a finite unit
is sold exactly once, an unlimited unit links to many orders). Literals are
frozen (no app imports).

Revision ID: orders_schema
Revises: billing_schema
Create Date: 2026-12-15 12:10:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "orders_schema"
down_revision: str | None = "billing_schema"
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


def upgrade() -> None:
    """Create orders and order_items with their indexes."""
    op.create_table(
        "orders",
        *_business_columns(),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("product_id", sa.Uuid(), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("is_unlimited", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("unit_price", sa.Numeric(12, 2), nullable=False),
        sa.Column("total_amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'PAID'"), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_orders_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name=op.f("fk_orders_customer_id_customers"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["product_id"],
            ["products.id"],
            name=op.f("fk_orders_product_id_products"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("quantity > 0", name=op.f("ck_orders_quantity_positive")),
        sa.CheckConstraint(
            "unit_price >= 0", name=op.f("ck_orders_unit_price_non_negative")
        ),
        sa.CheckConstraint(
            "total_amount >= 0", name=op.f("ck_orders_total_amount_non_negative")
        ),
        sa.CheckConstraint(
            "currency IN ('RUB', 'USD', 'EUR')", name=op.f("ck_orders_currency")
        ),
        sa.CheckConstraint("status IN ('PAID')", name=op.f("ck_orders_status")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_orders")),
    )
    op.create_index(op.f("ix_orders_is_deleted"), "orders", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_orders_tenant_id"), "orders", ["tenant_id"], unique=False)
    op.create_index(op.f("ix_orders_customer_id"), "orders", ["customer_id"], unique=False)
    op.create_index(op.f("ix_orders_product_id"), "orders", ["product_id"], unique=False)

    op.create_table(
        "order_items",
        *_business_columns(),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("order_id", sa.Uuid(), nullable=False),
        sa.Column("product_item_id", sa.Uuid(), nullable=False),
        sa.Column("is_unlimited", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_order_items_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["order_id"],
            ["orders.id"],
            name=op.f("fk_order_items_order_id_orders"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["product_item_id"],
            ["product_items.id"],
            name=op.f("fk_order_items_product_item_id_product_items"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_order_items")),
        sa.UniqueConstraint(
            "order_id",
            "product_item_id",
            name=op.f("uq_order_items_order_id_product_item_id"),
        ),
    )
    op.create_index(op.f("ix_order_items_is_deleted"), "order_items", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_order_items_tenant_id"), "order_items", ["tenant_id"], unique=False)
    op.create_index(
        "ix_order_items_finite_unit",
        "order_items",
        ["product_item_id"],
        unique=True,
        postgresql_where=sa.text("NOT is_unlimited"),
    )


def downgrade() -> None:
    """Drop the order tables (indexes go with their tables).

    Irreversible data loss: the whole purchase history (orders and their unit
    links, including SOLD references) is dropped; a later upgrade restores
    empty tables only.
    """
    op.drop_table("order_items")
    op.drop_table("orders")
