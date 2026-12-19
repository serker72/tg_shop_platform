"""Dishka provider of the orders module (task-08), pattern of ``catalog/ioc.py``."""

from __future__ import annotations

from dishka import Provider, Scope, provide
from faststream_outbox import OutboxBroker
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.logging.ports import ActivityLogger, AuditLogger
from app.modules.orders.service import PurchaseService
from app.shared_kernel.infrastructure.tenant_log_events import TenantLogPublisher


class OrdersProvider(Provider):
    """Request-scoped atomic purchase service."""

    @provide(scope=Scope.REQUEST)
    def provide_purchase_service(
        self,
        session: AsyncSession,
        audit: AuditLogger,
        activity: ActivityLogger,
        outbox_broker: OutboxBroker,
    ) -> PurchaseService:
        return PurchaseService(
            session, audit=audit, activity=activity, tenant_log=TenantLogPublisher(outbox_broker)
        )


__all__ = ["OrdersProvider"]
