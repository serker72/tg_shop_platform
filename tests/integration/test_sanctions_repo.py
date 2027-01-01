"""Integration tests for CustomerSanction lifecycle, isolation, audit, tenant.logs and RBAC seed.

Stage A contract (task-02, milestone IV):
- table ``customer_sanctions`` (model ``CustomerSanction`` in ``app.modules.bot_manager.models``);
- at most one unrevoked row per ``(tenant_id, customer_id)`` via partial unique index
  ``uq_customer_sanctions_active`` (``WHERE revoked_at IS NULL``); replacing/extending a mute
  revokes the previous row and inserts a new one so history is preserved;
- ``CustomerSanctionRepository`` (data access) and ``CustomerSanctionService`` (RBAC + audit +
  ``tenant.logs`` ``LogStream.CLIENTS`` outbox event in the same transaction);
- ``BuyersService.search(..., filter="muted")`` returns only customers with an active mute in
  that tenant;
- ``sanctions.manage`` seeded in PostgreSQL for ``admin``, ``senior_moderator``, ``moderator``
  and NOT for ``seller``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.modules.billing.buyers import BuyersService
from app.modules.bot_manager.models import Customer, CustomerSanction
from app.modules.bot_manager.repository import CustomerSanctionRepository
from app.modules.bot_manager.sanctions import CustomerSanctionService
from app.modules.iam.models import (
    Permission,
    Role,
    RolePermission,
    Tenant,
    TenantLogChannel,
    User,
)
from app.modules.iam.permissions import (
    ROLE_ADMIN,
    ROLE_MODERATOR,
    ROLE_SELLER,
    ROLE_SENIOR_MODERATOR,
    SANCTIONS_MANAGE,
)
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.models import AuditLog
from app.shared_kernel.infrastructure.outbox import build_outbox_broker, outbox_messages
from app.shared_kernel.infrastructure.tenant_log_events import (
    TENANT_LOG_QUEUE,
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
)

pytestmark = [pytest.mark.integration, pytest.mark.req("R-IV.2")]

_TG_IDS = iter(range(3_200_000_000, 3_200_000_500))


class _Allow:
    async def require(self, actor: int, slug: str, tenant_id: object = None) -> object:
        return None


@pytest.fixture
def maker(clean_db: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(clean_db, expire_on_commit=False)


async def _seed_tenant_customer(
    maker: async_sessionmaker[AsyncSession], *, username: str = "buyer"
) -> tuple[Tenant, Customer, User]:
    async with maker() as session:
        tenant = Tenant(name=f"Shop {uuid4().hex[:6]}", slug=f"s-{uuid4().hex[:8]}")
        staff = User(telegram_user_id=next(_TG_IDS), telegram_user_name="mod", is_superuser=True)
        session.add_all([tenant, staff])
        await session.flush()
        customer = Customer(
            tenant_id=tenant.id,
            telegram_user_id=next(_TG_IDS),
            username=username,
        )
        session.add(customer)
        await session.commit()
        return tenant, customer, staff


async def test_sanction_lifecycle_permanent_temp_extend_revoke_and_expiry(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    tenant, customer, staff = await _seed_tenant_customer(maker)
    now = datetime.now(UTC)

    async with maker() as session:
        repo = CustomerSanctionRepository(session)
        assert await repo.get_active(tenant.id, customer.id, now=now) is None
        assert (
            await repo.is_muted_by_telegram_id(tenant.id, customer.telegram_user_id, now=now)
            is False
        )

        # Permanent mute (expires_at=None).
        perm = CustomerSanction(
            tenant_id=tenant.id,
            customer_id=customer.id,
            expires_at=None,
            reason="spam",
            created_by_user_id=staff.id,
        )
        await repo.add(perm)
        await session.commit()

        active = await repo.get_active(tenant.id, customer.id, now=now + timedelta(days=365))
        assert active is not None and active.id == perm.id
        assert (
            await repo.is_muted_by_telegram_id(tenant.id, customer.telegram_user_id, now=now)
            is True
        )

        # Revoke and replace with a temporary mute (1 hour).
        revoked = await repo.revoke_active(
            tenant.id, customer.id, revoked_by_user_id=staff.id, revoked_at=now
        )
        assert revoked is not None and revoked.revoked_at is not None
        assert revoked.revoked_by_user_id == staff.id
        temp = CustomerSanction(
            tenant_id=tenant.id,
            customer_id=customer.id,
            expires_at=now + timedelta(hours=1),
            reason="flood",
            created_by_user_id=staff.id,
        )
        await repo.add(temp)
        await session.commit()

        # Active before expiry, inactive at/after expiry.
        assert (
            await repo.get_active(tenant.id, customer.id, now=now + timedelta(minutes=30))
            is not None
        )
        assert await repo.get_active(tenant.id, customer.id, now=now + timedelta(hours=1)) is None
        assert (
            await repo.is_muted_by_telegram_id(
                tenant.id, customer.telegram_user_id, now=now + timedelta(hours=2)
            )
            is False
        )

        history = await repo.list_for_customer(tenant.id, customer.id)
        assert len(history) == 2


async def test_partial_unique_index_blocks_two_unrevoked_sanctions(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    tenant, customer, staff = await _seed_tenant_customer(maker)

    async with maker() as session:
        session.add(
            CustomerSanction(
                tenant_id=tenant.id,
                customer_id=customer.id,
                expires_at=None,
                reason="first",
                created_by_user_id=staff.id,
            )
        )
        await session.commit()

    async with maker() as session:
        session.add(
            CustomerSanction(
                tenant_id=tenant.id,
                customer_id=customer.id,
                expires_at=None,
                reason="duplicate",
                created_by_user_id=staff.id,
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


async def test_tenant_isolation_for_sanctions_and_buyers_muted_filter(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    tenant_a, customer_a, staff_a = await _seed_tenant_customer(maker, username="alice_a")
    tenant_b, customer_b, _ = await _seed_tenant_customer(maker, username="alice_b")
    now = datetime.now(UTC)

    async with maker() as session:
        repo = CustomerSanctionRepository(session)
        await repo.add(
            CustomerSanction(
                tenant_id=tenant_a.id,
                customer_id=customer_a.id,
                expires_at=now + timedelta(hours=2),
                reason="abuse",
                created_by_user_id=staff_a.id,
            )
        )
        await session.commit()

        assert await repo.get_active(tenant_a.id, customer_a.id, now=now) is not None
        assert await repo.get_active(tenant_b.id, customer_a.id, now=now) is None
        assert await repo.get_active(tenant_b.id, customer_b.id, now=now) is None

        buyers = BuyersService(session)
        page_a = await buyers.search(tenant_a.id, filter="muted")
        page_b = await buyers.search(tenant_b.id, filter="muted")
        assert [row.id for row in page_a.items] == [customer_a.id]
        assert page_b.items == []


async def test_mute_and_unmute_write_audit_and_clients_outbox_in_same_transaction(
    engine: AsyncEngine,
    maker: async_sessionmaker[AsyncSession],
    redis_client: Any,
) -> None:
    _ = redis_client
    tenant, customer, staff = await _seed_tenant_customer(maker)
    outbox = build_outbox_broker(engine)

    async with maker() as session:
        session.add(
            TenantLogChannel(
                tenant_id=tenant.id,
                stream=LogStream.CLIENTS.value,
                chat_id=-1001234567890,
            )
        )
        await session.commit()

        service = CustomerSanctionService(
            session,
            permissions=_Allow(),
            audit=SqlAuditLogger(),
            tenant_log=TenantLogPublisher(outbox),
        )
        sanction = await service.mute(
            staff.telegram_user_id,
            tenant.id,
            customer.id,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            reason="flooding",
        )
        revoked = await service.unmute(staff.telegram_user_id, tenant.id, customer.id)
        await session.commit()

    assert revoked is not None and revoked.id == sanction.id

    async with maker() as session:
        audits = (
            await session.scalars(
                select(AuditLog)
                .where(
                    AuditLog.tenant_id == tenant.id,
                    AuditLog.entity_type == "customer_sanction",
                    AuditLog.entity_id == sanction.id,
                )
                .order_by(AuditLog.created_at)
            )
        ).all()
        assert [a.action for a in audits] == ["customer.mute", "customer.unmute"]

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                select(outbox_messages.c.payload)
                .where(outbox_messages.c.queue == TENANT_LOG_QUEUE)
                .order_by(outbox_messages.c.id)
            )
        ).all()
    envelopes = [json.loads(p) if isinstance(p, (bytes, str)) else p for (p,) in rows]
    tenant_events = [e for e in envelopes if e["tenant_id"] == str(tenant.id)]
    assert [(e["stream"], e["type"]) for e in tenant_events] == [
        (LogStream.CLIENTS.value, TenantLogEventType.CUSTOMER_MUTED.value),
        (LogStream.CLIENTS.value, TenantLogEventType.CUSTOMER_UNMUTED.value),
    ]


async def test_sanctions_manage_permission_is_seeded_for_expected_roles(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    async with maker() as session:
        rows = (
            await session.execute(
                select(Role.slug)
                .join(RolePermission, RolePermission.role_id == Role.id)
                .join(Permission, Permission.id == RolePermission.permission_id)
                .where(Permission.slug == SANCTIONS_MANAGE)
            )
        ).all()
    role_slugs = {slug for (slug,) in rows}
    assert {ROLE_ADMIN, ROLE_SENIOR_MODERATOR, ROLE_MODERATOR} <= role_slugs
    assert ROLE_SELLER not in role_slugs


class _Deny:
    async def require(self, actor: int, slug: str, tenant_id: object = None) -> object:
        raise PermissionError(slug)


async def test_sliding_window_rate_limiter_real_redis_lua_and_pexpire(redis_client: Any) -> None:
    import asyncio as _asyncio

    from app.entrypoints.bot_worker.rate_limit import SlidingWindowRateLimiter

    prefix = f"test:rl:{uuid4().hex[:8]}"
    key = "u1"
    redis_key = f"{prefix}:{key}"
    try:
        limiter = SlidingWindowRateLimiter(redis_client, 2, window_seconds=0.35, key_prefix=prefix)
        assert await limiter.try_acquire(key) is True
        assert await limiter.try_acquire(key) is True
        assert await limiter.try_acquire(key) is False
        pttl = await redis_client.pttl(redis_key)
        assert pttl > 0
        await _asyncio.sleep(0.42)
        assert await limiter.try_acquire(key) is True
    finally:
        await redis_client.delete(redis_key)


async def test_concurrent_mute_serializes_with_row_lock_no_integrity_error(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    import asyncio as _asyncio

    tenant, customer, staff = await _seed_tenant_customer(maker)

    async def _do_mute(reason: str) -> None:
        async with maker() as session:
            service = CustomerSanctionService(
                session,
                permissions=_Allow(),
                audit=SqlAuditLogger(),
                tenant_log=TenantLogPublisher(build_outbox_broker(session.bind)),  # type: ignore[arg-type]
            )
            await service.mute(
                staff.telegram_user_id,
                tenant.id,
                customer.id,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                reason=reason,
            )
            await session.commit()

    await _asyncio.gather(_do_mute("r1"), _do_mute("r2"))

    async with maker() as session:
        rows = (
            await session.scalars(
                select(CustomerSanction).where(
                    CustomerSanction.tenant_id == tenant.id,
                    CustomerSanction.customer_id == customer.id,
                )
            )
        ).all()
    assert len(rows) == 2
    assert sum(1 for row in rows if row.revoked_at is None) == 1


async def test_unmute_expired_sanction_returns_none_and_emits_no_audit_or_log(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    tenant, customer, staff = await _seed_tenant_customer(maker)
    past = datetime.now(UTC) - timedelta(minutes=10)
    async with maker() as session:
        session.add(
            CustomerSanction(
                tenant_id=tenant.id,
                customer_id=customer.id,
                expires_at=past,
                reason="old",
                created_by_user_id=staff.id,
            )
        )
        await session.commit()

    async with maker() as session:
        service = CustomerSanctionService(
            session,
            permissions=_Allow(),
            audit=SqlAuditLogger(),
            tenant_log=TenantLogPublisher(build_outbox_broker(session.bind)),  # type: ignore[arg-type]
        )
        revoked = await service.unmute(staff.telegram_user_id, tenant.id, customer.id)
        await session.commit()

    assert revoked is None
    async with maker() as session:
        audits = (
            await session.scalars(
                select(AuditLog).where(
                    AuditLog.tenant_id == tenant.id,
                    AuditLog.action == "customer.unmute",
                )
            )
        ).all()
        assert audits == []
        outbox_rows = (
            await session.execute(
                select(outbox_messages.c.payload).where(outbox_messages.c.queue == TENANT_LOG_QUEUE)
            )
        ).all()
        envelopes = [json.loads(p) if isinstance(p, (bytes, str)) else p for (p,) in outbox_rows]
        assert not any(
            e.get("tenant_id") == str(tenant.id)
            and e.get("type") == TenantLogEventType.CUSTOMER_UNMUTED.value
            for e in envelopes
        )


async def test_mute_denied_without_sanctions_manage(
    maker: async_sessionmaker[AsyncSession],
) -> None:
    tenant, customer, staff = await _seed_tenant_customer(maker)
    async with maker() as session:
        service = CustomerSanctionService(session, permissions=_Deny(), audit=SqlAuditLogger())
        with pytest.raises(PermissionError):
            await service.mute(
                staff.telegram_user_id,
                tenant.id,
                customer.id,
                expires_at=None,
                reason="denied",
            )


async def test_sanction_gate_and_rate_limit_loader_redis_cache_and_invalidation(
    maker: async_sessionmaker[AsyncSession],
    redis_client: Any,
) -> None:
    from app.entrypoints.bot_worker.app import _TenantRateLimitLoader
    from app.modules.bot_manager.sanctions import CustomerSanctionGate, sanction_cache_key
    from app.modules.iam.models import TenantSettings

    tenant, customer, staff = await _seed_tenant_customer(maker)
    mute_key = sanction_cache_key(tenant.id, customer.telegram_user_id)
    rl_key = f"sf:rl:cfg:{tenant.id}"
    try:
        async with maker() as session:
            session.add(
                TenantSettings(
                    tenant_id=tenant.id,
                    rate_limit_max_requests=7,
                    rate_limit_window_seconds=3.5,
                )
            )
            await session.commit()

        gate = CustomerSanctionGate(maker, redis_client, ttl_seconds=60)
        assert await gate.is_muted(tenant.id, customer.telegram_user_id) is False
        assert await redis_client.get(mute_key) in (b"0", "0")

        async with maker() as session:
            service = CustomerSanctionService(
                session, permissions=_Allow(), audit=SqlAuditLogger(), redis=redis_client
            )
            await service.mute(
                staff.telegram_user_id,
                tenant.id,
                customer.id,
                expires_at=datetime.now(UTC) + timedelta(seconds=10),
                reason="temp",
            )
            await session.commit()
            await service.invalidate_customer_cache(tenant.id, customer.id)

        assert await redis_client.get(mute_key) is None
        assert await gate.is_muted(tenant.id, customer.telegram_user_id) is True
        ttl = await redis_client.ttl(mute_key)
        assert 0 < ttl <= 10

        async with maker() as session:
            service = CustomerSanctionService(
                session, permissions=_Allow(), audit=SqlAuditLogger(), redis=redis_client
            )
            await service.unmute(staff.telegram_user_id, tenant.id, customer.id)
            await session.commit()
            await service.invalidate_customer_cache(tenant.id, customer.id)

        assert await redis_client.get(mute_key) is None
        assert await gate.is_muted(tenant.id, customer.telegram_user_id) is False

        loader = _TenantRateLimitLoader(maker, redis_client, ttl_seconds=60)
        assert await loader.get_limits(tenant.id) == (7, 3.5)
        assert await redis_client.ttl(rl_key) > 0
    finally:
        await redis_client.delete(mute_key, rl_key)
