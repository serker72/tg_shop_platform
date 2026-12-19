"""Dishka provider of the userbot module (task-03), pattern of ``billing/ioc.py``."""

from __future__ import annotations

from dishka import Provider, Scope, provide
from faststream_outbox import OutboxBroker
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.userbot.service import UserbotService


class UserbotProvider(Provider):
    """Request-scoped userbot service wired to the shared transactional outbox."""

    @provide(scope=Scope.REQUEST)
    def provide_userbot_service(
        self, session: AsyncSession, outbox: OutboxBroker
    ) -> UserbotService:
        return UserbotService(session, outbox=outbox)


__all__ = ["UserbotProvider"]
