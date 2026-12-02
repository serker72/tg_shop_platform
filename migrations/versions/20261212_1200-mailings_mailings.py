"""mailings

Customer mailings schema (task 13b, R-II.19): ``customers.is_active`` (T1-a: a confirmed
bot block deactivates the customer, ``/start`` reactivates), ``mailing_buttons`` (button
templates of a shop), ``mailings`` (a mailing with a frozen ``buttons_snapshot`` and the
fixed sender ``bot_id``, T3-a) and ``mailing_deliveries`` (one row per recipient, UNIQUE
on the pair so a redelivered command never inflates the counters).

Revision ID: 20261212_1200
Revises: 20261211_1200
Create Date: 2026-12-12 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261212_1200"
down_revision: str | None = "20261211_1200"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BUTTON_TYPES: tuple[str, ...] = ("category", "subcategory", "product", "link", "contest")
MEDIA_TYPES: tuple[str, ...] = ("text", "photo", "video", "animation", "document")
MAILING_STATUSES: tuple[str, ...] = ("DRAFT", "QUEUED", "RUNNING", "COMPLETED", "FAILED")
DELIVERY_STATUSES: tuple[str, ...] = ("PENDING", "SENT", "BLOCKED", "FAILED")


def _in(values: tuple[str, ...]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    op.add_column(
        "customers", sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False)
    )

    op.create_table(
        "mailing_buttons",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column("button_type", sa.Text(), nullable=False),
        sa.Column("target_value", sa.String(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            f"button_type IN ({_in(BUTTON_TYPES)})",
            name=op.f("ck_mailing_buttons_button_type"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_mailing_buttons_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mailing_buttons")),
    )
    op.create_index(op.f("ix_mailing_buttons_tenant_id"), "mailing_buttons", ["tenant_id"])

    op.create_table(
        "mailings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("bot_id", sa.Uuid(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("media_type", sa.Text(), server_default="text", nullable=False),
        sa.Column("media_ref", sa.Text(), nullable=True),
        sa.Column(
            "buttons_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("status", sa.Text(), server_default="DRAFT", nullable=False),
        sa.Column("total_recipients", sa.Integer(), server_default="0", nullable=False),
        sa.Column("sent_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("blocked_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claim_owner", sa.Uuid(), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            f"media_type IN ({_in(MEDIA_TYPES)})", name=op.f("ck_mailings_media_type")
        ),
        sa.CheckConstraint(
            f"status IN ({_in(MAILING_STATUSES)})", name=op.f("ck_mailings_status")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_mailings_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["bot_id"], ["bots.id"], name=op.f("fk_mailings_bot_id_bots"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["users.id"],
            name=op.f("fk_mailings_created_by_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mailings")),
    )
    op.create_index(op.f("ix_mailings_tenant_id"), "mailings", ["tenant_id"])
    op.create_index(op.f("ix_mailings_bot_id"), "mailings", ["bot_id"])
    op.create_index(op.f("ix_mailings_created_by"), "mailings", ["created_by"])

    op.create_table(
        "mailing_deliveries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("mailing_id", sa.Uuid(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            f"status IN ({_in(DELIVERY_STATUSES)})",
            name=op.f("ck_mailing_deliveries_status"),
        ),
        sa.ForeignKeyConstraint(
            ["mailing_id"],
            ["mailings.id"],
            name=op.f("fk_mailing_deliveries_mailing_id_mailings"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["customer_id"],
            ["customers.id"],
            name=op.f("fk_mailing_deliveries_customer_id_customers"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mailing_deliveries")),
        sa.UniqueConstraint(
            "mailing_id",
            "customer_id",
            name=op.f("uq_mailing_deliveries_mailing_id_customer_id"),
        ),
    )
    op.create_index(
        op.f("ix_mailing_deliveries_customer_id"), "mailing_deliveries", ["customer_id"]
    )


def downgrade() -> None:
    op.drop_table("mailing_deliveries")
    op.drop_table("mailings")
    op.drop_table("mailing_buttons")
    op.drop_column("customers", "is_active")
