"""``tenant.logs`` consumer end to end (tenant-log-streams W3): the REAL relay delivers an
envelope to the production consumer, a ``bot_factory`` fake receives the send in the channel
chat / topic; a disabled channel is ACKed without a send."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest
from faststream.rabbit import RabbitMessage, RabbitQueue
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from app.core.config import Settings
from app.core.observability.broker import build_rabbit_broker
from app.entrypoints.bot_worker.tenant_logs import (
    declare_tenant_log_topology,
    register_tenant_log_consumer,
)
from app.modules.iam.models import Tenant, TenantLogChannel
from app.shared_kernel.infrastructure.outbox import (
    SharedOutboxRelay,
    build_outbox_broker,
    outbox_messages,
)
from app.shared_kernel.infrastructure.tenant_log_events import (
    TENANT_LOG_DLQ_QUEUE,
    TENANT_LOG_QUEUE,
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    build_envelope,
    tenant_log_idempotency_key,
)
from tests.integration._guards import guarded_rabbit_broker, guarded_rabbit_url

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.7")]

CHAT_ID = -1001234567891
THREAD_ID = 5
PURCHASE: dict[str, Any] = {
    "order_id": "o-1",
    "customer_display": "@alice",
    "product_title": "Ключ",
    "quantity": 2,
    "amount": "5.00",
    "currency": "USD",
    "balance_after": "15.00",
    "purchase_number": 3,
}


async def _new_tenant(session: AsyncSession) -> Tenant:
    tenant = Tenant(name="W3 shop", slug=f"w3-{uuid.uuid4().hex[:8]}")
    session.add(tenant)
    await session.commit()
    return tenant


async def _outbox_rows(engine: AsyncEngine, key: str) -> int:
    async with engine.connect() as conn:
        return int(
            await conn.scalar(
                select(func.count())
                .select_from(outbox_messages)
                .where(outbox_messages.c.timer_id == key)
            )
            or 0
        )


def _fake_bot() -> tuple[AsyncMock, asyncio.Future[tuple[int, int | None, str]]]:
    bot = AsyncMock()
    sent: asyncio.Future[tuple[int, int | None, str]] = asyncio.get_running_loop().create_future()

    async def send_message(chat_id: int, text: str, **kwargs: Any) -> None:
        if not sent.done():
            sent.set_result((chat_id, kwargs.get("message_thread_id"), text))

    bot.send_message.side_effect = send_message
    return bot, sent


async def test_consumer_delivers_relayed_event_to_channel_chat_and_topic(
    engine: AsyncEngine, settings: Settings, clean_db: AsyncEngine, redis_client: Any
) -> None:
    """Enabled channel + publisher -> outbox -> the production relay -> the production consumer
    -> the send lands in the channel chat with its topic id (real PostgreSQL / Redis / RabbitMQ)."""
    guarded_rabbit_url(settings)
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    bot, sent = _fake_bot()

    async def factory(settings: Settings) -> Any:
        return bot

    register_tenant_log_consumer(
        broker,
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
        storage=AsyncMock(),
        redis=redis_client,
        settings=settings,
        bot_factory=factory,
    )
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = await _new_tenant(session)
        session.add(
            TenantLogChannel(
                tenant_id=tenant.id,
                stream=LogStream.CLIENTS.value,
                chat_id=CHAT_ID,
                message_thread_id=THREAD_ID,
            )
        )
        await session.commit()
    key = tenant_log_idempotency_key(TenantLogEventType.PURCHASE, uuid.uuid4())
    publisher = TenantLogPublisher(build_outbox_broker(engine))
    async with AsyncSession(engine, expire_on_commit=False) as session:
        ok = await publisher.publish(
            session,
            tenant_id=tenant.id,
            stream=LogStream.CLIENTS,
            event_type=TenantLogEventType.PURCHASE,
            payload=PURCHASE,
            idempotency_key=key,
        )
        assert ok is True
        await session.commit()
    relay = SharedOutboxRelay(
        outbox_broker=build_outbox_broker(engine),
        rabbit_broker=broker,
        engine=engine,
        queues=(TENANT_LOG_QUEUE,),
    )
    try:
        async with broker:
            await broker.start()
            # ==1 assumes no foreign rows in tenant.logs (low risk, the queue is drained).
            assert await relay.run_once() == 1
            chat_id, thread_id, text = await asyncio.wait_for(sent, 10)
        assert (chat_id, thread_id) == (CHAT_ID, THREAD_ID)
        assert "Покупка #3" in text
        assert "@alice" in text and "5.00 USD" in text
        assert await _outbox_rows(engine, key) == 0
    finally:
        async with engine.begin() as conn:
            await conn.execute(outbox_messages.delete().where(outbox_messages.c.timer_id == key))


async def test_consumer_acks_disabled_channel_without_send(
    engine: AsyncEngine, settings: Settings, clean_db: AsyncEngine, redis_client: Any
) -> None:
    """The stream was switched off after publication: the delivery is skipped and ACKed."""
    guarded_rabbit_url(settings)
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    bot, sent = _fake_bot()

    async def factory(settings: Settings) -> Any:
        return bot

    register_tenant_log_consumer(
        broker,
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
        storage=AsyncMock(),
        redis=redis_client,
        settings=settings,
        bot_factory=factory,
    )
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = await _new_tenant(session)
        session.add(
            TenantLogChannel(
                tenant_id=tenant.id,
                stream=LogStream.OPS.value,
                chat_id=CHAT_ID,
                is_enabled=False,
            )
        )
        await session.commit()
    body = build_envelope(
        tenant_id=tenant.id,
        stream=LogStream.OPS,
        event_type=TenantLogEventType.SETTINGS_CHANGE,
        payload={"changes": {"is_store_open": {"before": True, "after": False}}},
        occurred_at=__import__("datetime").datetime.now(__import__("datetime").UTC),
    )
    async with broker:
        await broker.start()
        with capture_logs() as logs:
            await broker.publish(body, queue=TENANT_LOG_QUEUE, persist=True)
            for _ in range(100):
                if any(e["event"] == "tenant_log_skipped_disabled" for e in logs):
                    break
                await asyncio.sleep(0.05)
    assert any(e["event"] == "tenant_log_skipped_disabled" for e in logs)
    assert not sent.done()
    bot.send_message.assert_not_awaited()


async def test_consumer_skips_soft_deleted_tenant_without_send(
    engine: AsyncEngine, settings: Settings, clean_db: AsyncEngine, redis_client: Any
) -> None:
    """B6 (fix-plan 1): an ENABLED channel of a soft-deleted shop is not delivered - the
    delivery lookup joins ``tenants`` and the message is ACKed like a disabled stream."""
    guarded_rabbit_url(settings)
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    bot, sent = _fake_bot()

    async def factory(settings: Settings) -> Any:
        return bot

    register_tenant_log_consumer(
        broker,
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
        storage=AsyncMock(),
        redis=redis_client,
        settings=settings,
        bot_factory=factory,
    )
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = await _new_tenant(session)
        session.add(
            TenantLogChannel(tenant_id=tenant.id, stream=LogStream.CLIENTS.value, chat_id=CHAT_ID)
        )
        await session.commit()
        tenant_id = tenant.id
        await session.execute(update(Tenant).where(Tenant.id == tenant_id).values(is_deleted=True))
        await session.commit()
    body = build_envelope(
        tenant_id=tenant_id,
        stream=LogStream.CLIENTS,
        event_type=TenantLogEventType.PURCHASE,
        payload=PURCHASE,
        occurred_at=datetime.now(UTC),
    )
    async with broker:
        await broker.start()
        with capture_logs() as logs:
            await broker.publish(body, queue=TENANT_LOG_QUEUE, persist=True)
            for _ in range(100):
                if any(e["event"] == "tenant_log_skipped_disabled" for e in logs):
                    break
                await asyncio.sleep(0.05)
    assert any(e["event"] == "tenant_log_skipped_disabled" for e in logs)
    assert not sent.done()
    bot.send_message.assert_not_awaited()


@pytest.mark.parametrize("raw", [False, True])
async def test_invalid_envelope_is_dead_lettered_through_rabbit(
    engine: AsyncEngine,
    settings: Settings,
    clean_db: AsyncEngine,
    redis_client: Any,
    raw: bool,
) -> None:
    """B11: an invalid envelope (raw=False) is rejected by the PRODUCTION consumer
    (``parse_envelope`` -> ``RejectMessage(requeue=False)``) and lands in the DLQ; a NON-JSON body
    without content-type (raw=True) fails the DI validation of ``handle(body: dict[str, Any], ...)`
    BEFORE the handler is called (pydantic ``dict_type``: the decoded body stays ``bytes``) and
    FastStream's ``REJECT_ON_ERROR`` dead-letters it too - no infinite redelivery in either case.
    The DLQ is declared before ``broker.start()`` by ``declare_tenant_log_topology``."""
    guarded_rabbit_url(settings)
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    bot, sent = _fake_bot()
    dead: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    marker = uuid.uuid4().hex

    async def factory(settings: Settings) -> Any:
        return bot

    @broker.subscriber(RabbitQueue(TENANT_LOG_DLQ_QUEUE, durable=True))
    async def consume_dead_letter(body: Any, message: RabbitMessage) -> None:
        # The DLQ is shared by every test run: older dead letters are consumed and ignored,
        # only OUR message (identified by the marker) resolves the future.
        if not dead.done() and marker in repr(body):
            dead.set_result({"body": body, "headers": dict(message.headers)})

    register_tenant_log_consumer(
        broker,
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
        storage=AsyncMock(),
        redis=redis_client,
        settings=settings,
        bot_factory=factory,
    )
    async with broker:
        await declare_tenant_log_topology(broker)  # the DLQ must exist before the first reject
        await broker.start()
        envelope: dict[str, Any] = {
            "v": 2,
            "marker": marker,
            "tenant_id": str(uuid.uuid4()),
            "stream": "clients",
            "payload": {},
        }
        body: Any = b"not-json-" + marker.encode() if raw else envelope
        await broker.publish(body, queue=TENANT_LOG_QUEUE, persist=True)
        result = await asyncio.wait_for(dead, 10)
    if raw:
        raw_body: Any = result["body"]
        encoded = raw_body if isinstance(raw_body, bytes) else str(raw_body).encode()
        assert b"not-json" in encoded, repr(raw_body)[:200]
    else:
        assert result["body"]["v"] == 2 and result["body"]["marker"] == marker
    assert result["headers"].get("x-death")  # dead-lettered by RabbitMQ, not re-published
    assert not sent.done()
    bot.send_message.assert_not_awaited()


async def test_album_charges_one_rate_token_per_media_on_real_redis(
    engine: AsyncEngine, settings: Settings, clean_db: AsyncEngine, redis_client: Any
) -> None:
    """B11: an album of 3 media charges 3 tokens of the per-chat Lua window (real Redis)."""
    guarded_rabbit_url(settings)
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    chat_id = -1001234567892
    bot = AsyncMock()

    async def factory(settings: Settings) -> Any:
        return bot

    register_tenant_log_consumer(
        broker,
        session_factory=async_sessionmaker(engine, expire_on_commit=False),
        storage=AsyncMock(),
        redis=redis_client,
        settings=settings,
        bot_factory=factory,
    )
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = await _new_tenant(session)
        session.add(
            TenantLogChannel(tenant_id=tenant.id, stream=LogStream.CATALOG.value, chat_id=chat_id)
        )
        await session.commit()
        tenant_id = tenant.id
    body = build_envelope(
        tenant_id=tenant_id,
        stream=LogStream.CATALOG,
        event_type=TenantLogEventType.STOCK_UPLOAD,
        payload={
            "product_title": "Ключ",
            "items_count": 1,
            "media_keys": ["k/1.jpg", "k/2.jpg", "k/3.jpg"],
        },
        occurred_at=datetime.now(UTC),
    )
    key = f"log:rate:{chat_id}"
    try:
        async with broker:
            await broker.start()
            await broker.publish(body, queue=TENANT_LOG_QUEUE, persist=True)
            for _ in range(100):
                if bot.send_media_group.await_count:
                    break
                await asyncio.sleep(0.05)
        assert len(bot.send_media_group.await_args.args[1]) == 3
        assert await redis_client.zcard(key) == 3
    finally:
        await redis_client.delete(key)
    bot.send_message.assert_not_awaited()


async def test_manage_holders_returns_active_manage_holders_only(
    engine: AsyncEngine, clean_db: AsyncEngine, redis_client: Any
) -> None:
    """Recipients of the auto-disable DM = ACTIVE ``tenants.manage`` holders only: the superuser
    and an active admin; a deleted / deactivated admin and a moderator without the right are
    excluded. Real PostgreSQL / Redis, the real ``PermissionService``."""
    from app.entrypoints.bot_worker.tenant_logs import _manage_holders
    from app.modules.iam.cache import PermissionCache
    from app.modules.iam.models import Role, User, UserRole
    from app.modules.iam.service import PermissionService

    ids = iter(range(2_400_000_000, 2_400_000_010))
    async with AsyncSession(engine, expire_on_commit=False) as session:
        admin_role = await session.scalar(select(Role.id).where(Role.slug == "admin"))
        moderator_role = await session.scalar(select(Role.id).where(Role.slug == "moderator"))
        assert admin_role is not None and moderator_role is not None
        superuser = User(telegram_user_id=next(ids), telegram_user_name="root", is_superuser=True)
        admin = User(telegram_user_id=next(ids), telegram_user_name="admin")
        deleted_admin = User(telegram_user_id=next(ids), is_deleted=True)
        inactive_admin = User(telegram_user_id=next(ids), is_active=False)
        moderator = User(telegram_user_id=next(ids))
        session.add_all([superuser, admin, deleted_admin, inactive_admin, moderator])
        await session.flush()
        for holder in (admin, deleted_admin, inactive_admin):
            session.add(UserRole(user_id=holder.id, role_id=admin_role))
        session.add(UserRole(user_id=moderator.id, role_id=moderator_role))
        await session.commit()
        expected = sorted(u.telegram_user_id for u in (superuser, admin))

    async with AsyncSession(engine, expire_on_commit=False) as session:
        confirmed = await _manage_holders(
            session, PermissionService(session, PermissionCache(redis_client))
        )
        assert confirmed == expected
        # Without a checker the SQL selection alone gives the same active holders.
        assert await _manage_holders(session, None) == expected
