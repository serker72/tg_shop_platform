"""rbac_stock_permissions

Milestone II feedback: four new per-shop permissions, pattern of ``staff_permissions``:

* ``products.restock`` ("Загрузка / пополнение товара"), ``stock.view`` ("Просмотр стока"),
  ``stock.manage`` ("Управление стоком / остатками") - admin, senior_moderator, moderator;
* ``referrals.manage`` ("Управление рефералами") - admin only.

NOT global permissions. Superusers get them automatically (snapshot bypass). Custom roles
are NOT granted anything here: a custom role that needs the new rights gets them manually
in the roles UI after the upgrade.

Downgrade also deletes manually granted role links and personal overrides of the new
slugs (custom roles included); a re-upgrade restores the system-role grants only -
custom roles need a manual grant again. Deploy via migrate.sh (invalidates the
permission cache).

Revision ID: 20261214_1200
Revises: 20261212_1210
Create Date: 2026-12-14 12:00:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261214_1200"
down_revision: str | None = "20261212_1210"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NEW_PERMISSIONS = (
    (
        "products.restock",
        "Загрузка / пополнение товара",
        "('admin', 'senior_moderator', 'moderator')",
    ),
    ("stock.view", "Просмотр стока", "('admin', 'senior_moderator', 'moderator')"),
    (
        "stock.manage",
        "Управление стоком / остатками",
        "('admin', 'senior_moderator', 'moderator')",
    ),
    ("referrals.manage", "Управление рефералами", "('admin')"),
)
NEW_SLUGS = "('products.restock', 'stock.view', 'stock.manage', 'referrals.manage')"
#: Expected number of permissions of the system roles after the upgrade.
EXPECTED_LINKS = {"admin": 37, "senior_moderator": 24, "moderator": 23}
#: ... and after the downgrade (state of ``20261212_1210``).
DOWNGRADE_LINKS = {"admin": 33, "senior_moderator": 21, "moderator": 20}


def _guard_links(stage: str, expected: dict[str, int]) -> None:
    for role, count in expected.items():
        op.execute(
            "DO $$ DECLARE n bigint; BEGIN "
            "SELECT count(*) INTO n FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
            f"WHERE r.slug = '{role}'; "
            f"IF n <> {count} THEN "
            f"RAISE EXCEPTION 'rbac_stock_permissions {stage}: {role} has % permissions, "
            f"expected {count}', n; "
            "END IF; END $$"
        )


def upgrade() -> None:
    for slug, name, roles in NEW_PERMISSIONS:
        op.execute(
            "INSERT INTO permissions (id, slug, name) "
            f"VALUES (gen_random_uuid(), '{slug}', '{name}')"
        )
        op.execute(
            "INSERT INTO role_permissions (role_id, permission_id) "
            "SELECT r.id, p.id FROM roles r JOIN permissions p "
            f"ON p.slug = '{slug}' WHERE r.slug IN {roles}"
        )
    # admin holds every permission (permissions.py): fail loudly otherwise.
    op.execute(
        "DO $$ DECLARE n bigint; BEGIN "
        "SELECT count(*) INTO n FROM permissions p WHERE NOT EXISTS ("
        "SELECT 1 FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
        "WHERE r.slug = 'admin' AND rp.permission_id = p.id); "
        "IF n <> 0 OR NOT EXISTS (SELECT 1 FROM roles WHERE slug = 'admin') THEN "
        "RAISE EXCEPTION 'rbac_stock_permissions: admin misses % permissions', n; "
        "END IF; END $$"
    )
    _guard_links("upgrade", EXPECTED_LINKS)


def downgrade() -> None:
    for table in ("user_permission_overrides", "role_permissions"):
        op.execute(
            f"DELETE FROM {table} WHERE permission_id IN "
            f"(SELECT id FROM permissions WHERE slug IN {NEW_SLUGS})"
        )
    op.execute(f"DELETE FROM permissions WHERE slug IN {NEW_SLUGS}")
    _guard_links("downgrade", DOWNGRADE_LINKS)
