"""task-01d: quick top-up amounts + unique index on active btcpay invoices

``tenant_settings.quick_topup_amounts`` - JSONB array of the client-bot quick
top-up presets (default ``[50, 100, 200]``).

``uq_payments_btcpay_pending`` - a partial UNIQUE index over
``(tenant_id, customer_id, amount) WHERE status = 'PENDING' AND provider = 'btcpay'``:
one active btcpay invoice per buyer and amount (the service reuses it).

Revision ID: 20260105_1000_task01d_finance
Revises: 20260104_1000_stock_stream
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20260105_1000_task01d_finance"
down_revision = "20260104_1000_stock_stream"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenant_settings",
        sa.Column(
            "quick_topup_amounts",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[50, 100, 200]'::jsonb"),
        ),
    )
    # task-01d (E2, A6/B2): deduplicate existing PENDING btcpay rows before creating
    # the partial UNIQUE index. Keep the newest row per (tenant_id, customer_id, amount)
    # (tie-break: non-null checkout_url, then updated_at DESC, then id DESC);
    # older duplicates are moved to EXPIRED. Idempotent (0 rows affected on clean DB).
    op.execute(
        sa.text(
            """
            WITH ranked AS (
                SELECT
                    id,
                    ROW_NUMBER() OVER (
                        PARTITION BY tenant_id, customer_id, amount
                        ORDER BY
                            created_at DESC,
                            (checkout_url IS NOT NULL) DESC,
                            updated_at DESC,
                            id DESC
                    ) AS rn
                FROM payments
                WHERE status = 'PENDING' AND provider = 'btcpay'
            )
            UPDATE payments p
            SET status = 'EXPIRED', updated_at = NOW()
            FROM ranked r
            WHERE p.id = r.id AND r.rn > 1
            """
        )
    )
    op.create_index(
        "uq_payments_btcpay_pending",
        "payments",
        ["tenant_id", "customer_id", "amount"],
        unique=True,
        postgresql_where=sa.text("status = 'PENDING' AND provider = 'btcpay'"),
    )


def downgrade() -> None:
    op.drop_index("uq_payments_btcpay_pending", table_name="payments")
    op.drop_column("tenant_settings", "quick_topup_amounts")
