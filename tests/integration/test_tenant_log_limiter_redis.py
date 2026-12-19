"""B11 (fix-plan 1, section 6): the per-chat Lua sliding window on a REAL Redis - 15 text
tokens fill the window of one chat; an album of 3 media (``tokens=3``) must WAIT (``need`` > 0)
and is charged nothing while it waits."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from app.entrypoints.bot_worker.rate_limit import SlidingWindowRateLimiter

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.7")]

CHAT_ID = -1001234567893
LIMIT = 15


async def test_album_waits_when_the_chat_window_is_full_on_real_redis(
    redis_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    limiter = SlidingWindowRateLimiter(
        redis_client, LIMIT, window_seconds=60.0, key_prefix="log:rate"
    )
    key = f"log:rate:{CHAT_ID}"
    waits: list[float] = []

    class _Stop(Exception):
        pass

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)
        raise _Stop  # the wait itself is not the subject here - the fact of waiting is

    try:
        for _ in range(LIMIT):
            await limiter.acquire(CHAT_ID, tokens=1)
        assert await redis_client.zcard(key) == LIMIT

        monkeypatch.setattr(asyncio, "sleep", fake_sleep)
        with pytest.raises(_Stop):
            await limiter.acquire(CHAT_ID, tokens=3)  # the album
        assert len(waits) == 1 and 0 < waits[0] <= 60.5
        assert await redis_client.zcard(key) == LIMIT  # not charged while waiting

        # A single text token does not fit either: the window is full regardless of the price.
        with pytest.raises(_Stop):
            await limiter.acquire(CHAT_ID, tokens=1)
        assert len(waits) == 2
    finally:
        monkeypatch.undo()
        await redis_client.delete(key)
