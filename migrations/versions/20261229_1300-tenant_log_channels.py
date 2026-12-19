"""Tenant log channels: the 3 Telegram log streams of a tenant (milestone III, tenant-log-streams).

Table ``tenant_log_channels``: one row per ``(tenant_id, stream)`` with ``stream IN
('clients', 'catalog', 'ops')`` (the tenant's client / catalog / operations log), the target
``chat_id`` (``bigint``, groups and channels are negative), the optional forum topic
``message_thread_id`` (NULL or > 0) and ``is_enabled`` (server default true: a channel that
was configured is delivered; the service switches it off explicitly). ``tenant_id`` cascades
on a physical purge of the tenant only. Downgrade drops the table.

Revision ID: tenant_log_channels
Revises: tenant_captcha
Create Date: 2026-12-29 13:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "tenant_log_channels"
down_revision: str | None = "tenant_captcha"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Mirrors ``LOG_STREAMS`` of ``app/modules/iam/models.py`` (literal copy, no app import here).
LOG_STREAMS = ("clients", "catalog", "ops")


def upgrade() -> None:
    op.create_table(
        "tenant_log_channels",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("stream", sa.Text(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_thread_id", sa.BigInteger(), nullable=True),
        sa.Column("is_enabled", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "stream IN (" + ", ".join(f"'{value}'" for value in LOG_STREAMS) + ")",
            name=op.f("ck_tenant_log_channels_stream"),
        ),
        sa.CheckConstraint(
            "message_thread_id IS NULL OR message_thread_id > 0",
            name=op.f("ck_tenant_log_channels_thread_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_tenant_log_channels_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant_log_channels")),
        sa.UniqueConstraint("tenant_id", "stream", name=op.f("uq_tenant_log_channels_tenant_id_stream")),
    )
    op.create_index(op.f("ix_tenant_log_channels_tenant_id"), "tenant_log_channels", ["tenant_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_tenant_log_channels_tenant_id"), table_name="tenant_log_channels")
    op.drop_table("tenant_log_channels")
