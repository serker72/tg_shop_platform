"""Tenant log events end to end (tenant-log-streams W1): the publisher gate, the REAL relay
into ``tenant.logs`` and the log channel service against PostgreSQL / Redis."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from faststream.rabbit import RabbitMessage, RabbitQueue
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.core.observability.broker import build_rabbit_broker
from app.entrypoints.bot_worker.tenant_logs import TENANT_LOG_QUEUE_ARGUMENTS
from app.modules.iam.cache import PermissionCache
from app.modules.iam.log_channel_repository import TenantLogChannelRepository
from app.modules.iam.log_channel_service import (
    INVALID_CHAT_ID,
    INVALID_LOG_STREAM,
    LOG_CHANNEL_ENABLED,
    LOG_CHANNEL_NOT_FOUND,
    LOG_CHANNEL_SET,
    TenantLogChannelService,
)
from app.modules.iam.models import Tenant, TenantLogChannel, User
from app.modules.iam.service import PermissionService
from app.modules.logging.models import AuditLog
from app.shared_kernel.domain.exceptions import (
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)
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
    tenant_log_idempotency_key,
)
from tests.integration._guards import guarded_rabbit_broker, guarded_rabbit_url

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.7")]

CHAT_ID = -1001234567890
OTHER_CHAT_ID = -1009876543210
_IDS = iter(range(2_100_000_000, 2_100_000_100))


async def _new_tenant(session: AsyncSession) -> Tenant:
    tenant = Tenant(name="Logs shop", slug=f"logs-{uuid.uuid4().hex[:8]}")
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


async def test_publisher_enabled_channel_is_relayed_to_tenant_logs(
    engine: AsyncEngine, settings: Settings, clean_db: AsyncEngine
) -> None:
    """Enabled channel -> publish in a tx -> commit -> the production relay delivers the
    envelope to a ``tenant.logs`` subscriber declared with the production DLQ arguments."""
    guarded_rabbit_url(settings)
    broker = guarded_rabbit_broker(build_rabbit_broker(settings), settings)
    received: asyncio.Future[tuple[dict[str, Any], dict[str, Any]]] = (
        asyncio.get_running_loop().create_future()
    )

    @broker.subscriber(
        RabbitQueue(TENANT_LOG_QUEUE, durable=True, arguments=cast(Any, TENANT_LOG_QUEUE_ARGUMENTS))
    )
    async def consume_tenant_log(body: dict[str, Any], message: RabbitMessage) -> None:
        if not received.done():
            received.set_result((body, dict(message.headers)))

    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = await _new_tenant(session)
        session.add(
            TenantLogChannel(tenant_id=tenant.id, stream=LogStream.CLIENTS.value, chat_id=CHAT_ID)
        )
        await session.commit()
    tenant_id = tenant.id

    outbox = build_outbox_broker(engine)
    publisher = TenantLogPublisher(outbox)
    key = tenant_log_idempotency_key(TenantLogEventType.PURCHASE, uuid.uuid4())
    payload: dict[str, Any] = {"order_id": "o-1", "purchase_number": 3, "amount": "10.00"}
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(InMemorySpanExporter()))
    tracer = provider.get_tracer("tenant-log-test")
    async with AsyncSession(engine, expire_on_commit=False) as session:
        with tracer.start_as_current_span("purchase"):
            ok = await publisher.publish(
                session,
                tenant_id=tenant_id,
                stream=LogStream.CLIENTS,
                event_type=TenantLogEventType.PURCHASE,
                payload=payload,
                idempotency_key=key,
            )
        assert ok is True
        await session.commit()

    relay = SharedOutboxRelay(
        outbox_broker=outbox, rabbit_broker=broker, engine=engine, queues=(TENANT_LOG_QUEUE,)
    )
    try:
        async with broker:
            await broker.start()
            # ==1 assumes no foreign rows in tenant.logs (new queue, low risk).
            assert await relay.run_once() == 1
            body, headers = await asyncio.wait_for(received, 5)
        assert body["v"] == 1
        assert body["tenant_id"] == str(tenant_id)
        assert body["stream"] == "clients"
        assert body["type"] == "purchase"
        assert body["payload"] == payload
        occurred = datetime.fromisoformat(body["occurred_at"])
        assert occurred.tzinfo is not None
        assert abs((datetime.now(UTC) - occurred).total_seconds()) < 60
        assert headers["content-type"] == "application/json"
        assert headers["x-event-type"] == "purchase"
        assert str(headers["traceparent"]).startswith("00-")
        assert await _outbox_rows(engine, key) == 0
    finally:
        async with engine.begin() as conn:
            await conn.execute(outbox_messages.delete().where(outbox_messages.c.timer_id == key))


async def test_publisher_skips_without_enabled_channel(
    engine: AsyncEngine, clean_db: AsyncEngine
) -> None:
    """No channel / disabled channel -> ``False`` and NO outbox row (skipped on publication)."""
    outbox = build_outbox_broker(engine)
    publisher = TenantLogPublisher(outbox)
    key_ops = tenant_log_idempotency_key(TenantLogEventType.SETTINGS_CHANGE, uuid.uuid4())
    key_catalog = tenant_log_idempotency_key(TenantLogEventType.STOCK_UPLOAD, uuid.uuid4())
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = await _new_tenant(session)
        session.add(
            TenantLogChannel(
                tenant_id=tenant.id,
                stream=LogStream.CATALOG.value,
                chat_id=CHAT_ID,
                is_enabled=False,
            )
        )
        await session.commit()
        assert (
            await publisher.publish(
                session,
                tenant_id=tenant.id,
                stream=LogStream.OPS,
                event_type=TenantLogEventType.SETTINGS_CHANGE,
                payload={"changes": {}},
                idempotency_key=key_ops,
            )
            is False
        )
        assert (
            await publisher.publish(
                session,
                tenant_id=tenant.id,
                stream=LogStream.CATALOG,
                event_type=TenantLogEventType.STOCK_UPLOAD,
                payload={"product_id": "p"},
                idempotency_key=key_catalog,
            )
            is False
        )
        await session.commit()
    assert await _outbox_rows(engine, key_ops) == 0
    assert await _outbox_rows(engine, key_catalog) == 0


async def _audit_count(session: AsyncSession, action: str, actor_id: int | None) -> int:
    stmt = (
        select(func.count())
        .select_from(AuditLog)
        .where(AuditLog.action == action, AuditLog.actor_id == actor_id)
    )
    return int(await session.scalar(stmt) or 0)


async def test_log_channel_service_lifecycle(
    engine: AsyncEngine, clean_db: AsyncEngine, redis_client: Any
) -> None:
    """Upsert / enable / system disable with audit records; validation and RBAC errors."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        admin = User(telegram_user_id=next(_IDS), is_superuser=True)
        stranger = User(telegram_user_id=next(_IDS))
        session.add_all([admin, stranger])
        await session.commit()
        tenant = await _new_tenant(session)
        service = TenantLogChannelService(
            session, PermissionService(session, PermissionCache(redis_client))
        )
        actor = admin.telegram_user_id

        with pytest.raises(ValidationError) as stream_error:
            await service.set_channel(actor, tenant.id, "other", CHAT_ID)
        assert stream_error.value.code == INVALID_LOG_STREAM
        with pytest.raises(ValidationError) as chat_error:
            await service.set_channel(actor, tenant.id, "clients", 0)
        assert chat_error.value.code == INVALID_CHAT_ID

        channel = await service.set_channel(actor, tenant.id, "clients", CHAT_ID, 5)
        assert channel.is_enabled is True
        assert channel.chat_id == CHAT_ID
        assert channel.message_thread_id == 5
        created = await _audit_count(session, LOG_CHANNEL_SET, actor)
        assert created == 1

        # Same values again: the read is committed, no second audit record.
        await service.set_channel(actor, tenant.id, "clients", CHAT_ID, 5)
        assert await _audit_count(session, LOG_CHANNEL_SET, actor) == 1

        channel = await service.set_channel(actor, tenant.id, "clients", OTHER_CHAT_ID)
        assert channel.chat_id == OTHER_CHAT_ID
        assert channel.message_thread_id is None
        assert channel.is_enabled is True
        assert await _audit_count(session, LOG_CHANNEL_SET, actor) == 2
        rows = await session.scalar(
            select(func.count())
            .select_from(TenantLogChannel)
            .where(TenantLogChannel.tenant_id == tenant.id)
        )
        assert rows == 1
        last = await session.scalar(
            select(AuditLog.payload)
            .where(AuditLog.action == LOG_CHANNEL_SET)
            .order_by(AuditLog.created_at.desc())
            .limit(1)
        )
        assert last is not None
        assert last["before"]["chat_id"] == CHAT_ID
        assert last["after"] == {
            "stream": "clients",
            "chat_id": OTHER_CHAT_ID,
            "message_thread_id": None,
            "is_enabled": True,
        }
        assert [c.stream for c in await service.list_channels(actor, tenant.id)] == ["clients"]
        assert (await service.get_channel(actor, tenant.id, "ops")) is None

        # Owner switches off -> the publisher skips the stream.
        assert (await service.set_enabled(actor, tenant.id, "clients", False)).is_enabled is False
        assert await _audit_count(session, LOG_CHANNEL_ENABLED, actor) == 1
        publisher = TenantLogPublisher(build_outbox_broker(engine))
        assert (
            await publisher.publish(
                session,
                tenant_id=tenant.id,
                stream=LogStream.CLIENTS,
                event_type=TenantLogEventType.PURCHASE,
                payload={},
                idempotency_key=uuid.uuid4().hex,
            )
            is False
        )

        # System path (W3 consumer): nothing to do when already off; disables + audits with reason.
        system_service = TenantLogChannelService(session)
        assert (
            await system_service.disable_by_system(tenant.id, "clients", "chat not found") is None
        )
        await service.set_enabled(actor, tenant.id, "clients", True)
        disabled = await system_service.disable_by_system(tenant.id, "clients", "chat not found")
        assert disabled is not None
        assert disabled.is_enabled is False
        system_rows = (
            await session.execute(
                select(AuditLog.actor_type, AuditLog.payload).where(
                    AuditLog.action == LOG_CHANNEL_ENABLED, AuditLog.actor_type == "system"
                )
            )
        ).all()
        assert len(system_rows) == 1
        assert system_rows[0][1]["reason"] == "chat not found"
        assert system_rows[0][1]["after"]["is_enabled"] is False

        # The failed call above rolled the session back (ORM objects are expired): plain ids.
        tenant_id, stranger_id = tenant.id, stranger.telegram_user_id
        with pytest.raises(EntityNotFoundError) as missing:
            await service.set_enabled(actor, tenant_id, "ops", True)
        assert missing.value.code == LOG_CHANNEL_NOT_FOUND
        with pytest.raises(PermissionDeniedError):
            await service.set_channel(stranger_id, tenant_id, "ops", CHAT_ID)


async def test_soft_deleted_tenant_keeps_channel_but_publishes_and_delivers_nothing(
    engine: AsyncEngine, clean_db: AsyncEngine
) -> None:
    """B6 (fix-plan 1): a soft-deleted shop keeps its enabled channel row, but the publisher
    gate returns ``False`` and the delivery lookup (``get_enabled``) returns ``None``."""
    publisher = TenantLogPublisher(build_outbox_broker(engine))
    key = tenant_log_idempotency_key(TenantLogEventType.PURCHASE, uuid.uuid4())
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = await _new_tenant(session)
        session.add(
            TenantLogChannel(tenant_id=tenant.id, stream=LogStream.CLIENTS.value, chat_id=CHAT_ID)
        )
        await session.commit()
        assert (
            await publisher.publish(
                session,
                tenant_id=tenant.id,
                stream=LogStream.CLIENTS,
                event_type=TenantLogEventType.PURCHASE,
                payload={},
                idempotency_key=key,
            )
            is True
        )
        assert (
            await TenantLogChannelRepository(session).get_enabled(tenant.id, "clients") is not None
        )
        await session.execute(update(Tenant).where(Tenant.id == tenant.id).values(is_deleted=True))
        await session.commit()
        assert (
            await publisher.publish(
                session,
                tenant_id=tenant.id,
                stream=LogStream.CLIENTS,
                event_type=TenantLogEventType.PURCHASE,
                payload={},
                idempotency_key=f"{key}:deleted",
            )
            is False
        )
        assert await TenantLogChannelRepository(session).get_enabled(tenant.id, "clients") is None
    try:
        assert await _outbox_rows(engine, key) == 1  # the event of the LIVE shop only
        assert await _outbox_rows(engine, f"{key}:deleted") == 0
    finally:
        async with engine.begin() as conn:
            await conn.execute(outbox_messages.delete().where(outbox_messages.c.timer_id == key))


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("list_channels", ()),
        ("get_channel", ("clients",)),
        ("set_channel", ("ops", OTHER_CHAT_ID)),
        ("set_enabled", ("clients", False)),
    ],
)
async def test_log_channel_service_requires_manage_for_every_method(
    engine: AsyncEngine,
    clean_db: AsyncEngine,
    redis_client: Any,
    method: str,
    args: tuple[Any, ...],
) -> None:
    """Every method of ``TenantLogChannelService`` is guarded by ``tenants.manage``: a user
    without the right gets ``PermissionDeniedError`` on list / get / set_channel / set_enabled
    (nothing is written); a service built WITHOUT a permission checker denies as well."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        owner = User(telegram_user_id=next(_IDS), is_superuser=True)
        stranger = User(telegram_user_id=next(_IDS))
        session.add_all([owner, stranger])
        await session.commit()
        tenant = await _new_tenant(session)
        service = TenantLogChannelService(
            session, PermissionService(session, PermissionCache(redis_client))
        )
        await service.set_channel(owner.telegram_user_id, tenant.id, "clients", CHAT_ID)
        tenant_id, actor, owner_id = tenant.id, stranger.telegram_user_id, owner.telegram_user_id

        with pytest.raises(PermissionDeniedError):
            await getattr(service, method)(actor, tenant_id, *args)
        # ``permissions=None`` is not "allow all": the same refusal for the owner too.
        with pytest.raises(PermissionDeniedError):
            await getattr(TenantLogChannelService(session), method)(owner_id, tenant_id, *args)

        # Nothing was written by the refused calls: the owner's channel is intact and enabled.
        kept = await service.get_channel(owner_id, tenant_id, "clients")
        assert kept is not None and kept.chat_id == CHAT_ID and kept.is_enabled is True
        assert await service.get_channel(owner_id, tenant_id, "ops") is None


async def test_log_channel_set_channel_keeps_topic_for_the_same_chat(
    engine: AsyncEngine, clean_db: AsyncEngine, redis_client: Any
) -> None:
    """F26 (R5): the same chat id keeps the topic (``None`` - not set), an explicit topic
    replaces it, a new chat drops the topic of the old one; R5a: the switch audit names the
    stream."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        admin = User(telegram_user_id=next(_IDS), is_superuser=True)
        session.add(admin)
        await session.commit()
        tenant = await _new_tenant(session)
        service = TenantLogChannelService(
            session, PermissionService(session, PermissionCache(redis_client))
        )
        actor = admin.telegram_user_id
        await service.set_channel(actor, tenant.id, "catalog", CHAT_ID, 5)

        # The same chat id again (the dialog passes ``None``): the topic survives (F26).
        channel = await service.set_channel(actor, tenant.id, "catalog", CHAT_ID)
        assert channel.message_thread_id == 5 and channel.is_enabled is True

        # The same chat id with an explicit new topic.
        channel = await service.set_channel(actor, tenant.id, "catalog", CHAT_ID, 9)
        assert channel.message_thread_id == 9

        # The same chat id with an explicit ``None``: the topic is cleared and audited (TP-1).
        audited = await _audit_count(session, LOG_CHANNEL_SET, actor)
        channel = await service.set_channel(actor, tenant.id, "catalog", CHAT_ID, None)
        assert channel.message_thread_id is None
        assert await _audit_count(session, LOG_CHANNEL_SET, actor) == audited + 1

        # The dialog's «the same chat id again» (``UNSET``): nothing changes, no audit record.
        channel = await service.set_channel(actor, tenant.id, "catalog", CHAT_ID)
        assert channel.message_thread_id is None
        assert await _audit_count(session, LOG_CHANNEL_SET, actor) == audited + 1

        # A new chat drops the topic of the old one.
        channel = await service.set_channel(actor, tenant.id, "catalog", OTHER_CHAT_ID)
        assert channel.chat_id == OTHER_CHAT_ID and channel.message_thread_id is None

        await service.set_enabled(actor, tenant.id, "catalog", False)
        payload = cast(
            "dict[str, Any]",
            await session.scalar(
                select(AuditLog.payload).where(AuditLog.action == LOG_CHANNEL_ENABLED)
            ),
        )
        assert payload["stream"] == "catalog"  # R5a: the switch events name the stream
