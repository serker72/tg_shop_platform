"""Dishka provider of the IAM module.

Requires ``redis.asyncio.Redis`` (``RedisProvider``), ``AsyncSession``
(``DatabaseProvider``) and ``SystemSettingsCache`` (``SystemProvider``).
"""

from __future__ import annotations

from dishka import Provider, Scope, provide
from faststream_outbox import OutboxBroker
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.iam.admin_service import (
    AccessAdminService,
    RoleAdminService,
    TenantAdminService,
    UserAdminService,
)
from app.modules.iam.cache import PermissionCache
from app.modules.iam.language_cache import invalidate_language_context
from app.modules.iam.log_channel_service import TenantLogChannelService
from app.modules.iam.presentation.tg_master.queries import IamAdminQueries
from app.modules.iam.service import PermissionService
from app.modules.system.cache import SystemSettingsCache
from app.shared_kernel.infrastructure.tenant_log_events import TenantLogPublisher

__all__ = ["IamProvider"]


class IamProvider(Provider):
    """``PermissionCache`` (APP), ``PermissionService`` and admin services (REQUEST)."""

    @provide(scope=Scope.APP)
    def provide_permission_cache(self, redis: Redis) -> PermissionCache:
        """Process-wide cache over the shared Redis client."""
        return PermissionCache(redis)

    @provide(scope=Scope.REQUEST)
    def provide_permission_service(
        self, session: AsyncSession, cache: PermissionCache, settings_cache: SystemSettingsCache
    ) -> PermissionService:
        """Permission checker bound to the request session (TTL from the settings cache)."""
        return PermissionService(session, cache, settings_cache=settings_cache)

    @provide(scope=Scope.REQUEST)
    def provide_tenant_admin_service(
        self,
        session: AsyncSession,
        permissions: PermissionService,
        redis: Redis,
        outbox_broker: OutboxBroker,
    ) -> TenantAdminService:
        async def on_language_change() -> None:
            # Bump the client LanguageContext generation after a committed
            # default_language_code change (task 13, best effort).
            await invalidate_language_context(redis)

        return TenantAdminService(
            session,
            permissions,
            on_language_change=on_language_change,
            tenant_log=TenantLogPublisher(outbox_broker),
        )

    @provide(scope=Scope.REQUEST)
    def provide_user_admin_service(
        self, session: AsyncSession, permissions: PermissionService, outbox_broker: OutboxBroker
    ) -> UserAdminService:
        return UserAdminService(session, permissions, tenant_log=TenantLogPublisher(outbox_broker))

    @provide(scope=Scope.REQUEST)
    def provide_role_admin_service(
        self, session: AsyncSession, permissions: PermissionService, outbox_broker: OutboxBroker
    ) -> RoleAdminService:
        return RoleAdminService(session, permissions, tenant_log=TenantLogPublisher(outbox_broker))

    @provide(scope=Scope.REQUEST)
    def provide_access_admin_service(
        self, session: AsyncSession, permissions: PermissionService, outbox_broker: OutboxBroker
    ) -> AccessAdminService:
        return AccessAdminService(
            session, permissions, tenant_log=TenantLogPublisher(outbox_broker)
        )

    @provide(scope=Scope.REQUEST)
    def provide_log_channel_service(
        self, session: AsyncSession, permissions: PermissionService
    ) -> TenantLogChannelService:
        """The 3 tenant log streams (milestone III): the Master Bot «Лог-каналы» screens."""
        return TenantLogChannelService(session, permissions)

    @provide(scope=Scope.REQUEST)
    def provide_admin_queries(self, session: AsyncSession) -> IamAdminQueries:
        """Read-only queries of the Master Bot IAM dialogs."""
        return IamAdminQueries(session)
