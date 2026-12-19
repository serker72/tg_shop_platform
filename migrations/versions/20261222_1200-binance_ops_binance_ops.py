"""binance_ops

task-01c (decision 6a): Owner-only Binance management. addresses_withdraw is
the PLATFORM withdrawal allowlist (UNIQUE coin+network+address); binance_operations
is the LOCAL idempotency guard registry: the operation UUID is the PRIMARY KEY
(= withdrawOrderId for withdraw), INSERTed and COMMITted BEFORE any API call -
a repeated submit hits the PK and never produces a second API call (strict
withdrawOrderId idempotency is NOT claimed by Binance). Minimal schema: one
registry for all three op types (params JSONB), no per-type tables, no FKs
(platform level, actor is a telegram id) - hence no FK indexes are needed.

Revision ID: binance_ops
Revises: binance_fiat_rates
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "binance_ops"
down_revision = "binance_fiat_rates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "addresses_withdraw",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("coin", sa.Text(), nullable=False),
        sa.Column("network", sa.Text(), nullable=False),
        sa.Column("address", sa.Text(), nullable=False),
        sa.Column("address_tag", sa.Text(), nullable=True),
        sa.Column("label", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("created_by", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_addresses_withdraw")),
        sa.UniqueConstraint("coin", "network", "address", name=op.f("uq_addresses_withdraw_target")),
    )
    op.create_index(
        op.f("ix_addresses_withdraw_is_deleted"),
        "addresses_withdraw",
        ["is_deleted"],
        unique=False,
    )
    op.create_table(
        "binance_operations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("op_type", sa.Text(), nullable=False),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'CREATED'"), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("actor_id", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_binance_operations")),
    )
    op.create_index(
        op.f("ix_binance_operations_is_deleted"),
        "binance_operations",
        ["is_deleted"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_binance_operations_is_deleted"), table_name="binance_operations")
    op.drop_table("binance_operations")
    op.drop_index(op.f("ix_addresses_withdraw_is_deleted"), table_name="addresses_withdraw")
    op.drop_table("addresses_withdraw")
