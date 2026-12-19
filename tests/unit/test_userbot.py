"""Unit tests of the userbot domain (task-03): masking, intervals, jitter, lease.

Telethon is never connected here; the delivery engine is covered by integration
tests with mock clients only.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.modules.userbot.lease import (
    LEASE_TTL_SECONDS,
    SessionLease,
    lease_key,
)
from app.modules.userbot.models import UserbotPlatformSettings, UserbotSession
from app.modules.userbot.security import (
    compute_next_run,
    mask_phone,
    validate_intervals,
)
from app.modules.userbot.worker import _telethon_proxy
from app.shared_kernel.domain.exceptions import ValidationError


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("+79991234567", "+799******67"),
        ("7 (999) 123-45-67", "+799******67"),
        ("+1 555 010 9999", "+155******99"),
        ("123", "***"),
        ("", "***"),
    ],
)
def test_mask_phone(raw: str, expected: str) -> None:
    assert mask_phone(raw) == expected


def test_mask_phone_never_keeps_the_middle() -> None:
    masked = mask_phone("+79991234567")
    assert "12345" not in masked


@pytest.mark.parametrize(
    ("frequency", "interval"),
    [(0, 0), (-5, 0), (60, 60), (60, 61), (10, -1), (31 * 24 * 60, 0)],
)
def test_invalid_intervals(frequency: int, interval: int) -> None:
    with pytest.raises(ValidationError):
        validate_intervals(frequency, interval)


@pytest.mark.parametrize(("frequency", "interval"), [(1, 0), (60, 30), (1440, 120)])
def test_valid_intervals(frequency: int, interval: int) -> None:
    validate_intervals(frequency, interval)


def test_compute_next_run_jitter_bounds() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    rng = random.Random(42)
    for _ in range(200):
        nxt = compute_next_run(now, 60, 15, rng.randint)
        delta = (nxt - now).total_seconds() / 60
        assert 45 <= delta <= 75


def test_compute_next_run_zero_interval_is_exact() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    assert compute_next_run(now, 30, 0) == now + timedelta(minutes=30)


def test_session_repr_hides_secrets() -> None:
    row = UserbotSession(
        tenant_id=uuid4(),
        proxy_id=uuid4(),
        phone_masked="+799*****67",
        encrypted_session="SUPER-SECRET-STRING-SESSION",
    )
    text = repr(row)
    assert "SUPER-SECRET" not in text
    assert "+799" not in text
    assert "api_hash" not in repr(UserbotPlatformSettings(api_id=1, api_hash="x"))


def test_telethon_proxy_dict() -> None:
    proxy = _telethon_proxy("socks5://user:pass@10.0.0.1:1080")
    assert proxy["proxy_type"] == "socks5"
    assert proxy["addr"] == "10.0.0.1"
    assert proxy["port"] == 1080
    assert proxy["username"] == "user"
    assert proxy["password"] == "pass"


async def test_lease_acquire_nx_ttl() -> None:
    redis = AsyncMock()
    redis.set.return_value = True
    lease = SessionLease(redis)
    sid = uuid4()
    token = await lease.acquire(sid)
    assert token is not None
    args, kwargs = redis.set.call_args
    assert args[0] == lease_key(sid)
    assert kwargs == {"nx": True, "ex": LEASE_TTL_SECONDS}
    redis.set.return_value = None
    assert await lease.acquire(sid) is None


async def test_lease_renew_checks_owner() -> None:
    redis = AsyncMock()
    redis.eval.return_value = 1
    lease = SessionLease(redis)
    sid = uuid4()
    assert await lease.renew(sid, "token") is True
    script, numkeys, key, token, ttl = redis.eval.call_args.args
    assert "expire" in script and "get" in script
    assert (numkeys, key, token, ttl) == (1, lease_key(sid), "token", LEASE_TTL_SECONDS)
    redis.eval.return_value = 0
    assert await lease.renew(sid, "token") is False


async def test_lease_release_compare_and_delete() -> None:
    redis = AsyncMock()
    redis.eval.return_value = 1
    lease = SessionLease(redis)
    sid = uuid4()
    assert await lease.release(sid, "token") is True
    script = redis.eval.call_args.args[0]
    assert "del" in script
    redis.eval.return_value = 0
    assert await lease.release(sid, "token") is False
