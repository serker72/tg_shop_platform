"""customer_sanctions, tenant rate limit overrides and sanctions.manage RBAC seed

task-02 (milestone IV):
* ``customer_sanctions`` table with partial unique index ``uq_customer_sanctions_active``
  (``(tenant_id, customer_id) WHERE revoked_at IS NULL``) and FK indexes;
* nullable ``rate_limit_max_requests`` (``Integer``) and ``rate_limit_window_seconds``
  (``Float``) columns on ``tenant_settings``;
* idempotent seed of permission ``sanctions.manage`` granted to ``admin``,
  ``senior_moderator`` and ``moderator`` (NOT ``seller``).

Revision ID: 20260107_1000_customer_sanctions
Revises: 20260106_1000_products_sort
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "20260107_1000_customer_sanctions"
down_revision: str | None = "20260106_1000_products_sort"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_SLUG = "sanctions.manage"
_NAME = "Управление санкциями покупателей"
_ROLES = ("admin", "senior_moderator", "moderator")


def upgrade() -> None:
    op.create_table(
        "customer_sanctions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, nullable=False),
        sa.Column(
            "tenant_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "customer_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("customers.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column(
            "created_by_user_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "revoked_by_user_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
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
    )
    op.create_index(
        "ix_customer_sanctions_tenant_id",
        "customer_sanctions",
        ["tenant_id"],
    )
    op.create_index(
        "ix_customer_sanctions_customer_id",
        "customer_sanctions",
        ["customer_id"],
    )
    op.create_index(
        "ix_customer_sanctions_created_by_user_id",
        "customer_sanctions",
        ["created_by_user_id"],
    )
    op.create_index(
        "ix_customer_sanctions_revoked_by_user_id",
        "customer_sanctions",
        ["revoked_by_user_id"],
    )
    op.create_index(
        "uq_customer_sanctions_active",
        "customer_sanctions",
        ["tenant_id", "customer_id"],
        unique=True,
        postgresql_where=sa.text("revoked_at IS NULL"),
    )

    op.add_column(
        "tenant_settings",
        sa.Column("rate_limit_max_requests", sa.Integer(), nullable=True),
    )
    op.add_column(
        "tenant_settings",
        sa.Column("rate_limit_window_seconds", sa.Float(), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_tenant_settings_rate_limit_max_requests_pos"),
        "tenant_settings",
        "rate_limit_max_requests IS NULL OR rate_limit_max_requests > 0",
    )
    op.create_check_constraint(
        op.f("ck_tenant_settings_rate_limit_window_seconds_pos"),
        "tenant_settings",
        "rate_limit_window_seconds IS NULL OR rate_limit_window_seconds > 0",
    )

    # Idempotent permission seed (tolerates alembic_version-only rewinds in integration tests).
    op.execute(
        "INSERT INTO permissions (id, slug, name) "
        f"VALUES (gen_random_uuid(), '{_SLUG}', '{_NAME}') "
        "ON CONFLICT (slug) DO NOTHING"
    )
    role_values = ", ".join(f"'{role}'" for role in _ROLES)
    op.execute(
        "INSERT INTO role_permissions (role_id, permission_id) "
        "SELECT r.id, p.id FROM roles r JOIN permissions p "
        f"ON p.slug = '{_SLUG}' WHERE r.slug IN ({role_values}) "
        "ON CONFLICT DO NOTHING"
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM role_permissions WHERE permission_id IN "
        f"(SELECT id FROM permissions WHERE slug = '{_SLUG}')"
    )
    op.execute(
        "DELETE FROM user_permission_overrides WHERE permission_id IN "
        f"(SELECT id FROM permissions WHERE slug = '{_SLUG}')"
    )
    op.execute(f"DELETE FROM permissions WHERE slug = '{_SLUG}'")

    op.drop_constraint(
        op.f("ck_tenant_settings_rate_limit_window_seconds_pos"),
        "tenant_settings",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_tenant_settings_rate_limit_max_requests_pos"),
        "tenant_settings",
        type_="check",
    )
    op.drop_column("tenant_settings", "rate_limit_window_seconds")
    op.drop_column("tenant_settings", "rate_limit_max_requests")

    op.drop_index("uq_customer_sanctions_active", table_name="customer_sanctions")
    op.drop_index("ix_customer_sanctions_revoked_by_user_id", table_name="customer_sanctions")
    op.drop_index("ix_customer_sanctions_created_by_user_id", table_name="customer_sanctions")
    op.drop_index("ix_customer_sanctions_customer_id", table_name="customer_sanctions")
    op.drop_index("ix_customer_sanctions_tenant_id", table_name="customer_sanctions")
    op.drop_table("customer_sanctions")
