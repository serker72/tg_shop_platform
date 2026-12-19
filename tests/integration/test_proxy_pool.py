"""ProxyPoolService / ProxyHealthTracker against the test PostgreSQL and Redis (DB 15).

The service commits itself: service tests use ``clean_db`` (real commits, truncated after
the test) and fresh sessions per call (separate connections, ``NullPool``); data is passed
between steps as ids.
"""

# ruff: noqa: S608

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from alembic import command
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import ProxySettings
from app.modules.bot_manager.lease import BotLease
from app.modules.bot_manager.metrics import FAILURE_VERDICTS, LabeledCounter
from app.modules.bot_manager.models import (
    PROXY_PURPOSE_STORE_BOT,
    PROXY_PURPOSE_USERBOT,
    Bot,
    Proxy,
)
from app.modules.bot_manager.proxy_health import ProxyHealthTracker, strike_key
from app.modules.bot_manager.proxy_repository import ProxyRepository
from app.modules.bot_manager.proxy_service import (
    INVALID_PROXY_CAPACITY,
    INVALID_PROXY_PURPOSE,
    PROXY_CAPACITY_BELOW_LOAD,
    PROXY_IN_USE,
    PROXY_NOT_FOUND,
    PROXY_STATUS_CHANGED,
    NoProxyAvailableError,
    ProxyPoolService,
    ProxyVersion,
    proxy_url_hash,
)
from app.modules.bot_manager.security import token_hash
from app.modules.iam.permissions import SEED_PERMISSION_SLUGS
from app.modules.iam.superuser import SuperuserInstaller
from app.modules.userbot.service import UserbotService
from app.shared_kernel.domain.exceptions import (
    DomainError,
    EntityAlreadyExistsError,
    EntityNotFoundError,
    PermissionDeniedError,
)
from tests.integration.conftest import Query
from tests.integration.conftest import run_alembic as _alembic
from tests.integration.test_iam_models import _tenant

pytestmark = [pytest.mark.integration, pytest.mark.req("R-II.14", "S-II.11")]

ACTOR = 777_000


class _Allow:
    def __init__(self) -> None:
        self.slugs: list[str] = []

    async def require(self, telegram_user_id: int, slug: str, tenant_id: Any = None) -> None:
        self.slugs.append(slug)


class _Deny:
    async def require(self, telegram_user_id: int, slug: str, tenant_id: Any = None) -> None:
        raise PermissionDeniedError("denied", code="permission_denied")


class _DownRedis:
    async def set(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisConnectionError("down")

    async def mget(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisConnectionError("down")

    async def delete(self, *args: Any, **kwargs: Any) -> Any:
        raise RedisConnectionError("down")


def _settings(**overrides: Any) -> ProxySettings:
    values: dict[str, Any] = {
        "proxy_max_bots_per_ip": 2,
        "proxy_strikes_to_quarantine": 2,
        "proxy_quarantine_days": 7,
        "proxy_strike_window_seconds": 3600,
        "proxy_failure_threshold": 5,
        "proxy_outage_ratio": 0.5,
    }
    values.update(overrides)
    return ProxySettings.model_validate(values)


@pytest.fixture
async def redis(redis_client: Any) -> AsyncIterator[Any]:
    async def drop() -> None:
        keys = [key async for key in redis_client.scan_iter(match="proxy:*", count=500)]
        if keys:
            await redis_client.delete(*keys)

    await drop()
    yield redis_client
    await drop()


@pytest.fixture
def factory(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


class Pool:
    def __init__(
        self, factory: async_sessionmaker[AsyncSession], redis: Any, settings: ProxySettings
    ) -> None:
        self.factory = factory
        self.settings = settings
        self.verdicts = LabeledCounter(FAILURE_VERDICTS)
        self.tracker = ProxyHealthTracker(
            redis, window_seconds=settings.proxy_strike_window_seconds, ok_throttle_seconds=0
        )

    async def call(
        self, method: str, *args: Any, tracker: Any = None, perms: Any = None, **kwargs: Any
    ) -> Any:
        async with self.factory() as session:
            service = ProxyPoolService(
                session,
                self.settings,
                tracker or self.tracker,
                permissions=perms,
                verdicts=self.verdicts,
            )
            return await getattr(service, method)(*args, **kwargs)

    async def sql(self, statement: str, **params: Any) -> Any:
        async with self.factory() as session:
            result: Any = await session.execute(text(statement), params)
            rows = result.all() if result.returns_rows else None
            await session.commit()
            return rows


async def _seed(
    factory: async_sessionmaker[AsyncSession],
    proxies: int,
    bots: int,
    strikes: list[int] | None = None,
    purposes: list[str] | None = None,
) -> tuple[list[uuid.UUID], list[uuid.UUID]]:
    async with factory() as session:
        tenant = await _tenant(session)
        proxy_rows = []
        for index in range(proxies):
            url = f"socks5://user:pass@10.9.0.{index + 1}:1080"
            purpose = (purposes or [PROXY_PURPOSE_STORE_BOT] * proxies)[index]
            proxy_rows.append(
                Proxy(
                    url=url,
                    url_hash=proxy_url_hash(url),
                    strike_count=(strikes or [0] * proxies)[index],
                    purpose=purpose,
                    max_bindings=1 if purpose == PROXY_PURPOSE_USERBOT else 20,
                )
            )
        bot_rows = [
            Bot(
                tenant_id=tenant.id,
                telegram_bot_id=880_000 + index,
                encrypted_token=f"{index}:tok",
                token_hash=token_hash(f"{index}:tok"),
            )
            for index in range(bots)
        ]
        session.add_all([*proxy_rows, *bot_rows])
        await session.flush()
        ids = [p.id for p in proxy_rows], [b.id for b in bot_rows]
        await session.commit()
    return ids


async def _userbot_tenant(pool: Pool) -> uuid.UUID:
    rows = await pool.sql(
        "INSERT INTO tenants (id, slug, name) VALUES (gen_random_uuid(), :s, 'UB') RETURNING id",
        s=f"ub-{uuid.uuid4().hex[:8]}",
    )
    return cast(uuid.UUID, rows[0][0])


async def _onboard(pool: Pool, tenant_id: uuid.UUID, actor: int) -> uuid.UUID:
    """Reserve a userbot proxy via production onboarding (creates the LIVE session)."""
    async with pool.factory() as session:
        row = await UserbotService(session).start_onboarding(tenant_id, "+79990000000", actor)
        await session.commit()
        return row.id


async def _revoke(pool: Pool, session_id: uuid.UUID, tenant_id: uuid.UUID) -> None:
    async with pool.factory() as session:
        await UserbotService(session).revoke_session(session_id, tenant_id)
        await session.commit()


def _slow_count(monkeypatch: pytest.MonkeyPatch) -> None:
    """Widen the window between the proxy lock and the bind: without ``FOR UPDATE`` every
    parallel assignment would see the same count and overfill the proxy."""
    original = ProxyRepository.bot_count

    async def slow(self: ProxyRepository, proxy_id: uuid.UUID) -> int:
        await asyncio.sleep(0.05)
        return await original(self, proxy_id)

    monkeypatch.setattr(ProxyRepository, "bot_count", slow)


async def test_parallel_assignment_respects_limit(
    factory: Any, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _slow_count(monkeypatch)
    pool = Pool(factory, redis, _settings(proxy_max_bots_per_ip=3))
    (proxy,), bots = await _seed(factory, 1, 10)
    results = await asyncio.gather(
        *(pool.call("assign_proxy", bot) for bot in bots), return_exceptions=True
    )
    kinds = sorted(type(r).__name__ for r in results)
    assert kinds == ["NoProxyAvailableError"] * 7 + ["UUID"] * 3
    rows = await pool.sql("SELECT count(*) FROM bots WHERE proxy_id = :p", p=proxy)
    assert rows[0][0] == 3


async def test_parallel_assignment_and_ban_do_not_deadlock(
    factory: Any, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _slow_count(monkeypatch)
    pool = Pool(factory, redis, _settings(proxy_max_bots_per_ip=10, proxy_strikes_to_quarantine=1))
    (a, b), bots = await _seed(factory, 2, 6)
    calls = [pool.call("assign_proxy", bot) for bot in bots]
    calls.insert(2, pool.call("ban", a, ACTOR, perms=_Allow()))
    calls.insert(4, pool.call("register_strike", b, "TimeoutError"))
    results = await asyncio.wait_for(asyncio.gather(*calls, return_exceptions=True), 60)
    errors = [r for r in results if isinstance(r, BaseException)]
    assert all(isinstance(e, NoProxyAvailableError) for e in errors), errors
    rows = await pool.sql("SELECT count(*) FROM bots WHERE proxy_id IS NOT NULL")
    assert rows[0][0] == 0  # assigned before the ban/quarantine -> released, after -> none
    rows = await pool.sql("SELECT status FROM proxies ORDER BY status")
    assert [r[0] for r in rows] == ["banned", "quarantine"]


async def test_ordering_limit_sticky_release(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings(proxy_max_bots_per_ip=2))
    (a, b), bots = await _seed(factory, 2, 5, strikes=[1, 0])
    # fewer strikes first, then load
    assert await pool.call("assign_proxy", bots[0]) == b
    assert await pool.call("assign_proxy", bots[0]) == b  # sticky
    assert await pool.call("assign_proxy", bots[1]) == b
    assert await pool.call("assign_proxy", bots[2]) == a  # b is full
    assert await pool.call("assign_proxy", bots[3]) == a
    with pytest.raises(NoProxyAvailableError):
        await pool.call("assign_proxy", bots[4])
    assert await pool.call("get_available_proxy") is None
    assert await pool.call("release_proxy", bots[3]) == a
    available = await pool.call("get_available_proxy")
    assert available is not None and available.id == a


async def test_sticky_proxy_left_when_quarantined(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings(proxy_max_bots_per_ip=5))
    (a, b), (bot,) = await _seed(factory, 2, 1)
    first = await pool.call("assign_proxy", bot)
    await pool.sql("UPDATE proxies SET status = 'quarantine' WHERE id = :p", p=first)
    assert await pool.call("assign_proxy", bot) == ({a, b} - {first}).pop()


async def test_strike_dedup_quarantine_and_rehabilitate(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings(proxy_max_bots_per_ip=5))
    (a,), bots = await _seed(factory, 1, 2)  # both bots land on ``a``
    for bot in bots:
        await pool.call("assign_proxy", bot)
    first = await pool.call("register_strike", a, "TelegramNetworkError")
    assert first.applied and not first.quarantined
    second = await pool.call("register_strike", a, "TelegramNetworkError")
    assert not second.applied  # same window
    await redis.delete(strike_key(a))  # next window
    third = await pool.call("register_strike", a, "TelegramNetworkError")
    assert third.quarantined
    assert set(third.released_bot_ids) == set(bots)
    rows = await pool.sql(
        "SELECT status, strike_count, last_ban_at FROM proxies WHERE id = :p", p=a
    )
    assert rows[0][0] == "quarantine" and rows[0][1] == 2 and rows[0][2] is not None
    rows = await pool.sql("SELECT count(*) FROM bots WHERE proxy_id IS NOT NULL")
    assert rows[0][0] == 0
    audit = await pool.sql(
        "SELECT action, actor_type FROM audit_logs WHERE entity_id = :p ORDER BY created_at", p=a
    )
    assert [tuple(r) for r in audit] == [
        ("proxy.strike", "system"),
        ("proxy.quarantine", "system"),
    ]
    now = datetime.now(UTC)
    assert await pool.call("rehabilitate", now) == 0  # too early
    later = now + timedelta(days=8)
    assert await pool.call("rehabilitate", later) == 1
    assert await pool.call("rehabilitate", later) == 0  # idempotent
    rows = await pool.sql("SELECT status, strike_count FROM proxies WHERE id = :p", p=a)
    assert tuple(rows[0]) == ("active", 0)


async def test_strike_dedup_falls_back_to_last_strike_at(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (a, _b), _ = await _seed(factory, 2, 0)
    down = ProxyHealthTracker(_DownRedis(), window_seconds=3600)
    assert (await pool.call("register_strike", a, "x", tracker=down)).applied
    assert not (await pool.call("register_strike", a, "x", tracker=down)).applied


async def test_on_delete_set_null(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (a,), (bot,) = await _seed(factory, 1, 1)
    await pool.call("assign_proxy", bot)
    await pool.sql("DELETE FROM proxies WHERE id = :p", p=a)
    rows = await pool.sql("SELECT proxy_id FROM bots WHERE id = :b", b=bot)
    assert rows[0][0] is None


async def test_correlation_strike_when_others_ok(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (a, b), _ = await _seed(factory, 2, 0)
    await pool.tracker.mark_ok(b)
    await pool.tracker.mark_fail(a)
    verdict = await pool.call("report_failure", a, TimeoutError())
    assert verdict.verdict == "strike"
    rows = await pool.sql("SELECT strike_count, last_error FROM proxies WHERE id = :p", p=a)
    assert tuple(rows[0]) == (1, "TimeoutError")
    assert (await pool.call("report_failure", a, TimeoutError())).verdict == "deduplicated"
    assert pool.verdicts.snapshot()["strike"] == 1


async def test_second_window_report_failure_quarantines_without_restart(
    factory: Any, redis: Any
) -> None:
    """R-II.14: a continuous failure series reports every window (runtime resets its counter);
    window 2 gives strike 2 -> quarantine + bots released, without a runner RESTART."""
    pool = Pool(factory, redis, _settings(proxy_max_bots_per_ip=5))
    (a, b), bots = await _seed(factory, 2, 2)
    for bot in bots:
        await pool.sql("UPDATE bots SET proxy_id = :p WHERE id = :bot", p=a, bot=bot)
    await pool.tracker.mark_ok(b)  # real traffic of the second ACTIVE proxy (correlation)
    await pool.tracker.mark_fail(a)
    first = await pool.call("report_failure", a, TimeoutError())
    assert first.verdict == "strike" and not first.released_bot_ids
    # the dedup key carries a real TTL (SET NX EX): it expires on its own next window
    assert 0 < await redis.ttl(strike_key(a)) <= 3600
    # same window: the service-side SET NX EX dedup still holds
    assert (await pool.call("report_failure", a, TimeoutError())).verdict == "deduplicated"
    await redis.delete(strike_key(a))  # next window, no RESTART
    second = await pool.call("report_failure", a, TimeoutError())
    assert second.verdict == "strike"
    assert set(second.released_bot_ids) == set(bots)
    rows = await pool.sql("SELECT status, strike_count FROM proxies WHERE id = :p", p=a)
    assert tuple(rows[0]) == ("quarantine", 2)
    rows = await pool.sql("SELECT count(*) FROM bots WHERE proxy_id IS NOT NULL")
    assert rows[0][0] == 0


async def test_correlation_outage_when_all_fail(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (a, b), _ = await _seed(factory, 2, 0)
    await pool.tracker.mark_ok(b)
    await pool.tracker.mark_fail(b)  # newer fail wins
    await pool.tracker.mark_fail(a)
    assert (await pool.call("report_failure", a, TimeoutError())).verdict == "outage"
    assert await pool.tracker.outage_active()
    assert 0 < await redis.ttl("proxy:outage") <= 3600
    rows = await pool.sql("SELECT sum(strike_count) FROM proxies")
    assert rows[0][0] == 0
    # another process (own tracker, no local state) clears the shared key
    other = ProxyHealthTracker(redis, window_seconds=3600)
    assert await other.mark_ok(b)
    assert not await pool.tracker.outage_active()


async def test_correlation_outage_without_ok_marks(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (a, _b, _c), _ = await _seed(factory, 3, 0)
    assert (await pool.call("report_failure", a, TimeoutError())).verdict == "outage"


async def test_correlation_single_proxy(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (a,), _ = await _seed(factory, 1, 0)
    assert (await pool.call("report_failure", a, TimeoutError())).verdict == "single_proxy"
    rows = await pool.sql("SELECT strike_count FROM proxies")
    assert rows[0][0] == 0


async def test_correlation_redis_down_is_fail_closed(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (a, b), _ = await _seed(factory, 2, 0)
    await pool.tracker.mark_ok(b)
    down = ProxyHealthTracker(_DownRedis(), window_seconds=3600)
    verdict = await pool.call("report_failure", a, TimeoutError(), tracker=down)
    assert verdict.verdict == "error"
    assert pool.verdicts.snapshot()["error"] == 1
    rows = await pool.sql("SELECT sum(strike_count) FROM proxies")
    assert rows[0][0] == 0


async def test_report_failure_strike_without_redis_fallback(factory: Any, redis: Any) -> None:
    """Health readable, strike key not: no PG fallback inside ``report_failure``."""
    pool = Pool(factory, redis, _settings())
    (a, b), _ = await _seed(factory, 2, 0)
    await pool.tracker.mark_ok(b)

    class _NoStrikeKey(ProxyHealthTracker):
        async def try_acquire_strike(
            self, proxy_id: uuid.UUID, *, lease: BotLease | None = None
        ) -> str | None:
            raise RedisConnectionError("down")

    tracker = _NoStrikeKey(redis, window_seconds=3600)
    assert (await pool.call("report_failure", a, None, tracker=tracker)).verdict == "error"
    rows = await pool.sql("SELECT strike_count FROM proxies WHERE id = :p", p=a)
    assert rows[0][0] == 0


async def test_failed_strike_frees_dedup_key(
    factory: Any, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = Pool(factory, redis, _settings())
    (a, _b), _ = await _seed(factory, 2, 0)

    async def boom(self: ProxyRepository, proxy_id: uuid.UUID, *, for_update: bool = False) -> Any:
        raise RuntimeError("db failure")

    monkeypatch.setattr(ProxyRepository, "get", boom)
    with pytest.raises(RuntimeError):
        await pool.call("register_strike", a, "x")
    assert await redis.exists(strike_key(a)) == 0


async def test_manual_add_ban_activate(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    perms = _Allow()
    _, (bot,) = await _seed(factory, 0, 1)
    proxy = await pool.call(
        "add", "SOCKS5://u:secret@Proxy.Example:1080", " main ", ACTOR, perms=perms
    )
    with pytest.raises(EntityAlreadyExistsError):  # same proxy, other case of scheme/host
        await pool.call("add", "socks5://u:secret@proxy.example:1080", None, ACTOR, perms=perms)
    with pytest.raises(PermissionDeniedError):
        await pool.call("ban", proxy, ACTOR, perms=_Deny())
    assert await pool.call("assign_proxy", bot) == proxy
    assert await pool.call("ban", proxy, ACTOR, perms=perms) == (bot,)
    await pool.call("activate", proxy, ACTOR, perms=perms)
    assert set(perms.slugs) == {"proxies.manage"}
    rows = await pool.sql("SELECT status, label, url FROM proxies WHERE id = :p", p=proxy)
    assert rows[0][0] == "active" and rows[0][1] == "main"
    assert "secret" not in rows[0][2]  # encrypted at rest
    async with factory() as session:
        stored = await session.get(Proxy, proxy)
        assert stored is not None and stored.url == "socks5://u:secret@proxy.example:1080"
    audit = await pool.sql(
        "SELECT action, actor_id, payload::text FROM audit_logs WHERE entity_id = :p "
        "ORDER BY created_at",
        p=proxy,
    )
    assert [r[0] for r in audit] == ["proxy.add", "proxy.ban", "proxy.activate"]
    assert all(r[1] == ACTOR and "secret" not in r[2] for r in audit)


async def test_proxy_reads_require_permission_and_return_masked_live_load(
    factory: Any, redis: Any
) -> None:
    pool = Pool(factory, redis, _settings())
    perms = _Allow()
    (other, deleted), (live, soft_deleted, unbound, elsewhere) = await _seed(factory, 2, 4)
    url = "socks5://fixture-login:fixture-pass@proxy.invalid:1080"
    proxy = await pool.call("add", url, "Fixture proxy", ACTOR, perms=perms, max_bindings=20)
    await pool.sql("UPDATE proxies SET is_deleted = true WHERE id = :p", p=deleted)
    await pool.sql(
        "UPDATE bots SET proxy_id = :p WHERE id IN (:a, :b)", p=proxy, a=live, b=soft_deleted
    )
    await pool.sql("UPDATE bots SET is_deleted = true WHERE id = :b", b=soft_deleted)
    await pool.sql("UPDATE bots SET proxy_id = :p WHERE id = :b", p=other, b=elsewhere)

    with pytest.raises(PermissionDeniedError):
        await pool.call("list_proxies", ACTOR, perms=_Deny())
    for proxy_id in (proxy, deleted, uuid.uuid4()):
        with pytest.raises(PermissionDeniedError):
            await pool.call("get_proxy", proxy_id, ACTOR, perms=_Deny())
    with pytest.raises(EntityNotFoundError) as exc:
        await pool.call("get_proxy", deleted, ACTOR, perms=perms)
    assert exc.value.code == PROXY_NOT_FOUND

    listed = {row.id: row for row in await pool.call("list_proxies", ACTOR, perms=perms)}
    assert {key: row.bot_count for key, row in listed.items()} == {other: 1, proxy: 1}
    assert await pool.sql("SELECT proxy_id FROM bots WHERE id = :b", b=unbound) == [(None,)]
    card = await pool.call("get_proxy", proxy, ACTOR, perms=perms)
    assert card == listed[proxy]
    assert (card.label, card.bot_limit, card.masked_url) == (
        "Fixture proxy",
        2,
        "socks5://proxy.invalid:1080",
    )
    for dto in (*listed.values(), card):
        assert not hasattr(dto, "url")
        assert "fixture-login" not in repr(dto) and "fixture-pass" not in repr(dto)
    assert perms.slugs == ["proxies.manage"] * 4


@pytest.mark.parametrize(("method", "status"), [("ban", "active"), ("activate", "quarantine")])
@pytest.mark.parametrize("change", ["status", "updated_at"])
async def test_manual_confirmation_rechecks_row_version_before_mutating(
    factory: Any, redis: Any, method: str, status: str, change: str
) -> None:
    pool = Pool(factory, redis, _settings())
    perms = _Allow()
    (proxy,), (bot,) = await _seed(factory, 1, 1, strikes=[1])
    await pool.sql("UPDATE proxies SET status = :status WHERE id = :p", status=status, p=proxy)
    await pool.sql("UPDATE bots SET proxy_id = :p WHERE id = :b", p=proxy, b=bot)
    async with factory() as session:
        service = ProxyPoolService(session, pool.settings, pool.tracker, permissions=perms)
        # Keep an actual stale ORM row in this session across the other transaction.
        cached = await session.get(Proxy, proxy)
        assert cached is not None
        expected = (await service.get_proxy(proxy, ACTOR)).version
        await session.commit()
        if change == "status":
            newer = ProxyVersion("banned", expected.updated_at)
        else:
            newer = ProxyVersion(status, expected.updated_at + timedelta(seconds=1))
        await pool.sql(
            "UPDATE proxies SET status = :status, updated_at = :moment WHERE id = :p",
            status=newer.status,
            moment=newer.updated_at,
            p=proxy,
        )
        assert ProxyVersion(cached.status, cached.updated_at) == expected
        with pytest.raises(DomainError) as exc:
            await getattr(service, method)(proxy, ACTOR, expected=expected)
        assert exc.value.code == PROXY_STATUS_CHANGED

    card = await pool.call("get_proxy", proxy, ACTOR, perms=perms)
    assert card.version == newer
    assert (card.strike_count, card.bot_count, card.last_ban_at) == (1, 1, None)
    assert await pool.sql("SELECT action FROM audit_logs WHERE entity_id = :p", p=proxy) == []


async def test_release_strike_only_by_owner(redis: Any) -> None:
    tracker = ProxyHealthTracker(redis, window_seconds=3600)
    proxy_id = uuid.uuid4()
    token = await tracker.try_acquire_strike(proxy_id)
    assert token is not None
    assert await tracker.try_acquire_strike(proxy_id) is None  # taken
    assert not await tracker.release_strike(proxy_id, "foreign-token")
    assert await redis.exists(strike_key(proxy_id)) == 1
    assert await tracker.release_strike(proxy_id, token)
    assert await redis.exists(strike_key(proxy_id)) == 0
    # expired and re-taken by another process: the old owner can not remove it
    other = await tracker.try_acquire_strike(proxy_id)
    assert other is not None and other != token
    assert not await tracker.release_strike(proxy_id, token)
    assert await redis.exists(strike_key(proxy_id)) == 1


# --- head catalogue and the revision ring -------------------------------------------------

_ADMIN_SLUGS = (
    "SELECT p.slug FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
    "JOIN permissions p ON p.id = rp.permission_id WHERE r.slug = 'admin'"
)


async def test_head_permission_catalogue_matches_seed(session: AsyncSession) -> None:
    slugs = set((await session.scalars(text("SELECT slug FROM permissions"))).all())
    assert slugs == SEED_PERMISSION_SLUGS
    assert len(slugs) == 38
    assert set((await session.scalars(text(_ADMIN_SLUGS))).all()) == SEED_PERMISSION_SLUGS
    # The superuser installer refuses to run on an incomplete catalogue: head is complete.
    await SuperuserInstaller(session, cast(Any, None))._ensure_seed()


def test_proxy_pool_revision_ring(migrated_scratch_db: tuple[str, Query]) -> None:
    url, query = migrated_scratch_db
    _alembic(url, command.downgrade, "bots")
    assert query("SELECT to_regclass('public.proxies')") == [(None,)]
    assert (
        query(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = 'bots' AND column_name = 'proxy_id'"
        )
        == []
    )
    assert query("SELECT count(*) FROM permissions WHERE slug = 'proxies.manage'") == [(0,)]
    assert len(query(_ADMIN_SLUGS)) == 28
    _alembic(url, command.upgrade, "head")
    assert query("SELECT to_regclass('public.proxies')") != [(None,)]
    assert query("SELECT indexname FROM pg_indexes WHERE indexname = 'ix_bots_proxy_id'") == [
        ("ix_bots_proxy_id",)
    ]
    assert {r[0] for r in query(_ADMIN_SLUGS)} == SEED_PERMISSION_SLUGS


_ROLE_LINKS = (
    "SELECT r.slug, p.slug FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
    "JOIN permissions p ON p.id = rp.permission_id WHERE r.slug IN ({roles}) "
    "AND p.slug IN ('users.view', 'users.manage', 'logs.view', 'moderators.manage', "
    "'tenants.manage', 'bots.manage', 'mailings.manage') ORDER BY 1, 2"
)
_ROLE_COUNTS = (
    "SELECT r.slug, count(*) FROM role_permissions rp JOIN roles r ON r.id = rp.role_id "
    "WHERE r.slug IN ('admin', 'senior_moderator', 'moderator') GROUP BY 1 ORDER BY 1"
)
_CUSTOMER_NAMES = (
    "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass('public.{t}') "
    "UNION SELECT indexname FROM pg_indexes WHERE tablename = '{t}' ORDER BY 1"
)


def _customer_names(table: str) -> list[str]:
    return sorted(
        name.format(t=table)
        for name in (
            "pk_{t}",
            "fk_{t}_tenant_id_tenants",
            "fk_{t}_language_code_languages",
            "fk_{t}_first_bot_id_bots",
            "uq_{t}_tenant_id_telegram_user_id",
            "ix_{t}_first_bot_id",
            "ix_{t}_language_code",
        )
    )


@pytest.mark.req("R-II.2", "R-II.4")
def test_staff_permissions_revision_ring(migrated_scratch_db: tuple[str, Query]) -> None:
    """``staff_permissions``: logs.view for admin, users.view/manage only for admin, customers."""
    url, query = migrated_scratch_db
    roles = "'admin', 'senior_moderator', 'moderator'"

    def check_head() -> None:
        assert [tuple(r) for r in query(_ROLE_LINKS.format(roles=roles))] == [
            ("admin", "bots.manage"),
            ("admin", "logs.view"),
            ("admin", "mailings.manage"),
            ("admin", "moderators.manage"),
            ("admin", "tenants.manage"),
            ("admin", "users.manage"),
            ("admin", "users.view"),
            ("moderator", "bots.manage"),
            ("moderator", "mailings.manage"),
            ("senior_moderator", "bots.manage"),
            ("senior_moderator", "mailings.manage"),
        ]
        assert [tuple(r) for r in query(_ROLE_COUNTS)] == [
            ("admin", 38),
            ("moderator", 24),
            ("senior_moderator", 25),
        ]
        assert {r[0] for r in query(_ADMIN_SLUGS)} == SEED_PERMISSION_SLUGS
        assert query("SELECT to_regclass('public.tenant_customers')") == [(None,)]
        assert [r[0] for r in query(_CUSTOMER_NAMES.format(t="customers"))] == _customer_names(
            "customers"
        )

    check_head()
    _alembic(url, command.downgrade, "proxy_pool")
    assert query(
        "SELECT count(*) FROM permissions WHERE slug IN ('logs.view', 'tenants.manage', "
        "'bots.manage')"
    ) == [(0,)]
    assert [tuple(r) for r in query(_ROLE_LINKS.format(roles=roles))] == [
        ("admin", "moderators.manage"),
        ("admin", "users.manage"),
        ("admin", "users.view"),
        ("moderator", "moderators.manage"),
        ("moderator", "users.manage"),
        ("moderator", "users.view"),
        ("senior_moderator", "moderators.manage"),
        ("senior_moderator", "users.manage"),
        ("senior_moderator", "users.view"),
    ]
    assert [tuple(r) for r in query(_ROLE_COUNTS)] == [
        ("admin", 29),
        ("moderator", 21),
        ("senior_moderator", 22),
    ]
    assert query("SELECT to_regclass('public.customers')") == [(None,)]
    assert [r[0] for r in query(_CUSTOMER_NAMES.format(t="tenant_customers"))] == (
        _customer_names("tenant_customers")
    )
    _alembic(url, command.upgrade, "head")
    check_head()


@pytest.mark.req("R-II.2")
def test_staff_permissions_guard_blocks_tenant_overrides(
    migrated_scratch_db: tuple[str, Query],
) -> None:
    """users.view/users.manage become global: tenant-scoped overrides stop the upgrade."""
    url, query = migrated_scratch_db
    _alembic(url, command.downgrade, "proxy_pool")
    query(
        "INSERT INTO tenants (id, slug, name) "
        "VALUES ('00000000-0000-0000-0000-0000000000a1', 'guard-shop', 'Guard')"
    )
    query(
        "INSERT INTO users (id, telegram_user_id) "
        "VALUES ('00000000-0000-0000-0000-0000000000b1', 990000001)"
    )
    query(
        "INSERT INTO user_permission_overrides (id, user_id, permission_id, tenant_id, is_granted) "
        "SELECT gen_random_uuid(), '00000000-0000-0000-0000-0000000000b1', p.id, "
        "'00000000-0000-0000-0000-0000000000a1', true FROM permissions p "
        "WHERE p.slug = 'users.manage'"
    )
    with pytest.raises(DBAPIError, match="tenant-scoped overrides of users.view/users.manage"):
        _alembic(url, command.upgrade, "head")
    assert query("SELECT count(*) FROM permissions WHERE slug = 'logs.view'") == [(0,)]
    assert query("SELECT to_regclass('public.tenant_customers')") != [(None,)]
    query("UPDATE user_permission_overrides SET tenant_id = NULL")  # make it global
    _alembic(url, command.upgrade, "head")
    assert query("SELECT count(*) FROM permissions WHERE slug = 'logs.view'") == [(1,)]


@pytest.mark.req("R-II.2", "R-II.4")
def test_staff_permissions_drops_global_access_assignments(
    migrated_scratch_db: tuple[str, Query],
) -> None:
    """Superusers / holders of tenants.view_all lose shop assignments, each audited."""
    url, query = migrated_scratch_db
    _alembic(url, command.downgrade, "proxy_pool")
    shop = "00000000-0000-0000-0000-0000000000a2"
    query(f"INSERT INTO tenants (id, slug, name) VALUES ('{shop}', 'ga-shop', 'GA')")
    users = {
        "super": ("00000000-0000-0000-0000-0000000000c1", 990000011, True, None),
        "senior": ("00000000-0000-0000-0000-0000000000c2", 990000012, False, "senior_moderator"),
        "mod": ("00000000-0000-0000-0000-0000000000c3", 990000013, False, "moderator"),
    }
    for uid, tg, superuser, role in users.values():
        query(
            "INSERT INTO users (id, telegram_user_id, is_superuser) "
            f"VALUES ('{uid}', {tg}, {str(superuser).lower()})"
        )
        if role:
            query(
                "INSERT INTO user_roles (id, user_id, role_id) "
                f"SELECT gen_random_uuid(), '{uid}', id FROM roles WHERE slug = '{role}'"
            )
        query(
            "INSERT INTO tenant_moderators (id, user_id, tenant_id) "
            f"VALUES (gen_random_uuid(), '{uid}', '{shop}')"
        )
    _alembic(url, command.upgrade, "head")
    assert query("SELECT user_id::text FROM tenant_moderators") == [(users["mod"][0],)]
    audits = query(
        "SELECT entity_id::text, actor_type, payload->>'reason', tenant_id::text, "
        "(payload->>'telegram_user_id')::bigint "
        "FROM audit_logs WHERE action = 'iam.moderator.unassign' ORDER BY 1"
    )
    assert [tuple(r) for r in audits] == [
        (users["super"][0], "system", "global_access", shop, users["super"][1]),
        (users["senior"][0], "system", "global_access", shop, users["senior"][1]),
    ]


# --- task 13a: purposes, capacity and userbot reservation (R-II.18) ------------------------


@pytest.mark.req("R-II.18", "S-II.17")
async def test_store_selection_never_sees_userbot(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (userbot,), (bot,) = await _seed(factory, 1, 1, purposes=[PROXY_PURPOSE_USERBOT])
    with pytest.raises(NoProxyAvailableError):
        await pool.call("assign_proxy", bot)
    assert await pool.call("get_available_proxy") is None
    assert await pool.sql("SELECT proxy_id FROM bots WHERE id = :b", b=bot) == [(None,)]
    # Failure correlation ignores userbot proxies: not in the store ACTIVE set.
    assert (await pool.call("report_failure", userbot, TimeoutError())).verdict == "deduplicated"


@pytest.mark.req("R-II.18", "S-II.17")
async def test_userbot_reservation_never_sees_store(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (store, userbot), (bot,) = await _seed(
        factory, 2, 1, purposes=[PROXY_PURPOSE_STORE_BOT, PROXY_PURPOSE_USERBOT]
    )
    tenant = await _userbot_tenant(pool)
    await _onboard(pool, tenant, ACTOR)
    assert await pool.sql("SELECT proxy_id FROM tenant_userbot_sessions WHERE NOT is_deleted") == [
        (userbot,)
    ]
    with pytest.raises(DomainError) as exc:  # store proxy is not a reservation candidate
        await _onboard(pool, tenant, ACTOR + 1)
    assert exc.value.code == "no_proxy_available"
    assert await pool.call("assign_proxy", bot) == store  # and vice versa
    with pytest.raises(PermissionDeniedError):
        await pool.call("update_proxy", store, ACTOR, perms=_Deny(), max_bindings=5)


@pytest.mark.req("R-II.18", "S-II.17")
async def test_parallel_userbot_reservation_single_winner(
    factory: Any, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = ProxyRepository.reserve_userbot

    async def slow(self: ProxyRepository) -> Proxy | None:
        proxy = await original(self)
        await asyncio.sleep(0.05)  # widen the lock window before the session commits
        return proxy

    monkeypatch.setattr(ProxyRepository, "reserve_userbot", slow)
    pool = Pool(factory, redis, _settings())
    (proxy,), _ = await _seed(factory, 1, 0, purposes=[PROXY_PURPOSE_USERBOT])
    tenant = await _userbot_tenant(pool)
    results = await asyncio.wait_for(
        asyncio.gather(
            *(_onboard(pool, tenant, ACTOR + i) for i in range(10)), return_exceptions=True
        ),
        60,
    )
    kinds = sorted(type(r).__name__ for r in results)
    assert kinds == ["DomainError"] * 9 + ["UUID"]
    rows = await pool.sql(
        "SELECT count(*) FROM tenant_userbot_sessions WHERE proxy_id = :p AND NOT is_deleted",
        p=proxy,
    )
    assert rows[0][0] == 1


@pytest.mark.req("R-II.18", "S-II.17")
async def test_userbot_release_quarantine_without_auto_activation(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (userbot, store), _ = await _seed(
        factory, 2, 0, purposes=[PROXY_PURPOSE_USERBOT, PROXY_PURPOSE_STORE_BOT]
    )
    tenant = await _userbot_tenant(pool)
    session_id = await _onboard(pool, tenant, ACTOR)
    card = await pool.call("get_proxy", userbot, ACTOR, perms=_Allow())
    assert (card.purpose, card.bot_count, card.bot_limit, card.reserved) == ("userbot", 1, 1, True)
    await _revoke(pool, session_id, tenant)
    rows = await pool.sql("SELECT status FROM proxies WHERE id = :p", p=userbot)
    assert rows[0][0] == "quarantine"
    assert await pool.sql(
        "SELECT count(*) FROM tenant_userbot_sessions WHERE id = :s AND NOT is_deleted",
        s=session_id,
    ) == [(0,)]
    # Old quarantine: the store proxy rehabilitates, the userbot proxy does NOT.
    await pool.sql(
        "UPDATE proxies SET status = 'quarantine', "
        "last_ban_at = now() - interval '30 days' WHERE id = :p",
        p=store,
    )
    await pool.sql(
        "UPDATE proxies SET last_ban_at = now() - interval '30 days' WHERE id = :p", p=userbot
    )
    assert await pool.call("rehabilitate", datetime.now(UTC)) == 1
    rows = await pool.sql("SELECT status FROM proxies WHERE id = :p", p=userbot)
    assert rows[0][0] == "quarantine"
    # Q5-A: ban of a BUSY userbot proxy tombstones the session and quarantines the proxy.
    await pool.call("activate", userbot, ACTOR, perms=_Allow())
    session2 = await _onboard(pool, tenant, ACTOR + 1)
    await pool.call("ban", userbot, ACTOR, perms=_Allow())
    rows = await pool.sql("SELECT status FROM proxies WHERE id = :p", p=userbot)
    assert rows[0][0] == "quarantine"
    assert await pool.sql(
        "SELECT is_deleted FROM tenant_userbot_sessions WHERE id = :s", s=session2
    ) == [(True,)]
    # After manual activation a NEW reservation is possible (no stale marker blocks it).
    await pool.call("activate", userbot, ACTOR, perms=_Allow())
    session3 = await _onboard(pool, tenant, ACTOR + 2)
    assert await pool.sql(
        "SELECT proxy_id FROM tenant_userbot_sessions WHERE id = :s", s=session3
    ) == [(userbot,)]


@pytest.mark.req("R-II.18")
async def test_effective_limit_least_env_and_max_bindings(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings(proxy_max_bots_per_ip=5))
    (proxy,), bots = await _seed(factory, 1, 4)
    await pool.sql("UPDATE proxies SET max_bindings = 2 WHERE id = :p", p=proxy)
    assert await pool.call("assign_proxy", bots[0]) == proxy
    assert await pool.call("assign_proxy", bots[1]) == proxy
    with pytest.raises(NoProxyAvailableError):
        await pool.call("assign_proxy", bots[2])
    assert await pool.call("assign_proxy", bots[1]) == proxy  # sticky keep=True at the limit
    card = await pool.call("get_proxy", proxy, ACTOR, perms=_Allow())
    assert (card.bot_count, card.bot_limit, card.max_bindings) == (2, 2, 2)
    # Occupancy above a lowered capacity: even the sticky bot must leave (keep=True).
    await pool.sql("UPDATE proxies SET max_bindings = 1 WHERE id = :p", p=proxy)
    with pytest.raises(NoProxyAvailableError):
        await pool.call("assign_proxy", bots[1])
    # The env value stays a cap: lower env wins over a larger max_bindings.
    strict = Pool(factory, redis, _settings(proxy_max_bots_per_ip=1))
    await pool.sql("UPDATE proxies SET max_bindings = 20 WHERE id = :p", p=proxy)
    with pytest.raises(NoProxyAvailableError):
        await strict.call("assign_proxy", bots[2])


@pytest.mark.req("R-II.18", "S-II.17")
async def test_update_proxy_rejects_busy_purpose_change_and_capacity_drop(
    factory: Any, redis: Any
) -> None:
    pool = Pool(factory, redis, _settings())
    perms = _Allow()
    (store, userbot), bots = await _seed(
        factory, 2, 2, purposes=[PROXY_PURPOSE_STORE_BOT, PROXY_PURPOSE_USERBOT]
    )
    for bot in bots:
        assert await pool.call("assign_proxy", bot) == store
    with pytest.raises(DomainError) as exc:
        await pool.call("update_proxy", store, ACTOR, perms=perms, purpose="userbot")
    assert exc.value.code == PROXY_IN_USE
    with pytest.raises(DomainError) as exc:
        await pool.call("update_proxy", store, ACTOR, perms=perms, max_bindings=1)
    assert exc.value.code == PROXY_CAPACITY_BELOW_LOAD
    await pool.call("update_proxy", store, ACTOR, perms=perms, max_bindings=2)  # == load is ok
    tenant = await _userbot_tenant(pool)
    session_id = await _onboard(pool, tenant, ACTOR)
    with pytest.raises(DomainError) as exc:
        await pool.call("update_proxy", userbot, ACTOR, perms=perms, purpose="store_bot")
    assert exc.value.code == PROXY_IN_USE
    with pytest.raises(DomainError) as exc:
        await pool.call("update_proxy", userbot, ACTOR, perms=perms, max_bindings=2)
    assert exc.value.code == INVALID_PROXY_CAPACITY
    with pytest.raises(DomainError) as exc:
        await pool.call("update_proxy", store, ACTOR, perms=perms, purpose="bogus")
    assert exc.value.code == INVALID_PROXY_PURPOSE
    # W6-fix F6: a tombstoned session still FK-references (proxy_id, 'userbot')
    # via the composite RESTRICT — purpose change is refused with a DOMAIN error
    # (PROXY_IN_USE), not a 500/'Concurrent change conflict'. No manual DELETE.
    await _revoke(pool, session_id, tenant)
    await pool.call("activate", userbot, ACTOR, perms=perms)
    with pytest.raises(DomainError) as exc:
        await pool.call(
            "update_proxy", userbot, ACTOR, perms=perms, purpose="store_bot", max_bindings=7
        )
    assert exc.value.code == PROXY_IN_USE


@pytest.mark.req("R-II.18", "S-II.17")
async def test_ban_free_userbot_proxy_stays_banned(factory: Any, redis: Any) -> None:
    """W6-fix F2: a FREE userbot proxy (no live session) bans to BANNED, no quarantine."""
    pool = Pool(factory, redis, _settings())
    (userbot,), _ = await _seed(factory, 1, 0, purposes=[PROXY_PURPOSE_USERBOT])
    await pool.call("ban", userbot, ACTOR, perms=_Allow())
    assert await pool.sql("SELECT status FROM proxies WHERE id = :p", p=userbot) == [("banned",)]
    assert await pool.sql("SELECT count(*) FROM tenant_userbot_sessions") == [(0,)]


@pytest.mark.req("R-II.18", "S-II.17")
async def test_update_free_userbot_proxy_purpose_succeeds_with_audit(
    factory: Any, redis: Any
) -> None:
    """W6-fix2 W6F-2: a FREE userbot proxy (no sessions) switches purpose successfully;
    the success branch writes a proxy.update audit with before/after; a repeat no-op
    update writes no second audit row (early return)."""
    import json

    pool = Pool(factory, redis, _settings())
    (userbot,), _ = await _seed(factory, 1, 0, purposes=[PROXY_PURPOSE_USERBOT])
    await pool.call(
        "update_proxy", userbot, ACTOR, perms=_Allow(), purpose="store_bot", max_bindings=5
    )
    assert await pool.sql("SELECT purpose, max_bindings FROM proxies WHERE id = :p", p=userbot) == [
        ("store_bot", 5)
    ]
    audit = await pool.sql(
        "SELECT action, actor_id, payload::text FROM audit_logs "
        "WHERE entity_id = :p AND action = 'proxy.update'",
        p=userbot,
    )
    assert len(audit) == 1
    action, actor, payload_text = audit[0]
    assert action == "proxy.update" and actor == ACTOR
    payload = json.loads(payload_text)
    assert payload["before"]["purpose"] == "userbot"
    assert payload["before"]["max_bindings"] == 1
    assert payload["purpose"] == "store_bot"
    assert payload["max_bindings"] == 5
    # Repeat no-op update: early return, no second audit row.
    await pool.call(
        "update_proxy", userbot, ACTOR, perms=_Allow(), purpose="store_bot", max_bindings=5
    )
    assert await pool.sql(
        "SELECT count(*) FROM audit_logs WHERE entity_id = :p AND action = 'proxy.update'",
        p=userbot,
    ) == [(1,)]


@pytest.mark.req("R-II.18", "S-II.17")
async def test_ban_userbot_with_only_tombstone_session_stays_banned(
    factory: Any, redis: Any
) -> None:
    """W6-fix F2: only a tombstoned session (no live) -> ban stays BANNED."""
    pool = Pool(factory, redis, _settings())
    (userbot,), _ = await _seed(factory, 1, 0, purposes=[PROXY_PURPOSE_USERBOT])
    tenant = await _userbot_tenant(pool)
    session_id = await _onboard(pool, tenant, ACTOR)
    await _revoke(pool, session_id, tenant)  # tombstone + quarantine
    await pool.call("activate", userbot, ACTOR, perms=_Allow())
    await pool.call("ban", userbot, ACTOR, perms=_Allow())
    assert await pool.sql("SELECT status FROM proxies WHERE id = :p", p=userbot) == [("banned",)]


@pytest.mark.req("R-II.18")
async def test_add_validates_purpose_and_capacity(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    perms = _Allow()
    url = "socks5://u:pass@add-check.invalid:1080"
    with pytest.raises(DomainError) as exc:
        await pool.call("add", url, None, ACTOR, perms=perms, purpose="bogus")
    assert exc.value.code == INVALID_PROXY_PURPOSE
    with pytest.raises(DomainError) as exc:
        await pool.call("add", url, None, ACTOR, perms=perms, purpose="userbot", max_bindings=2)
    assert exc.value.code == INVALID_PROXY_CAPACITY
    with pytest.raises(DomainError) as exc:
        await pool.call("add", url, None, ACTOR, perms=perms, max_bindings=0)
    assert exc.value.code == INVALID_PROXY_CAPACITY
    proxy = await pool.call("add", url, None, ACTOR, perms=perms, purpose="userbot")
    card = await pool.call("get_proxy", proxy, ACTOR, perms=perms)
    assert (card.purpose, card.max_bindings, card.bot_count, card.bot_limit, card.reserved) == (
        "userbot",
        1,
        0,
        1,
        False,
    )


@pytest.mark.req("R-II.18")
async def test_purpose_check_constraints_in_db(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    # W6 cutover: the reserved_by CHECK is gone; purpose/capacity CHECKs remain.
    for position, (purpose, bindings) in enumerate(
        [("userbot", 2), ("bogus", 1), ("store_bot", 0)]
    ):
        with pytest.raises(DBAPIError):
            await pool.sql(
                "INSERT INTO proxies (id, url, url_hash, purpose, max_bindings) "
                "VALUES (gen_random_uuid(), 'enc', :hash, :purpose, :bindings)",
                hash=f"check-{position}",
                purpose=purpose,
                bindings=bindings,
            )


@pytest.mark.req("R-II.18")
def test_proxy_purpose_backfill_and_revision_ring(migrated_scratch_db: tuple[str, Query]) -> None:
    """Old rows keep bindings and get max_bindings=20; new rows default to 1; ring is symmetric."""
    url, query = migrated_scratch_db
    columns = (
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'proxies' AND column_name IN ('purpose', 'max_bindings', 'reserved_by')"
    )
    _alembic(url, command.downgrade, "20261127_1200")
    assert query(columns) == []
    proxy_id = "00000000-0000-0000-0000-0000000000d1"
    query(
        "INSERT INTO proxies (id, url, url_hash) "
        f"VALUES ('{proxy_id}', 'socks5://old:1080', 'backfill-hash')"
    )
    query(
        "INSERT INTO tenants (id, slug, name) "
        "VALUES ('00000000-0000-0000-0000-0000000000a3', 'bf-shop', 'BF')"
    )
    query(
        "INSERT INTO bots (id, tenant_id, telegram_bot_id, encrypted_token, token_hash, proxy_id) "
        "VALUES ('00000000-0000-0000-0000-0000000000b2', "
        f"'00000000-0000-0000-0000-0000000000a3', 990000101, 'enc', 'bf-hash', '{proxy_id}')"
    )
    checks = (
        "SELECT conname FROM pg_constraint WHERE conrelid = 'proxies'::regclass AND contype = 'c'"
    )
    _alembic(url, command.upgrade, "head")
    assert query("SELECT purpose, max_bindings FROM proxies") == [("store_bot", 20)]
    assert query("SELECT proxy_id::text FROM bots") == [(proxy_id,)]  # bindings intact
    # W6 cutover: head has NO reserved_by column/CHECK.
    assert {r[0] for r in query(columns)} == {"purpose", "max_bindings"}
    head_checks = {r[0] for r in query(checks)}
    assert "ck_proxies_reserved_by_userbot_only" not in head_checks
    assert {
        "ck_proxies_status",
        "ck_proxies_strike_count_non_negative",
        "ck_proxies_purpose",
        "ck_proxies_max_bindings_positive",
        "ck_proxies_userbot_single_binding",
    } == head_checks
    query(
        "INSERT INTO proxies (id, url, url_hash) "
        "VALUES ('00000000-0000-0000-0000-0000000000d2', 'socks5://new:1080', 'new-hash')"
    )
    assert query(
        "SELECT purpose, max_bindings FROM proxies "
        "WHERE id = '00000000-0000-0000-0000-0000000000d2'"
    ) == [("store_bot", 1)]
    # Downgrade to the cutover's parent: cutover.downgrade RESTORES column + CHECK.
    _alembic(url, command.downgrade, "binance_guard_perf")
    assert {r[0] for r in query(columns)} == {"purpose", "max_bindings", "reserved_by"}
    assert "ck_proxies_reserved_by_userbot_only" in {r[0] for r in query(checks)}
    # Downgrade further (proxy_purpose still applied): column + CHECK still present.
    _alembic(url, command.downgrade, "20261211_1200")
    assert {r[0] for r in query(columns)} == {"purpose", "max_bindings", "reserved_by"}
    assert "ck_proxies_reserved_by_userbot_only" in {r[0] for r in query(checks)}
    _alembic(url, command.upgrade, "head")
    # Q6-A backfill: LIVE session -> reserved_by filled; tombstone-only and
    # zero-live-session proxies -> reserved_by NULL (W6-fix F4).
    tenant_a3 = "00000000-0000-0000-0000-0000000000a3"
    ub_proxy = "00000000-0000-0000-0000-0000000000e1"
    ub_session = "00000000-0000-0000-0000-0000000000e2"
    tomb_proxy = "00000000-0000-0000-0000-0000000000e3"
    tomb_session = "00000000-0000-0000-0000-0000000000e4"
    free_proxy = "00000000-0000-0000-0000-0000000000e5"
    for pid, hash_ in (
        (ub_proxy, "ub-hash"),
        (tomb_proxy, "tomb-hash"),
        (free_proxy, "free-hash"),
    ):
        query(
            "INSERT INTO proxies (id, url, url_hash, purpose, max_bindings) "
            f"VALUES ('{pid}', 'socks5://{hash_}:1080', '{hash_}', 'userbot', 1)"
        )
    query(
        "INSERT INTO tenant_userbot_sessions "
        "(id, tenant_id, proxy_id, proxy_purpose, phone_masked, created_by_tg_id, is_deleted) "
        f"VALUES ('{ub_session}', '{tenant_a3}', '{ub_proxy}', 'userbot', '+799******00', 1, false)"
    )
    query(
        "INSERT INTO tenant_userbot_sessions "
        "(id, tenant_id, proxy_id, proxy_purpose, phone_masked, created_by_tg_id, is_deleted) "
        f"VALUES ('{tomb_session}', '{tenant_a3}', '{tomb_proxy}', 'userbot', "
        "'+799******01', 1, true)"
    )
    _alembic(url, command.downgrade, "binance_guard_perf")
    assert query(f"SELECT reserved_by::text FROM proxies WHERE id = '{ub_proxy}'") == [
        (ub_session,)
    ]
    assert query(f"SELECT reserved_by FROM proxies WHERE id = '{tomb_proxy}'") == [(None,)]
    assert query(f"SELECT reserved_by FROM proxies WHERE id = '{free_proxy}'") == [(None,)]
    _alembic(url, command.upgrade, "head")
    assert {r[0] for r in query(columns)} == {"purpose", "max_bindings"}
    # Full ring back down; bindings still intact.
    _alembic(url, command.downgrade, "20261127_1200")
    assert query(columns) == []
    assert query("SELECT proxy_id::text FROM bots") == [(proxy_id,)]


@pytest.mark.req("R-II.18", "S-II.17")
async def test_reserve_skips_occupied_quarantine_banned_and_release_keeps_ban(
    factory: Any, redis: Any
) -> None:
    pool = Pool(factory, redis, _settings())
    (free, quarantined, banned, occupied), _ = await _seed(
        factory, 4, 0, purposes=[PROXY_PURPOSE_USERBOT] * 4
    )
    tenant = await _userbot_tenant(pool)
    await pool.sql("UPDATE proxies SET status = 'quarantine' WHERE id = :p", p=quarantined)
    await pool.sql("UPDATE proxies SET status = 'banned' WHERE id = :p", p=banned)
    # Occupy one proxy with a LIVE session (the cutover occupancy source).
    await pool.sql(
        "INSERT INTO tenant_userbot_sessions (id, tenant_id, proxy_id, proxy_purpose) "
        "VALUES (gen_random_uuid(), :t, :p, 'userbot')",
        t=tenant,
        p=occupied,
    )
    session_id = await _onboard(pool, tenant, ACTOR)
    assert await pool.sql(
        "SELECT proxy_id FROM tenant_userbot_sessions WHERE id = :s", s=session_id
    ) == [(free,)]
    with pytest.raises(DomainError) as exc:
        await _onboard(pool, tenant, ACTOR + 1)
    assert exc.value.code == "no_proxy_available"
    # quarantine/banned stay untouched (no legacy release API anymore).
    assert await pool.sql("SELECT status FROM proxies WHERE id = :p", p=banned) == [("banned",)]
    assert await pool.sql("SELECT status FROM proxies WHERE id = :p", p=quarantined) == [
        ("quarantine",)
    ]


@pytest.mark.req("R-II.18")
async def test_update_proxy_stale_version_rejected(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (proxy,), _ = await _seed(factory, 1, 0)
    perms = _Allow()
    card = await pool.call("get_proxy", proxy, ACTOR, perms=perms)
    stale = ProxyVersion(card.status, card.version.updated_at - timedelta(seconds=1))
    with pytest.raises(DomainError) as exc:
        await pool.call("update_proxy", proxy, ACTOR, perms=perms, max_bindings=5, expected=stale)
    assert exc.value.code == PROXY_STATUS_CHANGED
    assert await pool.sql("SELECT max_bindings FROM proxies WHERE id = :p", p=proxy) == [(20,)]


@pytest.mark.req("R-II.18", "S-II.17")
async def test_parallel_reserve_and_ban_never_leaves_double_marker(
    factory: Any, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = ProxyRepository.reserve_userbot

    async def slow(self: ProxyRepository) -> Proxy | None:
        proxy = await original(self)
        await asyncio.sleep(0.05)  # widen the lock window before the session commits
        return proxy

    monkeypatch.setattr(ProxyRepository, "reserve_userbot", slow)
    pool = Pool(factory, redis, _settings())
    (proxy,), _ = await _seed(factory, 1, 0, purposes=[PROXY_PURPOSE_USERBOT])
    tenant = await _userbot_tenant(pool)
    results = await asyncio.wait_for(
        asyncio.gather(
            _onboard(pool, tenant, ACTOR),
            _onboard(pool, tenant, ACTOR + 1),
            pool.call("ban", proxy, ACTOR, perms=_Allow()),
            return_exceptions=True,
        ),
        60,
    )
    assert len([r for r in results if isinstance(r, uuid.UUID)]) <= 1
    rows = await pool.sql("SELECT status FROM proxies WHERE id = :p", p=proxy)
    live = await pool.sql(
        "SELECT count(*) FROM tenant_userbot_sessions WHERE proxy_id = :p AND NOT is_deleted",
        p=proxy,
    )
    assert live[0][0] <= 1
    if rows[0][0] != "active":
        assert live[0][0] == 0  # ban tombstoned any live session; no double booking


@pytest.mark.req("R-II.18", "S-II.17")
async def test_release_and_reserve_interleaving(factory: Any, redis: Any) -> None:
    pool = Pool(factory, redis, _settings())
    (a, b), _ = await _seed(factory, 2, 0, purposes=[PROXY_PURPOSE_USERBOT] * 2)
    tenant = await _userbot_tenant(pool)
    first = await _onboard(pool, tenant, ACTOR)
    first_proxy = (
        await pool.sql("SELECT proxy_id FROM tenant_userbot_sessions WHERE id = :s", s=first)
    )[0][0]
    other = b if first_proxy == a else a
    released, reserved = await asyncio.wait_for(
        asyncio.gather(
            _revoke(pool, first, tenant),
            _onboard(pool, tenant, ACTOR + 1),
        ),
        60,
    )
    assert released is None
    assert await pool.sql(
        "SELECT proxy_id FROM tenant_userbot_sessions WHERE id = :s", s=reserved
    ) == [(other,)]  # the released row is quarantined: never re-reserved
    assert await pool.sql("SELECT status FROM proxies WHERE id = :p", p=first_proxy) == [
        ("quarantine",)
    ]
