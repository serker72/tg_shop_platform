"""Generation key + invalidation of the client LanguageContext cache (task 13).

The per-tenant snapshots live in the storefront client
(``tg_client/router.py::LanguageContextCache``); IAM owns the write path
(``TenantAdminService.update_settings`` -> ``default_language_code``) and bumps the
generation after commit, like the ``invalidate*`` pattern of the permission cache.
``Language`` rows have no write service in milestone II (seed / migrations only): a
migration changing them must bump the generation too (same rule as
``invalidate_permissions``); the snapshot TTL is the safety net until then.
"""

from __future__ import annotations

from typing import Final

from redis.asyncio import Redis

from app.shared_kernel.infrastructure.generational_cache import (
    GenerationalCache,
    InvalidationResult,
    RedisCircuitBreaker,
)

__all__ = [
    "LANGUAGE_CONTEXT_GEN_KEY",
    "LANGUAGE_CONTEXT_KEY_PREFIX",
    "LANGUAGE_CONTEXT_TTL_SECONDS",
    "invalidate_language_context",
]

#: Global generation of every client language snapshot (INCR on a committed change).
LANGUAGE_CONTEXT_GEN_KEY: Final = "client:langctx:gen"
#: Per-tenant snapshot key: ``client:langctx:<tenant_id>`` (JSON, TTL-bounded).
LANGUAGE_CONTEXT_KEY_PREFIX: Final = "client:langctx:"
#: Safety-net TTL of a snapshot; correctness comes from the generation guard.
LANGUAGE_CONTEXT_TTL_SECONDS: Final = 60

#: One breaker per process (not per call): the invalidation path is hot on every committed
#: language change, and RedisCircuitBreaker keeps per-name failure state worth sharing.
_BREAKER: Final = RedisCircuitBreaker("client_langctx")


async def invalidate_language_context(redis: Redis) -> InvalidationResult:
    """Bump the generation after a committed language / default-language change.

    Best effort: ``ok=False`` means Redis did not confirm it (stale snapshots possible
    until the TTL); the caller's business transaction is already committed.
    """
    cache = GenerationalCache(redis, breaker=_BREAKER)
    return await cache.bump(LANGUAGE_CONTEXT_GEN_KEY, event="invalidate_failed")
