"""Unit: W4 p.8 — stale-lease force-release is TTL-guarded (Redis mocked)."""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

from app.modules.userbot.lease import (
    LEASE_HEARTBEAT_SECONDS,
    LEASE_TTL_SECONDS,
    STALE_RELEASE_MAX_TTL,
    SessionLease,
    lease_key,
)


def test_stale_threshold_below_renew_horizon() -> None:
    # A live owner renews to LEASE_TTL every heartbeat; only a lease that missed
    # at least one renew (+margin) may be re-claimed from the UI.
    assert STALE_RELEASE_MAX_TTL == LEASE_TTL_SECONDS - LEASE_HEARTBEAT_SECONDS - 10
    assert 0 < STALE_RELEASE_MAX_TTL < LEASE_TTL_SECONDS - LEASE_HEARTBEAT_SECONDS


async def test_force_release_stale_guarded_by_ttl() -> None:
    redis = AsyncMock()
    redis.eval.return_value = 1
    lease = SessionLease(redis)
    sid = uuid4()
    assert await lease.force_release_stale(sid, STALE_RELEASE_MAX_TTL) is True
    script, numkeys, key, threshold = redis.eval.call_args.args
    assert numkeys == 1
    assert key == lease_key(sid)
    assert threshold == STALE_RELEASE_MAX_TTL
    assert "ttl" in script and "del" in script
    redis.eval.return_value = 0
    assert await lease.force_release_stale(sid, STALE_RELEASE_MAX_TTL) is False
