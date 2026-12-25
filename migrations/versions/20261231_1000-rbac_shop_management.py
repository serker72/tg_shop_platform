"""rbac_shop_management

task-01a (milestone IV): granular shop management rights and the «Продавец» role, pattern of
``20261228_1200`` (stock_view_own):

* 5 new per-shop permissions ``shop.rename`` / ``shop.settings`` / ``shop.log_channels`` /
  ``shop.deactivate`` / ``shop.delete`` (NOT global; ``shop.delete`` stays with admin only).
* new system role ``seller`` («Продавец»): own stock (``products.*``, ``stock.*``),
  ``payouts.request`` and ``accounting.view`` — nothing of the moderator / admin rights.
* ``admin`` gets the 5 new slugs; ``senior_moderator`` and ``moderator`` get
  ``shop.rename/settings/log_channels/deactivate`` plus the already seeded ``payouts.request``
  and ``accounting.view`` (new links only, duplicates skipped). Custom roles are NOT granted
  anything here.

Downgrade deletes the links of the new slugs (custom roles and personal overrides included),
the links of the ``seller`` role, the role itself and the 5 permissions; a re-upgrade restores
the system-role grants only. Deploy via migrate.sh (invalidates the permission cache).

Idempotent re-application: integration tests imitate a rollback by rewinding
``alembic_version`` to an earlier revision WITHOUT reverting the data and then upgrade to head,
so this revision must tolerate its own rows already being present (permissions/role ``seller``
already seeded by the previous run): inserts skip existing slugs instead of raising
``UniqueViolation: uq_permissions_slug``.

Revision ID: rbac_shop_management
Revises: product_prices_nullable
Create Date: 2026-12-31 10:00:00.000000+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "rbac_shop_management"
down_revision: str | None = "product_prices_nullable"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Literal copy of ``app/modules/iam/permissions.py`` (no app import here).
NEW_PERMISSIONS: tuple[tuple[str, str], ...] = (
    ("shop.rename", "Переименование магазина"),
    ("shop.settings", "Настройки магазина"),
    ("shop.log_channels", "Лог-каналы магазина"),
    ("shop.deactivate", "Деактивация / активация магазина"),
    ("shop.delete", "Удаление / восстановление магазина"),
)
SHOP_RIGHTS = ("shop.rename", "shop.settings", "shop.log_channels", "shop.deactivate")
#: Already seeded slugs that become part of the moderator roles and ``seller``.
EXISTING_MODERATOR_RIGHTS = ("payouts.request", "accounting.view")
SELLER_RIGHTS = (
    "products.view",
    "products.create",
    "products.edit",
    "products.delete",
    "products.restock",
    "stock.view_own",
    "stock.view",
    "stock.manage",
    *EXISTING_MODERATOR_RIGHTS,
)
ROLE_SELLER = "seller"
ROLE_SELLER_NAME = "Продавец"
#: Expected number of permissions of the system roles after the upgrade.
EXPECTED_LINKS = {"admin": 43, "senior_moderator": 31, "moderator": 30, "seller": 10}
#: ... and after the downgrade (state of ``tenant_log_channels``).
DOWNGRADE_LINKS = {"admin": 38, "senior_moderator": 25, "moderator": 24}
_EXISTING_SLUGS = ", ".join(f"'{slug}'" for slug in EXISTING_MODERATOR_RIGHTS)


def _grant(role: str, slugs: tuple[str, ...]) -> None:
    """Links of ``role`` to the permissions with the given slugs (duplicates skipped)."""
    values = ", ".join(f"'{slug}'" for slug in slugs)
    op.execute(
        "INSERT INTO role_permissions (role_id, permission_id) "
        "SELECT r.id, p.id FROM roles r JOIN permissions p "
        f"ON p.slug IN ({values}) WHERE r.slug = '{role}' "
        "ON CONFLICT DO NOTHING"
    )


def _guard_links(stage: str, expected: dict[str, int]) -> None:
    for role, count in expected.items():
        op.execute(
            "DO $$ DECLARE n bigint; BEGIN "
            "SELECT count(*) INTO n FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
            f"WHERE r.slug = '{role}'; "
            f"IF n <> {count} THEN "
            f"RAISE EXCEPTION 'rbac_shop_management {stage}: {role} has % permissions, "
            f"expected {count}', n; "
            "END IF; END $$"
        )


def upgrade() -> None:
    # Idempotent: the slugs may already exist after an alembic_version-only rewind (see module
    # docstring) — skip them instead of failing on uq_permissions_slug.
    for slug, name in NEW_PERMISSIONS:
        op.execute(
            "INSERT INTO permissions (id, slug, name) "
            f"VALUES (gen_random_uuid(), '{slug}', '{name}') "
            "ON CONFLICT (slug) DO NOTHING"
        )
    # A CUSTOM role may already own the slug (review F5): refuse loudly instead of a silent no-op.
    # The SYSTEM role ``seller`` left by an alembic_version-only rewind is a normal re-run: the
    # insert below is skipped via ON CONFLICT (slug) DO NOTHING.
    op.execute(
        "DO $$ BEGIN IF EXISTS (SELECT 1 FROM roles WHERE slug = 'seller' AND is_system IS NOT true) "
        "THEN RAISE EXCEPTION 'rbac_shop_management: a custom role with slug ''seller'' already exists "
        "(rename or delete it before the upgrade)'; END IF; END $$"
    )
    op.execute(
        "INSERT INTO roles (id, slug, name, is_system) "
        f"VALUES (gen_random_uuid(), '{ROLE_SELLER}', '{ROLE_SELLER_NAME}', true) "
        "ON CONFLICT (slug) DO NOTHING"
    )
    _grant("admin", tuple(slug for slug, _ in NEW_PERMISSIONS))
    for role in ("senior_moderator", "moderator"):
        _grant(role, (*SHOP_RIGHTS, *EXISTING_MODERATOR_RIGHTS))
    _grant(ROLE_SELLER, SELLER_RIGHTS)
    # admin holds every permission (permissions.py): fail loudly otherwise.
    op.execute(
        "DO $$ DECLARE n bigint; BEGIN "
        "SELECT count(*) INTO n FROM permissions p WHERE NOT EXISTS ("
        "SELECT 1 FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
        "WHERE r.slug = 'admin' AND rp.permission_id = p.id); "
        "IF NOT EXISTS (SELECT 1 FROM roles WHERE slug = 'admin') THEN "
        "RAISE EXCEPTION 'rbac_shop_management: role admin not found'; "
        "ELSIF n <> 0 THEN "
        "RAISE EXCEPTION 'rbac_shop_management: admin misses % permissions', n; "
        "END IF; END $$"
    )
    _guard_links("upgrade", EXPECTED_LINKS)


def downgrade() -> None:
    new_slugs = ", ".join(f"'{slug}'" for slug, _ in NEW_PERMISSIONS)
    # The links to the already existing payouts.request / accounting.view were added by this
    # revision to the moderator roles only (admin had them from iam_rbac): remove exactly those.
    op.execute(
        "DELETE FROM role_permissions WHERE role_id IN "
        "(SELECT id FROM roles WHERE slug IN ('senior_moderator', 'moderator')) "
        f"AND permission_id IN (SELECT id FROM permissions WHERE slug IN ({_EXISTING_SLUGS}))"
    )
    op.execute(
        f"DELETE FROM role_permissions WHERE role_id IN (SELECT id FROM roles WHERE slug = '{ROLE_SELLER}')"
    )
    # ``user_roles.role_id`` is RESTRICT (review F2): drop the assignments of the role first.
    op.execute(
        f"DELETE FROM user_roles WHERE role_id IN (SELECT id FROM roles WHERE slug = '{ROLE_SELLER}')"
    )
    op.execute(f"DELETE FROM roles WHERE slug = '{ROLE_SELLER}'")
    for table in ("user_permission_overrides", "role_permissions"):
        op.execute(
            f"DELETE FROM {table} WHERE permission_id IN "
            f"(SELECT id FROM permissions WHERE slug IN ({new_slugs}))"
        )
    op.execute(f"DELETE FROM permissions WHERE slug IN ({new_slugs})")
    _guard_links("downgrade", DOWNGRADE_LINKS)
