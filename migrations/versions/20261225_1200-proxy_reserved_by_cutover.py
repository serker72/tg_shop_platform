"""proxy_reserved_by_cutover

followup W6 (п.19): drop the legacy userbot reservation marker
``proxies.reserved_by`` and its CHECK. Occupancy is now the LIVE session row
(``tenant_userbot_sessions.proxy_id`` partial UNIQUE ``WHERE NOT is_deleted``),
already written by both onboarding paths since task-03. The row lock
(``FOR UPDATE SKIP LOCKED``) plus the partial UNIQUE keep the 1:1 guarantee.

Downgrade restores the column + CHECK and BACKFILLS the marker from live sessions
(Q6-A) so an older build's panel/reserve sees the correct occupancy.

Revision ID: proxy_reserved_by_cutover
Revises: binance_guard_perf
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "proxy_reserved_by_cutover"
down_revision = "binance_guard_perf"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # IF EXISTS: the cutover may run on a DB where the marker was already removed
    # (idempotent re-rings); at head the column/CHECK are absent either way.
    op.execute("ALTER TABLE proxies DROP CONSTRAINT IF EXISTS ck_proxies_reserved_by_userbot_only")
    op.execute("ALTER TABLE proxies DROP COLUMN IF EXISTS reserved_by")


def downgrade() -> None:
    op.add_column("proxies", sa.Column("reserved_by", sa.Uuid(), nullable=True))
    op.create_check_constraint(
        op.f("ck_proxies_reserved_by_userbot_only"),
        "proxies",
        "purpose = 'userbot' OR reserved_by IS NULL",
    )
    # Q6-A: restore the marker from the live (non-tombstoned) session of each proxy.
    op.execute(
        "UPDATE proxies SET reserved_by = s.id "
        "FROM tenant_userbot_sessions s "
        "WHERE s.proxy_id = proxies.id AND NOT s.is_deleted"
    )
