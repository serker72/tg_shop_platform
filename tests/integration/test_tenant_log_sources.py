"""Tenant log sources against PostgreSQL (tenant-log-streams W2): a catalog change and a
settings change reach the REAL outbox (``tenant.logs``) with their stream; the purchase
counter is covered by ``test_purchase_service.py`` (its seed helpers)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.modules.catalog.service import CatalogService
from app.modules.iam.admin_service import TenantAdminService
from app.modules.iam.models import Tenant, TenantLogChannel, TenantSettings, User
from app.modules.logging.audit import SqlAuditLogger
from app.shared_kernel.infrastructure.outbox import build_outbox_broker, outbox_messages
from app.shared_kernel.infrastructure.tenant_log_events import (
    TENANT_LOG_QUEUE,
    TenantLogPublisher,
)

pytestmark = pytest.mark.integration

CHAT_ID = -1001234567890
_IDS = iter(range(2_200_000_000, 2_200_000_100))


class _Allow:
    """Permission stub: every ``require`` passes (RBAC is covered by the module tests)."""

    async def require(self, actor: int, slug: str, tenant_id: object = None) -> object:
        return None


async def test_catalog_and_settings_changes_reach_outbox_with_their_streams(
    engine: AsyncEngine, clean_db: AsyncEngine
) -> None:
    outbox = build_outbox_broker(engine)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        tenant = Tenant(name="W2 shop", slug=f"w2-{uuid4().hex[:8]}")
        owner = User(telegram_user_id=next(_IDS), telegram_user_name="owner", is_superuser=True)
        session.add_all([tenant, owner])
        await session.commit()
        session.add(TenantSettings(tenant_id=tenant.id))
        await session.commit()
        tenant_id, actor = tenant.id, owner.telegram_user_id
        for stream in ("catalog", "ops"):
            session.add(TenantLogChannel(tenant_id=tenant_id, stream=stream, chat_id=CHAT_ID))
        await session.commit()
        buy_enabled = await session.scalar(
            select(TenantSettings.is_buy_enabled).where(TenantSettings.tenant_id == tenant_id)
        )

        catalog = CatalogService(
            session,
            permissions=_Allow(),
            audit=SqlAuditLogger(),
            storage=SimpleNamespace(),
            tenant_log=TenantLogPublisher(outbox),
        )
        section = await catalog.create_section(actor, tenant_id, name="Игры")

        admin = TenantAdminService(session, _Allow(), tenant_log=TenantLogPublisher(outbox))  # type: ignore[arg-type]
        await admin.update_settings(actor, tenant_id, {"is_buy_enabled": not buy_enabled})

    rows: Any = []
    try:
        async with engine.connect() as conn:
            rows = (
                await conn.execute(
                    select(outbox_messages.c.id, outbox_messages.c.payload)
                    .where(outbox_messages.c.queue == TENANT_LOG_QUEUE)
                    .order_by(outbox_messages.c.id)
                )
            ).all()
        envelopes = [json.loads(p) if isinstance(p, (bytes, str)) else p for _, p in rows]
        assert [(e["stream"], e["type"]) for e in envelopes] == [
            ("catalog", "catalog_change"),
            ("ops", "settings_change"),
        ]
        change = envelopes[0]["payload"]
        assert change["action"] == "create"
        assert change["entity_type"] == "section"
        assert change["entity_id"] == str(section.id)
        assert change["entity_title"] == "Игры"  # localized on the tenant default language
        assert change["details"] == {"name": "Игры"}
        assert change["actor_display"] == "@owner"
        assert envelopes[0]["tenant_id"] == str(tenant_id)
        settings = envelopes[1]["payload"]
        assert settings["changes"] == {
            "is_buy_enabled": {"before": buy_enabled, "after": not buy_enabled}
        }
        assert settings["actor_display"] == "@owner"
    finally:
        if rows:
            async with engine.begin() as conn:
                await conn.execute(
                    outbox_messages.delete().where(
                        outbox_messages.c.id.in_([row_id for row_id, _ in rows])
                    )
                )
