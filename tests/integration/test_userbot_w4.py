"""Integration: W4 userbot tails — p.7 access_hash write-back, p.8 UI lease
re-claim (server guards), p.9 MinIO draft-media compensation on wizard cancel.
Real PostgreSQL + Redis DB15; Telethon and StorageService mocked."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from dishka import AsyncContainer, Provider, Scope, make_async_container, provide
from faststream_outbox import OutboxBroker
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from telethon.tl.types import InputPeerChannel

from app.core.config import Settings
from app.entrypoints.master_bot.middlewares import SNAPSHOT_KEY
from app.modules.bot_manager.models import Proxy
from app.modules.iam.models import Tenant
from app.modules.iam.models import User as IamUser
from app.modules.iam.snapshot import PermissionSnapshot
from app.modules.userbot.ioc import UserbotProvider
from app.modules.userbot.lease import STALE_RELEASE_MAX_TTL, SessionLease, lease_key
from app.modules.userbot.models import UserbotSession
from app.modules.userbot.presentation.tg_master import userbot as ub
from app.modules.userbot.presentation.tg_master.states import UserbotSG
from app.modules.userbot.service import UserbotService
from app.modules.userbot.worker import process_delivery
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.infrastructure.outbox import build_outbox_broker
from app.shared_kernel.presentation.tg_master.common import CONTAINER_NAME

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.3", "S-III.3")]

_SECRET = "W4-SECRET-STRING-SESSION"


class _OutboxProvider(Provider):
    @provide(scope=Scope.APP)
    def outbox(self, engine: AsyncEngine) -> OutboxBroker:
        return build_outbox_broker(engine)


@pytest.fixture(autouse=True)
def _encryption_key(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.shared_kernel.infrastructure.encrypted_string.get_settings", lambda: settings
    )


@pytest.fixture(autouse=True)
def _clean_draft_registry() -> Any:
    ub._DRAFT_MEDIA.clear()
    yield
    ub._DRAFT_MEDIA.clear()


@pytest.fixture
def storage_mock() -> AsyncMock:
    mock = AsyncMock(spec=StorageService)
    mock.get.return_value = b"img"
    return mock


@pytest.fixture
async def container(
    settings: Settings, clean_db: AsyncEngine, storage_mock: AsyncMock
) -> AsyncIterator[AsyncContainer]:
    from app.modules.iam.ioc import IamProvider
    from app.modules.system.ioc import SystemProvider
    from app.shared_kernel.infrastructure.providers import DatabaseProvider, RedisProvider

    class _StorageProvider(Provider):
        @provide(scope=Scope.APP)
        def storage(self) -> StorageService:
            return cast(StorageService, storage_mock)

    built = make_async_container(
        DatabaseProvider(),
        RedisProvider(),
        IamProvider(),
        SystemProvider(),
        UserbotProvider(),
        _OutboxProvider(),
        _StorageProvider(),
        context={Settings: settings},
    )
    try:
        yield built
    finally:
        await built.close()


def _manager(request: AsyncContainer, tenant: UUID) -> Any:
    actor = 777001
    bot = AsyncMock()
    bot.get_file.return_value = SimpleNamespace(file_path="p")
    bot.download_file.return_value = b"data"
    return SimpleNamespace(
        middleware_data={
            CONTAINER_NAME: request,
            SNAPSHOT_KEY: PermissionSnapshot(user_id=uuid4(), is_superuser=True),
            "event_from_user": SimpleNamespace(id=actor),
            "event_chat": SimpleNamespace(id=actor),
        },
        dialog_data={"tenant_id": tenant.hex},
        start_data={"tenant_id": tenant.hex},
        switch_to=AsyncMock(),
        start=AsyncMock(),
        bot=bot,
    )


async def _seed(engine: AsyncEngine) -> dict[str, Any]:
    ids: dict[str, Any] = {"tenant": uuid4(), "proxy": uuid4(), "session": uuid4()}
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Tenant(id=ids["tenant"], name="w4", slug=f"w4-{uuid4().hex[:10]}"))
        await session.execute(
            pg_insert(IamUser)
            .values(id=uuid4(), telegram_user_id=777001, is_superuser=True)
            .on_conflict_do_nothing(index_elements=["telegram_user_id"])
        )
        session.add(
            Proxy(
                id=ids["proxy"],
                url="socks5://u:p@10.9.9.9:1080",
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
                encrypted_session=_SECRET,
                created_by_tg_id=777001,
            )
        )
        service = UserbotService(session)
        await service.set_platform_credentials(1, "h", 1, AsyncMock())
        row = await service.create_mailing(
            ids["tenant"], ids["session"], chat_ids=[-1001], text="x", frequency_minutes=60
        )
        ids["mailing"] = row.id
        await session.commit()
    return ids


def _media_message() -> Any:
    return SimpleNamespace(photo=[SimpleNamespace(file_id="f1")], document=None, video=None)


# --- p.7: write-back of the fallback-resolved access_hash -------------------------------------


async def test_worker_writes_back_resolved_access_hash(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE userbot_mailings SET status='QUEUED', "
                "chat_ids='[-1001234567890]'::jsonb WHERE id=:i"
            ),
            {"i": ids["mailing"]},
        )
    client = AsyncMock()
    warmed: list[int] = []

    async def _dialogs(limit: int) -> Any:
        warmed.append(limit)
        yield SimpleNamespace(id=-1001234567890)

    client.iter_dialogs = _dialogs
    client.get_entity.return_value = SimpleNamespace(megagroup=True, access_hash=777)
    factory = async_sessionmaker(clean_db, expire_on_commit=False)
    result = await process_delivery(
        factory, redis_client, ids["mailing"], client_factory=lambda *a: client, pause_seconds=0
    )
    assert result == "completed"
    assert warmed == [5000]
    async with clean_db.connect() as conn:
        access = await conn.scalar(
            text("SELECT chat_access FROM userbot_mailings WHERE id=:i"), {"i": ids["mailing"]}
        )
    assert access == {"-1001234567890": 777}
    # Second delivery: the stored hash is used directly, NO warm fallback.
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status='QUEUED' WHERE id=:i"), {"i": ids["mailing"]}
        )
    client2 = AsyncMock()
    seen: list[Any] = []

    async def resolve(peer: Any) -> Any:
        seen.append(peer)
        return SimpleNamespace(megagroup=True)

    client2.get_entity.side_effect = resolve
    result2 = await process_delivery(
        factory, redis_client, ids["mailing"], client_factory=lambda *a: client2, pause_seconds=0
    )
    assert result2 == "completed"
    assert isinstance(seen[0], InputPeerChannel)
    assert seen[0].access_hash == 777


# --- p.8: UI re-claim of a hung lease ----------------------------------------------------------


async def test_ui_reclaim_stale_lease(
    container: AsyncContainer, clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    await redis_client.set(lease_key(ids["session"]), "dead-owner", ex=100)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        data = await ub.session_card_getter(manager)
        assert data["can_reclaim"] is True
        await ub.on_reclaim_lease(AsyncMock(), None, manager)
        assert manager.switch_to.await_args.args[0] == UserbotSG.session_card
    assert not await redis_client.exists(lease_key(ids["session"]))


async def test_ui_reclaim_refuses_fresh_lease(
    container: AsyncContainer, clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    await redis_client.set(lease_key(ids["session"]), "live-owner", ex=300)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        data = await ub.session_card_getter(manager)
        assert data["can_reclaim"] is False
        await ub.on_reclaim_lease(AsyncMock(), None, manager)
    assert await redis_client.exists(lease_key(ids["session"]))


async def test_ui_reclaim_refuses_running_mailing(
    container: AsyncContainer, clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status='RUNNING' WHERE id=:i"),
            {"i": ids["mailing"]},
        )
    await redis_client.set(lease_key(ids["session"]), "worker", ex=100)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await ub.on_reclaim_lease(AsyncMock(), None, manager)
    assert await redis_client.exists(lease_key(ids["session"]))


async def test_ui_reclaim_forged_session_denied(
    container: AsyncContainer, clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    other = await _seed(clean_db)
    await redis_client.set(lease_key(other["session"]), "dead-owner", ex=100)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = other["session"].hex
        callback = AsyncMock()
        await ub.on_reclaim_lease(callback, None, manager)
        callback.answer.assert_awaited()
    assert await redis_client.exists(lease_key(other["session"]))


# --- p.9: MinIO draft-media compensation -------------------------------------------------------


async def test_draft_media_reupload_and_cancel_compensated(
    container: AsyncContainer, clean_db: AsyncEngine, storage_mock: AsyncMock
) -> None:
    ids = await _seed(clean_db)
    manager = _manager(container, ids["tenant"])
    manager.dialog_data["session_id"] = ids["session"].hex
    await ub.on_media(_media_message(), None, manager)
    ref1 = manager.dialog_data["draft_media"]["ref"]
    assert ref1.startswith("userbot/")
    storage_mock.save.assert_awaited_once()
    # Re-upload: the previous draft object is compensated.
    await ub.on_media(_media_message(), None, manager)
    ref2 = manager.dialog_data["draft_media"]["ref"]
    assert ref2 != ref1
    storage_mock.delete.assert_awaited_once_with(ref1)
    # First-step «Назад» out of the wizard: the current draft is compensated.
    await ub.on_create_cancel(AsyncMock(), None, manager)
    assert storage_mock.delete.await_args_list[-1].args == (ref2,)
    assert "draft_media" not in manager.dialog_data
    assert not ub._DRAFT_MEDIA
    manager.switch_to.assert_awaited_with(UserbotSG.mailings)


async def test_draft_media_skip_compensated(
    container: AsyncContainer, clean_db: AsyncEngine, storage_mock: AsyncMock
) -> None:
    ids = await _seed(clean_db)
    manager = _manager(container, ids["tenant"])
    await ub.on_media(_media_message(), None, manager)
    ref = manager.dialog_data["draft_media"]["ref"]
    await ub.on_skip_media(AsyncMock(), None, manager)
    storage_mock.delete.assert_awaited_once_with(ref)
    assert not ub._DRAFT_MEDIA


async def test_draft_media_reset_cleanup_survives_data_wipe(
    container: AsyncContainer, clean_db: AsyncEngine, storage_mock: AsyncMock
) -> None:
    ids = await _seed(clean_db)
    manager = _manager(container, ids["tenant"])
    await ub.on_media(_media_message(), None, manager)
    ref = manager.dialog_data["draft_media"]["ref"]
    manager.dialog_data.clear()  # RESET_STACK wipes dialog_data without on_close
    await ub.cleanup_userbot_draft_media(manager)
    storage_mock.delete.assert_awaited_once_with(ref)
    assert not ub._DRAFT_MEDIA


async def test_created_mailing_media_not_compensated(
    container: AsyncContainer, clean_db: AsyncEngine, storage_mock: AsyncMock
) -> None:
    ids = await _seed(clean_db)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data.update(
            {
                "session_id": ids["session"].hex,
                "draft_chats": [-1001234567890],
                "draft_text": "x",
                "draft_access": {"-1001234567890": 555},
            }
        )
        await ub.on_media(_media_message(), None, manager)
        ref = manager.dialog_data["draft_media"]["ref"]
        await ub.on_schedule(cast(Any, SimpleNamespace()), None, manager, "60 10")
        storage_mock.delete.assert_not_awaited()
        assert not ub._DRAFT_MEDIA
        assert "draft_media" not in manager.dialog_data
    async with clean_db.connect() as conn:
        media_ref = await conn.scalar(
            text(
                "SELECT media_ref FROM userbot_mailings "
                "WHERE tenant_id=:t AND media_ref IS NOT NULL"
            ),
            {"t": ids["tenant"]},
        )
    assert media_ref == ref


# --- W4-fix: zero-hash guard, Redis-down card, UUID guard, boundaries -------------------------


async def test_worker_zero_hash_not_written_back(clean_db: AsyncEngine, redis_client: Any) -> None:
    ids = await _seed(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE userbot_mailings SET status='QUEUED', "
                "chat_ids='[-1001234567890]'::jsonb WHERE id=:i"
            ),
            {"i": ids["mailing"]},
        )
    client = AsyncMock()
    warmed: list[int] = []

    async def _dialogs(limit: int) -> Any:
        warmed.append(limit)
        yield SimpleNamespace(id=-1001234567890)

    client.iter_dialogs = _dialogs
    client.get_entity.return_value = SimpleNamespace(megagroup=True, access_hash=0)
    result = await process_delivery(
        async_sessionmaker(clean_db, expire_on_commit=False),
        redis_client,
        ids["mailing"],
        client_factory=lambda *a: client,
        pause_seconds=0,
    )
    assert result == "completed"
    assert warmed == [5000]
    async with clean_db.connect() as conn:
        access = await conn.scalar(
            text("SELECT chat_access FROM userbot_mailings WHERE id=:i"), {"i": ids["mailing"]}
        )
    assert not access  # zero hash is unusable (min Channel) — never persisted


async def test_worker_heals_stored_zero_hash(clean_db: AsyncEngine, redis_client: Any) -> None:
    ids = await _seed(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE userbot_mailings SET status='QUEUED', "
                "chat_ids='[-1001234567890]'::jsonb, "
                "chat_access='{\"-1001234567890\": 0}'::jsonb WHERE id=:i"
            ),
            {"i": ids["mailing"]},
        )
    client = AsyncMock()
    warmed: list[int] = []

    async def _dialogs(limit: int) -> Any:
        warmed.append(limit)
        yield SimpleNamespace(id=-1001234567890)

    client.iter_dialogs = _dialogs
    client.get_entity.return_value = SimpleNamespace(megagroup=True, access_hash=777)
    result = await process_delivery(
        async_sessionmaker(clean_db, expire_on_commit=False),
        redis_client,
        ids["mailing"],
        client_factory=lambda *a: client,
        pause_seconds=0,
    )
    assert result == "completed"
    assert warmed == [5000]  # stored 0 -> peer None -> warm fallback re-enabled
    async with clean_db.connect() as conn:
        access = await conn.scalar(
            text("SELECT chat_access FROM userbot_mailings WHERE id=:i"), {"i": ids["mailing"]}
        )
    assert access == {"-1001234567890": 777}


async def test_session_card_opens_when_redis_down(
    container: AsyncContainer, clean_db: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)

    async def _boom(self: Any, *args: Any, **kwargs: Any) -> int:
        raise RedisError("down")

    monkeypatch.setattr("redis.asyncio.Redis.ttl", _boom)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        data = await ub.session_card_getter(manager)
    assert data["can_reclaim"] is False
    assert "Телефон" in data["text"]


async def test_reclaim_broken_session_id(container: AsyncContainer, clean_db: AsyncEngine) -> None:
    ids = await _seed(clean_db)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = "not-a-uuid"
        callback = AsyncMock()
        await ub.on_reclaim_lease(callback, None, manager)
        callback.answer.assert_awaited()
        manager.switch_to.assert_not_awaited()


async def test_reclaim_persistent_key_refused(
    container: AsyncContainer, clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    await redis_client.set(lease_key(ids["session"]), "no-ttl-owner")  # TTL=-1
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        data = await ub.session_card_getter(manager)
        assert data["can_reclaim"] is False
        await ub.on_reclaim_lease(AsyncMock(), None, manager)
    assert await redis_client.exists(lease_key(ids["session"]))
    await redis_client.delete(lease_key(ids["session"]))


async def test_reclaim_missing_key_noop(
    container: AsyncContainer, clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        data = await ub.session_card_getter(manager)
        assert data["can_reclaim"] is False
        await ub.on_reclaim_lease(AsyncMock(), None, manager)
        manager.switch_to.assert_awaited_with(UserbotSG.session_card)
    assert not await redis_client.exists(lease_key(ids["session"]))


async def test_force_release_threshold_deterministic(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    lease = SessionLease(redis_client)
    await redis_client.set(lease_key(ids["session"]), "x", ex=100)
    assert await lease.force_release_stale(ids["session"], 50) is False
    assert await redis_client.exists(lease_key(ids["session"]))
    assert await lease.force_release_stale(ids["session"], STALE_RELEASE_MAX_TTL) is True
    assert not await redis_client.exists(lease_key(ids["session"]))


async def test_reclaim_getter_threshold_margins(
    container: AsyncContainer, clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await redis_client.set(lease_key(ids["session"]), "x", ex=280)
        assert (await ub.session_card_getter(manager))["can_reclaim"] is False
        await redis_client.set(lease_key(ids["session"]), "x", ex=200)
        assert (await ub.session_card_getter(manager))["can_reclaim"] is True
    await redis_client.delete(lease_key(ids["session"]))


async def test_drop_draft_media_delete_failure_is_best_effort(
    container: AsyncContainer, clean_db: AsyncEngine, storage_mock: AsyncMock
) -> None:
    ids = await _seed(clean_db)
    storage_mock.delete.side_effect = RuntimeError("minio down")
    manager = _manager(container, ids["tenant"])
    await ub.on_media(_media_message(), None, manager)
    await ub.on_create_cancel(AsyncMock(), None, manager)  # must not raise
    assert not ub._DRAFT_MEDIA
    assert "draft_media" not in manager.dialog_data
    manager.switch_to.assert_awaited_with(UserbotSG.mailings)
