"""binance_fiat_rates

task-01b fix-1 (variant A, approved): platform_payment_settings.fiat_rates
JSONB nullable - {"RUB": "<units per 1 USD>", "EUR": "..."} set manually by the
superuser (no external rate API); USD = 1 implicitly. Deposit math:
usdt_amount = (amount_fiat + fee) / rate; crypto_amount = usdt_amount / price
+ unique tail quantized to the network decimals. The ledger still credits
exactly amount_fiat. Linear revision after binance_topup (no merge heads).

Revision ID: binance_fiat_rates
Revises: binance_topup
Create Date: 2026-12-21 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "binance_fiat_rates"
down_revision: str | None = "binance_topup"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "platform_payment_settings",
        sa.Column("fiat_rates", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )


def downgrade() -> None:
    """Reverse the fiat-rate cache (configured rates are lost)."""
    op.drop_column("platform_payment_settings", "fiat_rates")
