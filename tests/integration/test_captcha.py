"""First-/start captcha against real PostgreSQL + Redis (milestone III, captcha-first-start).

Redis helpers (TTL, one-shot tokens, regeneration, error counter, cooldown, rate limit,
regeneration slot, payload key, toggle cache), the gate's existence-SELECT (a ``customers``
row with NULL language still counts as an existing customer) and the ``tenant_captcha``
migration ring (pattern of test_stock_view_own_migration.py).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, cast
from uuid import uuid4

import pytest
from alembic import command
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.bot_manager.models import Customer
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.storefront.presentation.tg_client.captcha import (
    CHALLENGE_TTL_SECONDS,
    COOLDOWN_TTL_SECONDS,
    ENABLED_CACHE_TTL_SECONDS,
    ERRORS_TTL_SECONDS,
    PAYLOAD_TTL_SECONDS,
    RATE_LIMIT_TTL_SECONDS,
    REGENERATE_SLOT_TTL_SECONDS,
    TokenCheck,
    build_challenge,
    cache_enabled,
    challenge_key,
    check_token,
    clear_errors,
    cooldown_key,
    cooldown_remaining,
    delete_payload,
    enabled_key,
    errors_key,
    get_cached_enabled,
    get_payload,
    payload_key,
    rate_limit_key,
    regenerate_slot_key,
    register_error,
    save_challenge,
    save_payload,
    start_cooldown,
    take_regenerate_slot,
    take_regeneration_slot,
)
from app.modules.storefront.presentation.tg_client.middlewares import (
    CaptchaState,
    CustomerCaptchaGate,
)
from tests.integration.conftest import Query, run_alembic

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.6")]

PREVIOUS = "stock_view_own"
REVISION = "tenant_captcha"
_WHERE = (
    "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' "  # noqa: S608
    "AND table_name = 'tenant_settings' AND column_name = 'is_captcha_enabled'"
)
_COLUMN_DEF = (
    "SELECT column_default, is_nullable FROM information_schema.columns "  # noqa: S608
    "WHERE table_schema = 'public' AND table_name = 'tenant_settings' "
    "AND column_name = 'is_captcha_enabled'"
)


@pytest.fixture
async def captcha_redis(redis_client: Any) -> AsyncIterator[Redis]:
    """Test Redis with the ``sf:captcha:*`` keys removed around every test."""
    client = cast(Redis, redis_client)
    try:
        yield client
    finally:
        keys = [key async for key in client.scan_iter(match="sf:captcha:*")]
        if keys:
            await client.delete(*keys)


async def test_challenge_hash_ttl_and_one_shot_tokens(captcha_redis: Redis) -> None:
    bot_id, tg = uuid4(), 910_101
    key = challenge_key(bot_id, tg)
    challenge = build_challenge()
    await save_challenge(captcha_redis, key, challenge, payload="ref-1")
    await save_payload(captcha_redis, bot_id, tg, "ref-1")
    assert 0 < await captcha_redis.ttl(key) <= CHALLENGE_TTL_SECONDS
    assert await get_payload(captcha_redis, key, bot_id=bot_id, telegram_user_id=tg) == "ref-1"
    assert await captcha_redis.hlen(key) == 8  # 6 tokens + payload + created

    wrong = next(token for token in challenge.tokens if token != challenge.correct_token)
    assert await check_token(captcha_redis, key, wrong) is TokenCheck.WRONG
    assert await captcha_redis.hexists(key, f"t:{wrong}") is False  # consumed by the click
    assert await check_token(captcha_redis, key, challenge.correct_token) is TokenCheck.CORRECT
    # GETDEL semantics: the correct token is one shot as well.
    assert await check_token(captcha_redis, key, challenge.correct_token) is TokenCheck.EXPIRED

    await captcha_redis.delete(key)  # TTL passed
    assert await check_token(captcha_redis, key, challenge.correct_token) is TokenCheck.EXPIRED


async def test_concurrent_presses_consume_every_token_once(captcha_redis: Redis) -> None:
    """Review I12: two workers press the same task concurrently (real Redis, MULTI/EXEC
    HGET+HDEL) - every token is consumed exactly once."""
    bot_id, tg = uuid4(), 910_105
    key = challenge_key(bot_id, tg)
    challenge = build_challenge()
    await save_challenge(captcha_redis, key, challenge, payload=None)
    wrong = next(token for token in challenge.tokens if token != challenge.correct_token)
    results = await asyncio.gather(
        check_token(captcha_redis, key, challenge.correct_token),
        check_token(captcha_redis, key, challenge.correct_token),  # double tap / other worker
        check_token(captcha_redis, key, wrong),
        check_token(captcha_redis, key, wrong),
    )
    assert sorted(result.value for result in results) == ["correct", "expired", "expired", "wrong"]
    assert await captcha_redis.hlen(key) == 6  # 4 tokens consumed + payload + created


async def test_payload_key_outlives_the_task(captcha_redis: Redis) -> None:
    """Review WW7: the raw payload survives the task hash (TTL 1800 s) until the success."""
    bot_id, tg = uuid4(), 910_102
    key = challenge_key(bot_id, tg)
    await save_challenge(captcha_redis, key, build_challenge(), payload=None)
    await save_payload(captcha_redis, bot_id, tg, "ref-42")
    assert await get_payload(captcha_redis, key, bot_id=bot_id, telegram_user_id=tg) == "ref-42"
    assert 0 < await captcha_redis.ttl(payload_key(bot_id, tg)) <= PAYLOAD_TTL_SECONDS
    await captcha_redis.delete(key)  # the task expired
    assert await get_payload(captcha_redis, key, bot_id=bot_id, telegram_user_id=tg) == "ref-42"
    await save_payload(captcha_redis, bot_id, tg, None)  # a /start without a payload wins
    assert await get_payload(captcha_redis, key, bot_id=bot_id, telegram_user_id=tg) is None
    await save_payload(captcha_redis, bot_id, tg, "ref-7")
    await delete_payload(captcha_redis, bot_id, tg)
    assert await get_payload(captcha_redis, key, bot_id=bot_id, telegram_user_id=tg) is None


async def test_regeneration_invalidates_previous_tokens(captcha_redis: Redis) -> None:
    bot_id, tg = uuid4(), 910_103
    key = challenge_key(bot_id, tg)
    first = build_challenge()
    await save_challenge(captcha_redis, key, first, payload=None)
    second = build_challenge()
    assert second.text != first.text or second.options != first.options  # new example/layout
    await save_challenge(captcha_redis, key, second, payload="ref-2")
    assert await check_token(captcha_redis, key, first.correct_token) is TokenCheck.EXPIRED
    assert await get_payload(captcha_redis, key, bot_id=bot_id, telegram_user_id=tg) == "ref-2"
    assert await check_token(captcha_redis, key, second.correct_token) is TokenCheck.CORRECT


async def test_error_counter_cooldown_and_slots(captcha_redis: Redis) -> None:
    bot_id, tg = uuid4(), 910_104
    errors = errors_key(bot_id, tg)
    assert [await register_error(captcha_redis, bot_id, tg) for _ in range(3)] == [1, 2, 3]
    assert 0 < await captcha_redis.ttl(errors) <= ERRORS_TTL_SECONDS

    await start_cooldown(captcha_redis, bot_id, tg)
    remaining = await cooldown_remaining(captcha_redis, bot_id, tg)
    assert 0 < remaining <= COOLDOWN_TTL_SECONDS
    assert await captcha_redis.get(cooldown_key(bot_id, tg)) is not None  # timestamp value
    assert await cooldown_remaining(captcha_redis, bot_id, tg + 1) == 0

    # Review W2: the button-press slot (3 s) is separate from the /start slot (10 s).
    assert await take_regenerate_slot(captcha_redis, bot_id, tg) is True
    assert await take_regenerate_slot(captcha_redis, bot_id, tg) is False  # within 3 s
    assert (
        0 < await captcha_redis.ttl(regenerate_slot_key(bot_id, tg)) <= REGENERATE_SLOT_TTL_SECONDS
    )
    assert await take_regeneration_slot(captcha_redis, bot_id, tg) is True  # the other slot
    assert await take_regeneration_slot(captcha_redis, bot_id, tg) is False
    assert 0 < await captcha_redis.ttl(rate_limit_key(bot_id, tg)) <= RATE_LIMIT_TTL_SECONDS

    await clear_errors(captcha_redis, bot_id, tg)
    assert await captcha_redis.get(errors) is None


async def test_tenant_toggle_cache_ttl(captcha_redis: Redis) -> None:
    """Review W3: the flag is cached per tenant for 60 s, no invalidation."""
    tenant_id = uuid4()
    assert await get_cached_enabled(captcha_redis, tenant_id) is None
    await cache_enabled(captcha_redis, tenant_id, True)
    assert await get_cached_enabled(captcha_redis, tenant_id) is True
    assert 0 < await captcha_redis.ttl(enabled_key(tenant_id)) <= ENABLED_CACHE_TTL_SECONDS
    await cache_enabled(captcha_redis, tenant_id, False, ttl_seconds=5)
    assert await get_cached_enabled(captcha_redis, tenant_id) is False


async def test_gate_reads_toggle_and_customer_row_existence(
    session: AsyncSession, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """Real ``session_factory`` fixture (same savepoint connection as ``session``)."""
    gate = CustomerCaptchaGate(session_factory)
    enabled = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    disabled = Tenant(name="Shop", slug=f"shop-{uuid4().hex[:8]}")
    session.add_all([enabled, disabled])
    await session.flush()
    session.add_all(
        [
            TenantSettings(tenant_id=enabled.id, is_captcha_enabled=True),
            TenantSettings(tenant_id=disabled.id),
        ]
    )
    # An existing customer without a chosen language is NOT a newcomer (discovery trap).
    session.add(Customer(tenant_id=enabled.id, telegram_user_id=910_201))
    await session.flush()

    assert await gate.state(enabled.id, 910_201) == CaptchaState(enabled=True, exists=True)
    assert await gate.state(enabled.id, 910_202) == CaptchaState(enabled=True, exists=False)
    assert await gate.state(disabled.id, 910_202) == CaptchaState(enabled=False, exists=False)
    # A tenant without a settings row cannot have the captcha on.
    assert await gate.state(uuid4(), 910_202) == CaptchaState(enabled=False, exists=False)


def test_tenant_captcha_migration_ring(scratch_db: tuple[str, Query]) -> None:
    url, query = scratch_db
    run_alembic(url, command.upgrade, PREVIOUS)
    assert query(_WHERE) == [(0,)]

    run_alembic(url, command.upgrade, REVISION)
    assert query(_WHERE) == [(1,)]
    assert query(_COLUMN_DEF) == [("false", "NO")]  # NOT NULL DEFAULT false, off for all shops

    run_alembic(url, command.downgrade, PREVIOUS)
    assert query(_WHERE) == [(0,)]
