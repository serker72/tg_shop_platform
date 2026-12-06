"""task-10 §7: redelivery of paid-but-undelivered orders.

End-to-end on the savepoint session (real PostgreSQL): the scan delivers an
undelivered PAID order and marks ``delivered_at``; grace window / attempt cap /
already-delivered rows are excluded; a failure increments the attempt and the
cap logs an error. Migration parity: the partial index / CHECK definitions of
``orders`` match the model exactly; the revision backfills delivered_at=created_at.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from structlog.testing import capture_logs

from app.modules.bot_manager.models import Bot as ShopBot
from app.modules.bot_manager.models import Customer
from app.modules.catalog.models import Product, ProductItem
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.orders import tasks as orders_tasks
from app.modules.orders.models import Order, OrderItem
from app.shared_kernel.domain.storage import StorageObjectNotFoundError
from tests.integration.conftest import ALEMBIC_INI, Query

pytestmark = pytest.mark.integration


class _Factory:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @asynccontextmanager
    async def _cm(self) -> Any:
        yield self._session

    def __call__(self) -> Any:
        return self._cm()

    def begin(self) -> Any:
        return self._cm()


async def _seed_order(
    session: AsyncSession,
    *,
    attempts: int = 0,
    age_seconds: int = 600,
    delivered: bool = False,
) -> SimpleNamespace:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add(tenant)
    await session.flush()
    session.add(TenantSettings(tenant_id=tenant.id, is_store_open=True))
    customer = Customer(tenant_id=tenant.id, telegram_user_id=91002)
    bot = ShopBot(
        tenant_id=tenant.id,
        telegram_bot_id=uuid4().int % 10**12 + 1,
        encrypted_token="123456:token",  # noqa: S106 - test fixture, not a real token
        token_hash=uuid4().hex,
    )
    product = Product(
        tenant_id=tenant.id,
        name_i18n={"ru": "Товар"},
        price_rub=Decimal("10.00"),
        price_usd=Decimal("1.00"),
        price_eur=Decimal("1.00"),
    )
    session.add_all([customer, bot, product])
    await session.flush()
    item = ProductItem(
        tenant_id=tenant.id,
        product_id=product.id,
        media_type="photo",
        media={"files": [{"key": "catalog/items/r.jpg", "kind": "photo"}]},
        is_published=True,
        status="SOLD",
    )
    session.add(item)
    await session.flush()
    order = Order(
        id=uuid4(),
        tenant_id=tenant.id,
        customer_id=customer.id,
        product_id=product.id,
        quantity=1,
        currency="RUB",
        unit_price=Decimal("10.00"),
        total_amount=Decimal("10.00"),
        status="PAID",
        delivery_attempts=attempts,
        created_at=datetime.now(UTC) - timedelta(seconds=age_seconds),
        delivered_at=datetime.now(UTC) if delivered else None,
    )
    session.add(order)
    await session.flush()
    session.add(
        OrderItem(
            tenant_id=tenant.id, order_id=order.id, product_item_id=item.id, is_unlimited=False
        )
    )
    await session.flush()
    return SimpleNamespace(order_id=order.id, tenant_id=tenant.id, customer=customer)


def _fake_bot() -> Any:
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(photo=[SimpleNamespace(file_id="F")])
    return bot


async def _run(session: AsyncSession, storage: Any, bot: Any) -> int:
    return await orders_tasks.redeliver_orders(
        cast(Any, _Factory(session)), storage=storage, bot_factory=lambda _t, _p: bot
    )


async def test_redeliver_delivers_and_marks_delivered_at(session: AsyncSession) -> None:
    seed = await _seed_order(session)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    bot = _fake_bot()
    assert await _run(session, storage, bot) == 1
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivered_at is not None
    assert order.delivery_attempts == 1
    assert bot.send_photo.await_count == 1
    assert bot.send_message.await_count == 1  # the success notice
    assert bot.session.close.await_count == 1


async def test_grace_window_excludes_fresh_orders(session: AsyncSession) -> None:
    seed = await _seed_order(session, age_seconds=60)
    bot = _fake_bot()
    assert await _run(session, AsyncMock(), bot) == 0
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivered_at is None
    assert order.delivery_attempts == 0
    bot.send_photo.assert_not_awaited()


async def test_attempt_cap_excludes_exhausted_orders(session: AsyncSession) -> None:
    seed = await _seed_order(session, attempts=orders_tasks.REDELIVERY_MAX_ATTEMPTS)
    assert await _run(session, AsyncMock(), _fake_bot()) == 0
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivered_at is None
    assert order.delivery_attempts == orders_tasks.REDELIVERY_MAX_ATTEMPTS


async def test_already_delivered_orders_are_not_scanned(session: AsyncSession) -> None:
    seed = await _seed_order(session, delivered=True)
    bot = _fake_bot()
    assert await _run(session, AsyncMock(), bot) == 0
    bot.send_photo.assert_not_awaited()
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivery_attempts == 0


async def test_failure_increments_attempt_and_keeps_null(session: AsyncSession) -> None:
    seed = await _seed_order(session)
    storage = AsyncMock()
    storage.get.side_effect = StorageObjectNotFoundError("gone")
    assert await _run(session, storage, _fake_bot()) == 0
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivered_at is None
    assert order.delivery_attempts == 1


async def test_cap_reached_logs_error_with_order_id(session: AsyncSession) -> None:
    seed = await _seed_order(session, attempts=orders_tasks.REDELIVERY_MAX_ATTEMPTS - 1)
    storage = AsyncMock()
    storage.get.side_effect = StorageObjectNotFoundError("gone")
    with capture_logs() as logs:
        assert await _run(session, storage, _fake_bot()) == 0
    errors = [entry for entry in logs if entry["event"] == "order_redelivery_attempts_exhausted"]
    assert errors and errors[0]["order_id"] == str(seed.order_id)
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivery_attempts == orders_tasks.REDELIVERY_MAX_ATTEMPTS
    assert order.delivered_at is None


async def test_scan_statement_uses_partial_index_predicate(session: AsyncSession) -> None:
    """The scan filters match the partial index predicate (delivered_at IS NULL)."""
    seed = await _seed_order(session)
    now = datetime.now(UTC)
    rows = (await session.scalars(orders_tasks.redelivery_scan_stmt(now).limit(1000))).all()
    assert seed.order_id in [row.id for row in rows]


def _alembic(url: str, cmd: Any, target: str) -> None:
    config = Config(str(ALEMBIC_INI))
    config.attributes["sqlalchemy.url"] = url
    config.attributes["configure_logger"] = False
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="alembic-t10") as pool:
        pool.submit(cmd, config, target).result()


def test_orders_model_matches_migration(migrated_scratch_db: tuple[str, Query]) -> None:
    """CHECK / partial-index WHERE parity of ``orders`` (autogenerate misses them)."""
    from app.core.migrations_support import import_all_models
    from app.shared_kernel.infrastructure.database import Base

    import_all_models()
    url, query = migrated_scratch_db
    schema = "model_check_t10"
    tables = {table.name: table for table in Base.metadata.sorted_tables}
    needed = {"orders", "order_items"}
    changed = True
    while changed:
        changed = False
        for name in list(needed):
            for fk in tables[name].foreign_keys:
                dep = fk.column.table.name
                if dep not in needed:
                    needed.add(dep)
                    changed = True
    model_metadata = MetaData(naming_convention=Base.metadata.naming_convention)
    for name in needed:
        tables[name].to_metadata(model_metadata, schema=schema)
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(text(f"CREATE SCHEMA {schema}"))
            model_metadata.create_all(connection)
    finally:
        engine.dispose()

    def indexes(target: str) -> dict[str, str]:
        rows = query(
            "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i "  # noqa: S608
            "JOIN pg_class c ON c.oid = i.indexrelid "
            f"WHERE i.indrelid = '{target}.orders'::regclass"
        )
        return {str(r[0]): str(r[1]).replace(f" ON {target}.", " ON ") for r in rows}

    def checks(target: str) -> dict[str, str]:
        rows = query(
            "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "  # noqa: S608
            f"WHERE contype = 'c' AND conrelid = '{target}.orders'::regclass"
        )
        return {str(r[0]): str(r[1]) for r in rows}

    try:
        migrated_indexes = indexes("public")
        assert migrated_indexes == indexes(schema)
        assert migrated_indexes["ix_orders_redelivery_scan"].endswith(
            "WHERE (delivered_at IS NULL)"
        )
        assert checks("public") == checks(schema)
    finally:
        engine = create_engine(url)
        try:
            with engine.begin() as connection:
                connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        finally:
            engine.dispose()


def test_redelivery_revision_backfills_existing_orders(scratch_db: tuple[str, Query]) -> None:
    """Existing orders get delivered_at = created_at when the revision applies."""
    url, query = scratch_db
    _alembic(url, command.upgrade, "head")
    order_id = uuid4()
    engine = create_engine(url)
    try:
        with Session(engine) as orm:
            tenant = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
            orm.add(tenant)
            orm.flush()
            customer = Customer(tenant_id=tenant.id, telegram_user_id=91003)
            product = Product(
                tenant_id=tenant.id,
                name_i18n={"ru": "T"},
                price_rub=Decimal("1.00"),
                price_usd=Decimal("1.00"),
                price_eur=Decimal("1.00"),
            )
            orm.add_all([customer, product])
            orm.flush()
            orm.add(
                Order(
                    id=order_id,
                    tenant_id=tenant.id,
                    customer_id=customer.id,
                    product_id=product.id,
                    quantity=1,
                    currency="RUB",
                    unit_price=Decimal("1.00"),
                    total_amount=Decimal("1.00"),
                    status="PAID",
                )
            )
            orm.commit()
    finally:
        engine.dispose()
    # Simulate the pre-revision state, then re-apply the revision.
    query("DROP INDEX ix_orders_redelivery_scan")
    query("ALTER TABLE orders DROP COLUMN delivered_at, DROP COLUMN delivery_attempts")
    query("UPDATE alembic_version SET version_num = 'billing_hardening'")
    _alembic(url, command.upgrade, "head")
    rows = query(
        "SELECT delivered_at = created_at, delivery_attempts FROM orders "  # noqa: S608
        f"WHERE id = '{order_id}'"
    )
    assert rows == [(True, 0)]
