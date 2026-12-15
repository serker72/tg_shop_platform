"""``tenant.logs`` consumer end to end (tenant-log-streams W3): the REAL relay delivers an
envelope to the production consumer, a ``bot_factory`` fake receives the send in the channel
chat / topic; a disabled channel is ACKed without a send."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from app.core.config import Settings
from app.core.observability.broker import build_rabbit_broker
from app.entrypoints.bot_worker.tenant_logs import register_tenant_log_consumer
from app.modules.iam.models import Tenant, TenantLogChannel
from app.shared_kernel.infrastructure.outbox import (
    SharedOutboxRelay,
    build_outbox_broker,
    outbox_messages,
)
from app.shared_kernel.infrastructure.tenant_log_events import (
    TENANT_LOG_QUEUE,
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    build_envelope,
    tenant_log_idempotency_key,
)
from tests.integration._guards import guarded_rabbit_broker, guarded_rabbit_url

pytestmark = pytest.mark.integration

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
