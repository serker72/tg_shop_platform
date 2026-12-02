"""Dishka providers for the mailings module (task 13b)."""

from __future__ import annotations

from dishka import Provider, Scope, provide
from faststream_outbox import OutboxBroker
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.iam.service import PermissionService
from app.modules.mailings.publisher import MailingPublisher
from app.modules.mailings.service import MailingService
from app.shared_kernel.domain.storage import StorageService


class MailingsProvider(Provider):
    """Request-scoped mailing constructor / launch service."""

    @provide(scope=Scope.REQUEST)
    def provide_mailing_publisher(self, outbox_broker: OutboxBroker) -> MailingPublisher:
        return MailingPublisher(outbox_broker)

    @provide(scope=Scope.REQUEST)
    def provide_mailing_service(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        publisher: MailingPublisher,
        storage: StorageService,
    ) -> MailingService:
        return MailingService(
            session, permissions=permissions, publisher=publisher, storage=storage
        )


__all__ = ["MailingsProvider"]
