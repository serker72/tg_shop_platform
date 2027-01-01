"""task-10 §7: redelivery of paid-but-undelivered orders.

End-to-end on the savepoint session (real PostgreSQL): the scan delivers an
undelivered PAID order and marks ``delivered_at``; grace window / attempt cap /
already-delivered rows are excluded; a failure increments the attempt and the
cap logs an error. Migration parity: the partial index / CHECK definitions of
``orders`` match the model exactly; the revision backfills delivered_at=created_at.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.methods import SendMessage
from alembic import command
from alembic.config import Config
from sqlalchemy import MetaData, create_engine, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session
from structlog.testing import capture_logs

from app.modules.bot_manager.models import Bot as ShopBot
from app.modules.bot_manager.models import Customer
from app.modules.catalog.models import Product, ProductItem
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.orders import tasks as orders_tasks
from app.modules.orders.models import Order, OrderItem
from app.shared_kernel.domain.storage import (
    StorageConflictError,
    StorageObjectNotFoundError,
    StorageUnavailableError,
)
from tests.integration.conftest import ALEMBIC_INI, Query

pytestmark = pytest.mark.integration


async def _seed_order(
    session: AsyncSession,
    *,
    attempts: int = 0,
    age_seconds: int = 600,
    delivered: bool = False,
    bot_active: bool = True,
    keys: list[str] | None = None,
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
        is_active=bot_active,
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
        media={
            "files": [{"key": key, "kind": "photo"} for key in (keys or ["catalog/items/r.jpg"])]
        },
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
    return SimpleNamespace(order_id=order.id, tenant_id=tenant.id, customer=customer, bot=bot)


def _fake_bot() -> Any:
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(photo=[SimpleNamespace(file_id="F")])
    return bot


async def test_redelivery_batch_limit_knob_limits_pass(
    session_factory: Any, session: AsyncSession, settings: Any
) -> None:
    """W5 п.16б: settings.orders.redelivery_batch_limit caps the pass throughput
    (two eligible orders, knob=1 -> exactly one delivered, one untouched)."""
    await _seed_order(session)
    await _seed_order(session)
    storage = AsyncMock()
    storage.get.return_value = b"x"
    bot = _fake_bot()
    knob = settings.model_copy(
        update={"orders": settings.orders.model_copy(update={"redelivery_batch_limit": 1})}
    )
    delivered = await orders_tasks.redeliver_orders(
        cast(Any, session_factory),
        storage=storage,
        settings=knob,
        bot_factory=lambda _t, _p: bot,
    )
    assert delivered == 1
    attempts = (await session.scalars(select(Order.delivery_attempts))).all()
    assert sorted(attempts) == [0, 1]


async def _run(session_factory: Any, storage: Any, bot: Any) -> int:
    return await orders_tasks.redeliver_orders(
        cast(Any, session_factory), storage=storage, bot_factory=lambda _t, _p: bot
    )


async def test_redeliver_delivers_and_marks_delivered_at(
    session_factory: Any, session: AsyncSession
) -> None:
    seed = await _seed_order(session)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    bot = _fake_bot()
    assert await _run(session_factory, storage, bot) == 1
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivered_at is not None
    assert order.delivery_attempts == 1
    assert bot.send_photo.await_count == 1
    assert bot.send_message.await_count == 1  # the success notice
    assert bot.session.close.await_count == 1


async def test_grace_window_excludes_fresh_orders(
    session_factory: Any, session: AsyncSession
) -> None:
    seed = await _seed_order(session, age_seconds=60)
    bot = _fake_bot()
    assert await _run(session_factory, AsyncMock(), bot) == 0
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivered_at is None
    assert order.delivery_attempts == 0
    bot.send_photo.assert_not_awaited()


async def test_attempt_cap_excludes_exhausted_orders(
    session_factory: Any, session: AsyncSession
) -> None:
    seed = await _seed_order(session, attempts=orders_tasks.REDELIVERY_MAX_ATTEMPTS)
    assert await _run(session_factory, AsyncMock(), _fake_bot()) == 0
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivered_at is None
    assert order.delivery_attempts == orders_tasks.REDELIVERY_MAX_ATTEMPTS


async def test_already_delivered_orders_are_not_scanned(
    session_factory: Any, session: AsyncSession
) -> None:
    seed = await _seed_order(session, delivered=True)
    bot = _fake_bot()
    assert await _run(session_factory, AsyncMock(), bot) == 0
    bot.send_photo.assert_not_awaited()
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivery_attempts == 0


async def _run_marked(session_factory: Any, storage: Any, bot: Any, redis_client: Any) -> int:
    return await orders_tasks.redeliver_orders(
        cast(Any, session_factory),
        storage=storage,
        bot_factory=lambda _t, _p: bot,
        redis=redis_client,
    )


def _permanent_errors(logs: Any) -> list[Any]:
    return [entry for entry in logs if entry["event"] == "order_redelivery_permanent_files_failed"]


async def test_missing_object_is_transient_then_delivered_after_restore(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """F28 B: a missing object is transient - not delivered, no notice, the attempt is
    burned (cap / alert reachable), no skip marker; after the restore the next slot
    delivers the file."""
    seed = await _seed_order(session)
    storage = AsyncMock()
    storage.get.side_effect = StorageObjectNotFoundError("gone")
    bot = _fake_bot()
    with capture_logs() as logs:
        assert await _run_marked(session_factory, storage, bot, redis_client) == 0
    order = await session.get(Order, seed.order_id, populate_existing=True)
    assert order is not None
    assert order.delivered_at is None
    assert order.delivery_attempts == 1  # F28 B: the missing object is a real attempt
    bot.send_photo.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    assert [entry for entry in logs if entry["event"] == "order_redelivery_file_transient"]
    assert not _permanent_errors(logs)
    assert await redis_client.exists(f"order:redeliver:skip:{seed.order_id}") == 0
    # restore the object -> the next slot delivers it
    storage.get.side_effect = None
    storage.get.return_value = b"image-bytes"
    assert await _run_marked(session_factory, storage, bot, redis_client) == 1
    order = await session.get(Order, seed.order_id, populate_existing=True)
    assert order is not None and order.delivered_at is not None
    assert order.delivery_attempts == 2
    assert bot.send_photo.await_count == 1
    assert bot.send_message.await_count == 1  # the success notice


async def test_missing_object_reaches_cap_with_exhausted_log(
    session_factory: Any, session: AsyncSession
) -> None:
    """F28 B: 10 missing-object attempts (~50 min) -> the existing exhausted alert."""
    seed = await _seed_order(session, attempts=orders_tasks.REDELIVERY_MAX_ATTEMPTS - 1)
    storage = AsyncMock()
    storage.get.side_effect = StorageObjectNotFoundError("gone")
    bot = _fake_bot()
    with capture_logs() as logs:
        assert await _run(session_factory, storage, bot) == 0
    exhausted = [entry for entry in logs if entry["event"] == "order_redelivery_attempts_exhausted"]
    assert exhausted and exhausted[0]["order_id"] == str(seed.order_id)
    order = await session.get(Order, seed.order_id, populate_existing=True)
    assert order is not None
    assert order.delivery_attempts == orders_tasks.REDELIVERY_MAX_ATTEMPTS
    assert order.delivered_at is None
    bot.send_message.assert_not_awaited()
    # the cap drops the order out of the scan
    storage.get.reset_mock()
    assert await _run(session_factory, storage, bot) == 0
    storage.get.assert_not_awaited()


async def test_all_files_permanent_zero_sent_is_not_delivered_and_silent(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """F28 A: TelegramBadRequest on every file + 0 sends -> no delivered_at, no notice,
    error log; a real send was tried -> the attempt is burned, no skip marker."""
    seed = await _seed_order(session)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    bot = _fake_bot()
    bot.send_photo.side_effect = TelegramBadRequest(Mock(), "bad file")
    with capture_logs() as logs:
        assert await _run_marked(session_factory, storage, bot, redis_client) == 0
    order = await session.get(Order, seed.order_id, populate_existing=True)
    assert order is not None
    assert order.delivered_at is None
    assert order.delivery_attempts == 1
    bot.send_message.assert_not_awaited()
    errors = _permanent_errors(logs)
    assert errors and errors[0]["order_id"] == str(seed.order_id)
    assert errors[0]["sent"] == 0 and errors[0]["keys"] == ["catalog/items/r.jpg"]
    assert await redis_client.exists(f"order:redeliver:skip:{seed.order_id}") == 0


async def test_all_files_permanent_without_send_attempt_gets_skip_marker(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """F28 A + PLAN Q5: a storage error (not ObjectNotFound) skips every file before any
    send -> not delivered, nothing burned, error log + skip marker."""
    seed = await _seed_order(session)
    storage = AsyncMock()
    storage.get.side_effect = StorageConflictError("changed")
    bot = _fake_bot()
    with capture_logs() as logs:
        assert await _run_marked(session_factory, storage, bot, redis_client) == 0
    order = await session.get(Order, seed.order_id, populate_existing=True)
    assert order is not None
    assert order.delivered_at is None
    assert order.delivery_attempts == 0
    bot.send_photo.assert_not_awaited()
    bot.send_message.assert_not_awaited()
    errors = _permanent_errors(logs)
    assert errors and errors[0]["sent"] == 0
    assert await redis_client.exists(f"order:redeliver:skip:{seed.order_id}") == 1


async def test_partial_permanent_sends_partial_notice_and_is_not_counted(
    session_factory: Any, session: AsyncSession
) -> None:
    """F28 C: one file sent + one TelegramBadRequest -> delivered_at, the partial notice,
    the error log (sent=1), and the ``delivered`` metric does not count the order."""
    seed = await _seed_order(session, keys=["catalog/items/ok.jpg", "catalog/items/bad.jpg"])
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    bot = _fake_bot()
    bot.send_photo.side_effect = [
        SimpleNamespace(photo=[SimpleNamespace(file_id="F")]),
        TelegramBadRequest(Mock(), "bad file"),
    ]
    with capture_logs() as logs:
        assert await _run(session_factory, storage, bot) == 0
    order = await session.get(Order, seed.order_id, populate_existing=True)
    assert order is not None and order.delivered_at is not None
    assert order.delivery_attempts == 1
    assert bot.send_photo.await_count == 2
    bot.send_message.assert_awaited_once()
    assert (
        bot.send_message.await_args.args[1]
        == "Часть товаров не удалось доставить — обратитесь в поддержку."
    )
    errors = _permanent_errors(logs)
    assert errors and errors[0]["sent"] == 1
    assert errors[0]["keys"] == ["catalog/items/bad.jpg"]


async def test_cap_reached_logs_error_with_order_id(
    session_factory: Any, session: AsyncSession
) -> None:
    seed = await _seed_order(session, attempts=orders_tasks.REDELIVERY_MAX_ATTEMPTS - 1)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    bot = _fake_bot()
    bot.send_photo.side_effect = TelegramAPIError(Mock(), "telegram down")
    with capture_logs() as logs:
        assert await _run(session_factory, storage, bot) == 0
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


async def test_retry_after_over_threshold_fails_without_sleep(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """fix-1: a big RetryAfter is a pass failure, never a sleep (mailings policy)."""
    seed = await _seed_order(session)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    sleep = AsyncMock()
    monkeypatch.setattr("app.modules.orders.tasks.asyncio.sleep", sleep)
    bot = _fake_bot()
    bot.send_photo.side_effect = TelegramRetryAfter(
        method=SendMessage(chat_id=1, text="x"),
        message="flood",
        retry_after=orders_tasks.REDELIVERY_RETRY_AFTER_MAX_SECONDS + 10,
    )
    assert await _run(session_factory, storage, bot) == 0
    sleep.assert_not_awaited()
    assert bot.send_photo.await_count == 1
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivery_attempts == 1
    assert order.delivered_at is None


async def test_retry_after_within_threshold_sleeps_and_retries(
    session_factory: Any, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed = await _seed_order(session)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    sleep = AsyncMock()
    monkeypatch.setattr("app.modules.orders.tasks.asyncio.sleep", sleep)
    bot = _fake_bot()
    bot.send_photo.side_effect = [
        TelegramRetryAfter(method=SendMessage(chat_id=1, text="x"), message="flood", retry_after=1),
        SimpleNamespace(photo=[SimpleNamespace(file_id="F")]),
    ]
    assert await _run(session_factory, storage, bot) == 1
    sleep.assert_awaited_once_with(1)
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivered_at is not None
    assert order.delivery_attempts == 1  # one burn per pass, not per retry


async def test_transient_storage_unavailable_does_not_burn_attempt(
    session_factory: Any,
    session: AsyncSession,
) -> None:
    """fix-1: no Telegram send happened -> attempts stay 0, the order stays in the scan."""
    seed = await _seed_order(session)
    storage = AsyncMock()
    storage.get.side_effect = StorageUnavailableError("down")
    bot = _fake_bot()
    assert await _run(session_factory, storage, bot) == 0
    bot.send_photo.assert_not_awaited()
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivery_attempts == 0
    assert order.delivered_at is None
    rows = (
        await session.scalars(orders_tasks.redelivery_scan_stmt(datetime.now(UTC)).limit(1000))
    ).all()
    assert seed.order_id in [row.id for row in rows]


async def test_inactive_bot_skips_without_burn_then_reactivates(
    session_factory: Any, session: AsyncSession
) -> None:
    seed = await _seed_order(session, bot_active=False)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    bot = _fake_bot()
    assert await _run(session_factory, storage, bot) == 0
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivery_attempts == 0
    assert order.delivered_at is None
    seed.bot.is_active = True
    await session.flush()
    assert await _run(session_factory, storage, bot) == 1
    # TP-W2: the task commits through its own session - reload the identity-mapped row.
    order = await session.get(Order, seed.order_id, populate_existing=True)
    assert order is not None
    assert order.delivery_attempts == 1
    assert order.delivered_at is not None


async def test_already_delivered_deliver_order_returns_false(
    session_factory: Any, session: AsyncSession
) -> None:
    """fix-1: the done-metric is not inflated by an already-delivered row."""
    seed = await _seed_order(session, delivered=True)
    storage = AsyncMock()
    result = await orders_tasks.deliver_order(
        cast(Any, session_factory),
        seed.order_id,
        storage=storage,
        bot_factory=lambda _t, _p: _fake_bot(),
    )
    assert result is False
    storage.get.assert_not_awaited()


async def test_concurrent_deliver_order_increments_atomically(clean_db: AsyncEngine) -> None:
    """fix-2: the barrier sits in storage.get - BEFORE _increment_attempt.

    Both passes sync at the barrier, then race the atomic UPDATE...+1 RETURNING:
    a lost update would give 1, the atomic increment gives exactly 2.
    """
    engine = clean_db
    async with AsyncSession(engine, expire_on_commit=False) as session:
        seed = await _seed_order(session)
        await session.commit()
    barrier = asyncio.Barrier(2)

    class _BarrierStorage:
        async def get(self, _key: str) -> bytes:
            await barrier.wait()  # both passes sync BEFORE the increment
            return b"image-bytes"

    bot = _fake_bot()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await asyncio.gather(
        orders_tasks.deliver_order(
            factory,
            seed.order_id,
            storage=cast(Any, _BarrierStorage()),
            bot_factory=lambda _t, _p: bot,
        ),
        orders_tasks.deliver_order(
            factory,
            seed.order_id,
            storage=cast(Any, _BarrierStorage()),
            bot_factory=lambda _t, _p: bot,
        ),
    )
    async with AsyncSession(engine) as session:
        order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivery_attempts == 2
    assert order.delivered_at is not None


async def test_skip_marker_lets_tail_advance(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """fix-2: a stuck head (inactive bots) is marked and never starves the tail."""
    skipped = [await _seed_order(session, bot_active=False, age_seconds=700 + i) for i in range(6)]
    tail = await _seed_order(session, age_seconds=600)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    bot = _fake_bot()
    factory = cast(Any, session_factory)
    # pass 1: the batch fills with the 6 unmarked head orders -> all skip + mark
    assert (
        await orders_tasks.redeliver_orders(
            factory, storage=storage, bot_factory=lambda _t, _p: bot, redis=redis_client
        )
        == 0
    )
    for seed in skipped:
        assert await redis_client.exists(f"order:redeliver:skip:{seed.order_id}") == 1
        order = await session.get(Order, seed.order_id)
        assert order is not None
        assert order.delivery_attempts == 0
    # pass 2: the marked head is filtered -> the tail order is delivered
    assert (
        await orders_tasks.redeliver_orders(
            factory, storage=storage, bot_factory=lambda _t, _p: bot, redis=redis_client
        )
        == 1
    )
    order = await session.get(Order, tail.order_id)
    assert order is not None
    assert order.delivered_at is not None


async def test_zero_send_transient_gets_skip_marker(
    session_factory: Any, session: AsyncSession, redis_client: Any
) -> None:
    """fix-2: a transient abort before the first send is deprioritized like a skip."""
    seed = await _seed_order(session)
    storage = AsyncMock()
    storage.get.side_effect = StorageUnavailableError("down")
    await orders_tasks.redeliver_orders(
        cast(Any, session_factory),
        storage=storage,
        bot_factory=lambda _t, _p: _fake_bot(),
        redis=redis_client,
    )
    assert await redis_client.exists(f"order:redeliver:skip:{seed.order_id}") == 1
    order = await session.get(Order, seed.order_id)
    assert order is not None
    assert order.delivery_attempts == 0
    assert order.delivered_at is None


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
    # Simulate the pre-revision state, then re-apply the revision. The manual
    # rollback must also revert the LATER linear revisions (binance_topup).
    query("DROP INDEX ix_orders_redelivery_scan")
    query("ALTER TABLE orders DROP COLUMN delivered_at, DROP COLUMN delivery_attempts")
    query("DROP INDEX uq_payments_binance_pending_tail")
    query("DROP INDEX uq_payments_binance_txid")
    query("ALTER TABLE payments DROP COLUMN network, DROP COLUMN coin, DROP COLUMN crypto_amount")
    query("DROP INDEX ix_binance_operations_withdraw_guard")
    query("DROP TABLE binance_operations")
    query("DROP TABLE addresses_withdraw")
    query("DROP TABLE platform_payment_settings")
    query("DROP TABLE userbot_mailings")
    query("DROP TABLE tenant_userbot_sessions")
    query("DROP TABLE userbot_platform_settings")
    query("ALTER TABLE proxies DROP CONSTRAINT uq_proxies_id_purpose")
    # stock_view_own (later linear revision): revert its objects and seed too.
    query("DROP INDEX ix_product_items_uploaded_by")
    query("ALTER TABLE product_items DROP COLUMN uploaded_by")
    query(
        "DELETE FROM role_permissions WHERE permission_id IN "
        "(SELECT id FROM permissions WHERE slug = 'stock.view_own')"
    )
    query("DELETE FROM permissions WHERE slug = 'stock.view_own'")
    # tenant_captcha (later linear revision): revert its column too.
    query("ALTER TABLE tenant_settings DROP COLUMN is_captcha_enabled")
    # tenant_log_channels (later linear revision): revert its table too.
    query("DROP TABLE tenant_log_channels")
    # task-01d (later linear revision): revert its column and partial index too.
    query("ALTER TABLE tenant_settings DROP COLUMN quick_topup_amounts")
    query("DROP INDEX uq_payments_btcpay_pending")
    # products_sort (later linear revision): revert its column too.
    query("ALTER TABLE products DROP COLUMN IF EXISTS sort_order")
    # customer_sanctions (later linear revision): revert its table, columns and permission too.
    query(
        "DELETE FROM role_permissions WHERE permission_id IN "
        "(SELECT id FROM permissions WHERE slug = 'sanctions.manage')"
    )
    query("DELETE FROM permissions WHERE slug = 'sanctions.manage'")
    query("ALTER TABLE tenant_settings DROP COLUMN IF EXISTS rate_limit_window_seconds")
    query("ALTER TABLE tenant_settings DROP COLUMN IF EXISTS rate_limit_max_requests")
    query("DROP TABLE IF EXISTS customer_sanctions")
    query("UPDATE alembic_version SET version_num = 'billing_hardening'")
    _alembic(url, command.upgrade, "head")
    rows = query(
        "SELECT delivered_at = created_at, delivery_attempts FROM orders "  # noqa: S608
        f"WHERE id = '{order_id}'"
    )
    assert rows == [(True, 0)]


async def test_all_files_permanent_with_sends_reaches_cap_exhausted(
    session_factory: Any, session: AsyncSession
) -> None:
    """Review TP-3: F28 A up to the cap with real sends - TelegramBadRequest on the last
    attempt logs order_redelivery_attempts_exhausted; nothing delivered, no notice."""
    seed = await _seed_order(session, attempts=orders_tasks.REDELIVERY_MAX_ATTEMPTS - 1)
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    bot = _fake_bot()
    bot.send_photo.side_effect = TelegramBadRequest(Mock(), "bad file")
    with capture_logs() as logs:
        assert await _run(session_factory, storage, bot) == 0
    exhausted = [entry for entry in logs if entry["event"] == "order_redelivery_attempts_exhausted"]
    assert exhausted and exhausted[0]["order_id"] == str(seed.order_id)
    errors = _permanent_errors(logs)
    assert errors and errors[0]["sent"] == 0
    assert errors[0]["attempts"] == orders_tasks.REDELIVERY_MAX_ATTEMPTS
    order = await session.get(Order, seed.order_id, populate_existing=True)
    assert order is not None
    assert order.delivery_attempts == orders_tasks.REDELIVERY_MAX_ATTEMPTS
    assert order.delivered_at is None
    bot.send_message.assert_not_awaited()
    # the cap drops the order out of the scan: no further send is tried
    storage.get.reset_mock()
    assert await _run(session_factory, storage, bot) == 0
    storage.get.assert_not_awaited()


async def test_mixed_transient_and_permanent_is_not_delivered(
    session_factory: Any, session: AsyncSession
) -> None:
    """Review TP-3: a transient failure outranks the permanent files - the order is not
    marked delivered and gets no notice (no C alert either); once the transient cause
    is gone the next slot ends as a partial delivery (F28 C, not counted)."""
    seed = await _seed_order(session, keys=["catalog/items/bad.jpg", "catalog/items/net.jpg"])
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    bot = _fake_bot()
    bot.send_photo.side_effect = [
        TelegramBadRequest(Mock(), "bad file"),
        TelegramNetworkError(Mock(), "down"),
    ]
    with capture_logs() as logs:
        assert await _run(session_factory, storage, bot) == 0
    order = await session.get(Order, seed.order_id, populate_existing=True)
    assert order is not None
    assert order.delivered_at is None
    assert order.delivery_attempts == 1
    bot.send_message.assert_not_awaited()
    assert not _permanent_errors(logs)  # no C alert while a transient failure remains
    assert [
        entry["key"] for entry in logs if entry["event"] == "order_redelivery_file_permanent"
    ] == ["catalog/items/bad.jpg"]
    # next slot: the network is back, the rejected file is still rejected -> partial (C)
    bot.send_photo.side_effect = [
        TelegramBadRequest(Mock(), "bad file"),
        SimpleNamespace(photo=[SimpleNamespace(file_id="F")]),
    ]
    with capture_logs() as logs:
        assert await _run(session_factory, storage, bot) == 0  # partial is not counted
    order = await session.get(Order, seed.order_id, populate_existing=True)
    assert order is not None and order.delivered_at is not None
    assert order.delivery_attempts == 2
    bot.send_message.assert_awaited_once()
    errors = _permanent_errors(logs)
    assert errors and errors[0]["sent"] == 1
