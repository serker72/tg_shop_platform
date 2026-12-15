"""``tenant_log_channels`` migration ring (pattern of test_stock_view_own_migration.py).

Downgrade removes the table with its constraints and the FK index; the re-upgrade restores
the table, ``uq_tenant_log_channels_tenant_id_stream``, both CHECK constraints, the tenant FK
and its index.
"""

import pytest
from alembic import command

from tests.integration.conftest import Query, run_alembic

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.7")]

PREVIOUS = "tenant_captcha"
REVISION = "tenant_log_channels"
TABLE = (
    "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' "
    "AND table_name = 'tenant_log_channels'"
)
#: ``contype`` + definition of every constraint (c = CHECK, f = FK, p = PK, u = UNIQUE).
CONSTRAINTS = (
    "SELECT contype, conname, pg_get_constraintdef(oid) FROM pg_constraint "  # noqa: S608
    "WHERE conrelid = 'tenant_log_channels'::regclass ORDER BY 1, 2"
)
INDEX = (
    "SELECT count(*) FROM pg_indexes WHERE schemaname = 'public' "
    "AND tablename = 'tenant_log_channels' AND indexname = 'ix_tenant_log_channels_tenant_id'"
)
INDEX_DEF = (
    "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' "  # noqa: S608
    "AND indexname = 'ix_tenant_log_channels_tenant_id'"
)


def _assert_ring_objects(query: Query) -> None:
    assert query(TABLE) == [(1,)]
    rows = query(CONSTRAINTS)
    by_name = {name: (kind, definition) for kind, name, definition in rows}
    assert by_name["uq_tenant_log_channels_tenant_id_stream"][0] == "u"
    assert by_name["uq_tenant_log_channels_tenant_id_stream"][1].endswith("(tenant_id, stream)")
    stream_check = by_name["ck_tenant_log_channels_stream"]
    assert stream_check[0] == "c" and "stream" in stream_check[1]
    thread_check = by_name["ck_tenant_log_channels_thread_positive"]
    assert thread_check[0] == "c" and "message_thread_id" in thread_check[1]
    foreign_keys = [name for kind, name, _ in rows if kind == "f"]
    assert len(foreign_keys) == 1  # the only FK: tenant_id -> tenants
    assert by_name[foreign_keys[0]][1].startswith("FOREIGN KEY (tenant_id) REFERENCES tenants(id)")
    assert [kind for kind, _, _ in rows].count("p") == 1
    # The FK column is indexed (naming convention of the ``every_foreign_key_is_indexed`` guard).
    assert query(INDEX) == [(1,)]
    assert query(INDEX_DEF)[0][0].endswith("(tenant_id)")


def test_tenant_log_channels_ring(scratch_db: tuple[str, Query]) -> None:
    url, query = scratch_db
    run_alembic(url, command.upgrade, PREVIOUS)
    assert query(TABLE) == [(0,)]  # the revision before the feature has no log channel table
    assert query(INDEX) == [(0,)]

    run_alembic(url, command.upgrade, REVISION)
    _assert_ring_objects(query)

    run_alembic(url, command.downgrade, PREVIOUS)
    assert query(TABLE) == [(0,)]
    assert query(INDEX) == [(0,)]

    # Re-upgrade to THIS revision (not head): later revisions may change the picture.
    run_alembic(url, command.upgrade, REVISION)
    _assert_ring_objects(query)
