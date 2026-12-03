"""Dishka provider of the catalog module (task-05), pattern of ``mailings/ioc.py``."""

from __future__ import annotations

from dishka import Provider, Scope, provide
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.service import CatalogService
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.iam.service import PermissionService
from app.modules.logging.ports import AuditLogger
from app.shared_kernel.domain.storage import StorageService


class CatalogProvider(Provider):
    """Request-scoped catalog admin service."""

    @provide(scope=Scope.REQUEST)
    def provide_catalog_service(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        audit: AuditLogger,
        storage: StorageService,
    ) -> CatalogService:
        return CatalogService(session, permissions=permissions, audit=audit, storage=storage)

    @provide(scope=Scope.REQUEST)
    def provide_catalog_items_service(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        audit: AuditLogger,
        storage: StorageService,
    ) -> CatalogItemsService:
        return CatalogItemsService(session, permissions=permissions, audit=audit, storage=storage)


__all__ = ["CatalogProvider"]
