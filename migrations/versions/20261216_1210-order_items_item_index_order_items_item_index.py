"""order_items_item_index

Plain FK index on order_items(product_item_id) (task-08 fix-wave, review B8):
the partial UNIQUE index only covers finite units, unlimited links need a
regular index for FK checks and item -> orders lookups. Literals are frozen
(no app imports).

Revision ID: order_items_item_index
Revises: ledger_immutable_trigger
Create Date: 2026-12-16 12:10:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "order_items_item_index"
down_revision: str | None = "ledger_immutable_trigger"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the regular (non-partial) index on the FK column."""
    op.create_index(
        op.f("ix_order_items_product_item_id"),
        "order_items",
        ["product_item_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the index.

    No data loss: only the lookup index is removed; rows are untouched.
    """
    op.drop_index(op.f("ix_order_items_product_item_id"), table_name="order_items")
