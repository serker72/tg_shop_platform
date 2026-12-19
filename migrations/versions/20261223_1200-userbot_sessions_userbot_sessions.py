"""userbot_sessions

task-03 (III.2): tenant_userbot_sessions (1:1 dedicated userbot proxy, UNIQUE
proxy_id; composite FK (proxy_id, proxy_purpose) -> proxies(id, purpose) pins
purpose='userbot' in the database), userbot_mailings (frequency/interval CHECK,
composite FK (session_id, tenant_id) pins tenant consistency) and the
platform-level userbot_platform_settings (api_id / encrypted api_hash, D3).

The legacy proxies.reserved_by marker stays in place for this increment (the
Master Bot onboarding UI still uses ProxyPoolService.reserve_userbot_proxy);
sessions additionally bind the proxy via the UNIQUE FK. Dropping the marker is
the follow-up cutover of task-13a once onboarding switches to UserbotService.

Revision ID: userbot_sessions
Revises: binance_ops
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "userbot_sessions"
down_revision = "binance_ops"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(op.f("uq_proxies_id_purpose"), "proxies", ["id", "purpose"])
    op.create_table(
        "tenant_userbot_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("phone_masked", sa.Text(), nullable=True),
        sa.Column("encrypted_session", sa.Text(), nullable=True),
        sa.Column("proxy_id", sa.Uuid(), nullable=False),
        sa.Column("proxy_purpose", sa.Text(), server_default=sa.text("'userbot'"), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'ACTIVE'"), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_by_tg_id", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant_userbot_sessions")),
        sa.UniqueConstraint("id", "tenant_id", name="uq_userbot_sessions_id_tenant"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"],
            name=op.f("fk_tenant_userbot_sessions_tenant_id_tenants"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["proxy_id", "proxy_purpose"], ["proxies.id", "proxies.purpose"],
            name="fk_userbot_sessions_proxy_purpose", ondelete="RESTRICT",
        ),
        sa.CheckConstraint("status IN ('ACTIVE', 'INVALID', 'BANNED')", name=op.f("ck_tenant_userbot_sessions_status")),
        sa.CheckConstraint("proxy_purpose = 'userbot'", name=op.f("ck_tenant_userbot_sessions_proxy_purpose_userbot")),
    )
    op.create_index(op.f("ix_tenant_userbot_sessions_is_deleted"), "tenant_userbot_sessions", ["is_deleted"])
    op.create_index(op.f("ix_tenant_userbot_sessions_tenant_id"), "tenant_userbot_sessions", ["tenant_id"])
    op.create_index(op.f("ix_tenant_userbot_sessions_status"), "tenant_userbot_sessions", ["status"])
    op.create_index(
        op.f("ix_tenant_userbot_sessions_proxy_purpose"),
        "tenant_userbot_sessions",
        ["proxy_purpose"],
    )
    # G8: partial UNIQUE - a tombstoned session frees its proxy for re-onboarding.
    op.create_index(
        "uq_tenant_userbot_sessions_proxy_id",
        "tenant_userbot_sessions",
        ["proxy_id"],
        unique=True,
        postgresql_where=sa.text("is_deleted = false"),
    )
    op.create_table(
        "userbot_mailings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("is_deleted", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("chat_ids", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("chat_access", postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
        sa.Column("text", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("media_type", sa.Text(), server_default=sa.text("'text'"), nullable=False),
        sa.Column("media_ref", sa.Text(), nullable=True),
        sa.Column("frequency_minutes", sa.Integer(), nullable=False),
        sa.Column("interval_minutes", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'IDLE'"), nullable=False),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_userbot_mailings")),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"],
            name=op.f("fk_userbot_mailings_tenant_id_tenants"), ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["session_id", "tenant_id"],
            ["tenant_userbot_sessions.id", "tenant_userbot_sessions.tenant_id"],
            name="fk_userbot_mailings_session_tenant", ondelete="RESTRICT",
        ),
        sa.CheckConstraint("status IN ('IDLE', 'QUEUED', 'RUNNING', 'PAUSED')", name=op.f("ck_userbot_mailings_status")),
        sa.CheckConstraint("media_type IN ('text', 'photo', 'video', 'animation', 'document')", name=op.f("ck_userbot_mailings_media_type")),
        sa.CheckConstraint("frequency_minutes >= 1", name=op.f("ck_userbot_mailings_frequency_positive")),
        sa.CheckConstraint("interval_minutes >= 0 AND interval_minutes < frequency_minutes", name=op.f("ck_userbot_mailings_interval_bounds")),
    )
    op.create_index(op.f("ix_userbot_mailings_is_deleted"), "userbot_mailings", ["is_deleted"])
    op.create_index(op.f("ix_userbot_mailings_tenant_id"), "userbot_mailings", ["tenant_id"])
    op.create_index(op.f("ix_userbot_mailings_session_id"), "userbot_mailings", ["session_id"])
    op.create_index(op.f("ix_userbot_mailings_next_run_at"), "userbot_mailings", ["next_run_at"])
    op.create_index(op.f("ix_userbot_mailings_status"), "userbot_mailings", ["status"])
    op.create_table(
        "userbot_platform_settings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("api_id", sa.Integer(), nullable=True),
        sa.Column("api_hash", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_userbot_platform_settings")),
    )


def downgrade() -> None:
    op.drop_table("userbot_platform_settings")
    op.drop_index(op.f("ix_userbot_mailings_status"), table_name="userbot_mailings")
    op.drop_index(op.f("ix_userbot_mailings_next_run_at"), table_name="userbot_mailings")
    op.drop_index(op.f("ix_userbot_mailings_session_id"), table_name="userbot_mailings")
    op.drop_index(op.f("ix_userbot_mailings_tenant_id"), table_name="userbot_mailings")
    op.drop_index(op.f("ix_userbot_mailings_is_deleted"), table_name="userbot_mailings")
    op.drop_table("userbot_mailings")
    op.drop_index(
        op.f("ix_tenant_userbot_sessions_proxy_purpose"), table_name="tenant_userbot_sessions"
    )
    op.drop_index("uq_tenant_userbot_sessions_proxy_id", table_name="tenant_userbot_sessions")
    op.drop_index(op.f("ix_tenant_userbot_sessions_status"), table_name="tenant_userbot_sessions")
    op.drop_index(op.f("ix_tenant_userbot_sessions_tenant_id"), table_name="tenant_userbot_sessions")
    op.drop_index(op.f("ix_tenant_userbot_sessions_is_deleted"), table_name="tenant_userbot_sessions")
    op.drop_table("tenant_userbot_sessions")
    op.drop_constraint(op.f("uq_proxies_id_purpose"), "proxies", type_="unique")
