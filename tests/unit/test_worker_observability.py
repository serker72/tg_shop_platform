"""Unit tests of task 13 wave 1: worker heartbeat loop, heartbeat/pool collectors, monitors."""

from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import Mapping
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from prometheus_client import CollectorRegistry
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.exc import SQLAlchemyError

from app.core.observability.health import HeartbeatMonitor
from app.core.observability.metrics import (
    ProxyPoolCollector,
    WorkerHeartbeatCollector,
    build_metrics,
    register_component_metrics,
    render_metrics,
)
from app.core.process import TaskSupervisor
from app.modules.bot_manager.metrics import OutageState, ProxyPoolState
from app.modules.bot_manager.pool_metrics import ProxyPoolMonitor
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.bot_manager.worker import WORKER_HEARTBEAT, worker_heartbeat_forever

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.req("R-II.11")


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class BeatRedis:
    """Pipeline fake of ``publish_heartbeat`` (pattern of test_scheduler_runtime)."""

    def __init__(self) -> None:
        self.beats: list[tuple[str, dict[str, float]]] = []
        self.attempts = 0
        self.error: Exception | None = None
        self._pending: tuple[str, dict[str, float]] = ("", {})

    def pipeline(self, transaction: bool = True) -> BeatRedis:
        return self

    async def __aenter__(self) -> BeatRedis:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    def zadd(self, key: str, mapping: Mapping[str, float]) -> None:
        self._pending = (key, dict(mapping))

    def zremrangebyscore(self, *args: Any) -> None:
        return None

    def expire(self, *args: Any) -> None:
        return None

    async def execute(self) -> list[Any]:
        self.attempts += 1
        if self.error is not None:
            raise self.error
        self.beats.append(self._pending)
        return []


class ZCountRedis:
    """Fake of ``has_live_heartbeat`` (one ZCOUNT per component)."""

    def __init__(self) -> None:
        self.live = {f"heartbeat:{WORKER_HEARTBEAT}"}
        self.error: Exception | None = None
        self.keys: list[str] = []

    async def zcount(self, key: str, minimum: float, maximum: str) -> int:
        self.keys.append(key)
        if self.error is not None:
            raise self.error
        return 1 if key in self.live else 0


async def wait_until(predicate: Any, timeout: float = 3.0) -> None:  # noqa: ASYNC109
    async with asyncio.timeout(timeout):
        while not predicate():  # noqa: ASYNC110 - polling a fake's recorded calls
            await asyncio.sleep(0.01)


async def test_worker_heartbeat_beats_and_survives_redis_errors() -> None:
    redis = BeatRedis()
    task = asyncio.create_task(worker_heartbeat_forever(cast("Redis", redis), ttl=3))
    try:
        await wait_until(lambda: bool(redis.beats))
        key, members = redis.beats[0]
        assert key == "heartbeat:bot_worker"
        # Default instance identity: hostname:pid (same as the scheduler).
        assert list(members) == [f"{socket.gethostname()}:{os.getpid()}"]
        # A rejected write (connection lost / OOM) returns False and never kills the loop.
        redis.error = RedisConnectionError("down")
        await wait_until(lambda: redis.attempts >= 2)
        assert not task.done()
        redis.error = None
        await wait_until(lambda: len(redis.beats) >= 2)
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_worker_heartbeat_stops_gracefully_under_supervisor() -> None:
    supervisor = TaskSupervisor()
    redis = BeatRedis()
    task = supervisor.watch(
        asyncio.create_task(
            worker_heartbeat_forever(cast("Redis", redis), ttl=30, instance="i-1"),
            name="bot_worker-heartbeat",
        )
    )
    await wait_until(lambda: bool(redis.beats))
    # SIGTERM path: begin_shutdown runs before the component cancels its tasks.
    supervisor.begin_shutdown()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert supervisor.exit_code == 0
    assert not supervisor.stop_requested.is_set()


def test_worker_heartbeat_collector_values_and_absent() -> None:
    clock = Clock()
    states = {
        WORKER_HEARTBEAT: OutageState(clock=clock),
        "scheduler": OutageState(clock=clock),
    }
    registry = CollectorRegistry(auto_describe=False)
    registry.register(WorkerHeartbeatCollector(states))
    # Never checked -> absent (telegram_outage semantics).
    assert b"worker_heartbeat_live" not in render_metrics(registry)
    states[WORKER_HEARTBEAT].update(True)
    states["scheduler"].update(False)
    text = render_metrics(registry).decode()
    assert 'worker_heartbeat_live{component="bot_worker"} 1.0' in text
    assert 'worker_heartbeat_live{component="scheduler"} 0.0' in text
    # Stale (> 2 x 15 s poll interval) -> absent again.
    clock.now += 31
    assert b"worker_heartbeat_live" not in render_metrics(registry)


async def test_heartbeat_monitor_polls_and_keeps_old_value_on_error() -> None:
    clock = Clock()
    states = {c: OutageState(clock=clock) for c in (WORKER_HEARTBEAT, "scheduler")}
    redis = ZCountRedis()
    monitor = HeartbeatMonitor(redis, states, ttl=30)
    async with monitor.running() as task:
        assert task.get_name() == "worker-heartbeat-monitor"
        await wait_until(lambda: len(redis.keys) >= 2)
    assert task.cancelled()
    assert states[WORKER_HEARTBEAT].current() == 1
    assert states["scheduler"].current() == 0
    # Redis failure: check_once is False, the cached value survives until it goes stale.
    redis.error = RedisConnectionError("down")
    assert not await monitor.check_once()
    assert states[WORKER_HEARTBEAT].current() == 1
    clock.now += 31
    assert states[WORKER_HEARTBEAT].current() is None


def test_proxy_pool_collector_snapshot_and_absent() -> None:
    clock = Clock()
    state = ProxyPoolState(clock=clock)
    registry = CollectorRegistry(auto_describe=False)
    registry.register(ProxyPoolCollector(state))
    assert b"proxies" not in render_metrics(registry)
    assert b"proxy_free_capacity" not in render_metrics(registry)
    state.update(
        {
            ("active", "store_bot"): 2,
            ("quarantine", "store_bot"): 1,
            ("banned", "store_bot"): 0,
            ("active", "userbot"): 0,
            ("quarantine", "userbot"): 3,
            ("banned", "userbot"): 0,
        },
        17,
        {"stopped": 4, "starting": 0, "running": 3, "invalid_token": 1, "error": 0},
    )
    text = render_metrics(registry).decode()
    assert 'proxies{purpose="store_bot",status="active"} 2.0' in text
    assert 'proxies{purpose="store_bot",status="quarantine"} 1.0' in text
    assert 'proxies{purpose="store_bot",status="banned"} 0.0' in text
    assert 'proxies{purpose="userbot",status="quarantine"} 3.0' in text
    assert "proxy_free_capacity 17.0" in text
    assert 'bots{status="running"} 3.0' in text
    assert 'bots{status="stopped"} 4.0' in text
    assert 'bots{status="invalid_token"} 1.0' in text
    clock.now += 31
    stale = render_metrics(registry)
    assert b"proxies" not in stale
    assert b"proxy_free_capacity" not in stale
    assert b"bots" not in stale


class FakeSession:
    def __init__(self, bot_rows: list[Any] | None = None) -> None:
        self._bot_rows = bot_rows or []

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def execute(self, stmt: Any) -> Any:
        return SimpleNamespace(all=lambda: self._bot_rows)


def _factory(bot_rows: list[Any] | None = None) -> Any:
    return cast("async_sessionmaker[AsyncSession]", lambda: FakeSession(bot_rows))


async def test_proxy_pool_monitor_counts_and_per_proxy_clamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [
        (SimpleNamespace(status="active", purpose="store_bot", max_bindings=20), 25),
        (SimpleNamespace(status="active", purpose="store_bot", max_bindings=20), 3),
        (SimpleNamespace(status="quarantine", purpose="store_bot", max_bindings=20), 7),
        (SimpleNamespace(status="banned", purpose="store_bot", max_bindings=20), 0),
        # userbot proxies never contribute free store capacity (D3-a)
        (SimpleNamespace(status="active", purpose="userbot", max_bindings=1), 0),
        # effective limit LEAST(env cap, max_bindings) (D1-a): 5 - 3 = 2 free slots
        (SimpleNamespace(status="active", purpose="store_bot", max_bindings=5), 3),
    ]

    async def fake_list(self: ProxyRepository) -> list[Any]:
        return rows

    monkeypatch.setattr(ProxyRepository, "list_with_load", fake_list)
    state = ProxyPoolState(clock=Clock())
    monitor = ProxyPoolMonitor(
        _factory([("running", 3), ("stopped", 2)]), state, max_bots_per_ip=20
    )
    assert await monitor.check_once()
    snapshot = state.current()
    assert snapshot is not None
    assert snapshot.counts == {
        ("active", "store_bot"): 3,
        ("quarantine", "store_bot"): 1,
        ("banned", "store_bot"): 1,
        ("active", "userbot"): 1,
        ("quarantine", "userbot"): 0,
        ("banned", "userbot"): 0,
    }
    assert snapshot.free_capacity == 19  # 0 (overloaded clamp) + 17 + 2
    assert snapshot.bots == {
        "stopped": 2,
        "starting": 0,
        "running": 3,
        "invalid_token": 0,
        "error": 0,
    }


async def test_proxy_pool_monitor_failure_and_timeout_keep_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = ProxyPoolState(clock=Clock())
    state.update({("active", "store_bot"): 1}, 5)

    async def broken(self: ProxyRepository) -> list[Any]:
        raise SQLAlchemyError("down")

    monkeypatch.setattr(ProxyRepository, "list_with_load", broken)
    monitor = ProxyPoolMonitor(_factory(), state, max_bots_per_ip=20)
    assert not await monitor.check_once()
    snapshot = state.current()
    assert snapshot is not None and snapshot.free_capacity == 5

    async def hanging(self: ProxyRepository) -> list[Any]:
        await asyncio.sleep(3600)
        return []

    monkeypatch.setattr(ProxyRepository, "list_with_load", hanging)
    slow = ProxyPoolMonitor(_factory(), state, max_bots_per_ip=20, timeout_seconds=0.01)
    assert not await slow.check_once()
    assert state.current() is not None


async def test_proxy_pool_monitor_recovers_after_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock()
    state = ProxyPoolState(clock=clock)

    async def fake_list(self: ProxyRepository) -> list[Any]:
        return [(SimpleNamespace(status="active", purpose="store_bot", max_bindings=20), 1)]

    monkeypatch.setattr(ProxyRepository, "list_with_load", fake_list)
    monitor = ProxyPoolMonitor(_factory([("running", 1)]), state, max_bots_per_ip=20)
    assert await monitor.check_once()
    assert state.current() is not None
    clock.now += 31
    assert state.current() is None  # stale -> absent
    assert await monitor.check_once()  # a fresh poll restores the series
    assert state.current() is not None


def test_register_component_metrics_owners() -> None:
    master = build_metrics(component="master_bot")
    register_component_metrics(
        master,
        component="master_bot",
        heartbeat_states={WORKER_HEARTBEAT: OutageState()},
        pool_state=ProxyPoolState(),
    )
    # Nothing checked yet: collectors registered but series absent, scrape still works.
    assert b"worker_heartbeat_live" not in render_metrics(master.registry)
    worker = build_metrics(component="bot_worker")
    register_component_metrics(
        worker,
        component="bot_worker",
        heartbeat_states={WORKER_HEARTBEAT: OutageState()},
        pool_state=ProxyPoolState(),
    )
    text = render_metrics(worker.registry)
    assert b"worker_heartbeat_live" not in text
    assert b"proxy_free_capacity" not in text
    assert b"proxy_probe_total" in text
