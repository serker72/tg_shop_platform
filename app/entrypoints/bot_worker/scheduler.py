"""``bot_worker`` component: broker with task subscribers + :class:`SchedulerRunner`."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Final

import structlog
from faststream_outbox import OutboxBroker
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.observability.broker import build_rabbit_broker
from app.core.process import ServiceContext
from app.core.scheduler import (
    RabbitTaskPublisher,
    SchedulerCollector,
    SchedulerRunner,
    SchedulerStats,
    TaskRegistry,
)
from app.entrypoints.bot_worker.billing import (
    declare_billing_topology,
    register_billing_consumer,
)
from app.entrypoints.bot_worker.commands import (
    InMemoryCommandDeduplicator,
    declare_bot_command_topology,
    register_bot_command_consumer,
)
from app.entrypoints.bot_worker.mailings import (
    declare_mailing_topology,
    register_mailing_consumer,
)
from app.entrypoints.bot_worker.tenant_logs import (
    TenantLogConsumer,
    declare_tenant_log_topology,
    register_tenant_log_consumer,
)
from app.modules.billing.publisher import BILLING_EVENTS_QUEUE
from app.modules.billing.tasks import register_billing_tasks
from app.modules.bot_manager.commands import BOT_COMMAND_EXCHANGE, BOT_COMMAND_FANOUT
from app.modules.bot_manager.tasks import register_proxy_tasks
from app.modules.bot_manager.worker import BotWorker
from app.modules.mailings.metrics import MailingsMetrics
from app.modules.mailings.publisher import MAILING_QUEUE
from app.modules.orders.tasks import register_orders_tasks
from app.modules.userbot.publisher import USERBOT_QUEUE
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.infrastructure.outbox import OUTBOX_QUEUE, SharedOutboxRelay
from app.shared_kernel.infrastructure.tenant_log_events import TENANT_LOG_QUEUE, TenantLogPublisher

BOT_RUNTIME_READINESS = "bot_runtime"

#: Every queue the single production relay must fetch (task-18 step 14 regression):
#: bot.commands (fanout via ``exchanges``) AND bot.mailings (durable shared queue,
#: direct publish). Omitting bot.mailings left mailing outbox rows unclaimed forever.
#: ``tenant.logs`` (milestone III, tenant-log-streams W1): publisher gate + consumer (W3).
RELAY_QUEUES: Final = (
    OUTBOX_QUEUE,
    MAILING_QUEUE,
    BILLING_EVENTS_QUEUE,
    USERBOT_QUEUE,
    TENANT_LOG_QUEUE,
)


@asynccontextmanager
async def scheduler_component(
    ctx: ServiceContext, *, worker: BotWorker | None = None
) -> AsyncIterator[None]:
    """Run task subscribers independently of the optional bot command transport.

    Without a worker the scheduler and relay still run; unroutable commands
    stay in the SQL outbox for retry. Both transports share one broker.
    """
    settings = ctx.settings
    redis = await ctx.container.get(Redis)
    session_factory = await ctx.container.get(async_sessionmaker[AsyncSession])

    registry = TaskRegistry()
    runtime_ready = ctx.readiness_registry
    runtime_gate = (
        runtime_ready.readiness.get(BOT_RUNTIME_READINESS) if runtime_ready is not None else None
    )
    if runtime_gate is None:
        runtime_gate = (
            runtime_ready.register_readiness(BOT_RUNTIME_READINESS) if runtime_ready else None
        )
    if runtime_gate is not None:
        runtime_gate.set_not_ready()
    if worker is None:
        structlog.get_logger(__name__).warning(
            "bot_command_consumer_paused",
            readiness=BOT_RUNTIME_READINESS,
            reason="runtime_adapter_unavailable",
        )
    # aio-pika calls on_reconnected after robust channels restore queues,
    # bindings and consumers; TCP connectivity alone is insufficient.
    connected = True
    initialized = False
    closing = False

    def update_gate() -> None:
        if runtime_gate is not None:
            if connected and initialized and not closing:
                runtime_gate.set_ready()
            else:
                runtime_gate.set_not_ready()

    def disconnected(_: object, _error: BaseException | None) -> None:
        nonlocal connected
        connected = False
        update_gate()

    def restored(_: object) -> None:
        nonlocal connected
        connected = True
        update_gate()

    broker = (
        build_rabbit_broker(settings, on_close=disconnected, on_reconnected=restored)
        if worker is not None
        else build_rabbit_broker(settings)
    )
    register_proxy_tasks(
        registry, broker, settings=settings, session_factory=session_factory, redis=redis
    )
    outbox_broker = await ctx.container.get(OutboxBroker)
    register_billing_tasks(
        registry,
        broker,
        settings=settings,
        session_factory=session_factory,
        outbox=outbox_broker,
        tenant_log=TenantLogPublisher(outbox_broker),
    )
    # task-10 §7: redelivery of paid-but-undelivered orders (same rules as billing).
    register_orders_tasks(
        registry,
        broker,
        settings=settings,
        session_factory=session_factory,
        storage=await ctx.container.get(StorageService),
        redis=redis,
    )
    stats = SchedulerStats()
    ctx.metrics.registry.register(SchedulerCollector(stats, registry.names))
    # RabbitBroker.__aenter__ only connects; it does not start subscribers.
    # Declare the DLQ and register the command consumer before broker.start(),
    # which is the point where FastStream activates delivery.
    # D1 (fix-plan 3): the log bot session of the tenant log consumer is closed AFTER the broker
    # stop (LIFO of the exit stack) - ``stop`` drains the in-flight deliveries, which must not
    # hit a closed aiohttp session (dead letter) or reopen it (leak). A no-op until the consumer
    # is registered.
    tenant_log_consumer: TenantLogConsumer | None = None

    async def close_log_bot(*_: object) -> None:
        if tenant_log_consumer is not None:
            async with asyncio.timeout(3):
                await tenant_log_consumer.aclose()

    async with AsyncExitStack() as broker_stack:
        if worker is None:
            broker_stack.push_async_exit(close_log_bot)
            await broker_stack.enter_async_context(broker)
        else:

            async def close_broker(*_: object) -> None:
                async with asyncio.timeout(18):
                    await broker.stop()

            # Register before connect, including cancellation during the first connection.
            # LIFO: ``broker.stop()`` runs first, ``close_log_bot`` after it (D1).
            broker_stack.push_async_exit(close_log_bot)
            broker_stack.push_async_exit(close_broker)
            await broker.connect()
        await declare_bot_command_topology(broker)
        # Mailings (task 13b): durable shared queue, competing consumers; registered
        # before broker.start() and NOT gated by bot_runtime (delivery needs no polling).
        await declare_mailing_topology(broker)
        register_mailing_consumer(
            broker,
            session_factory=session_factory,
            redis=redis,
            settings=settings,
            storage=await ctx.container.get(StorageService),
            metrics=MailingsMetrics(ctx.metrics.registry),
            tenant_log=TenantLogPublisher(outbox_broker),
        )
        # Billing events (task-09): durable shared queue + DLQ, registered before
        # broker.start() and NOT gated by bot_runtime (same rule as mailings).
        await declare_billing_topology(broker)
        register_billing_consumer(broker, session_factory=session_factory, settings=settings)
        # Tenant log streams (milestone III, W1/W3): durable queue + DLQ declared before
        # broker.start(); the consumer is not gated by bot_runtime either.
        await declare_tenant_log_topology(broker)
        # (W3) per-chat limiter, RetryAfter wait, permanent-error auto-disable of the channel.
        tenant_log_consumer = register_tenant_log_consumer(
            broker,
            session_factory=session_factory,
            storage=await ctx.container.get(StorageService),
            redis=redis,
            settings=settings,
        )
        relay = SharedOutboxRelay(
            outbox_broker=outbox_broker,
            rabbit_broker=broker,
            engine=await ctx.container.get(AsyncEngine),
            queues=RELAY_QUEUES,
            exchanges={BOT_COMMAND_EXCHANGE: BOT_COMMAND_FANOUT},
        )
        renew = reconcile = None
        if worker is not None:
            register_bot_command_consumer(broker, worker, InMemoryCommandDeduplicator())
            renew = asyncio.create_task(worker.renew_loop(), name="bot-lease-renew")
            ctx.supervisor.watch(renew)
        try:
            await broker.start()
            if worker is not None:
                await worker.reconcile(strict=True)
                reconcile = asyncio.create_task(worker.reconcile_loop(), name="bot-reconcile")
                ctx.supervisor.watch(reconcile)
                initialized = True
                update_gate()
            await relay.start()
            if relay.task is not None:
                ctx.supervisor.watch(relay.task)
            if not settings.scheduler.scheduler_enabled:
                yield
                return
            runner = SchedulerRunner(
                registry,
                redis,
                RabbitTaskPublisher(broker),
                stats=stats,
                tick_seconds=settings.scheduler.scheduler_tick_seconds,
                heartbeat_ttl=settings.observability.heartbeat_ttl_seconds,
            )
            async with AsyncExitStack() as scheduler_stack:
                tasks = await scheduler_stack.enter_async_context(runner.running())
                for task in tasks:
                    ctx.supervisor.watch(task)
                try:
                    yield
                finally:
                    closing = True
                    update_gate()
                    if worker is not None:
                        worker.close_admission()
                    async with asyncio.timeout(3):
                        await scheduler_stack.aclose()
        finally:
            closing = True
            update_gate()
            if worker is not None:
                worker.close_admission()
            try:
                async with asyncio.timeout(12):
                    if reconcile is not None:
                        reconcile.cancel()
                        await asyncio.gather(reconcile, return_exceptions=True)
                    if worker is not None:
                        await worker.shutdown()
            finally:
                if renew is not None:
                    renew.cancel()
                async with asyncio.timeout(3):
                    await asyncio.gather(
                        relay.stop(),
                        *((renew,) if renew is not None else ()),
                        return_exceptions=True,
                    )
