"""Integration: task-03 fix-1 delivery lifecycle (G6/G9/G11/G12, FloodWait, ban).

Real PostgreSQL + Redis DB15; Telethon exclusively mocked.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from telethon import errors as tg_errors

from app.core.config import Settings
from app.modules.bot_manager.models import Proxy
from app.modules.iam.models import Tenant
from app.modules.userbot.lease import lease_key
from app.modules.userbot.models import UserbotSession
from app.modules.userbot.service import UserbotService
from app.modules.userbot.worker import process_delivery
from app.shared_kernel.domain.storage import StorageUnavailableError

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.3", "S-III.3")]


@pytest.fixture(autouse=True)
def _encryption_key(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.shared_kernel.infrastructure.encrypted_string.get_settings", lambda: settings
    )


async def _seed(
    engine: AsyncEngine, *, media: bool = False, created_by: int | None = 777001
) -> dict[str, Any]:
    ids: dict[str, Any] = {"tenant": uuid4(), "proxy": uuid4(), "session": uuid4()}
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Tenant(id=ids["tenant"], name="fix shop", slug=f"fix-{uuid4().hex[:10]}"))
        session.add(
            Proxy(
                id=ids["proxy"],
                url="socks5://u:p@10.2.2.2:1080",
                url_hash=uuid4().hex,
                purpose="userbot",
                max_bindings=1,
                reserved_by=ids["session"],
            )
        )
        await session.flush()
        session.add(
            UserbotSession(
                id=ids["session"],
                tenant_id=ids["tenant"],
                proxy_id=ids["proxy"],
                phone_masked="+799******67",
                encrypted_session="SECRET",
                created_by_tg_id=created_by,
            )
        )
        service = UserbotService(session)
        await service.set_platform_credentials(1, "h", 1, AsyncMock())
        row = await service.create_mailing(
            ids["tenant"],
            ids["session"],
            chat_ids=[-1001],
            text="hi",
            media_type="photo" if media else "text",
            media_ref="userbot/m" if media else None,
            frequency_minutes=60,
        )
        ids["mailing"] = row.id
        await session.commit()
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status = 'QUEUED' WHERE id = :i"), {"i": row.id}
        )
    return ids


def _client() -> AsyncMock:
    client = AsyncMock()
    client.get_entity.return_value = object()
    return client


async def _run(engine: AsyncEngine, redis: Any, ids: dict[str, Any], client: Any, **kw: Any) -> str:
    return await process_delivery(
        async_sessionmaker(engine, expire_on_commit=False),
        redis,
        ids["mailing"],
        client_factory=lambda *a: client,
        pause_seconds=0,
        **kw,
    )


async def test_transient_get_entity_defers_not_paused(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    client = _client()
    client.get_entity.side_effect = OSError("network")
    result = await _run(clean_db, redis_client, ids, client)
    assert result == "transient_deferred"
    async with clean_db.connect() as conn:
        status = await conn.scalar(
            text("SELECT status FROM userbot_mailings WHERE id = :i"), {"i": ids["mailing"]}
        )
    assert status == "IDLE"
    assert not await redis_client.exists(lease_key(ids["session"]))


async def test_forbidden_get_entity_pauses(clean_db: AsyncEngine, redis_client: Any) -> None:
    ids = await _seed(clean_db)
    client = _client()
    client.get_entity.side_effect = tg_errors.ChatWriteForbiddenError(request=None)
    result = await _run(clean_db, redis_client, ids, client)
    assert result == "consent_refused"
    async with clean_db.connect() as conn:
        status = await conn.scalar(
            text("SELECT status FROM userbot_mailings WHERE id = :i"), {"i": ids["mailing"]}
        )
    assert status == "PAUSED"


async def test_storage_failure_releases_lease(clean_db: AsyncEngine, redis_client: Any) -> None:
    ids = await _seed(clean_db, media=True)
    client = _client()
    storage = AsyncMock()
    storage.get.side_effect = StorageUnavailableError("minio down")
    with pytest.raises(StorageUnavailableError):
        await _run(clean_db, redis_client, ids, client, storage=storage)
    assert not await redis_client.exists(lease_key(ids["session"]))


async def test_heartbeat_loss_stops_without_settle(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    # C2-4: two chats so the lost-check AFTER the first send actually runs.
    ids = await _seed(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET chat_ids = '[-1001, -1002]'::jsonb WHERE id = :i"),
            {"i": ids["mailing"]},
        )
    client = _client()
    sent: list[int] = []

    async def steal(chat: Any, text: str) -> None:
        sent.append(1)
        await redis_client.delete(lease_key(ids["session"]))
        # let the heartbeat task observe the stolen lease before the next chat
        await asyncio.sleep(0.05)

    client.send_message.side_effect = steal
    result = await process_delivery(
        async_sessionmaker(clean_db, expire_on_commit=False),
        redis_client,
        ids["mailing"],
        client_factory=lambda *a: client,
        pause_seconds=0,
        heartbeat_seconds=0.01,
    )
    assert result == "lease_lost"
    assert len(sent) == 1  # second chat never sent after ownership loss
    async with clean_db.connect() as conn:
        status = await conn.scalar(
            text("SELECT status FROM userbot_mailings WHERE id = :i"), {"i": ids["mailing"]}
        )
    if result == "lease_lost":
        assert status == "RUNNING"  # not settled by the lost owner


async def test_short_floodwait_sleeps_and_retries(
    clean_db: AsyncEngine, redis_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    client = _client()
    client.send_message.side_effect = [tg_errors.FloodWaitError(request=None, capture=1), None]
    slept: list[float] = []
    monkeypatch.setattr("app.modules.userbot.worker.asyncio.sleep", lambda s: _noop(slept, s))
    result = await _run(clean_db, redis_client, ids, client)
    assert result == "completed"
    assert client.send_message.await_count == 2
    assert 1 in slept


async def _noop(slept: list[float], s: float) -> None:
    slept.append(s)


async def test_ban_with_created_by_none_does_not_crash(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db, created_by=None)
    client = _client()
    client.send_message.side_effect = tg_errors.UserDeactivatedBanError(request=None)
    report = AsyncMock()
    result = await _run(clean_db, redis_client, ids, client, report_sender=report)
    assert result == "banned"
    report.assert_not_awaited()
    async with clean_db.connect() as conn:
        status = await conn.scalar(
            text("SELECT status FROM tenant_userbot_sessions WHERE id = :i"), {"i": ids["session"]}
        )
    assert status == "BANNED"
