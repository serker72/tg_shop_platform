"""add products.sort_order for catalog position ordering

Keeps ``product_placements.sort_order`` (BF1 storefront order inside a subcategory)
untouched and initializes ``products.sort_order`` per tenant from the previous
``list_products`` order (``MIN(product_placements.sort_order)``, unplaced last).

Revision ID: 20260106_1000_products_sort
Revises: 20260105_1000_task01d_finance
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20260106_1000_products_sort"
down_revision: str | None = "20260105_1000_task01d_finance"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None


def upgrade() -> None:
    op.add_column(
        "products",
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.execute(
        sa.text(
            """
            WITH ranked AS (
                SELECT p.id,
                       ROW_NUMBER() OVER (
                           PARTITION BY p.tenant_id
                           ORDER BY COALESCE(pl.min_sort, 1000001), p.created_at, p.id
                       ) - 1 AS rn
                FROM products p
                LEFT JOIN (
                    SELECT product_id, MIN(sort_order) AS min_sort
                    FROM product_placements
                    WHERE is_deleted IS FALSE
                    GROUP BY product_id
                ) pl ON pl.product_id = p.id
            )
            UPDATE products p
            SET sort_order = ranked.rn
            FROM ranked
            WHERE p.id = ranked.id
            """
        )
    )


def downgrade() -> None:
    op.drop_column("products", "sort_order")
