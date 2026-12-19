"""Integration tests of task-03 (external group notifications).

Real PostgreSQL (clean_db) + real Redis (DB 15); Telethon is mocked exclusively
(mock client factory) - no real Telegram connections are ever made.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from telethon import errors as tg_errors

from app.core.config import Settings
from app.modules.bot_manager.models import Proxy
from app.modules.iam.models import Tenant
from app.modules.userbot.lease import SessionLease, lease_key
from app.modules.userbot.models import (
    MAILING_STATUS_IDLE,
    MAILING_STATUS_PAUSED,
    MAILING_STATUS_RUNNING,
    SESSION_STATUS_BANNED,
    SESSION_STATUS_INVALID,
    UserbotSession,
)
from app.modules.userbot.repository import UserbotRepository
from app.modules.userbot.service import UserbotService, seeded_randint
from app.modules.userbot.worker import process_delivery
from app.shared_kernel.domain.exceptions import DomainError, EntityNotFoundError
from app.shared_kernel.infrastructure.outbox import build_outbox_broker

pytestmark = [pytest.mark.integration, pytest.mark.req("R-III.3", "S-III.3")]

_SECRET_SESSION = "SECRET-STRING-SESSION-VALUE"
_PROXY_URL = "socks5://user:pass@10.9.9.9:1080"


@pytest.fixture(autouse=True)
def _encryption_key(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.shared_kernel.infrastructure.encrypted_string.get_settings", lambda: settings
    )


async def _seed(engine: AsyncEngine, *, mailings: int = 1) -> dict[str, Any]:
    """Tenant + ACTIVE userbot proxy + logged-in ACTIVE session + IDLE mailings."""
    factory = async_sessionmaker(engine, expire_on_commit=False)
    ids: dict[str, Any] = {"tenant": uuid4(), "proxy": uuid4(), "session": uuid4(), "mailings": []}
    async with factory() as session:
        session.add(Tenant(id=ids["tenant"], name="task03 shop", slug=f"task03-{uuid4().hex[:10]}"))
        session.add(
            Proxy(
                id=ids["proxy"],
                url=_PROXY_URL,
                url_hash=uuid4().hex,
                purpose="userbot",
                max_bindings=1,
            )
        )
        await session.flush()
        session.add(
            UserbotSession(
                id=ids["session"],
                tenant_id=ids["tenant"],
                proxy_id=ids["proxy"],
                phone_masked="+799*****67",
                encrypted_session=_SECRET_SESSION,
                created_by_tg_id=777001,
            )
        )
        await session.flush()
        service = UserbotService(session, randint=seeded_randint(7))
        await service.set_platform_credentials(
            12345, "hash-secret", 1, AsyncMock(return_value=None)
        )
        for index in range(mailings):
            row = await service.create_mailing(
                ids["tenant"],
                ids["session"],
                chat_ids=[-100111, -100222],
                text=f"hello {index}",
                frequency_minutes=60,
                interval_minutes=10,
            )
            ids["mailings"].append(row.id)
        await session.commit()
    return ids


def _factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def _mock_client() -> AsyncMock:
    client = AsyncMock()
    client.get_entity.return_value = object()
    return client


async def _status(engine: AsyncEngine, mailing_id: UUID) -> tuple[str, datetime]:
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT status, next_run_at FROM userbot_mailings WHERE id = :i"),
                {"i": mailing_id},
            )
        ).one()
    return row[0], row[1]


async def test_ban_force_pauses_mailings_and_due_join_excludes_tombstone(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    """W6-fix п.9: force-ban of a busy userbot proxy pauses IDLE mailings, settles a
    RUNNING one PAUSED (not eternal IDLE due), and due_candidates' live-session join
    excludes the tombstone; credentials are wiped."""
    from typing import cast

    from app.core.config import ProxySettings
    from app.modules.bot_manager.proxy_service import ProxyPoolService
    from app.modules.userbot.worker import _Outcome, _settle

    ids = await _seed(clean_db, mailings=2)
    factory = _factory(clean_db)
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET next_run_at = now() - interval '1 hour'")
        )
    running_id = ids["mailings"][0]
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status = 'RUNNING' WHERE id = :i"),
            {"i": running_id},
        )

    class _Allow:
        async def require(self, *a: Any, **k: Any) -> None:
            return None

    async with factory() as session:
        service = ProxyPoolService(session, ProxySettings(), cast(Any, None), permissions=_Allow())
        await service.ban(ids["proxy"], 777001)
        await session.commit()

    # IDLE mailing paused by pause_all; session tombstoned; credentials wiped.
    status_idle, _ = await _status(clean_db, ids["mailings"][1])
    assert status_idle == "PAUSED"
    async with factory() as session:
        repo = UserbotRepository(session)
        assert await repo.due_candidates() == []  # live-session join excludes tombstone
        tomb = await session.get(UserbotSession, ids["session"])
        assert tomb is not None and tomb.is_deleted and tomb.encrypted_session is None

    # RUNNING mailing: pause_all skipped it (G2); _settle on the tombstoned session
    # settles PAUSED; next_run_at preserved (finish_running skips None, column NOT NULL).
    _, before_next = await _status(clean_db, running_id)
    outcome = _Outcome()
    outcome.mailing_status = MAILING_STATUS_IDLE
    outcome.next_run_at = datetime.now(UTC) + timedelta(seconds=60)
    async with factory() as session:
        await _settle(session, running_id, outcome, None, None, report_sender=None, settings=None)
        await session.commit()
    status_running, after_next = await _status(clean_db, running_id)
    # PAUSED (not IDLE) -> never picked by due_candidates; next_run_at preserved (NOT NULL).
    assert status_running == "PAUSED"
    assert after_next == before_next


async def test_concurrent_manual_and_scheduled_enqueue_single_delivery(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    """AC: two due mailings of one session + a manual launch never compete."""
    ids = await _seed(clean_db, mailings=2)
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET next_run_at = now() - interval '1 minute'")
        )
    outbox = build_outbox_broker(clean_db)
    factory = _factory(clean_db)

    async def manual(mailing_id: UUID) -> bool:
        async with factory() as session:
            service = UserbotService(session, outbox=outbox, randint=seeded_randint(1))
            try:
                await service.enqueue(mailing_id, ids["tenant"])
            except DomainError:
                await session.rollback()
                return False
            await session.commit()
            return True

    async def scheduled() -> list[UUID]:
        async with factory() as session:
            service = UserbotService(session, outbox=outbox, randint=seeded_randint(2))
            enqueued = await service.scan_due()
            await session.commit()
            return enqueued

    results = await asyncio.gather(
        manual(ids["mailings"][0]), manual(ids["mailings"][1]), scheduled()
    )
    successes = sum(1 for item in results[:2] if item) + len(results[2])
    assert successes == 1
    async with clean_db.connect() as conn:
        queued = await conn.scalar(
            text("SELECT count(*) FROM userbot_mailings WHERE status = 'QUEUED'")
        )
        outbox_rows = await conn.scalar(
            text("SELECT count(*) FROM outbox_messages WHERE queue = 'userbot.mailings'")
        )
    assert queued == 1
    assert outbox_rows == 1


async def test_recovery_of_stuck_rows_without_live_lease(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    mailing_id = ids["mailings"][0]
    async with clean_db.begin() as conn:
        await conn.execute(
            text(
                "UPDATE userbot_mailings SET status = 'RUNNING', "
                "updated_at = now() - interval '10 minutes' WHERE id = :i"
            ),
            {"i": mailing_id},
        )
    factory = _factory(clean_db)
    lease = SessionLease(redis_client)
    # Live lease -> untouched.
    await redis_client.set(lease_key(ids["session"]), "other-owner", ex=300)
    async with factory() as session:
        service = UserbotService(session)
        assert await service.recover_stale(lease.exists) == []
        await session.commit()
    assert (await _status(clean_db, mailing_id))[0] == MAILING_STATUS_RUNNING
    # Expired lease -> IDLE + one minute.
    await redis_client.delete(lease_key(ids["session"]))
    async with factory() as session:
        service = UserbotService(session)
        recovered = await service.recover_stale(lease.exists)
        await session.commit()
    assert recovered == [mailing_id]
    status, next_run = await _status(clean_db, mailing_id)
    assert status == MAILING_STATUS_IDLE
    assert next_run > datetime.now(UTC)


async def test_busy_lease_defers_only_this_delivery(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db, mailings=2)
    active_id, pending_id = ids["mailings"]
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status = 'RUNNING' WHERE id = :i"),
            {"i": active_id},
        )
        await conn.execute(
            text("UPDATE userbot_mailings SET status = 'QUEUED' WHERE id = :i"),
            {"i": pending_id},
        )
    await redis_client.set(lease_key(ids["session"]), "active-owner", ex=300)
    result = await process_delivery(_factory(clean_db), redis_client, pending_id)
    assert result == "deferred_busy"
    assert (await _status(clean_db, active_id))[0] == MAILING_STATUS_RUNNING
    status, next_run = await _status(clean_db, pending_id)
    assert status == MAILING_STATUS_IDLE
    assert timedelta(seconds=30) < next_run - datetime.now(UTC) <= timedelta(seconds=90)
    # The active owner's lease is intact.
    assert await redis_client.get(lease_key(ids["session"])) == b"active-owner"


async def test_delivery_success_through_bound_proxy_and_secret_hygiene(
    clean_db: AsyncEngine, redis_client: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    ids = await _seed(clean_db)
    mailing_id = ids["mailings"][0]
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status = 'QUEUED' WHERE id = :i"),
            {"i": mailing_id},
        )
    client = _mock_client()
    seen: list[tuple[str, int, str, str]] = []

    def factory_fn(string_session: str, api_id: int, api_hash: str, proxy_url: str) -> Any:
        seen.append((string_session, api_id, api_hash, proxy_url))
        return client

    result = await process_delivery(
        _factory(clean_db),
        redis_client,
        mailing_id,
        client_factory=factory_fn,
        pause_seconds=0,
    )
    assert result == "completed"
    assert seen == [(_SECRET_SESSION, 12345, "hash-secret", _PROXY_URL)]
    assert client.connect.await_count == 1
    assert client.disconnect.await_count == 1
    assert client.get_entity.await_count == 2
    assert client.send_message.await_count == 2
    status, _ = await _status(clean_db, mailing_id)
    assert status == MAILING_STATUS_IDLE
    assert not await redis_client.exists(lease_key(ids["session"]))
    async with clean_db.connect() as conn:
        last_run = await conn.scalar(
            text("SELECT last_run_at FROM userbot_mailings WHERE id = :i"), {"i": mailing_id}
        )
    assert last_run is not None
    captured = capsys.readouterr()
    assert _SECRET_SESSION not in captured.out + captured.err
    assert "hash-secret" not in captured.out + captured.err


async def test_consent_refused_pauses_without_send(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    mailing_id = ids["mailings"][0]
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status = 'QUEUED' WHERE id = :i"),
            {"i": mailing_id},
        )
    client = _mock_client()
    client.get_entity.side_effect = ValueError("Cannot find any entity")
    result = await process_delivery(
        _factory(clean_db),
        redis_client,
        mailing_id,
        client_factory=lambda *a: client,
        pause_seconds=0,
    )
    assert result == "consent_refused"
    client.send_message.assert_not_awaited()
    assert (await _status(clean_db, mailing_id))[0] == MAILING_STATUS_PAUSED


async def test_flood_wait_long_defers(clean_db: AsyncEngine, redis_client: Any) -> None:
    ids = await _seed(clean_db)
    mailing_id = ids["mailings"][0]
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status = 'QUEUED' WHERE id = :i"),
            {"i": mailing_id},
        )
    client = _mock_client()
    client.send_message.side_effect = tg_errors.FloodWaitError(request=None, capture=3600)
    result = await process_delivery(
        _factory(clean_db),
        redis_client,
        mailing_id,
        client_factory=lambda *a: client,
        pause_seconds=0,
    )
    assert result == "flood_deferred"
    status, next_run = await _status(clean_db, mailing_id)
    assert status == MAILING_STATUS_IDLE
    assert next_run - datetime.now(UTC) > timedelta(seconds=3000)


@pytest.mark.parametrize(
    ("error", "expected_session", "expected_result"),
    [
        (
            tg_errors.AuthKeyUnregisteredError(request=None),
            SESSION_STATUS_INVALID,
            "invalid_session",
        ),
        (tg_errors.UserDeactivatedBanError(request=None), SESSION_STATUS_BANNED, "banned"),
    ],
)
async def test_ban_or_revoked_auth_stops_everything(
    clean_db: AsyncEngine,
    redis_client: Any,
    error: Exception,
    expected_session: str,
    expected_result: str,
) -> None:
    ids = await _seed(clean_db, mailings=2)
    mailing_id = ids["mailings"][0]
    async with clean_db.begin() as conn:
        await conn.execute(
            text("UPDATE userbot_mailings SET status = 'QUEUED' WHERE id = :i"),
            {"i": mailing_id},
        )
    client = _mock_client()
    client.send_message.side_effect = error
    report = AsyncMock()
    result = await process_delivery(
        _factory(clean_db),
        redis_client,
        mailing_id,
        client_factory=lambda *a: client,
        report_sender=report,
        pause_seconds=0,
    )
    assert result == expected_result
    async with clean_db.connect() as conn:
        session_status = await conn.scalar(
            text("SELECT status FROM tenant_userbot_sessions WHERE id = :i"),
            {"i": ids["session"]},
        )
        proxy_status = await conn.scalar(
            text("SELECT status FROM proxies WHERE id = :i"), {"i": ids["proxy"]}
        )
        paused = await conn.scalar(
            text("SELECT count(*) FROM userbot_mailings WHERE status = 'PAUSED'")
        )
    assert session_status == expected_session
    assert proxy_status == "quarantine"
    assert paused == 2
    report.assert_awaited_once()
    assert report.await_args is not None
    assert report.await_args.args[0] == 777001
    assert _SECRET_SESSION not in report.await_args.args[1]
    assert not await redis_client.exists(lease_key(ids["session"]))


async def test_tenant_isolation(clean_db: AsyncEngine, redis_client: Any) -> None:
    ids = await _seed(clean_db)
    mailing_id = ids["mailings"][0]
    async with _factory(clean_db)() as session:
        repo = UserbotRepository(session)
        assert await repo.get_mailing(mailing_id, uuid4()) is None
        assert await repo.get_session(ids["session"], uuid4()) is None
        service = UserbotService(session)
        with pytest.raises(EntityNotFoundError):
            await service.enqueue(mailing_id, uuid4())


async def test_session_encrypted_at_rest(clean_db: AsyncEngine, redis_client: Any) -> None:
    ids = await _seed(clean_db)
    async with clean_db.connect() as conn:
        stored = await conn.scalar(
            text("SELECT encrypted_session FROM tenant_userbot_sessions WHERE id = :i"),
            {"i": ids["session"]},
        )
        api_hash = await conn.scalar(text("SELECT api_hash FROM userbot_platform_settings"))
    assert stored is not None and stored != _SECRET_SESSION
    assert api_hash is not None and api_hash != "hash-secret"
    async with _factory(clean_db)() as session:
        repo = UserbotRepository(session)
        row = await repo.get_session(ids["session"], ids["tenant"])
        assert row is not None and row.encrypted_session == _SECRET_SESSION


async def test_revoke_session_releases_proxy_to_quarantine(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db, mailings=2)
    async with _factory(clean_db)() as session:
        service = UserbotService(session)
        await service.revoke_session(ids["session"], ids["tenant"])
        await session.commit()
    async with clean_db.connect() as conn:
        proxy = (
            await conn.execute(
                text("SELECT status FROM proxies WHERE id = :i"),
                {"i": ids["proxy"]},
            )
        ).one()
        deleted = await conn.scalar(
            text("SELECT is_deleted FROM tenant_userbot_sessions WHERE id = :i"),
            {"i": ids["session"]},
        )
        paused = await conn.scalar(
            text("SELECT count(*) FROM userbot_mailings WHERE status = 'PAUSED'")
        )
    assert proxy[0] == "quarantine"
    assert deleted is True
    assert paused == 2


async def test_db_constraints_intervals_tenant_and_purpose(
    clean_db: AsyncEngine, redis_client: Any
) -> None:
    ids = await _seed(clean_db)
    from sqlalchemy.exc import IntegrityError

    # interval >= frequency violates the CHECK.
    with pytest.raises(IntegrityError):
        async with clean_db.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO userbot_mailings (id, tenant_id, session_id, chat_ids, "
                    "frequency_minutes, interval_minutes, next_run_at) "
                    "VALUES (:i, :t, :s, '[]'::jsonb, 10, 10, now())"
                ),
                {"i": uuid4(), "t": ids["tenant"], "s": ids["session"]},
            )
    # Cross-tenant session reference violates the composite FK.
    with pytest.raises(IntegrityError):
        async with clean_db.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO userbot_mailings (id, tenant_id, session_id, chat_ids, "
                    "frequency_minutes, interval_minutes, next_run_at) "
                    "VALUES (:i, :t, :s, '[]'::jsonb, 10, 0, now())"
                ),
                {"i": uuid4(), "t": uuid4(), "s": ids["session"]},
            )
    # A store_bot proxy can never back a session (composite purpose FK).
    store_hash = uuid4().hex
    with pytest.raises(IntegrityError):
        async with clean_db.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO proxies (id, url, url_hash, purpose, max_bindings) "
                    "VALUES (:p, 'socks5://h:1', :h, 'store_bot', 5)"
                ),
                {"p": uuid4(), "h": store_hash},
            )
            await conn.execute(
                text(
                    "INSERT INTO tenant_userbot_sessions (id, tenant_id, proxy_id) "
                    "VALUES (:i, :t, (SELECT id FROM proxies WHERE url_hash = :h))"
                ),
                {"i": uuid4(), "t": ids["tenant"], "h": store_hash},
            )
