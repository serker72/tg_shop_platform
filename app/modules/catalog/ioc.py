"""Dishka provider of the catalog module (task-05), pattern of ``mailings/ioc.py``."""

from __future__ import annotations

from dishka import Provider, Scope, provide
from faststream_outbox import OutboxBroker
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.service import CatalogService
from app.modules.catalog.service_diagnostics import CatalogDiagnosticsService
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.iam.service import PermissionService
from app.modules.logging.ports import AuditLogger
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.infrastructure.tenant_log_events import TenantLogPublisher


class CatalogProvider(Provider):
    """Request-scoped catalog admin service."""

    @provide(scope=Scope.REQUEST)
    def provide_catalog_service(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        audit: AuditLogger,
        storage: StorageService,
        outbox_broker: OutboxBroker,
    ) -> CatalogService:
        return CatalogService(
            session,
            permissions=permissions,
            audit=audit,
            storage=storage,
            tenant_log=TenantLogPublisher(outbox_broker),
        )

    @provide(scope=Scope.REQUEST)
    def provide_catalog_diagnostics_service(
        self,
        session: AsyncSession,
        permissions: PermissionService,
    ) -> CatalogDiagnosticsService:
        return CatalogDiagnosticsService(session, permissions)

    @provide(scope=Scope.REQUEST)
    def provide_catalog_items_service(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        audit: AuditLogger,
        storage: StorageService,
        outbox_broker: OutboxBroker,
    ) -> CatalogItemsService:
        return CatalogItemsService(
            session,
            permissions=permissions,
            audit=audit,
            storage=storage,
            tenant_log=TenantLogPublisher(outbox_broker),
        )


__all__ = ["CatalogProvider"]
