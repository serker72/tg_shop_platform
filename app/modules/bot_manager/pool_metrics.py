"""Background read-only poll of the proxy pool for ``master_bot`` metrics (task 13).

``ProxyPoolMonitor`` reads the live ``proxies`` rows and their bot load through
``ProxyRepository.list_with_load`` every :data:`POOL_POLL_INTERVAL_SECONDS` into
:class:`~app.modules.bot_manager.metrics.ProxyPoolState`; the ``/metrics`` handler only
reads that cache and never waits for PostgreSQL (lesson of task 03a: a synchronous
dependency inside the scrape blocked the event loop).
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Final

import structlog
from sqlalchemy import false, func, select
from sqlalchemy.exc import SQLAlchemyError

from app.modules.bot_manager.metrics import ProxyPoolState
from app.modules.bot_manager.models import (
    BOT_STATUSES,
    PROXY_PURPOSE_STORE_BOT,
    PROXY_PURPOSES,
    PROXY_STATUS_ACTIVE,
    PROXY_STATUSES,
    Bot,
)
from app.modules.bot_manager.proxy_repository import ProxyRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

__all__ = ["POOL_POLL_INTERVAL_SECONDS", "ProxyPoolMonitor"]

#: Poll period of the proxy pool in ``master_bot``; the cached snapshot is served while it
#: is younger than twice the period, otherwise ``proxies`` / ``proxy_free_capacity`` are absent.
POOL_POLL_INTERVAL_SECONDS: Final = 15.0
#: Timeout of one read-only pool SELECT of :class:`ProxyPoolMonitor`, seconds.
POOL_QUERY_TIMEOUT_SECONDS: Final = 5.0

_log = structlog.get_logger(__name__)


class ProxyPoolMonitor:
    """One bounded read-only SELECT per interval (no commit, session closed after the read).

    A failed or timed-out poll keeps the old snapshot, which goes stale after
    ``2 x interval`` and the series disappear (``absent``), like ``telegram_outage``.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        state: ProxyPoolState,
        *,
        max_bots_per_ip: int,
        interval_seconds: float = POOL_POLL_INTERVAL_SECONDS,
        timeout_seconds: float = POOL_QUERY_TIMEOUT_SECONDS,
    ) -> None:
        self._sessions = session_factory
        self._state = state
        self._max_bots = max_bots_per_ip
        self._interval = interval_seconds
        self._timeout = timeout_seconds

    async def check_once(self) -> bool:
        """One bounded poll; ``False`` - PG failed or timed out (state unchanged)."""
        try:
            async with asyncio.timeout(self._timeout):
                async with self._sessions() as session:
                    rows = await ProxyRepository(session).list_with_load()
                    # Second read-only aggregate in the same cycle/session: bots by status.
                    bot_rows = (
                        await session.execute(
                            select(Bot.status, func.count())
                            .where(Bot.is_deleted.is_(false()))
                            .group_by(Bot.status)
                        )
                    ).all()
        except (SQLAlchemyError, OSError, TimeoutError) as error:
            _log.warning("proxy_pool_metrics_check_failed", error=type(error).__name__)
            return False
        counts: dict[tuple[str, str], int] = dict.fromkeys(
            ((status, purpose) for status in PROXY_STATUSES for purpose in PROXY_PURPOSES), 0
        )
        free = 0
        for proxy, load in rows:
            key = (proxy.status, proxy.purpose)
            counts[key] = counts.get(key, 0) + 1
            if proxy.purpose == PROXY_PURPOSE_STORE_BOT and proxy.status == PROXY_STATUS_ACTIVE:
                # Store pool only (D3-a); effective limit LEAST(env cap, max_bindings) (D1-a).
                # Per-proxy clamp: an overloaded proxy never offsets free slots elsewhere.
                free += max(0, min(self._max_bots, proxy.max_bindings) - load)
        bots: dict[str, int] = dict.fromkeys(BOT_STATUSES, 0)
        for status, cnt in bot_rows:
            bots[status] = int(cnt)
        self._state.update(counts, free, bots)
        return True

    async def run(self) -> None:
        while True:
            await self.check_once()
            await asyncio.sleep(self._interval)

    @asynccontextmanager
    async def running(self) -> AsyncIterator[asyncio.Task[None]]:
        """Run the poll loop for the duration of the block; cancelled and awaited on exit."""
        task = asyncio.create_task(self.run(), name="proxy-pool-monitor")
        try:
            yield task
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
