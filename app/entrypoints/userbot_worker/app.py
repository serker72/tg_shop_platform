"""``userbot_worker`` component: broker + ``userbot.mailings`` consumer + shared
relay + the due-scan scheduler loop (D5: independent from ``bot_worker``).

The scan tick is guarded by a per-slot Redis lock (``SlotLock``, fail-closed);
manual and scheduled enqueues are additionally serialized by the session row
``FOR UPDATE`` inside :class:`UserbotService`. Stuck QUEUED/RUNNING rows without
a live lease are recovered in the same pass.
"""

from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import AsyncIterator, Coroutine
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Final, cast
from uuid import UUID

import structlog
from faststream import AckPolicy
from faststream.rabbit import RabbitBroker, RabbitMessage, RabbitQueue
from faststream_outbox import OutboxBroker
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.observability.broker import build_rabbit_broker
from app.core.observability.health import publish_heartbeat
from app.core.process import ServiceContext
from app.core.scheduler.lock import SlotLock
from app.entrypoints.bot_worker.scheduler import RELAY_QUEUES
from app.modules.bot_manager.commands import BOT_COMMAND_EXCHANGE, BOT_COMMAND_FANOUT
from app.modules.userbot.lease import SessionLease
from app.modules.userbot.publisher import USERBOT_QUEUE
from app.modules.userbot.service import UserbotService
from app.modules.userbot.worker import ClientFactory, ReportSender, process_delivery
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.infrastructure.outbox import SharedOutboxRelay

USERBOT_DLQ: Final = "userbot.mailings.dlq"
USERBOT_QUEUE_ARGUMENTS: Final[dict[str, Any]] = {
    "x-dead-letter-exchange": "",
    "x-dead-letter-routing-key": USERBOT_DLQ,
}
SCAN_INTERVAL_SECONDS: Final = 10.0
SCAN_LOCK_TTL_SECONDS: Final = 60

_log = structlog.get_logger(__name__)


async def declare_userbot_topology(broker: RabbitBroker) -> None:
    await broker.declare_queue(RabbitQueue(USERBOT_DLQ, durable=True))
    await broker.declare_queue(
        RabbitQueue(USERBOT_QUEUE, durable=True, arguments=cast(Any, USERBOT_QUEUE_ARGUMENTS))
    )


def register_userbot_consumer(
    broker: RabbitBroker,
    *,
    session_factory: async_sessionmaker[AsyncSession],
    redis: Redis,
    storage: StorageService | None = None,
    settings: Any = None,
    client_factory: ClientFactory | None = None,
    report_sender: ReportSender | None = None,
) -> Any:
    """DI-safe handler signature (task-09 lesson): flat body + RabbitMessage."""

    @broker.subscriber(
        RabbitQueue(USERBOT_QUEUE, durable=True, arguments=cast(Any, USERBOT_QUEUE_ARGUMENTS)),
        ack_policy=AckPolicy.REJECT_ON_ERROR,
    )
    async def handle(body: dict[str, Any], message: RabbitMessage) -> None:
        mailing_id = UUID(str(body["mailing_id"]))
        result = await process_delivery(
            session_factory,
            redis,
            mailing_id,
            storage=storage,
            settings=settings,
            client_factory=client_factory,
            report_sender=report_sender,
        )
        _log.info("userbot_delivery_processed", mailing_id=str(mailing_id), result=result)

    return handle


async def scan_once(
    session_factory: async_sessionmaker[AsyncSession],
    redis: Redis,
    outbox: OutboxBroker,
) -> tuple[list[UUID], list[UUID]]:
    """One due-scan + recovery pass in a single transaction (caller-facing helper,
    also used by integration tests)."""
    async with session_factory() as session:
        service = UserbotService(session, outbox=outbox)
        enqueued = await service.scan_due()
        recovered = await service.recover_stale(SessionLease(redis).exists)
        await session.commit()
    return enqueued, recovered


async def _scan_loop(
    session_factory: async_sessionmaker[AsyncSession],
    redis: Redis,
    outbox: OutboxBroker,
) -> None:
    lock = SlotLock(redis)
    while True:
        try:
            now = datetime.now(UTC)
            slot = now.replace(second=0, microsecond=0)
            token = await lock.acquire("userbot.mailings.scan", slot, SCAN_LOCK_TTL_SECONDS)
            if token is not None:
                try:
                    enqueued, recovered = await scan_once(session_factory, redis, outbox)
                    if enqueued or recovered:
                        _log.info(
                            "userbot_scan",
                            enqueued=len(enqueued),
                            recovered=len(recovered),
                        )
                finally:
                    await lock.release("userbot.mailings.scan", slot, token)
        except Exception:
            _log.exception("userbot_scan_failed")
        await asyncio.sleep(SCAN_INTERVAL_SECONDS)


async def _heartbeat_loop(redis: Redis, ttl: int) -> None:
    instance = f"{socket.gethostname()}:{os.getpid()}"
    interval = max(1.0, ttl / 3)
    while True:
        try:
            await publish_heartbeat(redis, "userbot_worker", instance, ttl=ttl)
        except Exception:
            _log.exception("userbot_heartbeat_failed")
        await asyncio.sleep(interval)


@asynccontextmanager
async def userbot_worker_component(ctx: ServiceContext) -> AsyncIterator[None]:
    settings = ctx.settings
    redis = await ctx.container.get(Redis)
    session_factory = await ctx.container.get(async_sessionmaker[AsyncSession])
    outbox_broker = await ctx.container.get(OutboxBroker)
    engine = await ctx.container.get(AsyncEngine)
    storage = await ctx.container.get(StorageService)
    broker = build_rabbit_broker(settings)
    async with AsyncExitStack() as stack:

        async def close_broker(*_: object) -> None:
            async with asyncio.timeout(18):
                await broker.stop()

        stack.push_async_exit(close_broker)
        await broker.connect()
        await declare_userbot_topology(broker)
        register_userbot_consumer(
            broker,
            session_factory=session_factory,
            redis=redis,
            storage=storage,
            settings=settings,
        )
        relay = SharedOutboxRelay(
            outbox_broker=outbox_broker,
            rabbit_broker=broker,
            engine=engine,
            queues=RELAY_QUEUES,
            exchanges={BOT_COMMAND_EXCHANGE: BOT_COMMAND_FANOUT},
        )
        await broker.start()
        await relay.start()
        if relay.task is not None:
            ctx.supervisor.watch(relay.task)
        loops: list[asyncio.Task[None]] = [
            asyncio.create_task(
                _scan_loop(session_factory, redis, outbox_broker), name="userbot-due-scan"
            ),
            asyncio.create_task(
                _heartbeat_loop(redis, settings.observability.heartbeat_ttl_seconds),
                name="userbot-worker-heartbeat",
            ),
        ]
        for loop in loops:
            ctx.supervisor.watch(loop)
        try:
            yield
        finally:
            for loop in loops:
                loop.cancel()
            pending: list[Coroutine[Any, Any, Any]] = [relay.stop()]
            async with asyncio.timeout(6):
                await asyncio.gather(*loops, *pending, return_exceptions=True)
