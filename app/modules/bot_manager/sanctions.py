"""Customer sanction service (mute / unmute) with RBAC, audit and tenant.logs.

Stage B1 (task-02, milestone IV):
- Enforces ``SANCTIONS_MANAGE`` in tenant scope via ``permissions.require``.
- Re-issuing a mute revokes the active row (if any), flushes, and inserts a new row so
  the partial unique index ``uq_customer_sanctions_active`` is satisfied and history is kept.
- Writes ``AuditLog`` (``entity_type="customer_sanction"``, ``action="customer.mute"`` /
  ``"customer.unmute"``) and appends a ``tenant.logs`` event in ``LogStream.CLIENTS`` inside
  the caller's transaction (never commits).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.bot_manager.models import Customer, CustomerSanction
from app.modules.bot_manager.repository import CustomerSanctionRepository
from app.modules.iam.models import User
from app.modules.iam.permissions import SANCTIONS_MANAGE
from app.modules.logging.events import AuditEvent
from app.modules.logging.ports import AuditLogger
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    unique_log_key,
)

__all__ = [
    "SANCTION_AUDIT_ENTITY",
    "SANCTION_MUTE_ACTION",
    "SANCTION_UNMUTE_ACTION",
    "CustomerSanctionGate",
    "CustomerSanctionService",
]

SANCTION_AUDIT_ENTITY = "customer_sanction"
SANCTION_MUTE_ACTION = "customer.mute"
SANCTION_UNMUTE_ACTION = "customer.unmute"


class PermissionGate(Protocol):
    """Subset of ``PermissionService`` used by :class:`CustomerSanctionService`."""

    async def require(self, actor: int, slug: str, tenant_id: UUID | None = None) -> object: ...


def _ensure_aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("expires_at must be timezone-aware")
    return value.astimezone(UTC)


_log = structlog.get_logger(__name__)
SANCTION_CACHE_TTL_SECONDS = 30
SANCTION_CACHE_PREFIX = "sf:mute"


def sanction_cache_key(tenant_id: UUID, telegram_user_id: int) -> str:
    return f"{SANCTION_CACHE_PREFIX}:{tenant_id}:{telegram_user_id}"


async def invalidate_sanction_cache(
    redis: Redis | None, tenant_id: UUID, telegram_user_id: int
) -> None:
    """Best-effort delete of the cached mute flag for ``(tenant_id, telegram_user_id)``."""
    if redis is None:
        return
    try:
        await redis.delete(sanction_cache_key(tenant_id, telegram_user_id))
    except (RedisError, OSError) as error:
        _log.warning("sanction_cache_invalidate_failed", error=type(error).__name__)


class CustomerSanctionGate:
    """Read-only mute check for client-bot middleware (optional Redis cache + DB fallback)."""

    def __init__(  # type: ignore[no-untyped-def]
        self,
        session_factory,
        redis: Redis | None = None,
        *,
        ttl_seconds: int = SANCTION_CACHE_TTL_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._redis = redis
        self._ttl = max(1, int(ttl_seconds))

    async def is_muted(self, tenant_id: UUID, telegram_user_id: int) -> bool:
        key = sanction_cache_key(tenant_id, telegram_user_id)
        if self._redis is not None:
            try:
                cached = await self._redis.get(key)
            except (RedisError, OSError) as error:
                _log.warning("sanction_cache_read_failed", error=type(error).__name__)
            else:
                if cached in (b"1", "1"):
                    return True
                if cached in (b"0", "0"):
                    return False

        now = datetime.now(UTC)
        async with self._session_factory() as session:
            muted, expires_at = await CustomerSanctionRepository(session).active_mute_state(
                tenant_id, telegram_user_id, now=now
            )

        if self._redis is not None:
            ttl = self._ttl
            if muted and expires_at is not None:
                aware_exp = (
                    expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=UTC)
                )
                remaining = int((aware_exp - now).total_seconds())
                if remaining <= 0:
                    return False
                ttl = max(1, min(self._ttl, remaining))
            try:
                await self._redis.set(key, "1" if muted else "0", ex=ttl)
            except (RedisError, OSError) as error:
                _log.warning("sanction_cache_write_failed", error=type(error).__name__)
        return muted


class CustomerSanctionService:
    """Commands and queries for per-tenant customer mute sanctions (caller commits)."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        permissions: PermissionGate,
        audit: AuditLogger,
        tenant_log: TenantLogPublisher | None = None,
        redis: Redis | None = None,
        on_changed: Callable[[UUID, int], Awaitable[None]] | None = None,
    ) -> None:
        self._session = session
        self._permissions = permissions
        self._audit = audit
        self._tenant_log = tenant_log
        self._redis = redis
        self._on_changed = on_changed
        self._repo = CustomerSanctionRepository(session)
        self._last_telegram_ids: dict[UUID, int] = {}

    async def invalidate_customer_cache(self, tenant_id: UUID, customer_id: UUID) -> None:
        """Invalidate Redis mute cache for ``customer_id`` (call AFTER ``session.commit()``)."""
        tg_id = self._last_telegram_ids.pop(customer_id, None)
        if tg_id is None:
            tg_id = await self._session.scalar(
                select(Customer.telegram_user_id).where(
                    Customer.id == customer_id,
                    Customer.tenant_id == tenant_id,
                )
            )
        if tg_id is None:
            return
        if self._on_changed is not None:
            await self._on_changed(tenant_id, tg_id)
        await invalidate_sanction_cache(self._redis, tenant_id, tg_id)

    async def get_active(
        self,
        tenant_id: UUID,
        customer_id: UUID,
        *,
        now: datetime | None = None,
    ) -> CustomerSanction | None:
        return await self._repo.get_active(tenant_id, customer_id, now=now)

    async def list_for_customer(self, tenant_id: UUID, customer_id: UUID) -> list[CustomerSanction]:
        return await self._repo.list_for_customer(tenant_id, customer_id)

    async def mute(
        self,
        actor: int,
        tenant_id: UUID,
        customer_id: UUID,
        *,
        expires_at: datetime | None,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> CustomerSanction:
        await self._permissions.require(actor, SANCTIONS_MANAGE, tenant_id)
        moment = now if now is not None else datetime.now(UTC)
        aware_expires = _ensure_aware(expires_at)
        if aware_expires is not None and aware_expires <= moment:
            raise ValueError("expires_at must be in the future")
        clean_reason = reason.strip() if reason else None
        if clean_reason == "":
            clean_reason = None

        actor_user_id = await self._resolve_user_id(actor)
        customer = await self._require_customer(tenant_id, customer_id, for_update=True)
        self._last_telegram_ids[customer.id] = customer.telegram_user_id

        # Replace any active row by revoking it first (keeps partial unique index satisfied).
        previous = await self._repo.revoke_active(
            tenant_id,
            customer_id,
            revoked_by_user_id=actor_user_id,
            revoked_at=moment,
        )
        if previous is not None:
            await self._session.flush()

        sanction = CustomerSanction(
            tenant_id=tenant_id,
            customer_id=customer_id,
            expires_at=aware_expires,
            reason=clean_reason,
            created_by_user_id=actor_user_id,
        )
        await self._repo.add(sanction)

        payload = {
            "customer_id": str(customer.id),
            "telegram_user_id": customer.telegram_user_id,
            "username": customer.username,
            "expires_at": aware_expires.isoformat() if aware_expires is not None else None,
            "reason": clean_reason,
            "replaced_sanction_id": str(previous.id) if previous is not None else None,
        }
        await self._audit.record(
            self._session,
            AuditEvent(
                actor_type="user",
                actor_id=actor,
                action=SANCTION_MUTE_ACTION,
                tenant_id=tenant_id,
                entity_type=SANCTION_AUDIT_ENTITY,
                entity_id=sanction.id,
                payload=payload,
                result="ok",
                created_at=moment,
            ),
        )
        if self._tenant_log is not None:
            await self._tenant_log.publish(
                self._session,
                tenant_id=tenant_id,
                stream=LogStream.CLIENTS,
                event_type=TenantLogEventType.CUSTOMER_MUTED,
                payload=payload,
                idempotency_key=unique_log_key(TenantLogEventType.CUSTOMER_MUTED),
                occurred_at=moment,
            )
        return sanction

    async def unmute(
        self,
        actor: int,
        tenant_id: UUID,
        customer_id: UUID,
        *,
        now: datetime | None = None,
    ) -> CustomerSanction | None:
        await self._permissions.require(actor, SANCTIONS_MANAGE, tenant_id)
        moment = now if now is not None else datetime.now(UTC)
        actor_user_id = await self._resolve_user_id(actor)
        revoked = await self._repo.revoke_active(
            tenant_id,
            customer_id,
            revoked_by_user_id=actor_user_id,
            revoked_at=moment,
            active_only=True,
        )
        if revoked is None:
            return None
        customer = await self._session.scalar(
            select(Customer).where(
                Customer.id == customer_id,
                Customer.tenant_id == tenant_id,
            )
        )
        if customer is not None:
            self._last_telegram_ids[customer.id] = customer.telegram_user_id
        payload = {
            "customer_id": str(customer_id),
            "telegram_user_id": customer.telegram_user_id if customer is not None else None,
            "username": customer.username if customer is not None else None,
            "reason": revoked.reason,
        }
        await self._audit.record(
            self._session,
            AuditEvent(
                actor_type="user",
                actor_id=actor,
                action=SANCTION_UNMUTE_ACTION,
                tenant_id=tenant_id,
                entity_type=SANCTION_AUDIT_ENTITY,
                entity_id=revoked.id,
                payload=payload,
                result="ok",
                created_at=moment,
            ),
        )
        if self._tenant_log is not None:
            await self._tenant_log.publish(
                self._session,
                tenant_id=tenant_id,
                stream=LogStream.CLIENTS,
                event_type=TenantLogEventType.CUSTOMER_UNMUTED,
                payload=payload,
                idempotency_key=unique_log_key(TenantLogEventType.CUSTOMER_UNMUTED),
                occurred_at=moment,
            )
        return revoked

    async def _resolve_user_id(self, telegram_user_id: int) -> UUID | None:
        return await self._session.scalar(
            select(User.id).where(User.telegram_user_id == telegram_user_id)
        )

    async def customer_exists(self, tenant_id: UUID, customer_id: UUID) -> bool:
        found = await self._session.scalar(
            select(Customer.id).where(
                Customer.id == customer_id,
                Customer.tenant_id == tenant_id,
            )
        )
        return found is not None

    async def _require_customer(
        self, tenant_id: UUID, customer_id: UUID, *, for_update: bool = False
    ) -> Customer:
        stmt = select(Customer).where(
            Customer.id == customer_id,
            Customer.tenant_id == tenant_id,
        )
        if for_update:
            stmt = stmt.with_for_update()
        customer = await self._session.scalar(stmt)
        if customer is None:
            raise LookupError("customer_not_found")
        return customer
