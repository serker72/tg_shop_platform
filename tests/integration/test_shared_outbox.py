"""Shared outbox migration compatibility against the isolated PostgreSQL stack."""

from __future__ import annotations

import asyncio
import datetime as dt
from contextlib import suppress
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import aio_pika
import pytest
from aio_pika.exceptions import ChannelNotFoundEntity
from faststream.rabbit import ExchangeType, RabbitBroker, RabbitExchange, RabbitMessage, RabbitQueue
from faststream_outbox import make_dlq_table, make_outbox_table
from faststream_outbox.client import OutboxClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from redis.asyncio import Redis
from sqlalchemy import CheckConstraint, MetaData, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.observability.broker import build_rabbit_broker
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.infrastructure.outbox import (
    RelayConfig,
    SharedOutboxRelay,
    append_outbox,
    build_outbox_broker,
    outbox_dlq,
    outbox_messages,
)
from tests.integration._guards import guarded_rabbit_broker, guarded_rabbit_url

pytestmark = pytest.mark.integration


async def test_worker_retries_unroutable_commands_without_adapter(
    engine: AsyncEngine, settings: Settings, redis_client: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:

    import aio_pika
    from dishka import AsyncContainer
    from faststream_outbox import OutboxBroker
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from app.core.observability.health import HeartbeatRegistry
    from app.core.observability.metrics import build_metrics
    from app.core.process import ServiceContext
    from app.entrypoints.bot_worker import commands, scheduler
    from app.modules.bot_manager import tasks

    test_settings = settings
    url = guarded_rabbit_url(test_settings)

    def build_scheduler_broker(config: Settings) -> RabbitBroker:
        return guarded_rabbit_broker(build_rabbit_broker(config), test_settings)

    monkeypatch.setattr(scheduler, "build_rabbit_broker", build_scheduler_broker)
    name = f"test.worker.{uuid4().hex}"
    scheduler_queue = f"{name}.proxy.rehabilitate"
    monkeypatch.setattr(tasks, "task_queue", lambda _: scheduler_queue)
    dlq = f"{name}.dlq"
    exchange = RabbitExchange(name, type=ExchangeType.FANOUT, durable=True)
    monkeypatch.setattr(commands, "COMMAND_QUEUE", name)
    monkeypatch.setattr(commands, "COMMAND_DLQ", dlq)
    monkeypatch.setattr(
        commands,
        "COMMAND_QUEUE_ARGUMENTS",
        {
            "x-dead-letter-exchange": "",
            "x-dead-letter-routing-key": dlq,
        },
    )
    monkeypatch.setattr(commands, "BOT_COMMAND_FANOUT", exchange)
    monkeypatch.setattr(scheduler, "BOT_COMMAND_FANOUT", exchange)
    monkeypatch.setattr(scheduler, "BOT_COMMAND_EXCHANGE", name)

    # Isolate the test relay from other outbox rows while exercising production wiring.
    # Wiring guard (review pass 1): production MUST pass ``queues=RELAY_QUEUES``; assert
    # the original kwargs before the test override so dropping ``queues=`` fails here.
    def isolated_relay(**kw: Any) -> SharedOutboxRelay:
        assert kw.get("queues") == scheduler.RELAY_QUEUES
        return SharedOutboxRelay(**{**kw, "queues": (name,)})

    monkeypatch.setattr(scheduler, "SharedOutboxRelay", isolated_relay)
    # The UUID queue isolates delivery, not the scheduler's shared Redis lock.
    settings = settings.model_copy(
        update={
            "project_environment": "prod",
            "scheduler": settings.scheduler.model_copy(update={"scheduler_enabled": False}),
        }
    )
    outbox = build_outbox_broker(engine)

    dependencies: dict[object, object] = {
        Redis: redis_client,
        AsyncEngine: engine,
        OutboxBroker: outbox,
        async_sessionmaker[AsyncSession]: async_sessionmaker(engine),
        StorageService: AsyncMock(),
    }
    container = AsyncMock(spec=AsyncContainer)
    container.get.side_effect = dependencies.__getitem__

    readiness = HeartbeatRegistry()
    ctx = ServiceContext(
        name="bot_worker",
        settings=settings,
        container=container,
        metrics=build_metrics(component="bot_worker"),
        readiness_registry=readiness,
    )
    traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    async with await aio_pika.connect(url) as connection:
        channel = await connection.channel()
        try:
            async with scheduler.scheduler_component(ctx):
                subscriber_queue = await channel.declare_queue(scheduler_queue, passive=True)
                assert subscriber_queue.declaration_result.consumer_count == 1
                assert not ctx.settings.scheduler.scheduler_enabled
                assert not readiness.readiness[scheduler.BOT_RUNTIME_READINESS].ready
                async with AsyncSession(engine) as session:
                    await append_outbox(
                        outbox,
                        session,
                        payload={"kind": "START_BOT"},
                        headers={"traceparent": traceparent},
                        idempotency_key=uuid4().hex,
                        queue=name,
                    )
                    await session.commit()
                async with asyncio.timeout(5):
                    while True:
                        async with engine.connect() as conn:
                            attempts = await conn.scalar(
                                select(outbox_messages.c.deliveries_count).where(
                                    outbox_messages.c.queue == name
                                )
                            )
                        if attempts and attempts > 0:
                            break
                        await asyncio.sleep(0.05)
                dead = await channel.declare_queue(dlq, passive=True)
                assert dead.declaration_result.message_count == 0
        finally:
            # Rabbit can close a channel if a resource was never declared during startup.
            # Give each deletion its own channel and always clean the SQL row as well.
            try:
                for queue in (scheduler_queue, dlq):
                    with suppress(ChannelNotFoundEntity):
                        async with connection.channel() as cleanup:
                            await cleanup.queue_delete(queue)
                with suppress(ChannelNotFoundEntity):
                    async with connection.channel() as cleanup:
                        await cleanup.exchange_delete(name)
            finally:
                async with engine.begin() as conn:
                    await conn.execute(
                        outbox_messages.delete().where(outbox_messages.c.queue == name)
                    )


async def test_shared_outbox_commit_relay_rabbit_trace_and_precommit_visibility(
    engine: AsyncEngine,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.observability import broker as broker_module

    guarded_rabbit_url(settings)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(broker_module, "get_tracer_provider", lambda: provider)
    queue_name = f"test.outbox.{uuid4().hex}"
    exchange = RabbitExchange(queue_name, type=ExchangeType.FANOUT, auto_delete=True)
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    received: asyncio.Future[tuple[dict[str, str], str]] = (
        asyncio.get_running_loop().create_future()
    )

    @broker.subscriber(RabbitQueue(queue_name, auto_delete=True), exchange=exchange)
    async def consume(body: dict[str, str], message: RabbitMessage) -> None:
        if not received.done():
            received.set_result((body, str(message.headers["traceparent"])))

    outbox = build_outbox_broker(engine)
    relay = SharedOutboxRelay(
        outbox_broker=outbox,
        rabbit_broker=broker,
        engine=engine,
        queues=(queue_name,),
        exchanges={queue_name: exchange},
    )
    traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    async with broker:
        await broker.start()
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                await append_outbox(
                    outbox,
                    session,
                    payload={"kind": "START_BOT"},
                    headers={"traceparent": traceparent},
                    idempotency_key=uuid4().hex,
                    queue=queue_name,
                )
                assert await relay.run_once() == 0
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(received), 0.2)
                await session.commit()
            assert await relay.run_once() == 1
            body, header = await asyncio.wait_for(received, 5)
            assert body == {"kind": "START_BOT"}
            assert header.split("-")[1] == traceparent.split("-")[1]
            assert any(
                span.parent is not None
                and span.parent.span_id == int(traceparent.split("-")[2], 16)
                and span.context is not None
                and span.context.trace_id == int(traceparent.split("-")[1], 16)
                for span in exporter.get_finished_spans()
            )
        finally:
            async with engine.begin() as conn:
                await conn.execute(
                    outbox_messages.delete().where(outbox_messages.c.queue == queue_name)
                )


async def test_shared_outbox_unroutable_fanout_keeps_row_for_retry(
    engine: AsyncEngine, settings: Settings
) -> None:
    guarded_rabbit_url(settings)
    name = f"test.unroutable.{uuid4().hex}"
    exchange = RabbitExchange(name, type=ExchangeType.FANOUT, auto_delete=True)
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    outbox = build_outbox_broker(engine)
    relay = SharedOutboxRelay(
        outbox_broker=outbox,
        rabbit_broker=broker,
        engine=engine,
        queues=(name,),
        exchanges={name: exchange},
    )
    async with broker:
        declared = await broker.declare_exchange(exchange)
        try:
            async with AsyncSession(engine) as session:
                await append_outbox(
                    outbox,
                    session,
                    payload={"kind": "START_BOT"},
                    headers={},
                    idempotency_key=uuid4().hex,
                    queue=name,
                )
                await session.commit()
            assert await relay.run_once() == 1
            async with engine.connect() as conn:
                attempts = await conn.scalar(
                    select(outbox_messages.c.deliveries_count).where(
                        outbox_messages.c.queue == name
                    )
                )
            assert attempts == 1
        finally:
            async with engine.begin() as conn:
                await conn.execute(outbox_messages.delete().where(outbox_messages.c.queue == name))
            await declared.delete()


async def test_shared_outbox_schema_is_package_compatible(engine: AsyncEngine) -> None:
    """The migration exposes the faststream-outbox transport schema unchanged."""
    async with engine.connect() as connection:
        result = await connection.execute(
            text(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'outbox_messages'
                ORDER BY ordinal_position
                """
            )
        )
        columns = [str(row[0]) for row in result]

    assert columns
    for required in ("id", "queue", "payload", "headers", "created_at"):
        assert required in columns
    assert "tenant_id" not in columns
    assert "idempotency_key" not in columns


async def _insert_message(engine: AsyncEngine) -> int:
    async with engine.begin() as connection:
        result = await connection.execute(
            outbox_messages.insert()
            .values(
                queue="integration.outbox",
                payload=b"{}",
                headers={"content-type": "application/json"},
                timer_id="integration.timer",
            )
            .returning(outbox_messages.c.id)
        )
        return int(result.scalar_one())


@pytest.mark.integration
async def test_settlement_is_durable_after_writer_connection_closes(engine: AsyncEngine) -> None:
    client = OutboxClient(engine, outbox_messages, dlq_table=outbox_dlq)
    row_id = await _insert_message(engine)
    async with engine.connect() as claim:
        rows = await client.fetch(claim, ["integration.outbox"], limit=1, lease_ttl_seconds=120)
    assert rows and rows[0].id == row_id
    token = rows[0].acquired_token
    assert token is not None
    async with engine.connect() as writer_base:
        writer = await writer_base.execution_options(isolation_level="AUTOCOMMIT")
        assert await client.delete_with_lease(writer, row_id, token) is True
    async with engine.connect() as connection:
        assert (
            await connection.execute(
                text("SELECT count(*) FROM outbox_messages WHERE id=:id"), {"id": row_id}
            )
        ).scalar_one() == 0


@pytest.mark.integration
async def test_retry_and_dlq_settlement_are_durable(engine: AsyncEngine) -> None:
    client = OutboxClient(engine, outbox_messages, dlq_table=outbox_dlq)
    row_id = await _insert_message(engine)
    async with engine.connect() as claim:
        row = (await client.fetch(claim, ["integration.outbox"], limit=1, lease_ttl_seconds=120))[0]
    token = row.acquired_token
    assert token is not None
    async with engine.connect() as writer_base:
        writer = await writer_base.execution_options(isolation_level="AUTOCOMMIT")
        assert (
            await client.mark_pending_with_lease(
                writer,
                row.id,
                token,
                delay_seconds=0,
                attempts_count=1,
                first_attempt_at=dt.datetime.now(dt.UTC),
                last_attempt_at=dt.datetime.now(dt.UTC),
            )
            is True
        )
    async with engine.connect() as claim:
        retry = (await client.fetch(claim, ["integration.outbox"], limit=1, lease_ttl_seconds=120))[
            0
        ]
    retry_token = retry.acquired_token
    assert retry_token is not None
    async with engine.connect() as writer_base:
        writer = await writer_base.execution_options(isolation_level="AUTOCOMMIT")
        await client.delete_with_lease(
            writer,
            retry.id,
            retry_token,
            dlq_payload={"failure_reason": "integration", "last_exception": "boom"},
        )
    async with engine.connect() as connection:
        assert (
            await connection.execute(
                text("SELECT count(*) FROM outbox_messages WHERE id=:id"), {"id": row_id}
            )
        ).scalar_one() == 0
        assert (
            await connection.execute(
                text("SELECT count(*) FROM outbox_dlq WHERE original_id=:id"),
                {"id": row_id},
            )
        ).scalar_one() == 1
        dlq = (
            await connection.execute(
                text(
                    "SELECT original_id, payload, headers, deliveries_count, timer_id, "
                    "failure_reason, last_exception "
                    "FROM outbox_dlq WHERE original_id=:id"
                ),
                {"id": row_id},
            )
        ).one()
        assert dlq.original_id == row_id
        assert dlq.payload == b"{}"
        assert dlq.headers == {"content-type": "application/json"}
        assert dlq.deliveries_count == 2
        assert dlq.timer_id == "integration.timer"
        assert dlq.failure_reason == "integration"
        assert dlq.last_exception == "boom"


@pytest.mark.integration
async def test_stale_lease_token_does_not_create_dlq(engine: AsyncEngine) -> None:
    client = OutboxClient(engine, outbox_messages, dlq_table=outbox_dlq)
    row_id = await _insert_message(engine)
    async with engine.connect() as claim:
        row = (await client.fetch(claim, ["integration.outbox"], limit=1, lease_ttl_seconds=120))[0]
    async with engine.connect() as writer_base:
        writer = await writer_base.execution_options(isolation_level="AUTOCOMMIT")
        assert (
            await client.delete_with_lease(
                writer,
                row.id,
                uuid4(),
                dlq_payload={"failure_reason": "stale", "last_exception": "old"},
            )
            is False
        )
    async with engine.connect() as connection:
        assert (
            await connection.execute(
                text("SELECT count(*) FROM outbox_messages WHERE id=:id"), {"id": row_id}
            )
        ).scalar_one() == 1
        assert (
            await connection.execute(
                text("SELECT count(*) FROM outbox_dlq WHERE original_id=:id"), {"id": row_id}
            )
        ).scalar_one() == 0
    # Hygiene: the fixed timer_id is committed for real; leave no row for the next run.
    async with engine.begin() as connection:
        await connection.execute(outbox_messages.delete().where(outbox_messages.c.id == row_id))


@pytest.mark.req("R-II.8")
async def test_concurrent_relays_publish_each_row_exactly_once(
    engine: AsyncEngine, settings: Settings
) -> None:
    """Two relays claim the same queue concurrently: FOR UPDATE SKIP LOCKED splits
    the rows between them and every row is published exactly once."""
    url = guarded_rabbit_url(settings)
    name = f"test.claim.{uuid4().hex}"
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    received: list[int] = []

    @broker.subscriber(RabbitQueue(name, durable=True))
    async def consume(body: dict[str, int], _message: RabbitMessage) -> None:
        received.append(body["n"])

    outbox = build_outbox_broker(engine)
    # batch_size=3 caps one claim at 3 of 6 rows: both relays must participate.
    config = RelayConfig(
        lease_ttl_seconds=30.0,
        batch_size=3,
        publish_timeout_seconds=5.0,
        lease_margin_seconds=1.0,
    )
    relays = [
        SharedOutboxRelay(
            outbox_broker=outbox,
            rabbit_broker=broker,
            engine=engine,
            queues=(name,),
            config=config,
        )
        for _ in range(2)
    ]
    async with broker:
        await broker.start()
        try:
            async with AsyncSession(engine) as session:
                for n in range(6):
                    await append_outbox(
                        outbox,
                        session,
                        payload={"n": n},
                        headers={},
                        idempotency_key=uuid4().hex,
                        queue=name,
                    )
                await session.commit()
            processed = await asyncio.gather(*(relay.run_once() for relay in relays))
            assert sorted(processed) == [3, 3]
            async with asyncio.timeout(10):
                while len(received) < 6:  # noqa: ASYNC110 - observes external Rabbit state
                    await asyncio.sleep(0.025)
            # Exactly once: no duplicate and no lost row after concurrent claims.
            assert sorted(received) == list(range(6))
            async with engine.connect() as connection:
                assert (
                    await connection.execute(
                        text("SELECT count(*) FROM outbox_messages WHERE queue=:q"), {"q": name}
                    )
                ).scalar_one() == 0
        finally:
            async with engine.begin() as connection:
                await connection.execute(
                    outbox_messages.delete().where(outbox_messages.c.queue == name)
                )
                await connection.execute(outbox_dlq.delete().where(outbox_dlq.c.queue == name))
            async with await aio_pika.connect(url) as amqp:
                async with amqp.channel() as channel:
                    with suppress(ChannelNotFoundEntity):
                        await channel.queue_delete(name)


async def test_fetch_skips_locked_rows_and_live_lease_is_not_stolen(engine: AsyncEngine) -> None:
    """A row locked by another transaction is skipped (SKIP LOCKED), a live lease is
    never reclaimed, and the locked row becomes claimable once the lock is gone."""
    client = OutboxClient(engine, outbox_messages, dlq_table=outbox_dlq)
    queue = f"integration.lock.{uuid4().hex}"
    ids: list[int] = []
    async with engine.begin() as connection:
        for _ in range(2):
            result = await connection.execute(
                outbox_messages.insert()
                .values(queue=queue, payload=b"{}", headers={}, timer_id=uuid4().hex)
                .returning(outbox_messages.c.id)
            )
            ids.append(int(result.scalar_one()))
    try:
        async with engine.begin() as locker:
            locked_id = int(
                (
                    await locker.execute(
                        text(
                            "SELECT id FROM outbox_messages WHERE queue=:q "  # noqa: S608
                            "ORDER BY id LIMIT 1 FOR UPDATE"
                        ),
                        {"q": queue},
                    )
                ).scalar_one()
            )
            async with engine.connect() as claim:
                rows = await client.fetch(claim, [queue], limit=10, lease_ttl_seconds=120)
            assert [row.id for row in rows] == [i for i in ids if i != locked_id]
            # The freshly leased row is alive: a second fetch must not steal it.
            async with engine.connect() as claim:
                assert await client.fetch(claim, [queue], limit=10, lease_ttl_seconds=120) == []
        # The locker transaction ended: the row is unlocked and still unleased.
        async with engine.connect() as claim:
            rows = await client.fetch(claim, [queue], limit=10, lease_ttl_seconds=120)
        assert [row.id for row in rows] == [locked_id]
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                outbox_messages.delete().where(outbox_messages.c.queue == queue)
            )


async def test_expired_lease_is_reclaimed_and_old_token_fenced(engine: AsyncEngine) -> None:
    """After the lease TTL lapses a second claimant reclaims the row with a new token;
    the stale token can no longer settle the row."""
    client = OutboxClient(engine, outbox_messages, dlq_table=outbox_dlq)
    queue = f"integration.reclaim.{uuid4().hex}"
    async with engine.begin() as connection:
        row_id = int(
            (
                await connection.execute(
                    outbox_messages.insert()
                    .values(queue=queue, payload=b"{}", headers={}, timer_id=uuid4().hex)
                    .returning(outbox_messages.c.id)
                )
            ).scalar_one()
        )
    try:
        async with engine.connect() as claim:
            first = (await client.fetch(claim, [queue], limit=1, lease_ttl_seconds=120))[0]
        old_token = first.acquired_token
        assert old_token is not None
        # Controlled clock: age the lease past its TTL instead of sleeping.
        async with engine.begin() as connection:
            await connection.execute(
                text(
                    "UPDATE outbox_messages "  # noqa: S608
                    "SET acquired_at = acquired_at - interval '121 seconds' WHERE id=:id"
                ),
                {"id": row_id},
            )
        async with engine.connect() as claim:
            second = (await client.fetch(claim, [queue], limit=1, lease_ttl_seconds=120))[0]
        assert second.id == row_id
        new_token = second.acquired_token
        assert new_token is not None and new_token != old_token
        async with engine.connect() as writer_base:
            writer = await writer_base.execution_options(isolation_level="AUTOCOMMIT")
            assert await client.delete_with_lease(writer, row_id, old_token) is False
            assert await client.delete_with_lease(writer, row_id, new_token) is True
        async with engine.connect() as connection:
            assert (
                await connection.execute(
                    text("SELECT count(*) FROM outbox_messages WHERE id=:id"), {"id": row_id}
                )
            ).scalar_one() == 0
    finally:
        async with engine.begin() as connection:
            await connection.execute(
                outbox_messages.delete().where(outbox_messages.c.queue == queue)
            )


@pytest.mark.req("R1")
async def test_outbox_catalog_matches_package_reference(engine: AsyncEngine) -> None:
    """Catalog-level schema check for outbox_messages/outbox_dlq.

    Autogenerate compares neither CHECK constraints nor partial-index WHERE clauses,
    so the tables built by the migration in ``public`` are compared against a fresh
    reference from the installed faststream-outbox ``make_*_table`` in a scratch
    schema: every CHECK, every index definition (including the partial pending/leased
    WHERE and the unique (queue, timer_id) index), key constraints and all columns.
    """
    schema = "outbox_check"
    reference = MetaData()
    tables = (
        make_outbox_table(reference, table_name="outbox_messages"),
        make_dlq_table(reference, table_name="outbox_dlq"),
    )
    copied = MetaData()
    for table in tables:
        table.to_metadata(copied, schema=schema)
    async with engine.begin() as connection:
        # A crashed earlier run may have left the scratch schema behind.
        await connection.execute(text(f"DROP SCHEMA IF EXISTS {schema} CASCADE"))  # noqa: S608
        await connection.execute(text(f"CREATE SCHEMA {schema}"))  # noqa: S608
        await connection.run_sync(copied.create_all)

    async def catalog(
        target: str,
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str], list[tuple[str, ...]]]:
        refs = ", ".join(f"'{target}.{table.name}'::regclass" for table in tables)
        async with engine.connect() as connection:
            checks = (
                await connection.execute(
                    text(
                        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "  # noqa: S608
                        f"WHERE contype = 'c' AND conrelid IN ({refs})"
                    )
                )
            ).all()
            indexes = (
                await connection.execute(
                    text(
                        "SELECT c.relname, pg_get_indexdef(i.indexrelid) FROM pg_index i "  # noqa: S608
                        f"JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid IN ({refs})"
                    )
                )
            ).all()
            keys = (
                await connection.execute(
                    text(
                        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "  # noqa: S608
                        f"WHERE contype IN ('u', 'p') AND conrelid IN ({refs})"
                    )
                )
            ).all()
            columns = (
                await connection.execute(
                    text(
                        "SELECT table_name, column_name, data_type, is_nullable, column_default "  # noqa: S608
                        "FROM information_schema.columns WHERE table_schema = :schema "
                        "AND table_name IN ('outbox_messages', 'outbox_dlq') "
                        "ORDER BY table_name, ordinal_position"
                    ),
                    {"schema": target},
                )
            ).all()
        return (
            {str(r[0]): str(r[1]) for r in checks},
            {str(r[0]): str(r[1]).replace(f" ON {target}.", " ON ") for r in indexes},
            {str(r[0]): str(r[1]).replace(f"{target}.", "") for r in keys},
            [tuple(str(v).replace(f"{target}.", "") for v in row) for row in columns],
        )

    try:
        live = await catalog("public")
        model = await catalog(schema)
        live_checks, live_indexes, _, _ = live
        assert live == model
        # The lease parity CHECK exists and is part of the compared set.
        lease_checks = {
            constraint.name
            for table in tables
            for constraint in table.constraints
            if isinstance(constraint, CheckConstraint)
        }
        assert lease_checks and lease_checks <= set(live_checks)
        by_name = {str(index.name): index for table in tables for index in table.indexes}
        (timer_unique,) = (name for name, index in by_name.items() if index.unique)
        timer_def = live_indexes[timer_unique]
        assert timer_def.startswith("CREATE UNIQUE INDEX")
        assert "(queue, timer_id)" in timer_def
        assert timer_def.endswith("WHERE (timer_id IS NOT NULL)")
        partial_defs = [
            live_indexes[name]
            for name, index in by_name.items()
            if not index.unique and name.startswith("outbox_messages")
        ]
        assert any(d.endswith("WHERE (acquired_token IS NULL)") for d in partial_defs)
        assert any(d.endswith("WHERE (acquired_token IS NOT NULL)") for d in partial_defs)
    finally:
        async with engine.begin() as connection:
            await connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))  # noqa: S608


@pytest.mark.req("R-II.19")
@pytest.mark.req("R-III.7")
async def test_relay_production_queues_relay_mailings_and_commands(
    engine: AsyncEngine,
    settings: Settings,
) -> None:
    """Regression (task-18 step 14): the production relay must fetch ``bot.mailings``.

    Before the fix ``scheduler.py`` built ``SharedOutboxRelay`` without ``queues``,
    so only ``OUTBOX_QUEUE`` (bot.commands) was fetched and mailing outbox rows stayed
    unclaimed forever (acceptance: outbox id=17, attempts_count=0, mailing QUEUED).
    The test wires the relay with the production ``RELAY_QUEUES`` constant and a real
    broker (no FakeBroker/direct publish) and asserts both queues are relayed.
    """
    from app.entrypoints.bot_worker.billing import BILLING_QUEUE_ARGUMENTS
    from app.entrypoints.bot_worker.mailings import MAILING_QUEUE_ARGUMENTS
    from app.entrypoints.bot_worker.scheduler import RELAY_QUEUES
    from app.entrypoints.bot_worker.tenant_logs import TENANT_LOG_QUEUE_ARGUMENTS
    from app.modules.billing.publisher import BILLING_EVENTS_QUEUE
    from app.modules.mailings.publisher import MAILING_COMMAND_TYPE, MAILING_QUEUE
    from app.modules.userbot.publisher import USERBOT_QUEUE
    from app.shared_kernel.infrastructure.outbox import OUTBOX_QUEUE
    from app.shared_kernel.infrastructure.tenant_log_events import TENANT_LOG_QUEUE

    assert OUTBOX_QUEUE in RELAY_QUEUES
    assert MAILING_QUEUE in RELAY_QUEUES
    assert BILLING_EVENTS_QUEUE in RELAY_QUEUES
    assert USERBOT_QUEUE in RELAY_QUEUES
    assert TENANT_LOG_QUEUE in RELAY_QUEUES
    assert len(RELAY_QUEUES) == 5

    guarded_rabbit_url(settings)
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    loop = asyncio.get_running_loop()
    mailing_received: asyncio.Future[tuple[dict[str, str], dict[str, object]]] = (
        loop.create_future()
    )
    command_received: asyncio.Future[dict[str, str]] = loop.create_future()
    command_queue = f"test.relay.cmd.{uuid4().hex}"
    fanout = RabbitExchange(command_queue, type=ExchangeType.FANOUT, auto_delete=True)
    billing_received: asyncio.Future[dict[str, str]] = loop.create_future()
    tenant_log_received: asyncio.Future[dict[str, Any]] = loop.create_future()

    @broker.subscriber(
        RabbitQueue(
            BILLING_EVENTS_QUEUE, durable=True, arguments=cast(Any, BILLING_QUEUE_ARGUMENTS)
        )
    )
    async def consume_billing(body: dict[str, str], message: RabbitMessage) -> None:
        if not billing_received.done():
            billing_received.set_result(body)

    # tenant.logs (tenant-log-streams W1): same production DLQ arguments as the W3 subscriber.
    @broker.subscriber(
        RabbitQueue(TENANT_LOG_QUEUE, durable=True, arguments=cast(Any, TENANT_LOG_QUEUE_ARGUMENTS))
    )
    async def consume_tenant_log(body: dict[str, Any], message: RabbitMessage) -> None:
        if not tenant_log_received.done():
            tenant_log_received.set_result(body)

    # Declare with the production DLQ arguments (as register_mailing_consumer does):
    # a bare declaration poisons the shared test broker queue - the production
    # subscriber declaration then fails with PRECONDITION_FAILED (inequivalent args).
    @broker.subscriber(
        RabbitQueue(MAILING_QUEUE, durable=True, arguments=cast(Any, MAILING_QUEUE_ARGUMENTS))
    )
    async def consume_mailing(body: dict[str, str], message: RabbitMessage) -> None:
        if not mailing_received.done():
            mailing_received.set_result((body, dict(message.headers)))

    @broker.subscriber(RabbitQueue(command_queue, auto_delete=True), exchange=fanout)
    async def consume_command(body: dict[str, str], message: RabbitMessage) -> None:
        if not command_received.done():
            command_received.set_result(body)

    outbox = build_outbox_broker(engine)
    relay = SharedOutboxRelay(
        outbox_broker=outbox,
        rabbit_broker=broker,
        engine=engine,
        queues=RELAY_QUEUES,
        exchanges={OUTBOX_QUEUE: fanout},
    )
    mailing_id = str(uuid4())
    command_key = uuid4().hex
    billing_key = str(uuid4())
    tenant_log_key = f"purchase:{uuid4()}"
    traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    async with broker:
        await broker.start()
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                await append_outbox(
                    outbox,
                    session,
                    payload={"mailing_id": mailing_id},
                    headers={
                        "content-type": "application/json",
                        "x-command-type": MAILING_COMMAND_TYPE,
                        "traceparent": traceparent,
                    },
                    idempotency_key=mailing_id,
                    queue=MAILING_QUEUE,
                )
                await append_outbox(
                    outbox,
                    session,
                    payload={"kind": "START_BOT"},
                    headers={"traceparent": traceparent},
                    idempotency_key=command_key,
                    queue=OUTBOX_QUEUE,
                )
                await append_outbox(
                    outbox,
                    session,
                    payload={"payment_id": billing_key},
                    headers={"content-type": "application/json", "x-event-type": "PAYMENT_PAID"},
                    idempotency_key=billing_key,
                    queue=BILLING_EVENTS_QUEUE,
                )
                await append_outbox(
                    outbox,
                    session,
                    payload={
                        "v": 1,
                        "tenant_id": str(uuid4()),
                        "stream": "clients",
                        "type": "purchase",
                        "occurred_at": "2026-12-30T12:00:00+00:00",
                        "payload": {"order_id": "o-1"},
                    },
                    headers={
                        "content-type": "application/json",
                        "x-event-type": "purchase",
                        "traceparent": traceparent,
                    },
                    idempotency_key=tenant_log_key,
                    queue=TENANT_LOG_QUEUE,
                )
                await session.commit()
            # ==4 assumes no foreign rows for these queues (low risk, accepted in review).
            assert await relay.run_once() == 4
            mailing_body, mailing_headers = await asyncio.wait_for(mailing_received, 5)
            assert mailing_body == {"mailing_id": mailing_id}
            assert mailing_headers["x-command-type"] == MAILING_COMMAND_TYPE
            assert str(mailing_headers["traceparent"]).split("-")[1] == traceparent.split("-")[1]
            assert await asyncio.wait_for(command_received, 5) == {"kind": "START_BOT"}
            assert await asyncio.wait_for(billing_received, 5) == {"payment_id": billing_key}
            tenant_log_body = await asyncio.wait_for(tenant_log_received, 5)
            assert tenant_log_body["stream"] == "clients"
            assert tenant_log_body["payload"] == {"order_id": "o-1"}
            async with engine.connect() as conn:
                remaining = await conn.scalar(
                    select(outbox_messages.c.id).where(
                        outbox_messages.c.timer_id.in_(
                            [mailing_id, command_key, billing_key, tenant_log_key]
                        )
                    )
                )
            assert remaining is None
        finally:
            async with engine.begin() as conn:
                await conn.execute(
                    outbox_messages.delete().where(
                        outbox_messages.c.timer_id.in_(
                            [mailing_id, command_key, billing_key, tenant_log_key]
                        )
                    )
                )
