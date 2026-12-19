"""billing_schema

Billing tables (milestone III, task-08): balances (materialized remainder,
UNIQUE (tenant_id, customer_id), amount Numeric(12,2) CHECK >= 0, no currency
column - one currency per shop) and balance_transactions (append-only ledger,
no soft-delete flags, UNIQUE (tenant_id, reference), signed amount CHECK <> 0).
Literals are frozen (no app imports).

Revision ID: billing_schema
Revises: tenant_currency
Create Date: 2026-12-15 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "billing_schema"
down_revision: str | None = "tenant_currency"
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


def _ledger_columns() -> list[sa.Column[object]]:
    """``BaseEntity`` only: id + timestamps, NO soft-delete flags (append-only)."""
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def upgrade() -> None:
    """Create balances and balance_transactions with their indexes."""
    op.create_table(
        "balances",
        *_business_columns(),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), server_default=sa.text("0"), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_balances_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name=op.f("fk_balances_customer_id_customers"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint("amount >= 0", name=op.f("ck_balances_amount_non_negative")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_balances")),
        sa.UniqueConstraint(
            "tenant_id", "customer_id", name=op.f("uq_balances_tenant_id_customer_id")
        ),
    )
    op.create_index(op.f("ix_balances_is_deleted"), "balances", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_balances_tenant_id"), "balances", ["tenant_id"], unique=False)
    op.create_index(op.f("ix_balances_customer_id"), "balances", ["customer_id"], unique=False)

    op.create_table(
        "balance_transactions",
        *_ledger_columns(),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("reference", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_balance_transactions_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name=op.f("fk_balance_transactions_customer_id_customers"),
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "type IN ('DEPOSIT', 'PURCHASE', 'REFUND', 'COMMISSION', 'ADJUSTMENT')",
            name=op.f("ck_balance_transactions_type"),
        ),
        sa.CheckConstraint("amount <> 0", name=op.f("ck_balance_transactions_amount_non_zero")),
        sa.CheckConstraint(
            "currency IN ('RUB', 'USD', 'EUR')", name=op.f("ck_balance_transactions_currency")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_balance_transactions")),
        sa.UniqueConstraint(
            "tenant_id", "reference", name=op.f("uq_balance_transactions_tenant_id_reference")
        ),
    )
    op.create_index(
        op.f("ix_balance_transactions_tenant_id"),
        "balance_transactions",
        ["tenant_id"],
        unique=False,
    )
    op.create_index(
        op.f("ix_balance_transactions_customer_id"),
        "balance_transactions",
        ["customer_id"],
        unique=False,
    )
    op.create_index(
        "ix_balance_transactions_tenant_customer_created",
        "balance_transactions",
        ["tenant_id", "customer_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    """Drop the billing tables (indexes go with their tables).

    Irreversible data loss: every customer balance and the whole immutable
    financial ledger are dropped; a later upgrade restores empty tables only.
    """
    op.drop_table("balance_transactions")
    op.drop_table("balances")
