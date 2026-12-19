"""Data access of userbot sessions and mailings. Never commits: the caller owns
the transaction. Lock getters filter tombstones (task-06 lesson)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import false, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.modules.userbot.models import (
    MAILING_STATUS_IDLE,
    MAILING_STATUS_PAUSED,
    MAILING_STATUS_QUEUED,
    MAILING_STATUS_RUNNING,
    SESSION_STATUS_ACTIVE,
    USERBOT_SETTINGS_ID,
    UserbotMailing,
    UserbotPlatformSettings,
    UserbotSession,
)

__all__ = ["UserbotRepository"]


class UserbotRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, obj: UserbotSession | UserbotMailing | UserbotPlatformSettings) -> Any:
        self._session.add(obj)
        await self._session.flush()
        return obj

    async def get_session(
        self,
        session_id: UUID,
        tenant_id: UUID | None = None,
        *,
        for_update: bool = False,
        skip_locked: bool = False,
    ) -> UserbotSession | None:
        """The session row is the PostgreSQL serialization point of manual and
        scheduled enqueues (``FOR UPDATE``; ``SKIP LOCKED`` for the due scan)."""
        stmt = select(UserbotSession).where(
            UserbotSession.id == session_id, UserbotSession.is_deleted.is_(false())
        )
        if tenant_id is not None:
            stmt = stmt.where(UserbotSession.tenant_id == tenant_id)
        if for_update:
            stmt = stmt.with_for_update(skip_locked=skip_locked).execution_options(
                populate_existing=True
            )
        return (await self._session.scalars(stmt)).one_or_none()

    async def list_sessions(self, tenant_id: UUID) -> list[UserbotSession]:
        stmt = (
            select(UserbotSession)
            .where(
                UserbotSession.tenant_id == tenant_id,
                UserbotSession.is_deleted.is_(false()),
            )
            .order_by(UserbotSession.created_at, UserbotSession.id)
        )
        return list(await self._session.scalars(stmt))

    async def session_by_proxy(self, proxy_id: UUID) -> UserbotSession | None:
        stmt = select(UserbotSession).where(
            UserbotSession.proxy_id == proxy_id, UserbotSession.is_deleted.is_(false())
        )
        return (await self._session.scalars(stmt)).one_or_none()

    async def get_mailing(
        self,
        mailing_id: UUID,
        tenant_id: UUID | None = None,
        *,
        for_update: bool = False,
    ) -> UserbotMailing | None:
        stmt = select(UserbotMailing).where(
            UserbotMailing.id == mailing_id, UserbotMailing.is_deleted.is_(false())
        )
        if tenant_id is not None:
            stmt = stmt.where(UserbotMailing.tenant_id == tenant_id)
        if for_update:
            stmt = stmt.with_for_update().execution_options(populate_existing=True)
        return (await self._session.scalars(stmt)).one_or_none()

    async def list_mailings(self, tenant_id: UUID) -> list[UserbotMailing]:
        stmt = (
            select(UserbotMailing)
            .where(UserbotMailing.tenant_id == tenant_id, UserbotMailing.is_deleted.is_(false()))
            .order_by(UserbotMailing.created_at, UserbotMailing.id)
        )
        return list(await self._session.scalars(stmt))

    async def due_candidates(self, limit: int = 50) -> list[UserbotMailing]:
        """Deterministic due scan: ``DISTINCT ON (session_id)`` over IDLE rows with
        ``next_run_at <= NOW()`` and no QUEUED/RUNNING sibling for the session.
        W6-fix (defense-in-depth): INNER join on a LIVE session (``NOT is_deleted``)
        so no path that tombstones a session without pausing can create eternal due.
        No row locks here (PostgreSQL forbids FOR UPDATE with DISTINCT ON); the
        caller re-locks the session row and re-checks before the transition."""
        sibling = aliased(UserbotMailing)
        busy = (
            select(sibling.id)
            .where(
                sibling.session_id == UserbotMailing.session_id,
                sibling.status.in_((MAILING_STATUS_QUEUED, MAILING_STATUS_RUNNING)),
                sibling.is_deleted.is_(false()),
            )
            .exists()
        )
        stmt = (
            select(UserbotMailing)
            .join(UserbotSession, UserbotSession.id == UserbotMailing.session_id)
            .where(
                UserbotSession.is_deleted.is_(false()),
                UserbotMailing.status == MAILING_STATUS_IDLE,
                UserbotMailing.is_deleted.is_(false()),
                UserbotMailing.next_run_at <= func.now(),
                ~busy,
            )
            .order_by(UserbotMailing.session_id, UserbotMailing.next_run_at, UserbotMailing.id)
            .distinct(UserbotMailing.session_id)
            .limit(limit)
        )
        return list(await self._session.scalars(stmt))

    async def active_count(self, session_id: UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(UserbotMailing)
            .where(
                UserbotMailing.session_id == session_id,
                UserbotMailing.status.in_((MAILING_STATUS_QUEUED, MAILING_STATUS_RUNNING)),
                UserbotMailing.is_deleted.is_(false()),
            )
        )
        return int(await self._session.scalar(stmt) or 0)

    async def claim_running(self, mailing_id: UUID) -> bool:
        """QUEUED -> RUNNING, conditional: never overwrites another owner's state."""
        stmt = (
            update(UserbotMailing)
            .where(UserbotMailing.id == mailing_id, UserbotMailing.status == MAILING_STATUS_QUEUED)
            .values(status=MAILING_STATUS_RUNNING, updated_at=func.now())
            .returning(UserbotMailing.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.scalars(stmt)).first() is not None

    async def defer_if_queued(self, mailing_id: UUID, next_run_at: datetime) -> bool:
        """Busy lease: IDLE + postpone ONLY this undelivered QUEUED row (spec p.4)."""
        stmt = (
            update(UserbotMailing)
            .where(UserbotMailing.id == mailing_id, UserbotMailing.status == MAILING_STATUS_QUEUED)
            .values(status=MAILING_STATUS_IDLE, next_run_at=next_run_at, updated_at=func.now())
            .returning(UserbotMailing.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.scalars(stmt)).first() is not None

    async def finish_running(
        self,
        mailing_id: UUID,
        status: str,
        *,
        last_run_at: datetime | None = None,
        last_error: str | None = None,
        next_run_at: datetime | None = None,
    ) -> bool:
        """Settle only a row still RUNNING (a lost-lease worker never settles)."""
        values: dict[str, Any] = {
            "status": status,
            "last_error": last_error,
            "updated_at": func.now(),
        }
        if last_run_at is not None:
            values["last_run_at"] = last_run_at
        if next_run_at is not None:
            values["next_run_at"] = next_run_at
        stmt = (
            update(UserbotMailing)
            .where(UserbotMailing.id == mailing_id, UserbotMailing.status == MAILING_STATUS_RUNNING)
            .values(**values)
            .returning(UserbotMailing.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.scalars(stmt)).first() is not None

    async def incomplete_session(self, tenant_id: UUID, actor_tg_id: int) -> UserbotSession | None:
        """Newest ACTIVE session of the tenant OWNED BY THIS ACTOR without a stored
        StringSession (abandoned onboarding) - reused instead of reserving a new
        proxy. C2-6: never reuse another employee's incomplete session."""
        stmt = (
            select(UserbotSession)
            .where(
                UserbotSession.tenant_id == tenant_id,
                UserbotSession.created_by_tg_id == actor_tg_id,
                UserbotSession.is_deleted.is_(false()),
                UserbotSession.encrypted_session.is_(None),
                UserbotSession.status == SESSION_STATUS_ACTIVE,
            )
            .order_by(UserbotSession.created_at.desc(), UserbotSession.id.desc())
            .limit(1)
        )
        return (await self._session.scalars(stmt)).first()

    async def abandoned_sessions(self, tenant_id: UUID, cutoff: datetime) -> list[UserbotSession]:
        stmt = select(UserbotSession).where(
            UserbotSession.tenant_id == tenant_id,
            UserbotSession.is_deleted.is_(false()),
            UserbotSession.encrypted_session.is_(None),
            UserbotSession.created_at < cutoff,
        )
        return list(await self._session.scalars(stmt))

    async def pause_all(self, session_id: UUID) -> int:
        # G2: never overwrite a RUNNING delivery (the active owner settles it).
        stmt = (
            update(UserbotMailing)
            .where(
                UserbotMailing.session_id == session_id,
                UserbotMailing.status.in_((MAILING_STATUS_IDLE, MAILING_STATUS_QUEUED)),
                UserbotMailing.is_deleted.is_(false()),
            )
            .values(status=MAILING_STATUS_PAUSED, updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(stmt)
        return int(getattr(result, "rowcount", 0) or 0)

    async def stale_active(self, cutoff: datetime) -> list[UserbotMailing]:
        """QUEUED/RUNNING rows untouched since ``cutoff`` (recovery candidates:
        the caller additionally verifies that no live Redis lease exists)."""
        stmt = (
            select(UserbotMailing)
            .where(
                UserbotMailing.status.in_((MAILING_STATUS_QUEUED, MAILING_STATUS_RUNNING)),
                UserbotMailing.is_deleted.is_(false()),
                UserbotMailing.updated_at < cutoff,
            )
            .order_by(UserbotMailing.id)
        )
        return list(await self._session.scalars(stmt))

    async def reset_stale(self, mailing_id: UUID, next_run_at: datetime) -> bool:
        stmt = (
            update(UserbotMailing)
            .where(
                UserbotMailing.id == mailing_id,
                UserbotMailing.status.in_((MAILING_STATUS_QUEUED, MAILING_STATUS_RUNNING)),
            )
            .values(status=MAILING_STATUS_IDLE, next_run_at=next_run_at, updated_at=func.now())
            .returning(UserbotMailing.id)
            .execution_options(synchronize_session=False)
        )
        return (await self._session.scalars(stmt)).first() is not None

    async def platform_settings(self) -> UserbotPlatformSettings | None:
        stmt = select(UserbotPlatformSettings).where(
            UserbotPlatformSettings.id == USERBOT_SETTINGS_ID
        )
        return (await self._session.scalars(stmt)).one_or_none()
