"""binance_topup

task-01b (decisions 3a/4a): platform_payment_settings (one row per provider,
api_key/api_secret ciphertext, is_enabled, JSONB deposit-address cache);
payments.crypto_amount Numeric(36,18)/coin/network nullable; GLOBAL txid claim
partial UNIQUE(provider, external_id) WHERE provider='binance'; unique amount
tail partial UNIQUE(coin, crypto_amount) WHERE provider='binance' AND
status='PENDING'. Boolean predicates stay bare (no IS TRUE - partial index
lesson). Linear revision after orders_redelivery (no merge heads).

Revision ID: binance_topup
Revises: orders_redelivery
Create Date: 2026-12-20 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "binance_topup"
down_revision: str | None = "orders_redelivery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "platform_payment_settings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("provider", sa.Text(), server_default=sa.text("'binance'"), nullable=False),
        sa.Column("api_key", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("api_secret", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("address_cache", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_platform_payment_settings")),
        sa.UniqueConstraint("provider", name=op.f("uq_platform_payment_settings_provider")),
    )
    op.create_index(
        op.f("ix_platform_payment_settings_is_deleted"),
        "platform_payment_settings",
        ["is_deleted"],
        unique=False,
    )
    op.add_column("payments", sa.Column("crypto_amount", sa.Numeric(36, 18), nullable=True))
    op.add_column("payments", sa.Column("coin", sa.Text(), nullable=True))
    op.add_column("payments", sa.Column("network", sa.Text(), nullable=True))
    # GLOBAL txid claim: one deposit txid can never credit two tenants.
    op.create_index(
        "uq_payments_binance_txid",
        "payments",
        ["provider", "external_id"],
        unique=True,
        postgresql_where=sa.text("provider = 'binance'"),
    )
    # Unique crypto-amount tail among PENDING rows of the same coin.
    op.create_index(
        "uq_payments_binance_pending_tail",
        "payments",
        ["coin", "crypto_amount"],
        unique=True,
        postgresql_where=sa.text("provider = 'binance' AND status = 'PENDING'"),
    )


def downgrade() -> None:
    """Reverse the Binance schema (deposit attribution data is lost)."""
    op.drop_index("uq_payments_binance_pending_tail", table_name="payments")
    op.drop_index("uq_payments_binance_txid", table_name="payments")
    op.drop_column("payments", "network")
    op.drop_column("payments", "coin")
    op.drop_column("payments", "crypto_amount")
    op.drop_index(
        op.f("ix_platform_payment_settings_is_deleted"), table_name="platform_payment_settings"
    )
    op.drop_table("platform_payment_settings")
