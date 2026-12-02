"""proxy_purpose

Proxy pool purposes (task 13a, R-II.18): ``proxies.purpose`` (store_bot|userbot),
``proxies.max_bindings`` (per-proxy capacity; existing rows keep the acting limit 20,
new rows default to 1) and the userbot reservation marker ``proxies.reserved_by``.
Existing ``bots.proxy_id`` bindings are never touched.

Revision ID: 20261211_1200
Revises: 20261127_1200
Create Date: 2026-12-11 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261211_1200"
down_revision: str | None = "20261127_1200"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PROXY_PURPOSES: tuple[str, ...] = ("store_bot", "userbot")


def upgrade() -> None:
    op.add_column(
        "proxies", sa.Column("purpose", sa.Text(), server_default="store_bot", nullable=False)
    )
    # Backfill: existing rows keep the acting limit (D1-a); bindings stay intact.
    op.add_column(
        "proxies", sa.Column("max_bindings", sa.Integer(), server_default="20", nullable=False)
    )
    # New rows default to a single binding.
    op.alter_column("proxies", "max_bindings", server_default="1")
    op.add_column("proxies", sa.Column("reserved_by", sa.Uuid(), nullable=True))
    op.create_check_constraint(
        op.f("ck_proxies_purpose"),
        "proxies",
        "purpose IN (" + ", ".join(f"'{value}'" for value in PROXY_PURPOSES) + ")",
    )
    op.create_check_constraint(
        op.f("ck_proxies_max_bindings_positive"), "proxies", "max_bindings >= 1"
    )
    op.create_check_constraint(
        op.f("ck_proxies_userbot_single_binding"),
        "proxies",
        "purpose <> 'userbot' OR max_bindings = 1",
    )
    op.create_check_constraint(
        op.f("ck_proxies_reserved_by_userbot_only"),
        "proxies",
        "purpose = 'userbot' OR reserved_by IS NULL",
    )
    # No index on purpose: the pool is small (tens of rows), status is already indexed.


def downgrade() -> None:
    op.drop_constraint(op.f("ck_proxies_reserved_by_userbot_only"), "proxies", type_="check")
    op.drop_constraint(op.f("ck_proxies_userbot_single_binding"), "proxies", type_="check")
    op.drop_constraint(op.f("ck_proxies_max_bindings_positive"), "proxies", type_="check")
    op.drop_constraint(op.f("ck_proxies_purpose"), "proxies", type_="check")
    op.drop_column("proxies", "reserved_by")
    op.drop_column("proxies", "max_bindings")
    op.drop_column("proxies", "purpose")
