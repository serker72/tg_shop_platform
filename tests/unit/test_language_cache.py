"""LanguageContextCache: generation guard, TTL write, Redis-down fallback (task 13)."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from redis.exceptions import RedisError

from app.modules.iam.language_cache import (
    LANGUAGE_CONTEXT_GEN_KEY,
    LANGUAGE_CONTEXT_KEY_PREFIX,
    invalidate_language_context,
)
from app.modules.storefront.presentation.tg_client import router as client_router
from app.modules.storefront.presentation.tg_client.middlewares import LanguageContext
from app.modules.storefront.presentation.tg_client.router import LanguageContextCache

pytestmark = pytest.mark.req("R-II.10")

TENANT_ID = uuid4()
CTX = LanguageContext(
    choices=(("lv", "Latviešu"), ("ru", "Русский")), tenant_default=None, global_default="ru"
)


def _raw(generation: int) -> bytes:
    return json.dumps(
        {"g": generation, "choices": CTX.choices, "td": None, "gd": "ru"}, ensure_ascii=False
    ).encode()


class _Factory:
    @asynccontextmanager
    async def _open(self) -> Any:
        yield None

    def __call__(self) -> Any:
        return self._open()


def _cache(redis: Any, monkeypatch: pytest.MonkeyPatch) -> tuple[LanguageContextCache, AsyncMock]:
    loader = AsyncMock(return_value=CTX)
    monkeypatch.setattr(client_router, "load_language_context", loader)
    return LanguageContextCache(redis, cast(Any, _Factory())), loader


async def test_hit_skips_db_and_write(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = AsyncMock()
    redis.mget.return_value = [_raw(0), b"0"]
    cache, loader = _cache(redis, monkeypatch)
    assert await cache.get(TENANT_ID) == CTX
    loader.assert_not_awaited()
    redis.eval.assert_not_awaited()
    redis.mget.assert_awaited_once_with(
        f"{LANGUAGE_CONTEXT_KEY_PREFIX}{TENANT_ID}", LANGUAGE_CONTEXT_GEN_KEY
    )


async def test_miss_loads_and_writes_with_generation_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = AsyncMock()
    redis.mget.return_value = [None, b"2"]
    cache, loader = _cache(redis, monkeypatch)
    assert await cache.get(TENANT_ID) == CTX
    loader.assert_awaited_once()
    redis.eval.assert_awaited_once()
    args = redis.eval.await_args.args
    assert args[1] == 2  # one value key + one guard key
    assert args[2] == f"{LANGUAGE_CONTEXT_KEY_PREFIX}{TENANT_ID}"
    assert args[3] == LANGUAGE_CONTEXT_GEN_KEY
    assert args[5] == 60  # safety-net TTL
    assert args[6] == "2"  # guarded by the generation read before the DB load


async def test_stale_generation_reloads(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = AsyncMock()
    redis.mget.return_value = [_raw(0), b"1"]
    cache, loader = _cache(redis, monkeypatch)
    assert await cache.get(TENANT_ID) == CTX
    loader.assert_awaited_once()


async def test_redis_down_falls_back_to_db(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = AsyncMock()
    redis.mget.side_effect = RedisError("down")
    cache, loader = _cache(redis, monkeypatch)
    assert await cache.get(TENANT_ID) == CTX  # the update never breaks
    loader.assert_awaited_once()
    redis.eval.assert_not_awaited()


async def test_corrupted_generation_reloads_without_write(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = AsyncMock()
    redis.mget.return_value = [_raw(0), b"not-an-int"]
    cache, loader = _cache(redis, monkeypatch)
    assert await cache.get(TENANT_ID) == CTX
    loader.assert_awaited_once()
    redis.eval.assert_not_awaited()


async def test_corrupted_snapshot_reloads(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = AsyncMock()
    redis.mget.return_value = [b"{broken", b"0"]
    cache, loader = _cache(redis, monkeypatch)
    assert await cache.get(TENANT_ID) == CTX
    loader.assert_awaited_once()


async def test_invalidate_bumps_generation() -> None:
    redis = AsyncMock()
    redis.incr.return_value = 1
    result = await invalidate_language_context(redis)
    assert result.ok
    redis.incr.assert_awaited_once_with(LANGUAGE_CONTEXT_GEN_KEY)


async def test_invalidate_redis_down_reports_not_ok() -> None:
    redis = AsyncMock()
    redis.incr.side_effect = RedisError("down")
    result = await invalidate_language_context(redis)
    assert not result.ok
