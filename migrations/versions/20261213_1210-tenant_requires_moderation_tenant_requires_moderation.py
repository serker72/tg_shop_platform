"""tenant_requires_moderation

``tenants.requires_moderation`` - per-shop moderation flag (milestone III, task-04).
Effective moderation = global OR tenant (read logic arrives with task-06).
Separate revision for a new column of an existing table (``file_logs_retention``
precedent). Literals are frozen (no app imports).

Revision ID: tenant_requires_moderation
Revises: catalog_schema
Create Date: 2026-12-13 12:10:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "tenant_requires_moderation"
down_revision: str | None = "catalog_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the flag with a server default (existing tenants keep moderation off)."""
    op.add_column(
        "tenants",
        sa.Column("requires_moderation", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    """Drop the column.

    Irreversible data loss: per-shop moderation settings are lost; a later upgrade
    resets every shop to moderation off.
    """
    op.drop_column("tenants", "requires_moderation")
