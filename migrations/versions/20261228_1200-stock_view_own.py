"""stock_view_own

«Просмотр только своего стока» (milestone III feature), pattern of
``20261214_1200`` (rbac_stock_permissions):

* new per-shop permission ``stock.view_own`` ("Просмотр только своего стока") granted
  to admin, senior_moderator and moderator. NOT a global permission; superusers get it
  via the snapshot bypass. Custom roles are NOT granted anything here: a custom role
  that needs the new right gets it manually in the roles UI after the upgrade.
* ``product_items.uploaded_by``: nullable UUID FK -> users.id ON DELETE SET NULL with a
  separate index; legacy rows stay NULL (no backfill - approved fork 7). The OR rule
  (stock.view OR stock.view_own) lives in CatalogItemsService, not in the snapshot.

Downgrade also deletes manually granted role links and personal overrides of the new
slug (custom roles included) and drops the column/index/FK; a re-upgrade restores the
system-role grants only. Deploy via migrate.sh (invalidates the permission cache).

Revision ID: stock_view_own
Revises: proxy_reserved_by_cutover
Create Date: 2026-12-28 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "stock_view_own"
down_revision: str | None = "proxy_reserved_by_cutover"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SLUG = "stock.view_own"
NAME = "Просмотр только своего стока"
ROLES = "('admin', 'senior_moderator', 'moderator')"
#: Expected number of permissions of the system roles after the upgrade.
EXPECTED_LINKS = {"admin": 38, "senior_moderator": 25, "moderator": 24}
#: ... and after the downgrade (state of ``proxy_reserved_by_cutover``).
DOWNGRADE_LINKS = {"admin": 37, "senior_moderator": 24, "moderator": 23}


def _guard_links(stage: str, expected: dict[str, int], *, exact: bool = True) -> None:
    """``exact``: the role holds exactly ``count`` links; else at least ``count`` (a later
    revision - ``rbac_shop_management`` - adds links to the same roles; this guard then only
    checks that the links of THIS revision are present)."""
    comparison = "<>" if exact else "<"
    for role, count in expected.items():
        op.execute(
            "DO $$ DECLARE n bigint; BEGIN "
            "SELECT count(*) INTO n FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
            f"WHERE r.slug = '{role}'; "
            f"IF n {comparison} {count} THEN "
            f"RAISE EXCEPTION 'stock_view_own {stage}: {role} has % permissions, "
            f"expected {'exactly ' if exact else 'at least '}{count}', n; "
            "END IF; END $$"
        )


def upgrade() -> None:
    op.execute(
        "INSERT INTO permissions (id, slug, name) "
        f"VALUES (gen_random_uuid(), '{SLUG}', '{NAME}')"
    )
    op.execute(
        "INSERT INTO role_permissions (role_id, permission_id) "
        "SELECT r.id, p.id FROM roles r JOIN permissions p "
        f"ON p.slug = '{SLUG}' WHERE r.slug IN {ROLES}"
    )
    # admin holds every permission (permissions.py): fail loudly otherwise.
    op.execute(
        "DO $$ DECLARE n bigint; BEGIN "
        "SELECT count(*) INTO n FROM permissions p WHERE NOT EXISTS ("
        "SELECT 1 FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
        "WHERE r.slug = 'admin' AND rp.permission_id = p.id); "
        "IF NOT EXISTS (SELECT 1 FROM roles WHERE slug = 'admin') THEN "
        "RAISE EXCEPTION 'stock_view_own: role admin not found'; "
        "ELSIF n <> 0 THEN "
        "RAISE EXCEPTION 'stock_view_own: admin misses % permissions', n; "
        "END IF; END $$"
    )
    op.add_column("product_items", sa.Column("uploaded_by", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_product_items_uploaded_by_users"),
        "product_items",
        "users",
        ["uploaded_by"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(op.f("ix_product_items_uploaded_by"), "product_items", ["uploaded_by"])
    _guard_links("upgrade", EXPECTED_LINKS, exact=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_product_items_uploaded_by"), table_name="product_items")
    op.drop_constraint(
        op.f("fk_product_items_uploaded_by_users"), "product_items", type_="foreignkey"
    )
    op.drop_column("product_items", "uploaded_by")
    for table in ("user_permission_overrides", "role_permissions"):
        op.execute(
            f"DELETE FROM {table} WHERE permission_id IN "
            f"(SELECT id FROM permissions WHERE slug = '{SLUG}')"
        )
    op.execute(f"DELETE FROM permissions WHERE slug = '{SLUG}'")
    _guard_links("downgrade", DOWNGRADE_LINKS)
