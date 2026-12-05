"""billing_hardening

task-09 fix-wave (D1/D2): payments.paid_at TIMESTAMPTZ nullable (set on PAID),
payments.raw_payload JSONB nullable (secret-free invoice snapshot), provider
CHECK IN (btcpay, cryptobot, binance), external_id NOT NULL with '' server
default (the service writes a unique ``pending:<uuid>`` placeholder before the
HTTP call and replaces it with the real invoice id). Literals are frozen.

Revision ID: billing_hardening
Revises: billing_payments
Create Date: 2026-12-18 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "billing_hardening"
down_revision: str | None = "billing_payments"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("payments", sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "payments",
        sa.Column("raw_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    # WW5: a per-row placeholder avoids UNIQUE(tenant, provider, external_id)
    # collisions when several legacy rows had NULL external_id.
    op.execute("UPDATE payments SET external_id = 'pending:' || id::text WHERE external_id IS NULL")
    op.alter_column(
        "payments",
        "external_id",
        existing_type=sa.Text(),
        nullable=False,
        server_default=sa.text("''"),
    )
    op.create_check_constraint(
        op.f("ck_payments_provider"),
        "payments",
        "provider IN ('btcpay', 'cryptobot', 'binance')",
    )


def downgrade() -> None:
    """Reverse the hardening.

    Irreversible data loss: paid_at timestamps and raw_payload invoice
    snapshots are dropped; external_id becomes nullable again (placeholders
    survive as ordinary values).
    """
    op.drop_constraint(op.f("ck_payments_provider"), "payments", type_="check")
    op.alter_column(
        "payments",
        "external_id",
        existing_type=sa.Text(),
        nullable=True,
        server_default=None,
    )
    op.drop_column("payments", "raw_payload")
    op.drop_column("payments", "paid_at")
