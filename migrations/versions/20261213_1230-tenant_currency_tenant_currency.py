"""tenant_currency

``tenant_settings.currency`` - shop currency (milestone III, task-04; user decision:
one currency per shop, balance and purchases are kept in it). Text NOT NULL default
'RUB', CHECK IN ('RUB', 'USD', 'EUR'). Separate revision for a new column of an
existing table. Literals are frozen (no app imports).

Revision ID: tenant_currency
Revises: global_requires_moderation
Create Date: 2026-12-13 12:30:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "tenant_currency"
down_revision: str | None = "global_requires_moderation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the currency column with a server default and its CHECK."""
    op.add_column(
        "tenant_settings",
        sa.Column("currency", sa.Text(), server_default=sa.text("'RUB'"), nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_tenant_settings_currency"),
        "tenant_settings",
        "currency IN ('RUB', 'USD', 'EUR')",
    )


def downgrade() -> None:
    """Drop the CHECK and the column.

    Irreversible data loss: per-shop currency choices are lost; a later upgrade
    resets every shop to RUB.
    """
    op.drop_constraint(op.f("ck_tenant_settings_currency"), "tenant_settings", type_="check")
    op.drop_column("tenant_settings", "currency")
