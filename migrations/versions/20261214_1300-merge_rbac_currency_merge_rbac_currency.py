"""merge_rbac_currency

Gate B merge of the two milestone heads (no schema changes):

* ``20261214_1200`` — rbac_stock_permissions (bugfix/milestone-2);
* ``tenant_currency`` — 20261213_1230 (feature/milestone-3).

Revision ID: 20261214_1300
Revises: 20261214_1200, tenant_currency
Create Date: 2026-12-14 13:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

# revision identifiers, used by Alembic.
revision: str = "20261214_1300"
down_revision: tuple[str, str] = ("20261214_1200", "tenant_currency")
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Empty merge revision — joins the two heads."""


def downgrade() -> None:
    """Empty merge revision — nothing to undo."""
