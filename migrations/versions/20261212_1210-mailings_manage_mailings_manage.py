"""mailings_manage

Permission ``mailings.manage`` (task 13b, T2-a): per-shop management of customer mailings
(buttons, launch, history, reports), pattern of ``bots.manage`` - granted to admin,
senior_moderator and moderator; tenant isolation comes from the moderator assignment.
NOT a global permission. Separate revision per PLAN rule 6.

Revision ID: 20261212_1210
Revises: 20261212_1200
Create Date: 2026-12-12 12:10:00.000000+00:00

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261212_1210"
down_revision: str | None = "20261212_1200"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SLUG = "mailings.manage"
NAME = "Управление рассылками"
ROLES = "('admin', 'senior_moderator', 'moderator')"
#: Expected number of permissions of the system roles after the upgrade.
EXPECTED_LINKS = {"admin": 33, "senior_moderator": 21, "moderator": 20}
#: ... and after the downgrade (state of ``20261212_1200``).
DOWNGRADE_LINKS = {"admin": 32, "senior_moderator": 20, "moderator": 19}


def _guard_links(stage: str, expected: dict[str, int]) -> None:
    for role, count in expected.items():
        op.execute(
            "DO $$ DECLARE n bigint; BEGIN "
            "SELECT count(*) INTO n FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
            f"WHERE r.slug = '{role}'; "
            f"IF n <> {count} THEN "
            f"RAISE EXCEPTION 'mailings_manage {stage}: {role} has % permissions, "
            f"expected {count}', n; "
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
        "IF n <> 0 OR NOT EXISTS (SELECT 1 FROM roles WHERE slug = 'admin') THEN "
        "RAISE EXCEPTION 'mailings_manage: admin misses % permissions', n; "
        "END IF; END $$"
    )
    _guard_links("upgrade", EXPECTED_LINKS)


def downgrade() -> None:
    for table in ("user_permission_overrides", "role_permissions"):
        op.execute(
            f"DELETE FROM {table} WHERE permission_id IN "
            f"(SELECT id FROM permissions WHERE slug = '{SLUG}')"
        )
    op.execute(f"DELETE FROM permissions WHERE slug = '{SLUG}'")
    _guard_links("downgrade", DOWNGRADE_LINKS)
