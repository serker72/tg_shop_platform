"""Integration: task-03 fix-2 (C2-1..C2-12). Real PG + Redis DB15; Telethon mocked."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from telethon.tl.types import InputPeerChannel

from app.core.config import Settings
from app.modules.bot_manager.models import Proxy
from app.modules.iam.models import Tenant
from app.modules.userbot.models import UserbotSession
from app.modules.userbot.service import UserbotService
from app.modules.userbot.worker import process_delivery
from app.shared_kernel.domain.exceptions import EntityNotFoundError

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.3", "S-III.3")]


@pytest.fixture(autouse=True)
def _encryption_key(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.shared_kernel.infrastructure.encrypted_string.get_settings", lambda: settings
    )


async def _seed(
    engine: AsyncEngine, *, complete: bool = True, created_by: int = 777001
) -> dict[str, Any]:
    ids: dict[str, Any] = {"tenant": uuid4(), "proxy": uuid4(), "session": uuid4()}
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Tenant(id=ids["tenant"], name="f2", slug=f"f2-{uuid4().hex[:10]}"))
        session.add(
            Proxy(
                id=ids["proxy"],
                url="socks5://u:p@10.3.3.3:1080",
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
                encrypted_session="S" if complete else None,
                created_by_tg_id=created_by,
            )
        )
        service = UserbotService(session)
        await service.set_platform_credentials(1, "h", 1, AsyncMock())
        row = (
            await service.create_mailing(
                ids["tenant"], ids["session"], chat_ids=[-1001], text="x", frequency_minutes=60
            )
            if complete
            else None
        )
        ids["mailing"] = row.id if row else None
        await session.commit()
    return ids


async def test_release_onboarding_tombstones_and_frees_proxy(clean_db: AsyncEngine) -> None:
    ids = await _seed(clean_db, complete=False)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)
        await service.release_onboarding(ids["session"], ids["tenant"])
        await session.commit()
    async with clean_db.connect() as conn:
        deleted = await conn.scalar(
            text("SELECT is_deleted FROM tenant_userbot_sessions WHERE id=:i"),
            {"i": ids["session"]},
        )
        proxy = (
            await conn.execute(
                text("SELECT status, reserved_by FROM proxies WHERE id=:i"), {"i": ids["proxy"]}
            )
        ).one()
    assert deleted is True
    assert proxy[0] == "active" and proxy[1] is None


async def test_cleanup_abandoned_with_injected_clock(clean_db: AsyncEngine) -> None:
    ids = await _seed(clean_db, complete=False)
    async with clean_db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE tenant_userbot_sessions SET created_at = now() - interval '2 hours' "
                "WHERE id=:i"
            ),
            {"i": ids["session"]},
        )
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)  # real clock now > created_at + 1h
        cleaned = await service.cleanup_abandoned(ids["tenant"])
        await session.commit()
    assert cleaned == 1


async def test_update_mailing_recalculates_next_run(clean_db: AsyncEngine) -> None:
    ids = await _seed(clean_db)
    fixed = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session, clock=lambda: fixed)
        await service.update_mailing(
            ids["mailing"], ids["tenant"], frequency_minutes=30, interval_minutes=0
        )
        await session.commit()
    async with clean_db.connect() as conn:
        next_run = await conn.scalar(
            text("SELECT next_run_at FROM userbot_mailings WHERE id=:i"), {"i": ids["mailing"]}
        )
    assert next_run == fixed + timedelta(minutes=30)


async def test_update_mailing_session_guard(clean_db: AsyncEngine) -> None:
    ids = await _seed(clean_db)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)
        with pytest.raises(EntityNotFoundError):
            await service.update_mailing(
                ids["mailing"], ids["tenant"], session_id=uuid4(), text="x"
            )


async def test_reuse_only_own_actor(clean_db: AsyncEngine) -> None:
    ids = await _seed(clean_db, complete=False, created_by=111)
    # extra free proxy via ORM so Proxy.url is encrypted (raw SQL would store plaintext)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        session.add(
            Proxy(
                id=uuid4(),
                url="socks5://u:p@10.4.4.4:1080",
                url_hash=uuid4().hex,
                purpose="userbot",
                max_bindings=1,
            )
        )
        await session.commit()
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)
        row = await service.start_onboarding(ids["tenant"], "+79990000000", 222)
        await session.commit()
    assert row.id != ids["session"]  # foreign unfinished onboarding not reused


async def test_worker_uses_stored_access_hash(clean_db: AsyncEngine, redis_client: Any) -> None:
    ids = await _seed(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE userbot_mailings SET status='QUEUED', chat_ids='[-1001234567890]'::jsonb, "
                "chat_access='{\"-1001234567890\": 999}'::jsonb WHERE id=:i"
            ),
            {"i": ids["mailing"]},
        )
    client = AsyncMock()
    client.warm_dialogs = AsyncMock()
    seen: list[Any] = []

    async def resolve(peer: Any) -> Any:
        seen.append(peer)
        return SimpleNamespace(megagroup=True)

    client.get_entity.side_effect = resolve
    result = await process_delivery(
        async_sessionmaker(clean_db, expire_on_commit=False),
        redis_client,
        ids["mailing"],
        client_factory=lambda *a: client,
        pause_seconds=0,
    )
    assert result == "completed"
    assert isinstance(seen[0], InputPeerChannel)
    assert seen[0].channel_id == 1234567890 and seen[0].access_hash == 999


async def test_worker_cache_miss_fallback_warm(clean_db: AsyncEngine, redis_client: Any) -> None:
    # Channel id WITHOUT stored access_hash -> _input_peer None -> warm iter_dialogs.
    ids = await _seed(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE userbot_mailings SET status='QUEUED', chat_ids='[-1001234567890]'::jsonb "
                "WHERE id=:i"
            ),
            {"i": ids["mailing"]},
        )
    client = AsyncMock()
    warmed: list[int] = []

    async def _dialogs(limit: int) -> Any:
        warmed.append(limit)
        yield SimpleNamespace(id=-1001234567890)

    client.iter_dialogs = _dialogs
    client.get_entity.return_value = SimpleNamespace(megagroup=True)
    result = await process_delivery(
        async_sessionmaker(clean_db, expire_on_commit=False),
        redis_client,
        ids["mailing"],
        client_factory=lambda *a: client,
        pause_seconds=0,
    )
    assert result == "completed"
    assert warmed == [5000]  # F3: uncapped warm (safety total 5000, not 200)


async def test_transient_defer_next_run_about_minute(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status='QUEUED' WHERE id=:i"), {"i": ids["mailing"]}
        )
    client = AsyncMock()
    client.warm_dialogs = AsyncMock()
    client.get_entity.side_effect = OSError("network")
    result = await process_delivery(
        async_sessionmaker(clean_db, expire_on_commit=False),
        redis_client,
        ids["mailing"],
        client_factory=lambda *a: client,
        pause_seconds=0,
    )
    assert result == "transient_deferred"
    async with clean_db.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT status, next_run_at FROM userbot_mailings WHERE id=:i"),
                {"i": ids["mailing"]},
            )
        ).one()
        sess = await conn.scalar(
            text("SELECT status FROM tenant_userbot_sessions WHERE id=:i"), {"i": ids["session"]}
        )
    assert row[0] == "IDLE"
    assert timedelta(seconds=40) < row[1] - datetime.now(UTC) <= timedelta(seconds=80)
    assert sess == "ACTIVE"


async def test_worker_group_beyond_first_page_resolves(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    # F3: a channel outside the old top-200 cap still resolves after full warm.
    ids = await _seed(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE userbot_mailings SET status='QUEUED', chat_ids='[-1001234567890]'::jsonb "
                "WHERE id=:i"
            ),
            {"i": ids["mailing"]},
        )
    client = AsyncMock()
    count: list[int] = []

    async def _dialogs(limit: int) -> Any:
        for i in range(250):  # target sits beyond the former 200 cap
            count.append(i)
            yield SimpleNamespace(id=-1001234567890 if i == 249 else -(i + 1))

    client.iter_dialogs = _dialogs
    client.get_entity.return_value = SimpleNamespace(megagroup=True)
    result = await process_delivery(
        async_sessionmaker(clean_db, expire_on_commit=False),
        redis_client,
        ids["mailing"],
        client_factory=lambda *a: client,
        pause_seconds=0,
    )
    assert result == "completed"
    assert len(count) == 250


async def test_worker_warms_once_per_delivery(clean_db: AsyncEngine, redis_client: Any) -> None:
    # F4: two legacy chats without access_hash warm the cache only ONCE.
    ids = await _seed(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE userbot_mailings SET status='QUEUED', "
                "chat_ids='[-1001234567890, -1009876543210]'::jsonb WHERE id=:i"
            ),
            {"i": ids["mailing"]},
        )
    client = AsyncMock()
    calls: list[int] = []

    async def _dialogs(limit: int) -> Any:
        calls.append(limit)
        yield SimpleNamespace(id=-1001234567890)

    client.iter_dialogs = _dialogs
    client.get_entity.return_value = SimpleNamespace(megagroup=True)
    result = await process_delivery(
        async_sessionmaker(clean_db, expire_on_commit=False),
        redis_client,
        ids["mailing"],
        client_factory=lambda *a: client,
        pause_seconds=0,
    )
    assert result == "completed"
    assert calls == [5000]  # warmed once, not per chat
    assert client.get_entity.await_count == 2
