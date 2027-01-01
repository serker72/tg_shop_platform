"""Distributed sliding-window rate limiter (R2-a, atomic Lua, pattern redis_scripts).

Generalised from the mailings ``MailingRateLimiter`` (tenant-log-streams W3): one sorted
set per key shared by every replica. ``ZREMRANGEBYSCORE`` drops the entries older than the
window, ``ZCARD`` counts the rest; under the limit the send is recorded (one ``ZADD`` member
per token), otherwise the script returns the wait until enough old entries leave the window.
``tokens`` is the price of one send: ``1`` for a message, ``len(media)`` for an album (user
decision 2 of tenant-log-streams); a price above the limit is clipped to the limit.
Atomic - no read/modify race between replicas. Redis errors propagate and follow the
transient policy of the caller. The window allows a short burst up to the limit.
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Final
from uuid import uuid4

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

__all__ = ["MailingRateLimiter", "SlidingWindowRateLimiter", "resolve_rate_limit"]

_log = structlog.get_logger(__name__)


def resolve_rate_limit(
    tenant_limit: int | None,
    tenant_window: float | None,
    *,
    default_limit: int,
    default_window: float,
) -> tuple[int, float]:
    """Resolve effective ``(limit, window_seconds)`` from tenant overrides and global defaults."""
    limit = int(default_limit if tenant_limit is None else tenant_limit)
    window = float(default_window if tenant_window is None else tenant_window)
    if limit < 1:
        raise ValueError("rate limit must be a positive integer")
    if not math.isfinite(window) or window <= 0:
        raise ValueError("rate limit window_seconds must be positive")
    return limit, window


class SlidingWindowRateLimiter:
    """Per-key sliding window: ``limit`` tokens per ``window_seconds`` (``key_prefix:<key>``)."""

    _LUA: Final = (
        "local key = KEYS[1] "
        "local now = tonumber(ARGV[1]) "
        "local window = tonumber(ARGV[2]) "
        "local limit = tonumber(ARGV[3]) "
        "local tokens = tonumber(ARGV[4]) "
        "if tokens > limit then tokens = limit end "
        "redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window) "
        "local count = redis.call('ZCARD', key) "
        "if count + tokens > limit then "
        "  local need = count + tokens - limit "
        "  local oldest = redis.call('ZRANGE', key, need - 1, need - 1, 'WITHSCORES') "
        "  return math.ceil((tonumber(oldest[2]) + window - now) * 1000) "
        "end "
        "for i = 5, #ARGV do redis.call('ZADD', key, now, ARGV[i]) end "
        "redis.call('PEXPIRE', key, math.ceil(window * 1000) + 1000) "
        "return 0"
    )

    def __init__(
        self,
        redis: Redis,
        limit: int,
        *,
        window_seconds: float = 1.0,
        key_prefix: str = "rate",
    ) -> None:
        if limit < 1:
            raise ValueError("limit must be a positive integer")
        if not math.isfinite(window_seconds) or window_seconds <= 0:
            raise ValueError("window_seconds must be a positive finite number")
        self._script = redis.register_script(self._LUA)
        self._limit = int(limit)
        self._window = float(window_seconds)
        self._key_prefix = key_prefix
        self._last_redis_warn: float | None = None
        self._warn_interval = 15.0

    async def acquire(self, key: int | str, *, tokens: int = 1) -> None:
        """Block until ``tokens`` fit into the window of ``key`` (clipped to the limit)."""
        price = max(1, min(int(tokens), self._limit))
        while True:
            now = time.time()
            members = [f"{now}:{uuid4().hex}" for _ in range(price)]
            # Lua number returns are truncated to integers by Redis: the script returns
            # the wait in whole milliseconds, converted back to seconds here.
            delay_ms = await self._script(
                keys=[f"{self._key_prefix}:{key}"],
                args=[now, self._window, self._limit, price, *members],
            )
            delay = float(delay_ms) / 1000.0
            if delay <= 0:
                return
            await asyncio.sleep(min(delay, self._window) + 0.005)

    async def try_acquire(
        self,
        key: int | str,
        *,
        tokens: int = 1,
        limit: int | None = None,
        window_seconds: float | None = None,
    ) -> bool:
        """Non-blocking sliding-window check; fails open on Redis/OS errors."""
        eff_limit, eff_window = resolve_rate_limit(
            limit,
            window_seconds,
            default_limit=self._limit,
            default_window=self._window,
        )
        price = max(1, min(int(tokens), eff_limit))
        now = time.time()
        members = [f"{now}:{uuid4().hex}" for _ in range(price)]
        try:
            delay_ms = await self._script(
                keys=[f"{self._key_prefix}:{key}"],
                args=[now, eff_window, eff_limit, price, *members],
            )
        except (RedisError, OSError) as error:
            mono = time.monotonic()
            if self._last_redis_warn is None or mono - self._last_redis_warn >= self._warn_interval:
                self._last_redis_warn = mono
                _log.warning(
                    "rate_limit_redis_failed",
                    key_prefix=self._key_prefix,
                    error=type(error).__name__,
                )
            return True
        return float(delay_ms) <= 0


class MailingRateLimiter(SlidingWindowRateLimiter):
    """Per-bot limiter of the mailings delivery (``ml:rate:<telegram_bot_id>``); one token per send.

    Thin subclass of :class:`SlidingWindowRateLimiter`: the mailing behaviour (rate per second,
    one ZSET per bot, wait in whole milliseconds) is unchanged.
    """

    def __init__(self, redis: Redis, rate_per_second: int, *, window_seconds: float = 1.0) -> None:
        super().__init__(
            redis, rate_per_second, window_seconds=window_seconds, key_prefix="ml:rate"
        )
