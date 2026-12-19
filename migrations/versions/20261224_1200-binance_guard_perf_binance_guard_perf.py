"""binance_guard_perf

followup W3 (C3-7): the withdraw() in-flight guard used to scan ALL
CREATED/ERROR/RETRYING withdraw rows and filter the target in Python. The
target filter now lives in SQL (params->>'coin' / 'network' / 'address');
this partial expression index serves it exactly (same predicate, same
expressions - index columns as expressions are allowed in a partial index,
only the PREDICATE must not reference other rows).

The "reconciled against empty history" cache marker is stored INSIDE the
existing params JSONB (params.reconciled_empty=true) - deliberately NO new
column: minimal schema churn, the marker is read/written only together with
params, and it is cleared by the re-claim UPDATE (params - 'reconciled_empty').

Revision ID: binance_guard_perf
Revises: userbot_sessions
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "binance_guard_perf"
down_revision = "userbot_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_binance_operations_withdraw_guard",
        "binance_operations",
        [
            sa.text("(params->>'coin')"),
            sa.text("(params->>'network')"),
            sa.text("(params->>'address')"),
        ],
        postgresql_where=sa.text(
            "op_type = 'withdraw' AND status IN ('CREATED', 'ERROR', 'RETRYING')"
        ),
    )


def downgrade() -> None:
    op.drop_index("ix_binance_operations_withdraw_guard", table_name="binance_operations")
