"""Owned Redis lease of one userbot session: ``lock:userbot:session:{id}``.

SET NX EX (TTL 300 s), heartbeat every 60 s with an owner-checked Lua renew;
release is compare-and-delete. Unlike ``SlotLock`` this lease is renewable, so a
long delivery keeps ownership while a dead worker loses it after the TTL
(AUTH_KEY_DUPLICATED: one session must never run in two parallel connections).
"""

from __future__ import annotations

import secrets
from typing import Any, Final
from uuid import UUID

from app.shared_kernel.infrastructure.redis_scripts import compare_and_delete

__all__ = [
    "LEASE_HEARTBEAT_SECONDS",
    "LEASE_KEY_PREFIX",
    "LEASE_TTL_SECONDS",
    "STALE_RELEASE_MAX_TTL",
    "SessionLease",
    "lease_key",
]

LEASE_KEY_PREFIX: Final = "lock:userbot:session"
LEASE_TTL_SECONDS: Final = 300
LEASE_HEARTBEAT_SECONDS: Final = 60

#: Renew ``KEYS[1]`` only if it still holds ``ARGV[1]`` (owner token); 1/0.
_COMPARE_AND_EXPIRE_LUA: Final = (
    "if redis.call('get', KEYS[1]) == ARGV[1] "
    "then return redis.call('expire', KEYS[1], ARGV[2]) end return 0"
)

#: A lease with TTL <= this has missed at least one 60 s renew (+10 s margin):
#: the owner is dead or stuck. UI re-claim (W4 p.8) only touches such leases.
STALE_RELEASE_MAX_TTL: Final = LEASE_TTL_SECONDS - LEASE_HEARTBEAT_SECONDS - 10

#: W4 p.8: drop the key ONLY if its TTL decayed below the renew horizon;
#: atomic against a concurrent owner renew (which resets TTL to the full 300).
_FORCE_RELEASE_STALE_LUA: Final = (
    "local ttl = redis.call('ttl', KEYS[1]) "
    "if ttl >= 0 and ttl <= tonumber(ARGV[1]) then return redis.call('del', KEYS[1]) end "
    "return 0"
)


def lease_key(session_id: UUID | str) -> str:
    return f"{LEASE_KEY_PREFIX}:{session_id}"


class SessionLease:
    """One lease per session; the owner is identified by a random token."""

    def __init__(self, redis: Any) -> None:
        self._redis = redis

    async def acquire(
        self, session_id: UUID | str, ttl_seconds: int = LEASE_TTL_SECONDS
    ) -> str | None:
        """Token if this caller owns the session, ``None`` if taken. Redis errors
        propagate: the caller fails closed."""
        token = secrets.token_hex(16)
        acquired = await self._redis.set(lease_key(session_id), token, nx=True, ex=ttl_seconds)
        return token if acquired else None

    async def renew(
        self, session_id: UUID | str, token: str, ttl_seconds: int = LEASE_TTL_SECONDS
    ) -> bool:
        """Owner-checked heartbeat: extend the TTL only while we still own the key."""
        return bool(
            await self._redis.eval(
                _COMPARE_AND_EXPIRE_LUA, 1, lease_key(session_id), token, ttl_seconds
            )
        )

    async def release(self, session_id: UUID | str, token: str) -> bool:
        """Compare-and-delete: never remove a key re-taken by someone else."""
        return await compare_and_delete(self._redis, lease_key(session_id), token)

    async def exists(self, session_id: UUID | str) -> bool:
        return bool(await self._redis.exists(lease_key(session_id)))

    async def force_release_stale(self, session_id: UUID | str, max_ttl_seconds: int) -> bool:
        """W4 p.8: re-claim a hung lease (runbook procedure, now in the UI).
        A healthy renewing owner resets TTL to LEASE_TTL_SECONDS every heartbeat
        and is never dispossessed. Residual window (accepted, see runbook): an
        owner stuck >70 s without a heartbeat (blocked event loop) IS evicted
        while its Telethon connection may still be open — a narrow
        AUTH_KEY_DUPLICATED risk. The caller additionally verifies that no
        QUEUED/RUNNING mailing exists for the session."""
        return bool(
            await self._redis.eval(
                _FORCE_RELEASE_STALE_LUA, 1, lease_key(session_id), max_ttl_seconds
            )
        )
