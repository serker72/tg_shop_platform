"""billing_payments

Top-up schema (milestone III, task-09): payments (BTCPay invoices, status
PENDING/PAID/EXPIRED/FAILED, amount > 0, UNIQUE (tenant_id, provider,
external_id)) and tenant_payment_settings (per-tenant BTCPay credentials,
encrypted at the application level, fee_percent 0..100, UNIQUE (tenant_id,
provider)). Literals are frozen (no app imports).

Revision ID: billing_payments
Revises: order_items_item_index
Create Date: 2026-12-17 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "billing_payments"
down_revision: str | None = "order_items_item_index"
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
    op.create_table(
        "payments",
        *_business_columns(),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.Text(), server_default=sa.text("'btcpay'"), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=True),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("fee_percent", sa.Numeric(5, 2), server_default=sa.text("0"), nullable=False),
        sa.Column("currency", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'PENDING'"), nullable=False),
        sa.Column("checkout_url", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"],
            name=op.f("fk_payments_tenant_id_tenants"), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"], ["customers.id"],
            name=op.f("fk_payments_customer_id_customers"), ondelete="RESTRICT",
        ),
        sa.CheckConstraint("amount > 0", name=op.f("ck_payments_amount_positive")),
        sa.CheckConstraint(
            "fee_percent >= 0 AND fee_percent <= 100",
            name=op.f("ck_payments_fee_percent_range"),
        ),
        sa.CheckConstraint(
            "currency IN ('RUB', 'USD', 'EUR')", name=op.f("ck_payments_currency")
        ),
        sa.CheckConstraint(
            "status IN ('PENDING', 'PAID', 'EXPIRED', 'FAILED')",
            name=op.f("ck_payments_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payments")),
        sa.UniqueConstraint(
            "tenant_id", "provider", "external_id",
            name=op.f("uq_payments_tenant_id_provider_external_id"),
        ),
    )
    op.create_index(op.f("ix_payments_is_deleted"), "payments", ["is_deleted"], unique=False)
    op.create_index(op.f("ix_payments_tenant_id"), "payments", ["tenant_id"], unique=False)
    op.create_index(op.f("ix_payments_customer_id"), "payments", ["customer_id"], unique=False)
    op.create_index(op.f("ix_payments_status"), "payments", ["status"], unique=False)

    op.create_table(
        "tenant_payment_settings",
        *_business_columns(),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.Text(), server_default=sa.text("'btcpay'"), nullable=False),
        sa.Column("url", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("store_id", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("api_key", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("webhook_secret", sa.Text(), nullable=True),
        sa.Column("fee_percent", sa.Numeric(5, 2), server_default=sa.text("0"), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"],
            name=op.f("fk_tenant_payment_settings_tenant_id_tenants"), ondelete="CASCADE",
        ),
        sa.CheckConstraint(
            "fee_percent >= 0 AND fee_percent <= 100",
            name=op.f("ck_tenant_payment_settings_fee_percent_range"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant_payment_settings")),
        sa.UniqueConstraint(
            "tenant_id", "provider",
            name=op.f("uq_tenant_payment_settings_tenant_id_provider"),
        ),
    )
    op.create_index(
        op.f("ix_tenant_payment_settings_is_deleted"),
        "tenant_payment_settings", ["is_deleted"], unique=False,
    )
    op.create_index(
        op.f("ix_tenant_payment_settings_tenant_id"),
        "tenant_payment_settings", ["tenant_id"], unique=False,
    )


def downgrade() -> None:
    """Drop the top-up tables (indexes go with their tables).

    Irreversible data loss: the whole top-up history (payments) and every
    tenant's BTCPay credentials are dropped; a later upgrade restores empty
    tables only. Ledger DEPOSIT rows referencing dropped payments survive.
    """
    op.drop_table("tenant_payment_settings")
    op.drop_table("payments")
