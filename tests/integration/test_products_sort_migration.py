"""``20260106_1000_products_sort`` migration ring (pattern of ``test_tenant_log_migration.py``).

Verifies downgrade drops ``products.sort_order``, re-upgrade adds the NOT NULL column with
``server_default 0`` and initializes per-tenant order from ``MIN(product_placements.sort_order)``
over live placements (soft-deleted placements ignored, unplaced products last).
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from alembic import command

from tests.integration.conftest import Query, run_alembic

pytestmark = [pytest.mark.integration]

PREVIOUS = "20260105_1000_task01d_finance"
REVISION = "20260106_1000_products_sort"

COLUMN_INFO = (
    "SELECT data_type, is_nullable, column_default "
    "FROM information_schema.columns "
    "WHERE table_schema = 'public' AND table_name = 'products' AND column_name = 'sort_order'"
)


def test_products_sort_migration_round_trip_and_backfill(
    migrated_scratch_db: tuple[str, Query],
) -> None:
    """Downgrade removes ``products.sort_order``; upgrade restores and backfills per tenant."""
    url, query = migrated_scratch_db
    tenant_id = uuid4()
    other_tenant_id = uuid4()
    subcat_id = uuid4()
    p_early = uuid4()
    p_late = uuid4()
    p_unplaced = uuid4()
    p_other = uuid4()
    try:
        run_alembic(url, command.downgrade, PREVIOUS)
        assert query(COLUMN_INFO) == []

        query(
            f"INSERT INTO tenants (id, name, slug) VALUES "  # noqa: S608
            f"('{tenant_id}', 'Main', 'main-{tenant_id.hex[:8]}'), "
            f"('{other_tenant_id}', 'Other', 'other-{other_tenant_id.hex[:8]}')"
        )
        query(
            f"INSERT INTO subcategories (id, tenant_id) VALUES ('{subcat_id}', '{tenant_id}')"  # noqa: S608
        )
        subcat_b = uuid4()
        query(
            f"INSERT INTO subcategories (id, tenant_id) VALUES ('{subcat_b}', '{tenant_id}')"  # noqa: S608
        )
        query(
            "INSERT INTO products (id, tenant_id, price_rub) VALUES "  # noqa: S608
            f"('{p_unplaced}', '{tenant_id}', 10.00), "
            f"('{p_late}', '{tenant_id}', 10.00), "
            f"('{p_early}', '{tenant_id}', 10.00), "
            f"('{p_other}', '{other_tenant_id}', 10.00)"
        )
        # p_early has live MIN(sort_order) = 2; p_late has live sort_order = 10 and a
        # soft-deleted placement at 0 (must be ignored); p_unplaced has no placements.
        query(
            "INSERT INTO product_placements "  # noqa: S608
            "(id, tenant_id, product_id, subcategory_id, sort_order, is_deleted) VALUES "
            f"('{uuid4()}', '{tenant_id}', '{p_early}', '{subcat_id}', 2, FALSE), "
            f"('{uuid4()}', '{tenant_id}', '{p_early}', '{subcat_b}', 5, FALSE), "
            f"('{uuid4()}', '{tenant_id}', '{p_late}', '{subcat_id}', 10, FALSE), "
            f"('{uuid4()}', '{tenant_id}', '{p_late}', '{subcat_b}', 0, TRUE)"
        )

        run_alembic(url, command.upgrade, REVISION)
        info = query(COLUMN_INFO)
        assert len(info) == 1
        assert info[0][0] == "integer"
        assert info[0][1] == "NO"
        assert str(info[0][2]) == "0"

        rows = query(
            f"SELECT id::text, sort_order FROM products "  # noqa: S608
            f"WHERE tenant_id = '{tenant_id}' ORDER BY sort_order"
        )
        assert rows == [(str(p_early), 0), (str(p_late), 1), (str(p_unplaced), 2)]

        # Backfill is partitioned per tenant.
        other_rows = query(
            f"SELECT id::text, sort_order FROM products WHERE tenant_id = '{other_tenant_id}'"  # noqa: S608
        )
        assert other_rows == [(str(p_other), 0)]

        # Downgrade drops the column cleanly; final upgrade restores head.
        run_alembic(url, command.downgrade, PREVIOUS)
        assert query(COLUMN_INFO) == []
    finally:
        run_alembic(url, command.upgrade, "head")
    assert len(query(COLUMN_INFO)) == 1
