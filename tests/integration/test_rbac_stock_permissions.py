"""Seed migration ``20261214_1200`` (rbac_stock_permissions), milestone II feedback.

Upgrade seeds products.restock / stock.view / stock.manage / referrals.manage and grants
them to the system roles (first three: admin + senior_moderator + moderator;
referrals.manage: admin only). Downgrade removes the permissions, their role links and
personal overrides - manually granted ones of custom roles included; a re-upgrade
restores the system-role grants only. The ring is re-runnable.
"""

import pytest
from alembic import command

from tests.integration.conftest import Query, run_alembic

pytestmark = [pytest.mark.integration, pytest.mark.req("R2")]

PREVIOUS = "20261212_1210"
REVISION = "20261214_1200"
NEW_PERMISSIONS = (
    ("products.restock", "Загрузка / пополнение товара"),
    ("stock.view", "Просмотр стока"),
    ("stock.manage", "Управление стоком / остатками"),
    ("referrals.manage", "Управление рефералами"),
)
SLUGS = ", ".join(f"'{slug}'" for slug, _ in NEW_PERMISSIONS)
COUNTS = (
    "SELECT r.slug, count(*) FROM roles r JOIN role_permissions rp ON r.id = rp.role_id "
    "WHERE r.slug IN ('admin', 'senior_moderator', 'moderator') GROUP BY 1 ORDER BY 1"
)
LINKS = (
    "SELECT p.slug, r.slug FROM role_permissions rp "  # noqa: S608
    "JOIN roles r ON r.id = rp.role_id JOIN permissions p ON p.id = rp.permission_id "
    f"WHERE p.slug IN ({SLUGS}) ORDER BY 1, 2"
)
CUSTOM_SLUGS = (
    "SELECT p.slug FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
    "JOIN permissions p ON p.id = rp.permission_id WHERE r.slug = 'shop_custom' ORDER BY 1"
)
#: System role link counts before (state of ``20261212_1210``) and after the upgrade.
BEFORE = [("admin", 33), ("moderator", 20), ("senior_moderator", 21)]
AFTER = [("admin", 37), ("moderator", 23), ("senior_moderator", 24)]
ALL_THREE = ("admin", "moderator", "senior_moderator")
EXPECTED_LINKS = sorted(
    (slug, role)
    for slug, roles in (
        ("products.restock", ALL_THREE),
        ("stock.view", ALL_THREE),
        ("stock.manage", ALL_THREE),
        ("referrals.manage", ("admin",)),
    )
    for role in roles
)


def test_rbac_stock_permissions_migration_ring(scratch_db: tuple[str, Query]) -> None:
    url, query = scratch_db
    run_alembic(url, command.upgrade, PREVIOUS)
    assert query(f"SELECT slug FROM permissions WHERE slug IN ({SLUGS})") == []  # noqa: S608
    assert query(COUNTS) == BEFORE

    run_alembic(url, command.upgrade, REVISION)
    assert query(
        f"SELECT slug, name FROM permissions WHERE slug IN ({SLUGS}) ORDER BY slug"  # noqa: S608
    ) == sorted(NEW_PERMISSIONS)
    assert query(LINKS) == EXPECTED_LINKS
    assert query(COUNTS) == AFTER

    # A personal override of a new slug must be cleaned by the downgrade.
    query("INSERT INTO users (id, telegram_user_id) VALUES (gen_random_uuid(), 424242)")
    query(
        "INSERT INTO user_permission_overrides (id, user_id, permission_id, is_granted) "
        "SELECT gen_random_uuid(), u.id, p.id, true FROM users u "
        "JOIN permissions p ON p.slug = 'referrals.manage' WHERE u.telegram_user_id = 424242"
    )
    # A shop-scoped custom role: products.edit + a manually granted stock.manage, and a
    # deny override of stock.view for the shop moderator. The exact-count guard counts
    # system roles only; the downgrade must remove the new-slug links and the override.
    query("INSERT INTO roles (id, slug, name) VALUES (gen_random_uuid(), 'shop_custom', 'Custom')")
    query(
        "INSERT INTO role_permissions (role_id, permission_id) "
        "SELECT r.id, p.id FROM roles r JOIN permissions p "
        "ON p.slug IN ('products.edit', 'stock.manage') WHERE r.slug = 'shop_custom'"
    )
    query("INSERT INTO tenants (id, name, slug) VALUES (gen_random_uuid(), 'Shop', 'ring-shop')")
    query(
        "INSERT INTO tenant_moderators (id, user_id, tenant_id) "
        "SELECT gen_random_uuid(), u.id, t.id FROM users u, tenants t "
        "WHERE u.telegram_user_id = 424242 AND t.slug = 'ring-shop'"
    )
    query(
        "INSERT INTO user_permission_overrides (id, user_id, permission_id, is_granted) "
        "SELECT gen_random_uuid(), u.id, p.id, false FROM users u "
        "JOIN permissions p ON p.slug = 'stock.view' WHERE u.telegram_user_id = 424242"
    )
    assert query(CUSTOM_SLUGS) == [("products.edit",), ("stock.manage",)]

    run_alembic(url, command.downgrade, PREVIOUS)
    assert query(f"SELECT slug FROM permissions WHERE slug IN ({SLUGS})") == []  # noqa: S608
    assert query("SELECT count(*) FROM user_permission_overrides") == [(0,)]
    assert query(CUSTOM_SLUGS) == [("products.edit",)]  # manual stock.manage link is gone
    assert query(COUNTS) == BEFORE

    # Re-upgrade to THIS revision (not head): later revisions (stock_view_own) add
    # more system-role links, the historical AFTER counts belong to 20261214_1200.
    run_alembic(url, command.upgrade, REVISION)
    assert query(LINKS) == EXPECTED_LINKS  # system roles only: no new slugs for shop_custom
    assert query(CUSTOM_SLUGS) == [("products.edit",)]  # re-upgrade does not re-grant
    assert query(COUNTS) == AFTER
    assert query(
        "SELECT count(*) FROM user_permission_overrides WHERE permission_id IN "  # noqa: S608
        f"(SELECT id FROM permissions WHERE slug IN ({SLUGS}))"
    ) == [(0,)]
