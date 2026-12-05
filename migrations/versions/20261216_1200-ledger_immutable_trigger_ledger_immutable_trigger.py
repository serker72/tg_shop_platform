"""ledger_immutable_trigger

DB-level append-only guard of the ledger (task-08 fix-wave, review A6): a
BEFORE UPDATE OR DELETE row trigger on balance_transactions raises an
exception, so even raw SQL / Core statements cannot mutate or remove ledger
rows. The ORM-level guards in billing/service.py stay as the first line.
Literals are frozen (no app imports).

Revision ID: ledger_immutable_trigger
Revises: orders_schema
Create Date: 2026-12-16 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ledger_immutable_trigger"
down_revision: str | None = "orders_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the trigger function and the row trigger (UPDATE and DELETE)."""
    op.execute(
        "CREATE FUNCTION balance_transactions_append_only() RETURNS trigger "
        "LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION 'balance_transactions is append-only'; END $$"
    )
    op.execute(
        "CREATE TRIGGER trg_balance_transactions_append_only "
        "BEFORE UPDATE OR DELETE ON balance_transactions "
        "FOR EACH ROW EXECUTE FUNCTION balance_transactions_append_only()"
    )


def downgrade() -> None:
    """Drop the trigger and its function.

    No data loss: only the DB-level immutability protection is removed (the
    ORM guards remain); ledger rows themselves are untouched.
    """
    op.execute("DROP TRIGGER trg_balance_transactions_append_only ON balance_transactions")
    op.execute("DROP FUNCTION balance_transactions_append_only()")
