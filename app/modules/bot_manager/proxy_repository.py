"""Data access of the proxy pool. Never commits: the service owns the transaction."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, any_, bindparam, false, func, select, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.bot_manager.models import (
    PROXY_PURPOSE_STORE_BOT,
    PROXY_PURPOSE_USERBOT,
    PROXY_STATUS_ACTIVE,
    PROXY_STATUS_QUARANTINE,
    Bot,
    Proxy,
)

__all__ = ["ProxyRepository"]


def _locked[S: Select[Any]](stmt: S) -> S:
    """``FOR UPDATE`` + ``populate_existing`` (``expire_on_commit=False`` keeps stale objects)."""
    return stmt.with_for_update().execution_options(populate_existing=True)


def _load() -> ColumnElement[int]:
    """Live bots of the current ``proxies`` row (correlated ``COUNT``)."""
    return (
        select(func.count(Bot.id))
        .where(Bot.proxy_id == Proxy.id, Bot.is_deleted.is_(false()))
        .correlate(Proxy)
        .scalar_subquery()
    )


class ProxyRepository:
    """Data access for :class:`Proxy` and ``bots.proxy_id``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, proxy: Proxy) -> Proxy:
        self._session.add(proxy)
        await self._session.flush()
        return proxy

    async def get(self, proxy_id: UUID, *, for_update: bool = False) -> Proxy | None:
        stmt = select(Proxy).where(Proxy.id == proxy_id, Proxy.is_deleted.is_(false()))
        if for_update:
            stmt = _locked(stmt)
        return (await self._session.scalars(stmt)).one_or_none()

    async def list_with_load(self) -> list[tuple[Proxy, int]]:
        """All live rows (all statuses) and their loads in one SQL statement."""
        stmt = (
            select(Proxy, _load())
            .where(Proxy.is_deleted.is_(false()))
            .order_by(Proxy.created_at, Proxy.id)
        )
        return list((await self._session.execute(stmt)).tuples())

    async def get_with_load(self, proxy_id: UUID) -> tuple[Proxy, int] | None:
        stmt = select(Proxy, _load()).where(Proxy.id == proxy_id, Proxy.is_deleted.is_(false()))
        return (await self._session.execute(stmt)).tuples().one_or_none()

    async def by_url_hash(self, url_hash: str) -> Proxy | None:
        return (
            await self._session.scalars(select(Proxy).where(Proxy.url_hash == url_hash))
        ).one_or_none()

    async def active_ids(self) -> list[UUID]:
        """ACTIVE ``store_bot`` proxies only: failure correlation ignores userbots (D3-a)."""
        stmt = (
            select(Proxy.id)
            .where(
                Proxy.purpose == PROXY_PURPOSE_STORE_BOT,
                Proxy.status == PROXY_STATUS_ACTIVE,
                Proxy.is_deleted.is_(false()),
            )
            .order_by(Proxy.id)
        )
        return list(await self._session.scalars(stmt))

    def _available(self, max_bots: int) -> Select[Proxy]:
        load = _load()
        return (
            select(Proxy)
            .where(
                Proxy.purpose == PROXY_PURPOSE_STORE_BOT,
                Proxy.status == PROXY_STATUS_ACTIVE,
                Proxy.is_deleted.is_(false()),
                # Effective limit (D1-a): the env value stays the global IP cap.
                load < func.least(max_bots, Proxy.max_bindings),
            )
            .order_by(Proxy.strike_count, load, Proxy.id)
        )

    async def pick_available(
        self, max_bots: int, *, exclude: set[UUID] | None = None
    ) -> Proxy | None:
        """Best ACTIVE proxy with a free slot, excluding already attempted candidates."""
        stmt = self._available(max_bots)
        if exclude:
            stmt = stmt.where(Proxy.id.not_in(exclude))
        return (await self._session.scalars(stmt.limit(1))).first()

    async def available_ids(self, max_bots: int, *, exclude: UUID | None = None) -> list[UUID]:
        stmt = self._available(max_bots).with_only_columns(Proxy.id)
        if exclude is not None:
            stmt = stmt.where(Proxy.id != exclude)
        return list(await self._session.scalars(stmt))

    async def bot_proxy_id(self, bot_id: UUID) -> tuple[UUID | None] | None:
        """``(proxy_id,)`` of a live bot without a lock; ``None`` - no such bot."""
        stmt = select(Bot.proxy_id).where(Bot.id == bot_id, Bot.is_deleted.is_(false()))
        row = (await self._session.execute(stmt)).first()
        return None if row is None else (row[0],)

    async def bot_count(self, proxy_id: UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(Bot)
            .where(Bot.proxy_id == proxy_id, Bot.is_deleted.is_(false()))
        )
        return int(await self._session.scalar(stmt) or 0)

    async def release_bots(self, proxy_id: UUID) -> tuple[UUID, ...]:
        """With the proxy locked, clear its bindings and return the released bot ids."""
        # Match stop_tenant's lock order rather than letting UPDATE's plan choose it.
        lock_stmt = (
            select(Bot.id).where(Bot.proxy_id == proxy_id).order_by(Bot.id).with_for_update()
        )
        bot_ids = (await self._session.scalars(lock_stmt)).all()
        if not bot_ids:
            return ()
        locked_ids = bindparam("locked_bot_ids", bot_ids, type_=ARRAY(PG_UUID(as_uuid=True)))
        stmt = (
            update(Bot)
            .where(Bot.proxy_id == proxy_id, Bot.id == any_(locked_ids))
            .values(proxy_id=None, updated_at=func.now())
            .returning(Bot.id)
            .execution_options(synchronize_session=False)
        )
        return tuple(sorted((await self._session.scalars(stmt)).all()))

    async def reserve_userbot(self) -> Proxy | None:
        """Atomically claim a free ACTIVE userbot proxy (``FOR UPDATE SKIP LOCKED``).

        W6 cutover: occupancy is the LIVE session (partial UNIQUE on
        ``tenant_userbot_sessions.proxy_id``), not a marker column. The row lock is
        held until the service commits the session row, so parallel reservations of
        the same proxy never both succeed; ``SKIP LOCKED`` moves contenders on.
        """
        from app.modules.userbot.models import UserbotSession

        bound = (
            select(UserbotSession.id)
            .where(UserbotSession.proxy_id == Proxy.id, UserbotSession.is_deleted.is_(false()))
            .exists()
        )
        stmt = (
            select(Proxy)
            .where(
                Proxy.purpose == PROXY_PURPOSE_USERBOT,
                Proxy.status == PROXY_STATUS_ACTIVE,
                ~bound,
                Proxy.is_deleted.is_(false()),
            )
            .order_by(Proxy.id)
            .limit(1)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        return (await self._session.scalars(stmt)).first()

    async def userbot_busy_ids(self, proxy_ids: list[UUID]) -> set[UUID]:
        """W6 cutover: proxies with a LIVE userbot session (one batch query, no N+1)."""
        if not proxy_ids:
            return set()
        from app.modules.userbot.models import UserbotSession

        stmt = select(UserbotSession.proxy_id).where(
            UserbotSession.proxy_id.in_(proxy_ids), UserbotSession.is_deleted.is_(false())
        )
        return set((await self._session.scalars(stmt)).all())

    async def has_session_refs(self, proxy_id: UUID) -> bool:
        """W6-fix F6: ANY session row (live OR tombstone) FK-references the proxy via
        the composite (proxy_id, proxy_purpose) RESTRICT — a purpose change would
        otherwise raise IntegrityError (misleading UI 'Concurrent change conflict')."""
        from app.modules.userbot.models import UserbotSession

        stmt = select(UserbotSession.id).where(UserbotSession.proxy_id == proxy_id).limit(1)
        return (await self._session.scalars(stmt)).first() is not None

    async def rehabilitate(self, banned_before: datetime) -> int:
        """Idempotent: ``store_bot`` quarantine older than ``banned_before`` -> active.

        Released userbot proxies stay in quarantine until an operator activates them.
        """
        stmt = (
            update(Proxy)
            .where(
                Proxy.purpose == PROXY_PURPOSE_STORE_BOT,
                Proxy.status == PROXY_STATUS_QUARANTINE,
                Proxy.last_ban_at < banned_before,
            )
            .values(status=PROXY_STATUS_ACTIVE, strike_count=0, updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(stmt)
        return int(getattr(result, "rowcount", 0) or 0)
