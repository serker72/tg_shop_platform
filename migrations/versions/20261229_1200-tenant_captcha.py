"""tenant_captcha

Captcha at the first ``/start`` of the client bot (milestone III,
``.tasks/captcha-first-start``, decision (а)): per-tenant toggle
``tenant_settings.is_captcha_enabled`` BOOLEAN NOT NULL DEFAULT false - off for every
existing shop (precedent: ``is_referral_enabled``). The gate itself is Redis/`bot_worker`
code, this revision only adds the column; downgrade drops it.

Revision ID: tenant_captcha
Revises: stock_view_own
Create Date: 2026-12-29 12:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "tenant_captcha"
down_revision: str | None = "stock_view_own"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "tenant_settings",
        sa.Column("is_captcha_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("tenant_settings", "is_captcha_enabled")
