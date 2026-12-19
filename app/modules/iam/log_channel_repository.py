"""Queries of :class:`~app.modules.iam.log_channel_service.TenantLogChannelService`.

No commit here - the service commits. The table has no soft delete, so ``BaseRepository``
(filters ``is_deleted``) is not used.
"""

from __future__ import annotations

import uuid

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.iam.models import Tenant, TenantLogChannel

__all__ = ["TenantLogChannelRepository"]


def _locked[S: Select[TenantLogChannel]](stmt: S) -> S:
    """``FOR UPDATE`` + ``populate_existing``: the locked row overwrites a stale object of the
    identity map (``expire_on_commit=False`` keeps objects of earlier transactions)."""
    return stmt.with_for_update().execution_options(populate_existing=True)


class TenantLogChannelRepository:
    """Lookups and writes of ``tenant_log_channels`` (one row per ``(tenant_id, stream)``)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(
        self, tenant_id: uuid.UUID, stream: str, *, for_update: bool = False
    ) -> TenantLogChannel | None:
        stmt = select(TenantLogChannel).where(
            TenantLogChannel.tenant_id == tenant_id, TenantLogChannel.stream == stream
        )
        if for_update:
            stmt = _locked(stmt)
        return (await self._session.scalars(stmt)).one_or_none()

    async def list(self, tenant_id: uuid.UUID) -> list[TenantLogChannel]:
        stmt = (
            select(TenantLogChannel)
            .where(TenantLogChannel.tenant_id == tenant_id)
            .order_by(TenantLogChannel.stream)
        )
        return list((await self._session.scalars(stmt)).all())

    async def get_enabled(self, tenant_id: uuid.UUID, stream: str) -> TenantLogChannel | None:
        """The channel only when it is switched on AND the tenant is not soft-deleted
        (the delivery side skips disabled channels and deleted shops - B6)."""
        stmt = (
            select(TenantLogChannel)
            .join(Tenant, Tenant.id == TenantLogChannel.tenant_id)
            .where(
                TenantLogChannel.tenant_id == tenant_id,
                TenantLogChannel.stream == stream,
                TenantLogChannel.is_enabled.is_(True),
                Tenant.is_deleted.is_(False),
            )
        )
        return (await self._session.scalars(stmt)).one_or_none()

    async def add(self, channel: TenantLogChannel) -> TenantLogChannel:
        """Pending row + flush (``id``/timestamps are fetched through ``eager_defaults``)."""
        self._session.add(channel)
        await self._session.flush()
        return channel

    async def update(self, channel: TenantLogChannel) -> TenantLogChannel:
        """Flush the attributes changed by the caller."""
        self._session.add(channel)
        await self._session.flush()
        return channel
