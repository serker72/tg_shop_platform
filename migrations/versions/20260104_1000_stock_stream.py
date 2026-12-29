"""task-01c: 4th tenant log stream ``stock`` (uploads + approvals / rejects / pins)

The CHECK ``tenant_log_channels_stream`` is rebuilt idempotently (the ring tests replay the
revision after a simulated rollback), the extension / extension-less helpers of the
previous revisions are not touched. Downgrade narrows the CHECK back (rows of the
``stock`` stream are deleted first - they have no meaning in the old contract).

Revision ID: 20260104_1000_stock_stream
Revises: 20260103_1200_search_trgm
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20260104_1000_stock_stream"
down_revision = "20260103_1200_search_trgm"
branch_labels = None
depends_on = None

_NEW = ("clients", "catalog", "ops", "stock")
_OLD = ("clients", "catalog", "ops")


def _has_stock_stream() -> bool:
    """Whether the CHECK already accepts ``stock`` (idempotency: a replayed revision after a
    simulated rollback must not drop a constraint twice). PostgreSQL stores the predicate as
    ``stream = ANY (ARRAY[...])``, so the test is textual, not a parse of the list."""
    bind = op.get_bind()
    for check in sa.inspect(bind).get_check_constraints("tenant_log_channels"):
        if check["name"] == "ck_tenant_log_channels_stream":
            return "'stock'" in str(check["sqltext"]).replace(" ", "")
    return False


def _rebuild(streams: tuple[str, ...]) -> None:
    op.drop_constraint(op.f("ck_tenant_log_channels_stream"), "tenant_log_channels", type_="check")
    op.create_check_constraint(
        op.f("ck_tenant_log_channels_stream"),
        "tenant_log_channels",
        f"stream IN ({', '.join(repr(s) for s in streams)})",
    )


def upgrade() -> None:
    if not _has_stock_stream():
        _rebuild(_NEW)


def downgrade() -> None:
    if _has_stock_stream():
        op.execute("DELETE FROM tenant_log_channels WHERE stream = 'stock'")
        _rebuild(_OLD)
