"""Integration: Master Bot userbot UI (task-03 UI wave).

Real PostgreSQL/Redis DB15; Telethon exclusively mocked (auth_factory). Server
gates are exercised with forged callbacks; secrets never reach FSM/logs.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram_dialog import ShowMode
from dishka import AsyncContainer, Provider, Scope, make_async_container, provide
from faststream_outbox import OutboxBroker
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from app.core.config import Settings
from app.entrypoints.master_bot.middlewares import SNAPSHOT_KEY
from app.modules.bot_manager.models import Proxy
from app.modules.iam.models import Tenant
from app.modules.iam.models import User as IamUser
from app.modules.iam.snapshot import PermissionSnapshot
from app.modules.userbot.auth import SessionPasswordNeeded
from app.modules.userbot.ioc import UserbotProvider
from app.modules.userbot.lease import lease_key
from app.modules.userbot.models import UserbotSession
from app.modules.userbot.presentation.tg_master import platform as ub_platform
from app.modules.userbot.presentation.tg_master import userbot as ub
from app.modules.userbot.presentation.tg_master.states import UserbotPlatformSG, UserbotSG
from app.modules.userbot.service import UserbotService
from app.modules.userbot.worker import process_delivery
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.infrastructure.outbox import build_outbox_broker
from app.shared_kernel.presentation.tg_master.common import CONTAINER_NAME, NOTICE_KEY

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.3", "S-III.3")]

_SECRET = "UI-SECRET-STRING-SESSION"


class _OutboxProvider(Provider):
    @provide(scope=Scope.APP)
    def outbox(self, engine: AsyncEngine) -> OutboxBroker:
        return build_outbox_broker(engine)


class _StorageProvider(Provider):
    @provide(scope=Scope.APP)
    def storage(self) -> StorageService:
        mock = AsyncMock(spec=StorageService)
        mock.get.return_value = b"img"
        return cast(StorageService, mock)


@pytest.fixture(autouse=True)
def _encryption_key(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.shared_kernel.infrastructure.encrypted_string.get_settings", lambda: settings
    )


@pytest.fixture
async def container(settings: Settings, clean_db: AsyncEngine) -> AsyncIterator[AsyncContainer]:
    from app.modules.iam.ioc import IamProvider
    from app.modules.system.ioc import SystemProvider
    from app.shared_kernel.infrastructure.providers import DatabaseProvider, RedisProvider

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


@pytest.fixture
async def redis(redis_client: Any) -> AsyncIterator[Any]:
    yield redis_client
    async for key in redis_client.scan_iter(match="userbot:login:*"):
        await redis_client.unlink(key)


def _snapshot(superuser: bool) -> PermissionSnapshot:
    return PermissionSnapshot(user_id=uuid4(), is_superuser=superuser)


def _manager(request: AsyncContainer, tenant: UUID, *, superuser: bool = True) -> Any:
    actor = 777001
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=55)
    return SimpleNamespace(
        middleware_data={
            CONTAINER_NAME: request,
            SNAPSHOT_KEY: _snapshot(superuser),
            "event_from_user": SimpleNamespace(id=actor),
            "event_chat": SimpleNamespace(id=actor),
        },
        dialog_data={"tenant_id": tenant.hex},
        start_data={"tenant_id": tenant.hex},
        switch_to=AsyncMock(),
        start=AsyncMock(),
        bot=bot,
    )


async def _seed(engine: AsyncEngine, *, with_session: bool = True) -> dict[str, Any]:
    ids: dict[str, Any] = {"tenant": uuid4(), "proxy": uuid4(), "session": uuid4()}
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Tenant(id=ids["tenant"], name="ui shop", slug=f"ui-{uuid4().hex[:10]}"))
        await session.execute(
            pg_insert(IamUser)
            .values(id=uuid4(), telegram_user_id=777001, is_superuser=True)
            .on_conflict_do_nothing(index_elements=["telegram_user_id"])
        )
        session.add(
            Proxy(
                id=ids["proxy"],
                url="socks5://u:p@10.1.1.1:1080",
                url_hash=uuid4().hex,
                purpose="userbot",
                max_bindings=1,
                reserved_by=ids["session"] if with_session else None,
            )
        )
        await session.flush()
        if with_session:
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
        await service.set_platform_credentials(999, "hash-secret", 1, AsyncMock())
        await session.commit()
    return ids


def _mock_auth(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    client = AsyncMock()
    client.send_code_request.return_value = "code-hash"
    client.sign_in.return_value = _SECRET
    client.sign_in_password.return_value = _SECRET
    client.get_entity.return_value = SimpleNamespace(megagroup=True, title="g", access_hash=555)
    client.warm_dialogs = AsyncMock()
    monkeypatch.setattr(ub, "auth_factory", lambda *a: client)
    return client


async def test_getters_and_forged_callbacks_denied_for_non_owner(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any
) -> None:
    ids = await _seed(clean_db)
    async with container() as request:
        manager = _manager(request, ids["tenant"], superuser=False)
        assert (await ub.sessions_getter(manager))["items"] == []
        assert "Недостаточно прав" in (await ub.sessions_getter(manager))["text"]
        callback = AsyncMock()
        await ub.on_tenant(callback, None, manager, ids["tenant"].hex)
        callback.answer.assert_awaited()
        await ub.on_revoke(callback, None, manager)
        assert manager.switch_to.await_count == 0
        assert (await ub_platform.menu_getter(manager))["can_edit"] is False


async def test_onboarding_code_and_2fa_outside_fsm(
    container: AsyncContainer,
    clean_db: AsyncEngine,
    redis: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ids = await _seed(clean_db, with_session=False)
    client = _mock_auth(monkeypatch)
    client.sign_in.side_effect = SessionPasswordNeeded(request=None)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        message = AsyncMock()
        await ub.on_phone(message, None, manager, "+79991234567")
        manager.switch_to.assert_awaited_with(UserbotSG.code_input)
        session_id = manager.dialog_data["session_id"]
        assert "phone" not in manager.dialog_data and "code" not in manager.dialog_data
        assert await redis.exists(f"userbot:login:{UUID(session_id)}")
        await ub.on_code(message, None, manager, "12345")
        message.delete.assert_awaited()
        manager.switch_to.assert_awaited_with(UserbotSG.password_input)
        await ub.on_password(message, None, manager, "2fa-pass")
        manager.switch_to.assert_awaited_with(UserbotSG.session_card)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        row = await session.get(UserbotSession, UUID(session_id))
        assert row is not None and row.encrypted_session == _SECRET
        assert row.phone_masked == "+799******67" and "1234567" not in (row.phone_masked or "")
    assert not await redis.exists(f"userbot:login:{UUID(session_id)}")
    captured = capsys.readouterr()
    assert _SECRET not in captured.out + captured.err
    assert "2fa-pass" not in captured.out + captured.err
    assert client.log_out.await_count == 0


async def test_revoke_logs_out_quarantines_and_pauses(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    client = _mock_auth(monkeypatch)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)
        await service.create_mailing(
            ids["tenant"], ids["session"], chat_ids=[-1001], text="hi", frequency_minutes=60
        )
        await session.commit()
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await ub.on_revoke(AsyncMock(), None, manager)
    client.log_out.assert_awaited_once()
    async with clean_db.connect() as conn:
        assert (
            await conn.scalar(text("SELECT status FROM proxies WHERE id = :i"), {"i": ids["proxy"]})
        ) == "quarantine"
        assert (
            await conn.scalar(
                text("SELECT is_deleted FROM tenant_userbot_sessions WHERE id = :i"),
                {"i": ids["session"]},
            )
        ) is True
        assert (
            await conn.scalar(text("SELECT count(*) FROM userbot_mailings WHERE status = 'PAUSED'"))
        ) == 1


async def test_mailing_crud_validation_and_send_now(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    _mock_auth(monkeypatch)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        message = AsyncMock()
        await ub.on_chats(message, None, manager, "-1001, -1002")
        assert manager.dialog_data["draft_chats"] == [-1001, -1002]
        await ub.on_text(message, None, manager, "hello groups")
        await ub.on_skip_media(AsyncMock(), None, manager)
        await ub.on_schedule(message, None, manager, "10 10")  # invalid interval
        assert "mailing_id" not in manager.dialog_data
        await ub.on_schedule(message, None, manager, "60 10")
        mailing_id = manager.dialog_data["mailing_id"]
        manager.switch_to.assert_awaited_with(UserbotSG.preview, show_mode=ShowMode.DELETE_AND_SEND)
        await ub.on_preview_now(AsyncMock(), None, manager)
    async with clean_db.connect() as conn:
        status = await conn.scalar(
            text("SELECT status FROM userbot_mailings WHERE id = :i"), {"i": UUID(mailing_id)}
        )
        outbox = await conn.scalar(
            text("SELECT count(*) FROM outbox_messages WHERE queue = 'userbot.mailings'")
        )
    assert status == "QUEUED" and outbox == 1
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["mailing_id"] = mailing_id
        await ub.on_pause(AsyncMock(), None, manager)  # QUEUED -> busy notice, stays QUEUED
    async with clean_db.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT status FROM userbot_mailings WHERE id = :i"), {"i": UUID(mailing_id)}
            )
        ) == "QUEUED"


async def test_consent_refused_blocks_chat_freeze(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    client = _mock_auth(monkeypatch)
    client.get_entity.side_effect = ValueError("Cannot find any entity")
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await ub.on_chats(AsyncMock(), None, manager, "-1001")
        assert "draft_chats" not in manager.dialog_data


async def test_preview_separate_message_and_reset_cleanup(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any
) -> None:
    ids = await _seed(clean_db)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)
        row = await service.create_mailing(
            ids["tenant"],
            ids["session"],
            chat_ids=[-1001],
            text="preview text",
            frequency_minutes=60,
        )
        await session.commit()
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["mailing_id"] = row.id.hex
        data = await ub.preview_getter(manager)
        assert data["can_now"] is True
        manager.bot.send_message.assert_awaited_once_with(777001, "preview text")
        assert manager.dialog_data["ub_preview_id"] == 55
        from app.shared_kernel.presentation.tg_master.wizard_nav import run_reset_cleanups

        await run_reset_cleanups(manager)
        manager.bot.delete_message.assert_awaited_with(777001, 55)


async def test_platform_credentials_superuser_only_and_hash_deleted(
    container: AsyncContainer,
    clean_db: AsyncEngine,
    redis: Any,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ids = await _seed(clean_db)
    async with container() as request:
        denied = _manager(request, ids["tenant"], superuser=False)
        assert (await ub_platform.menu_getter(denied))["can_edit"] is False
        manager = _manager(request, ids["tenant"])
        message = AsyncMock()
        await ub_platform.on_api_hash(message, None, manager, "new-hash-secret")
        message.delete.assert_awaited()
        manager.switch_to.assert_awaited_with(UserbotPlatformSG.menu)
    async with clean_db.connect() as conn:
        stored = await conn.scalar(text("SELECT api_hash FROM userbot_platform_settings"))
    assert stored is not None and stored != "new-hash-secret"
    assert "new-hash-secret" not in capsys.readouterr().out


async def test_media_delivery_uses_send_file(
    clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)
        row = await service.create_mailing(
            ids["tenant"],
            ids["session"],
            chat_ids=[-1001],
            text="caption",
            media_type="photo",
            media_ref="userbot/media",
            frequency_minutes=60,
        )
        await session.commit()
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status = 'QUEUED' WHERE id = :i"), {"i": row.id}
        )
    client = AsyncMock()
    client.get_entity.return_value = object()
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    result = await process_delivery(
        async_sessionmaker(clean_db, expire_on_commit=False),
        redis,
        row.id,
        client_factory=lambda *a: client,
        storage=storage,
        pause_seconds=0,
    )
    assert result == "completed"
    client.send_file.assert_awaited_once()
    args, kwargs = client.send_file.await_args
    assert args[1] == b"image-bytes" and kwargs["caption"] == "caption"
    client.send_message.assert_not_awaited()


async def test_ui_connect_refused_while_lease_live(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    _mock_auth(monkeypatch)
    await redis.set(lease_key(ids["session"]), "worker-owner", ex=300)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await ub.on_chats(AsyncMock(), None, manager, "-1001")
        assert "draft_chats" not in manager.dialog_data


async def test_revoke_refused_while_running(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    client = _mock_auth(monkeypatch)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)
        row = await service.create_mailing(
            ids["tenant"], ids["session"], chat_ids=[-1001], text="hi", frequency_minutes=60
        )
        await session.commit()
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status = 'RUNNING' WHERE id = :i"), {"i": row.id}
        )
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await ub.on_revoke(AsyncMock(), None, manager)
    client.log_out.assert_not_awaited()
    async with clean_db.connect() as conn:
        assert (
            await conn.scalar(
                text("SELECT status FROM userbot_mailings WHERE id = :i"), {"i": row.id}
            )
        ) == "RUNNING"
        assert (
            await conn.scalar(
                text("SELECT is_deleted FROM tenant_userbot_sessions WHERE id = :i"),
                {"i": ids["session"]},
            )
        ) is False


async def test_reonboarding_same_proxy_after_revoke(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    _mock_auth(monkeypatch)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await ub.on_revoke(AsyncMock(), None, manager)
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE proxies SET status = 'active', reserved_by = NULL WHERE id = :i"),
            {"i": ids["proxy"]},
        )
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)
        row = await service.start_onboarding(ids["tenant"], "+79990000000", 777001)
        await session.commit()
        assert row.proxy_id == ids["proxy"]


async def test_forged_session_and_code_cross_tenant(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    other = await _seed(clean_db)
    _mock_auth(monkeypatch)
    await redis.set(f"userbot:login:{other['session']}", '{"phone":"+7","hash":"h"}', ex=600)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        callback = AsyncMock()
        await ub.on_session(callback, None, manager, other["session"].hex)
        assert manager.dialog_data.get("session_id") != other["session"].hex
        manager.dialog_data["session_id"] = other["session"].hex
        await ub.on_code(AsyncMock(), None, manager, "12345")
    assert await redis.exists(f"userbot:login:{other['session']}")


async def test_positive_chat_id_refused(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    _mock_auth(monkeypatch)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await ub.on_chats(AsyncMock(), None, manager, "12345")
        assert "draft_chats" not in manager.dialog_data


async def test_edit_chats_and_schedule_windows(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    _mock_auth(monkeypatch)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)
        row = await service.create_mailing(
            ids["tenant"], ids["session"], chat_ids=[-1001], text="hi", frequency_minutes=60
        )
        await session.commit()
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        manager.dialog_data["mailing_id"] = row.id.hex
        await ub.on_edit_schedule(AsyncMock(), None, manager, "30 5")
        await ub.on_edit_chats(AsyncMock(), None, manager, "-1009")
        await ub.on_edit_text(AsyncMock(), None, manager, "new text")
    async with clean_db.connect() as conn:
        freq, interval, chats, body = (
            await conn.execute(
                text(
                    "SELECT frequency_minutes, interval_minutes, chat_ids, text "
                    "FROM userbot_mailings WHERE id = :i"
                ),
                {"i": row.id},
            )
        ).one()
    assert (freq, interval) == (30, 5)
    assert chats == [-1009] and body == "new text"


async def test_media_preview_sends_file(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any
) -> None:
    ids = await _seed(clean_db)
    async with async_sessionmaker(clean_db, expire_on_commit=False)() as session:
        service = UserbotService(session)
        row = await service.create_mailing(
            ids["tenant"],
            ids["session"],
            chat_ids=[-1001],
            text="cap",
            media_type="photo",
            media_ref="userbot/m",
            frequency_minutes=60,
        )
        await session.commit()
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["mailing_id"] = row.id.hex
        data = await ub.preview_getter(manager)
        assert data["can_now"] is True
        manager.bot.send_photo.assert_awaited_once()
        manager.bot.send_message.assert_not_awaited()


async def test_expired_code_and_no_proxy(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db)
    _mock_auth(monkeypatch)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await ub.on_code(AsyncMock(), None, manager, "12345")
        manager.switch_to.assert_awaited_with(UserbotSG.session_card)
    async with clean_db.begin() as conn:
        await conn.execute(text("UPDATE proxies SET reserved_by = gen_random_uuid()"))
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        await ub.on_phone(AsyncMock(), None, manager, "+79990000000")
        manager.switch_to.assert_awaited_with(UserbotSG.sessions)


async def test_onboarding_reuse_and_cooldown(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await _seed(clean_db, with_session=False)
    _mock_auth(monkeypatch)
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        await ub.on_phone(AsyncMock(), None, manager, "+79991111111")
        first = manager.dialog_data["session_id"]
        manager2 = _manager(request, ids["tenant"])
        await ub.on_phone(AsyncMock(), None, manager2, "+79992222222")
        assert manager2.dialog_data["session_id"] == first
        manager3 = _manager(request, ids["tenant"])
        await ub.on_phone(AsyncMock(), None, manager3, "+79993333333")
        manager3.switch_to.assert_awaited_with(UserbotSG.code_input)


async def test_cooldown_same_phone_blocks_repeat(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Strengthened: repeat with the SAME phone (even via a fresh manager/session)
    # is blocked by the per-tenant+phone cooldown, not only different phones.
    ids = await _seed(clean_db, with_session=False)
    client = _mock_auth(monkeypatch)
    async with container() as request:
        m1 = _manager(request, ids["tenant"])
        await ub.on_phone(AsyncMock(), None, m1, "+79991111111")
        assert client.send_code_request.await_count == 1
        m2 = _manager(request, ids["tenant"])
        await ub.on_phone(AsyncMock(), None, m2, "+79991111111")
        assert client.send_code_request.await_count == 1  # no second code request
        m2.switch_to.assert_awaited_with(UserbotSG.code_input)


async def test_repeat_code_request_overwrites_login_hash_and_refreshes_ttl(
    container: AsyncContainer,
    clean_db: AsyncEngine,
    redis: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W5-fix A5/B1: plain SET (not SETNX) - a second code request while the
    login key is alive overwrites code_hash with the SECOND value and refreshes
    the TTL. A different phone reuses the same incomplete session (G4) and
    bypasses the per-phone cooldown, so the SAME Redis key is hit twice."""
    import json

    ids = await _seed(clean_db, with_session=False)
    client = _mock_auth(monkeypatch)
    client.send_code_request.side_effect = ["hash-1", "hash-2"]
    async with container() as request:
        m1 = _manager(request, ids["tenant"])
        await ub.on_phone(AsyncMock(), None, m1, "+79991111111")
        session_id = UUID(m1.dialog_data["session_id"])
        key = f"userbot:login:{session_id}"
        raw = await redis.get(key)
        assert json.loads(raw)["hash"] == "hash-1"
        await redis.expire(key, 30)  # simulate an aged but still live key
        m2 = _manager(request, ids["tenant"])
        await ub.on_phone(AsyncMock(), None, m2, "+79992222222")
        assert m2.dialog_data["session_id"] == session_id.hex  # same row/key
        raw = await redis.get(key)
        assert json.loads(raw)["hash"] == "hash-2"  # nx=True would keep hash-1
        assert await redis.ttl(key) > 30  # TTL refreshed by the plain SET


async def test_hmac_cooldown_key(
    container: AsyncContainer,
    clean_db: AsyncEngine,
    redis: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import hmac

    ids = await _seed(clean_db, with_session=False)
    _mock_auth(monkeypatch)
    phone = "+79991111111"
    async with container() as request:
        await ub.on_phone(AsyncMock(), None, _manager(request, ids["tenant"]), phone)
    keys = [k async for k in redis.scan_iter(match=f"userbot:cooldown:{ids['tenant']}:*")]
    assert len(keys) == 1
    suffix = keys[0].decode().rsplit(":", 1)[1]
    from app.core.config import get_settings

    bare = hashlib.sha256(phone.encode()).hexdigest()[:16]
    expected = hmac.new(
        get_settings().encryption_key_list[0].encode(), phone.encode(), hashlib.sha256
    ).hexdigest()[:16]
    assert suffix == expected and suffix != bare


async def test_disconnect_inside_lease_and_ttl300(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # F2: disconnect happens WHILE the lease is still held; F1: TTL is 300, not 60.
    ids = await _seed(clean_db, with_session=True)
    client = _mock_auth(monkeypatch)
    seen: list[bool] = []
    ttls: list[int] = []

    async def _disc() -> None:
        seen.append(bool(await redis.exists(lease_key(ids["session"]))))
        ttls.append(await redis.ttl(lease_key(ids["session"])))

    client.disconnect.side_effect = _disc
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await ub.on_chats(AsyncMock(), None, manager, "-1001")
    assert seen == [True]  # lease still held at disconnect time
    assert ttls[0] > 60  # F1: TTL 300


async def test_ui_lease_loss_aborts_consent(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # F1: a renew heartbeat that loses ownership sets the ``lost`` event so the
    # caller aborts before freezing consent. Deterministic via real sleep(0).
    import asyncio as _aio

    ids = await _seed(clean_db, with_session=True)
    _mock_auth(monkeypatch)
    real_sleep = _aio.sleep

    async def _fast_sleep(_seconds: float) -> None:
        await real_sleep(0)

    async def _lost_renew(self: Any, *a: Any, **k: Any) -> bool:
        return False

    monkeypatch.setattr(
        "app.modules.userbot.presentation.tg_master.userbot.asyncio.sleep", _fast_sleep
    )
    monkeypatch.setattr(
        "app.modules.userbot.presentation.tg_master.userbot.SessionLease.renew", _lost_renew
    )
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        async with ub._ui_lease(manager, ids["session"]) as lost:
            await real_sleep(0.05)  # let the renew task observe the loss
            assert lost.is_set()


async def test_revoke_busy_skip_notice(
    container: AsyncContainer, clean_db: AsyncEngine, redis: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # F5: busy lease -> DB revoke committed, user told to terminate TG manually.
    ids = await _seed(clean_db, with_session=True)
    _mock_auth(monkeypatch)
    await redis.set(lease_key(ids["session"]), "other-owner", ex=300)

    async def _not_busy(*a: Any, **k: Any) -> bool:
        return False

    # early busy-check passes; the logout acquire then fails on the live lease
    monkeypatch.setattr(
        "app.modules.userbot.presentation.tg_master.userbot._session_busy", _not_busy
    )
    async with container() as request:
        manager = _manager(request, ids["tenant"])
        manager.dialog_data["session_id"] = ids["session"].hex
        await ub.on_revoke(AsyncMock(), None, manager)
    notice = manager.dialog_data.get(NOTICE_KEY, "")
    assert "вручную" in notice
    async with clean_db.connect() as conn:
        deleted = await conn.scalar(
            text("SELECT is_deleted FROM tenant_userbot_sessions WHERE id=:i"),
            {"i": ids["session"]},
        )
    assert deleted is True
