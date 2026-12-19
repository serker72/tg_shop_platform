"""Seed migration ``stock_view_own`` (pattern of test_rbac_stock_permissions.py).

Upgrade seeds the permission, grants it to admin + senior_moderator + moderator and
adds product_items.uploaded_by (FK users.id ON DELETE SET NULL + separate index).
Downgrade removes the permission, its role links and personal overrides - manually
granted ones of custom roles included - and drops the column; a re-upgrade restores
the system-role grants only. The ring is re-runnable.
"""

import pytest
from alembic import command

from tests.integration.conftest import Query, run_alembic

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.5")]

PREVIOUS = "proxy_reserved_by_cutover"
REVISION = "stock_view_own"
SLUG = "stock.view_own"
COUNTS = (
    "SELECT r.slug, count(*) FROM roles r JOIN role_permissions rp ON r.id = rp.role_id "
    "WHERE r.slug IN ('admin', 'senior_moderator', 'moderator') GROUP BY 1 ORDER BY 1"
)
LINKS = (
    "SELECT r.slug FROM role_permissions rp "  # noqa: S608
    "JOIN roles r ON r.id = rp.role_id JOIN permissions p ON p.id = rp.permission_id "
    f"WHERE p.slug = '{SLUG}' ORDER BY 1"
)
COLUMN = (
    "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "
    "AND table_name = 'product_items' AND column_name = 'uploaded_by'"
)
INDEX = (
    "SELECT count(*) FROM pg_indexes WHERE schemaname = 'public' "
    "AND tablename = 'product_items' AND indexname = 'ix_product_items_uploaded_by'"
)
FK = "SELECT confdeltype FROM pg_constraint WHERE conname = 'fk_product_items_uploaded_by_users'"
CUSTOM = (
    "SELECT p.slug FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
    "JOIN permissions p ON p.id = rp.permission_id WHERE r.slug = 'shop_custom' ORDER BY 1"
)
#: System role link counts before (state of ``proxy_reserved_by_cutover``) and after.
BEFORE = [("admin", 37), ("moderator", 23), ("senior_moderator", 24)]
AFTER = [("admin", 38), ("moderator", 24), ("senior_moderator", 25)]
ALL_THREE = [("admin",), ("moderator",), ("senior_moderator",)]


def test_stock_view_own_migration_ring(scratch_db: tuple[str, Query]) -> None:
    url, query = scratch_db
    run_alembic(url, command.upgrade, PREVIOUS)
    assert query(f"SELECT slug FROM permissions WHERE slug = '{SLUG}'") == []  # noqa: S608
    assert query(COUNTS) == BEFORE
    assert query(COLUMN) == [(0,)]

    run_alembic(url, command.upgrade, REVISION)
    assert query(f"SELECT slug, name FROM permissions WHERE slug = '{SLUG}'") == [  # noqa: S608
        (SLUG, "Просмотр только своего стока")
    ]
    assert query(LINKS) == ALL_THREE
    assert query(COUNTS) == AFTER
    assert query(COLUMN) == [(1,)]
    assert query(INDEX) == [(1,)]
    assert query(FK) == [("n",)]  # 'n' = ON DELETE SET NULL

    # A personal override and a manually granted custom role: downgrade cleans both.
    query("INSERT INTO users (id, telegram_user_id) VALUES (gen_random_uuid(), 424243)")
    query(
        "INSERT INTO user_permission_overrides (id, user_id, permission_id, is_granted) "  # noqa: S608
        "SELECT gen_random_uuid(), u.id, p.id, true FROM users u "
        f"JOIN permissions p ON p.slug = '{SLUG}' WHERE u.telegram_user_id = 424243"
    )
    query("INSERT INTO roles (id, slug, name) VALUES (gen_random_uuid(), 'shop_custom', 'Custom')")
    query(
        "INSERT INTO role_permissions (role_id, permission_id) "  # noqa: S608
        "SELECT r.id, p.id FROM roles r JOIN permissions p "
        f"ON p.slug IN ('products.edit', '{SLUG}') WHERE r.slug = 'shop_custom'"
    )
    assert query(CUSTOM) == [("products.edit",), (SLUG,)]

    run_alembic(url, command.downgrade, PREVIOUS)
    assert query(f"SELECT slug FROM permissions WHERE slug = '{SLUG}'") == []  # noqa: S608
    assert query("SELECT count(*) FROM user_permission_overrides") == [(0,)]
    assert query(CUSTOM) == [("products.edit",)]  # manual stock.view_own link is gone
    assert query(COUNTS) == BEFORE
    assert query(COLUMN) == [(0,)]
    assert query(INDEX) == [(0,)]
    assert query(FK) == []

    # Re-upgrade to THIS revision (not head): later revisions may add more system-role
    # links, the AFTER counts belong to stock_view_own (rbac_stock pattern).
    run_alembic(url, command.upgrade, REVISION)
    assert query(LINKS) == ALL_THREE  # system roles only: no new slug for shop_custom
    assert query(CUSTOM) == [("products.edit",)]  # re-upgrade does not re-grant
    assert query(COUNTS) == AFTER
    assert query(COLUMN) == [(1,)]
    assert query(INDEX) == [(1,)]
    assert query(
        "SELECT count(*) FROM user_permission_overrides WHERE permission_id IN "  # noqa: S608
        f"(SELECT id FROM permissions WHERE slug = '{SLUG}')"
    ) == [(0,)]
