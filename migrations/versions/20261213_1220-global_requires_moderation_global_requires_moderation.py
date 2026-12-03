"""global_requires_moderation

``system_settings.global_requires_moderation`` - platform-wide moderation flag
(milestone III, task-04; singleton row ``id = 1`` already exists). Effective
moderation = global OR tenant; the global switch is super-admin only (task-06).
Separate revision for a new column of an existing table. Literals are frozen.

Revision ID: global_requires_moderation
Revises: tenant_requires_moderation
Create Date: 2026-12-13 12:20:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "global_requires_moderation"
down_revision: str | None = "tenant_requires_moderation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the flag with a server default (moderation stays off platform-wide)."""
    op.add_column(
        "system_settings",
        sa.Column(
            "global_requires_moderation", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
    )


def downgrade() -> None:
    """Drop the column.

    Irreversible data loss: the global moderation setting is lost; a later upgrade
    resets it to off.
    """
    op.drop_column("system_settings", "global_requires_moderation")
