"""bot_worker heartbeat and master_bot readiness against the real test stack (task 13)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy.pool import NullPool

from app.core.config import Settings
from app.core.observability.health import (
    HeartbeatRegistry,
    build_health_checker,
    has_live_heartbeat,
    heartbeat_key,
    publish_heartbeat,
)
from app.core.observability.providers import build_probe_storage_client
from app.modules.bot_manager.metrics import ProxyPoolState
from app.modules.bot_manager.models import BOT_STATUSES, PROXY_STATUSES
from app.modules.bot_manager.pool_metrics import ProxyPoolMonitor
from app.modules.bot_manager.worker import WORKER_HEARTBEAT
from app.shared_kernel.infrastructure.database import build_engine
from app.shared_kernel.infrastructure.storage.minio import MinIOStorage, build_minio_client
from tests.integration._guards import assert_test_database

pytestmark = [pytest.mark.integration, pytest.mark.req("R-II.11", "S-II.8")]


def _ensure_bucket(settings: Settings) -> None:
    client = build_minio_client(settings)
    bucket = settings.storage.resolved_bucket(settings.minio)
    try:
        client.head_bucket(Bucket=bucket)
    except Exception:  # noqa: BLE001 - fresh stack has no bucket yet
        client.create_bucket(Bucket=bucket)
    finally:
        client.close()


@pytest.fixture
async def heartbeat_redis(redis_client: Any) -> AsyncIterator[Any]:
    await redis_client.unlink(heartbeat_key(WORKER_HEARTBEAT))
    yield redis_client
    await redis_client.unlink(heartbeat_key(WORKER_HEARTBEAT))


async def test_heartbeat_zset_refresh_and_ttl_expiry(
    settings: Settings, heartbeat_redis: Any
) -> None:
    assert_test_database(settings)
    key = heartbeat_key(WORKER_HEARTBEAT)
    assert await publish_heartbeat(heartbeat_redis, WORKER_HEARTBEAT, "i-1", ttl=10)
    assert await heartbeat_redis.type(key) == b"zset"
    assert 0 < await heartbeat_redis.ttl(key) <= 10
    first = await heartbeat_redis.zscore(key, "i-1")
    assert first is not None
    # A repeated beat refreshes the score of the same instance (no duplicate members).
    assert await publish_heartbeat(heartbeat_redis, WORKER_HEARTBEAT, "i-1", ttl=10)
    assert await heartbeat_redis.zcard(key) == 1
    assert await heartbeat_redis.zscore(key, "i-1") >= first
    assert await has_live_heartbeat(heartbeat_redis, WORKER_HEARTBEAT, ttl=10)
    # EXPIRE follows the last beat: once every instance is silent for the TTL, the ZSET goes.
    assert await publish_heartbeat(heartbeat_redis, WORKER_HEARTBEAT, "i-1", ttl=1)
    await asyncio.sleep(1.2)
    assert await heartbeat_redis.exists(key) == 0
    assert not await has_live_heartbeat(heartbeat_redis, WORKER_HEARTBEAT, ttl=10)


async def test_master_bot_readiness_degraded_without_worker(
    settings: Settings, migrated_db: Any, heartbeat_redis: Any
) -> None:
    assert_test_database(settings)
    engine = build_engine(settings, poolclass=NullPool)
    _ensure_bucket(settings)
    storage = MinIOStorage(client=build_probe_storage_client(settings), settings=settings)
    registry = HeartbeatRegistry()
    # Q20: the worker heartbeat is registered as non-critical in master_bot.
    registry.register(WORKER_HEARTBEAT, required=False)
    checker = build_health_checker(
        settings, engine=engine, redis=heartbeat_redis, storage=storage, heartbeats=registry
    )
    try:
        report = await checker.run()
        check = next(c for c in report.checks if c.name == f"heartbeat:{WORKER_HEARTBEAT}")
        assert check.status == "degraded", report.as_dict()
        assert report.ready is True  # HTTP does not fail

        await publish_heartbeat(heartbeat_redis, WORKER_HEARTBEAT, "i-1", ttl=10)
        report = await checker.run()
        assert report.status == "ok", report.as_dict()
    finally:
        await engine.dispose()


async def test_heartbeat_zset_two_instances_prunes_stale(heartbeat_redis: Any) -> None:
    """Scale: two instances coexist; a stale member is pruned while the second stays alive."""
    key = heartbeat_key(WORKER_HEARTBEAT)
    await publish_heartbeat(heartbeat_redis, WORKER_HEARTBEAT, "i-1", ttl=10, now=1000.0)
    await publish_heartbeat(heartbeat_redis, WORKER_HEARTBEAT, "i-2", ttl=10, now=1005.0)
    members = await heartbeat_redis.zrange(key, 0, -1)
    assert members == [b"i-1", b"i-2"]
    # i-2 beats again at 1020: i-1 (silent > ttl) is pruned, i-2 stays live.
    await publish_heartbeat(heartbeat_redis, WORKER_HEARTBEAT, "i-2", ttl=10, now=1020.0)
    assert await heartbeat_redis.zrange(key, 0, -1) == [b"i-2"]
    assert await has_live_heartbeat(heartbeat_redis, WORKER_HEARTBEAT, ttl=10, now=1025.0)


async def test_proxy_pool_monitor_real_pg(settings: Settings, clean_db: Any) -> None:
    """ProxyPoolMonitor runs its real read-only SQL (proxies + bots aggregate)."""
    assert_test_database(settings)
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker

    # Do not depend on global DB emptiness: clear bots/proxies before the asserts
    # (clean_db truncates again after the test). bots first: FK bots.proxy_id -> proxies.
    async with clean_db.begin() as connection:
        await connection.execute(text("DELETE FROM bots"))
        await connection.execute(text("DELETE FROM proxies"))
    factory = async_sessionmaker(clean_db, expire_on_commit=False)
    state = ProxyPoolState()
    monitor = ProxyPoolMonitor(factory, state, max_bots_per_ip=20)
    assert await monitor.check_once()
    snapshot = state.current()
    assert snapshot is not None
    assert snapshot.counts == {
        (status, purpose): 0 for status in PROXY_STATUSES for purpose in ("store_bot", "userbot")
    }
    assert snapshot.bots == dict.fromkeys(BOT_STATUSES, 0)
    assert snapshot.free_capacity == 0
