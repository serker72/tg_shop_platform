"""orders_redelivery

task-10 §7: orders.delivered_at TIMESTAMPTZ nullable (set when the media of all
units reached the customer) + orders.delivery_attempts INTEGER NOT NULL DEFAULT 0
(cap 10 of the orders.redeliver scan). Partial index on created_at WHERE
delivered_at IS NULL serves the scan. Backfill: existing orders are considered
delivered (delivered_at = created_at).

Revision ID: orders_redelivery
Revises: billing_hardening
Create Date: 2026-12-19 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "orders_redelivery"
down_revision: str | None = "billing_hardening"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("orders", sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "orders",
        sa.Column("delivery_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    # Backfill: historical orders are treated as delivered (no redelivery storm).
    op.execute("UPDATE orders SET delivered_at = created_at")
    op.create_index(
        "ix_orders_redelivery_scan",
        "orders",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("delivered_at IS NULL"),
    )


def downgrade() -> None:
    """Reverse the redelivery markers (delivery history is lost)."""
    op.drop_index(
        "ix_orders_redelivery_scan",
        table_name="orders",
        postgresql_where=sa.text("delivered_at IS NULL"),
    )
    op.drop_column("orders", "delivery_attempts")
    op.drop_column("orders", "delivered_at")
