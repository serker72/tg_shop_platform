"""A2 (fix-plan 1): ``iam.user.delete`` publishes ONE ``staff_change/remove`` per LIVE shop of
the moderator (resolved before the assignments are removed); a user without shops publishes
nothing; a soft-deleted shop is skipped (B6). Real PostgreSQL / Redis, the REAL outbox."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.modules.iam.admin_service import UserAdminService
from app.modules.iam.cache import PermissionCache
from app.modules.iam.models import Tenant, TenantLogChannel, TenantModerator, User
from app.modules.iam.service import PermissionService
from app.shared_kernel.infrastructure.outbox import build_outbox_broker, outbox_messages
from app.shared_kernel.infrastructure.tenant_log_events import (
    TENANT_LOG_QUEUE,
    TenantLogPublisher,
)

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.7")]

_IDS = iter(range(2_300_000_000, 2_300_000_050))


async def test_user_delete_publishes_staff_remove_for_every_live_shop(
    engine: AsyncEngine, clean_db: AsyncEngine, redis_client: Any
) -> None:
    outbox = build_outbox_broker(engine)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        admin = User(telegram_user_id=next(_IDS), telegram_user_name="admin", is_superuser=True)
        moderator = User(telegram_user_id=next(_IDS), telegram_user_name="mod")
        loner = User(telegram_user_id=next(_IDS), telegram_user_name="loner")
        shops = [
            Tenant(name=f"A2 shop {index}", slug=f"a2-{uuid.uuid4().hex[:8]}-{index}")
            for index in range(3)
        ]
        session.add_all([admin, moderator, loner, *shops])
        await session.commit()
        for shop in shops:
            session.add(TenantModerator(tenant_id=shop.id, user_id=moderator.id))
            session.add(TenantLogChannel(tenant_id=shop.id, stream="ops", chat_id=-1001234560000))
        shops[2].is_deleted = True  # B6: a deleted shop keeps the assignment but gets no log
        await session.commit()
        shop_ids = [str(shop.id) for shop in shops]
        admin_id = admin.telegram_user_id
        moderator_id = moderator.telegram_user_id
        loner_id = loner.telegram_user_id

    service = UserAdminService(
        session,
        PermissionService(session, PermissionCache(redis_client)),
        tenant_log=TenantLogPublisher(outbox),
    )
    await service.soft_delete(admin_id, moderator_id)
    await service.soft_delete(admin_id, loner_id)

    own: list[tuple[int, dict[str, Any]]] = []
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(outbox_messages.c.id, outbox_messages.c.payload)
                    .where(outbox_messages.c.queue == TENANT_LOG_QUEUE)
                    .order_by(outbox_messages.c.id)
                )
            ).all()
        own = [
            (row_id, json.loads(payload) if isinstance(payload, (bytes, str)) else payload)
            for row_id, payload in rows
            if (json.loads(payload) if isinstance(payload, (bytes, str)) else payload)["tenant_id"]
            in shop_ids
        ]
        # Two live shops -> exactly two events (any order); the deleted shop and the loner -> none.
        assert sorted(env["tenant_id"] for _, env in own) == sorted(shop_ids[:2])
        for _, env in own:
            assert env["type"] == "staff_change"
            assert env["payload"]["action"] == "remove"
            assert env["payload"]["staff_display"].startswith("@mod")
            assert env["payload"]["actor_display"].startswith("@admin")
    finally:
        if own:
            async with engine.begin() as conn:
                await conn.execute(
                    outbox_messages.delete().where(
                        outbox_messages.c.id.in_([row_id for row_id, _ in own])
                    )
                )
