"""Composition root for polling workers."""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from aiogram import Dispatcher
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from prometheus_client import Counter
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.i18n import build_i18n
from app.core.observability.tracing import AiogramTracingMiddleware
from app.core.process import ServiceContext
from app.entrypoints.bot_worker.scheduler import scheduler_component
from app.modules.bot_manager.runtime import BotSupervisor
from app.modules.bot_manager.worker import BotWorker, worker_heartbeat_forever
from app.modules.logging.ports import ActivityLogger
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.modules.storefront.presentation.tg_client.middlewares import (
    ClientCaptchaMiddleware,
    ClientClickLogMiddleware,
    ClientI18nMiddleware,
    ClientMaintenanceMiddleware,
    CustomerCaptchaGate,
)
from app.modules.storefront.presentation.tg_client.router import (
    LanguageContextCache,
    build_client_router,
    locale_loader,
    start_flow,
)
from app.modules.system.cache import SystemSettingsCache
from app.modules.system.maintenance import MaintenanceGate
from app.shared_kernel.domain.storage import StorageService


def build_dispatcher(
    *,
    redis: Redis,
    session_factory: async_sessionmaker[AsyncSession],
    activity: ActivityLogger,
    default_timezone: str,
    card_storage: StorageService | None = None,
) -> Dispatcher:
    """Shared client-bot Dispatcher (task 12).

    FSM keys are per bot (``DefaultKeyBuilder(with_bot_id=True)``, Q18); outer middleware
    order: tracing -> i18n -> click-log -> maintenance -> captcha (click-log wraps both
    gates: ``result="maintenance"`` / ``result="captcha"``).
    ``default_timezone`` is ``Settings.default_timezone`` (effective customer timezone).
    """
    storage = RedisStorage(redis, key_builder=DefaultKeyBuilder(prefix="fsm", with_bot_id=True))
    dispatcher = Dispatcher(storage=storage)
    dispatcher.update.outer_middleware(AiogramTracingMiddleware())
    i18n = build_i18n()
    language_cache = LanguageContextCache(redis, session_factory)
    dispatcher.update.outer_middleware(
        ClientI18nMiddleware(i18n, locale_loader(session_factory, language_cache))
    )
    dispatcher.update.outer_middleware(ClientClickLogMiddleware(activity))
    gate = MaintenanceGate(SystemSettingsCache(redis, session_factory))
    dispatcher.update.outer_middleware(ClientMaintenanceMiddleware(gate))
    # First-/start captcha (milestone III): after maintenance, before the routers. A correct
    # answer continues with the regular /start flow (upsert -> language choice) + payload.
    # Review W3: the tenant toggle is cached in Redis for 60 s (no DB read when off).
    dispatcher.update.outer_middleware(
        ClientCaptchaMiddleware(
            CustomerCaptchaGate(session_factory, redis),
            redis,
            start_flow(session_factory, i18n),
        )
    )
    dispatcher.include_router(
        build_client_router(session_factory, i18n, default_timezone=default_timezone)
    )
    # Catalog storefront (task-07): pure aiogram Router, no dialog setup in the client.
    dispatcher.include_router(
        build_catalog_router(
            session_factory, i18n, storage=card_storage, activity=activity, redis=redis
        )
    )
    return dispatcher


@asynccontextmanager
async def bot_worker_component(ctx: ServiceContext) -> AsyncIterator[None]:
    # Resolve the app-scoped buffer now; the container drains it after the broker.
    activity = await ctx.container.get(ActivityLogger)
    redis = await ctx.container.get(Redis)
    session_factory = await ctx.container.get(async_sessionmaker[AsyncSession])
    dispatcher = build_dispatcher(
        redis=redis,
        session_factory=session_factory,
        activity=activity,
        default_timezone=ctx.settings.default_timezone,
        card_storage=await ctx.container.get(StorageService),
    )
    counter = Counter(
        "bots_no_proxy_total",
        "Bot starts blocked by an exhausted proxy pool",
        registry=ctx.metrics.registry,
    )
    worker = BotWorker(
        ctx.settings,
        redis,
        session_factory,
        BotSupervisor.from_settings(ctx.settings, metrics=ctx.metrics),
        dispatcher,
        on_no_proxy=counter.inc,
    )
    # Heartbeat of this replica (task 13): supervised like renew/reconcile, cancelled on exit.
    heartbeat = asyncio.create_task(
        worker_heartbeat_forever(redis, ttl=ctx.settings.observability.heartbeat_ttl_seconds),
        name="bot_worker-heartbeat",
    )
    ctx.supervisor.watch(heartbeat)
    try:
        async with scheduler_component(ctx, worker=worker):
            yield
    finally:
        heartbeat.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await heartbeat
