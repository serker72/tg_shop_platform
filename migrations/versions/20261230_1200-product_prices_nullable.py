"""Product prices are NULLable: one price in the shop currency (fix-wave III, task 2).

``products.price_rub / price_usd / price_eur`` lose ``NOT NULL``: a product is priced in
the currency of the shop (``tenant_settings.currency``) only, the other two columns stay
``NULL`` (the customer decision of the III acceptance fix-wave; earlier the service demanded
three positive prices). The ``CHECK (price_* >= 0)`` constraints are kept - in PostgreSQL a
CHECK passes NULL values. Downgrade restores ``NOT NULL`` (it fails while any live row has
a NULL price - fill them first).

Revision ID: product_prices_nullable
Revises: tenant_log_channels
Create Date: 2026-12-30 12:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "product_prices_nullable"
down_revision: str | None = "tenant_log_channels"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PRICE_COLUMNS = ("price_rub", "price_usd", "price_eur")


def upgrade() -> None:
    for column in _PRICE_COLUMNS:
        op.alter_column(
            "products",
            column,
            existing_type=sa.Numeric(12, 2),
            nullable=True,
        )


def downgrade() -> None:
    for column in _PRICE_COLUMNS:
        op.alter_column(
            "products",
            column,
            existing_type=sa.Numeric(12, 2),
            nullable=False,
        )
