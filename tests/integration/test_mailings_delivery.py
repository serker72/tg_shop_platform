"""Atomic launch, claim and delivery of mailings on the migrated test DB (task 13b).

Covers R-II.19 / S-II.18 and the fix-wave policies: PENDING freeze (R4-a), DB claim and
TTL takeover (R2-a), tenant isolation, redelivery idempotence, R1-a Forbidden narrowing,
the transient cap, the per-batch file_id cache, the creator report (R6-a) and the
distributed sliding-window limiter on real Redis (REDIS_DB=15). Telegram is faked at the
Bot seam; the DB and Redis are real.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import BufferedInputFile
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import Settings
from app.entrypoints.bot_worker import mailings as worker
from app.modules.bot_manager.models import Bot
from app.modules.bot_manager.repository import CustomerRepository
from app.modules.iam.models import Tenant, User
from app.modules.mailings.models import (
    DELIVERY_STATUS_BLOCKED,
    DELIVERY_STATUS_FAILED,
    DELIVERY_STATUS_PENDING,
    MAILING_STATUS_COMPLETED,
    MAILING_STATUS_FAILED,
    MAILING_STATUS_QUEUED,
    MAILING_STATUS_RUNNING,
    Mailing,
    MailingButton,
    MailingDelivery,
)
from app.modules.mailings.publisher import MailingPublisher
from app.modules.mailings.repository import MailingRepository
from app.modules.mailings.service import MailingService
from app.shared_kernel.domain.exceptions import (
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)
from app.shared_kernel.domain.storage import StorageUnavailableError
from app.shared_kernel.infrastructure.outbox import build_outbox_broker

pytestmark = pytest.mark.integration

ACTOR = 777001


class FakeBot:
    def __init__(self, behavior: dict[int, Exception] | None = None) -> None:
        self.telegram_bot_id = 111
        self.session = SimpleNamespace(close=AsyncMock())
        self.sent: list[int] = []
        self.behavior = behavior or {}
        self.send_message = AsyncMock(side_effect=self._send)

    async def _send(self, chat_id: int, _text: str, reply_markup: Any = None) -> Any:
        self.sent.append(chat_id)
        error = self.behavior.get(chat_id)
        if error is not None:
            raise error
        return SimpleNamespace()


class PhotoBot(FakeBot):
    def __init__(self, behavior: dict[int, Exception] | None = None) -> None:
        super().__init__(behavior)
        self.payloads: list[Any] = []
        self.send_photo = AsyncMock(side_effect=self._photo_send)

    async def _photo_send(
        self, chat_id: int, payload: Any, caption: str = "", reply_markup: Any = None
    ) -> Any:
        error = self.behavior.get(chat_id)
        if error is not None:
            self.sent.append(chat_id)
            raise error
        self.sent.append(chat_id)
        self.payloads.append(payload)
        return SimpleNamespace(photo=[SimpleNamespace(file_id="store-fid")])


async def _setup(session: AsyncSession) -> SimpleNamespace:
    tenant = Tenant(name="Shop", slug=f"shop-{uuid.uuid4().hex[:8]}")
    other = Tenant(name="Other", slug=f"shop-{uuid.uuid4().hex[:8]}")
    session.add_all([tenant, other])
    user = User(telegram_user_id=ACTOR)
    session.add(user)
    await session.flush()
    bot = Bot(
        tenant_id=tenant.id,
        telegram_bot_id=uuid.uuid4().int % 10**12 + 1,
        encrypted_token="123456:token",  # noqa: S106 - test fixture, not a real token
        token_hash=uuid.uuid4().hex,
    )
    session.add(bot)
    await session.flush()
    customers = CustomerRepository(session)
    c1 = await customers.upsert(tenant.id, 900001, "one")
    c2 = await customers.upsert(tenant.id, 900002, "two")
    c3 = await customers.upsert(tenant.id, 900003, "inactive")
    c3.is_active = False
    stranger = await customers.upsert(other.id, 900004, "stranger")
    await session.flush()
    return SimpleNamespace(
        tenant=tenant, other=other, user=user, bot=bot, c1=c1, c2=c2, c3=c3, stranger=stranger
    )


def _service(session: AsyncSession, engine: AsyncEngine) -> MailingService:
    return MailingService(
        session,
        permissions=AsyncMock(),
        publisher=MailingPublisher(build_outbox_broker(engine)),
        storage=AsyncMock(),
    )


async def _process(
    session: AsyncSession,
    mailing: Mailing,
    fake: FakeBot,
    *,
    storage: Any = None,
    report: AsyncMock | None = None,
    limiter: Any = None,
    owner: UUID | None = None,
) -> tuple[str, AsyncMock]:
    report = report if report is not None else AsyncMock()
    result = await worker.process_mailing(
        session,
        mailing.id,
        settings=Settings(_env_file=None),
        storage=storage if storage is not None else AsyncMock(),
        limiter=limiter if limiter is not None else AsyncMock(spec=worker.MailingRateLimiter),
        bot_factory=lambda _token, _proxy: fake,
        report_sender=report,
        owner=owner,
    )
    return result, report


async def _pending_count(session: AsyncSession, mailing_id: UUID) -> int:
    result = await session.execute(
        select(text("count(*)"))
        .select_from(MailingDelivery)
        .where(
            MailingDelivery.mailing_id == mailing_id,
            MailingDelivery.status == DELIVERY_STATUS_PENDING,
        )
    )
    return int(result.scalar_one())


@pytest.mark.req("R-II.19")
async def test_launch_freezes_pending_and_is_idempotent(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    env = await _setup(session)
    service = _service(session, engine)
    button = await service.create_button(
        ACTOR, env.tenant.id, label="Shop", button_type="link", target_value="https://shop.example"
    )
    mailing = await service.create_mailing(
        ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id, button_ids=[button.id]
    )
    launched = await service.launch(ACTOR, mailing.id)
    assert launched.status == MAILING_STATUS_QUEUED
    assert launched.total_recipients == 2  # c3 inactive, stranger other tenant
    assert await _pending_count(session, mailing.id) == 2
    count_sql = text("SELECT count(*) FROM outbox_messages WHERE queue = 'bot.mailings'")
    assert (await session.execute(count_sql)).scalar_one() == 1
    await service.launch(ACTOR, mailing.id)
    assert (await session.execute(count_sql)).scalar_one() == 1


@pytest.mark.req("R-II.19")
@pytest.mark.parametrize("flag", ["is_active", "is_deleted"])
async def test_create_mailing_rejects_inactive_or_deleted_creator(
    session: AsyncSession, engine: AsyncEngine, flag: str
) -> None:
    """F3: a deactivated/soft-deleted user no longer resolves as the mailing creator."""
    env = await _setup(session)
    setattr(env.user, flag, flag == "is_deleted")
    await session.flush()
    service = _service(session, engine)
    with pytest.raises(EntityNotFoundError) as exc:
        await service.create_mailing(ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id)
    assert exc.value.code == "user_not_found"


@pytest.mark.req("R-II.19")
async def test_snapshot_survives_template_deletion(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    env = await _setup(session)
    service = _service(session, engine)
    button = await service.create_button(
        ACTOR, env.tenant.id, label="Shop", button_type="link", target_value="https://shop.example"
    )
    mailing = await service.create_mailing(
        ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id, button_ids=[button.id]
    )
    await service.launch(ACTOR, mailing.id)
    snapshot = list(mailing.buttons_snapshot)
    await session.execute(delete(MailingButton).where(MailingButton.id == button.id))
    await session.flush()
    await session.refresh(mailing)
    assert mailing.buttons_snapshot == snapshot


@pytest.mark.req("S-II.18")
async def test_delivery_isolation_counters_and_report(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id)
    await service.launch(ACTOR, mailing.id)
    fake = FakeBot()
    result, report = await _process(session, mailing, fake)
    assert result == MAILING_STATUS_COMPLETED
    assert set(fake.sent) == {env.c1.telegram_user_id, env.c2.telegram_user_id}
    await session.refresh(mailing)
    assert mailing.status == MAILING_STATUS_COMPLETED
    assert (mailing.sent_count, mailing.blocked_count, mailing.failed_count) == (2, 0, 0)
    assert await _pending_count(session, mailing.id) == 0
    report.assert_awaited_once()
    assert report.await_args is not None
    assert report.await_args.args[1] == ACTOR
    # Repeat command: terminal mailing is not re-claimed, nothing resent.
    result2, _ = await _process(session, mailing, fake)
    assert result2 == "skipped"
    assert len(fake.sent) == 2


@pytest.mark.req("S-II.18")
async def test_recipient_freeze_added_and_deactivated_after_launch(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id)
    await service.launch(ACTOR, mailing.id)
    # A new customer after launch is NOT frozen; a deactivated one stays frozen.
    await CustomerRepository(session).upsert(env.tenant.id, 900009, "late")
    env.c1.is_active = False
    await session.flush()
    fake = FakeBot()
    await _process(session, mailing, fake)
    assert set(fake.sent) == {env.c1.telegram_user_id, env.c2.telegram_user_id}


@pytest.mark.req("S-II.18")
async def test_forbidden_narrowing_and_bad_request(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id)
    await service.launch(ACTOR, mailing.id)
    fake = FakeBot(
        {
            env.c1.telegram_user_id: TelegramForbiddenError(Mock(), "bot was blocked by the user"),
            env.c2.telegram_user_id: TelegramForbiddenError(
                Mock(), "Forbidden: bot can't send messages"
            ),
        }
    )
    await _process(session, mailing, fake)
    await session.refresh(env.c1)
    await session.refresh(env.c2)
    assert env.c1.is_active is False  # confirmed block -> deactivation (R1-a)
    assert env.c2.is_active is True  # other 403 -> FAILED, no deactivation
    statuses = {
        r.customer_id: r.status
        for r in (
            await session.execute(
                select(MailingDelivery).where(MailingDelivery.mailing_id == mailing.id)
            )
        ).scalars()
    }
    assert statuses == {
        env.c1.id: DELIVERY_STATUS_BLOCKED,
        env.c2.id: DELIVERY_STATUS_FAILED,
    }


@pytest.mark.req("S-II.18")
async def test_invalid_token_is_fatal(session: AsyncSession, engine: AsyncEngine) -> None:
    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id)
    await service.launch(ACTOR, mailing.id)
    fake = FakeBot({env.c1.telegram_user_id: TelegramUnauthorizedError(Mock(), "Unauthorized")})
    result, report = await _process(session, mailing, fake)
    assert result == MAILING_STATUS_FAILED
    await session.refresh(mailing)
    assert mailing.finished_at is not None
    assert await _pending_count(session, mailing.id) == 0  # remainder failed
    report.assert_awaited_once()


@pytest.mark.req("S-II.18")
async def test_media_file_id_cache_not_poisoned_by_first_failure(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(
        ACTOR,
        env.tenant.id,
        text="Hello",
        bot_id=env.bot.id,
        media_type="photo",
        media=b"img",
        media_filename="a.jpg",
    )
    await service.launch(ACTOR, mailing.id)
    storage = AsyncMock()
    storage.get.return_value = b"img"
    # First send fails (BadRequest) -> no file_id cached; second re-uploads bytes.
    fake = PhotoBot({env.c1.telegram_user_id: TelegramBadRequest(Mock(), "bad")})
    await _process(session, mailing, fake, storage=storage)
    assert len(fake.payloads) == 1  # only the successful second send uploaded
    assert isinstance(fake.payloads[0], BufferedInputFile)


@pytest.mark.req("S-II.18")
async def test_claim_takeover_by_ttl_and_live_claim_not_stolen(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id)
    await service.launch(ACTOR, mailing.id)
    repo = MailingRepository(session)
    # Live claim of another replica: fresh claimed_at -> not claimable.
    await repo.claim(mailing.id, ttl_seconds=worker.CLAIM_TTL_SECONDS, owner=uuid.uuid4())
    await session.commit()
    fake = FakeBot()
    result, _ = await _process(session, mailing, fake)
    assert result == "skipped"
    assert fake.sent == []
    # Expire the claim -> takeover succeeds.
    await session.execute(
        update(Mailing)
        .where(Mailing.id == mailing.id)
        .values(claimed_at=datetime.now(UTC) - timedelta(seconds=worker.CLAIM_TTL_SECONDS + 5))
    )
    await session.commit()
    result2, _ = await _process(session, mailing, fake)
    assert result2 == MAILING_STATUS_COMPLETED
    assert len(fake.sent) == 2


@pytest.mark.req("S-II.18")
async def test_zero_recipients_completes_immediately(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    tenant = Tenant(name="Empty", slug=f"shop-{uuid.uuid4().hex[:8]}")
    session.add(tenant)
    user = User(telegram_user_id=ACTOR)
    session.add(user)
    await session.flush()
    bot = Bot(
        tenant_id=tenant.id,
        telegram_bot_id=uuid.uuid4().int % 10**12 + 1,
        encrypted_token="123456:token",  # noqa: S106
        token_hash=uuid.uuid4().hex,
    )
    session.add(bot)
    await session.flush()
    service = _service(session, engine)
    mailing = await service.create_mailing(ACTOR, tenant.id, text="Hello", bot_id=bot.id)
    await service.launch(ACTOR, mailing.id)
    assert mailing.total_recipients == 0
    fake = FakeBot()
    result, _ = await _process(session, mailing, fake)
    assert result == MAILING_STATUS_COMPLETED
    assert fake.sent == []


@pytest.mark.req("S-II.18")
async def test_transient_storage_error_then_cap_fails(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(
        ACTOR,
        env.tenant.id,
        text="Hello",
        bot_id=env.bot.id,
        media_type="photo",
        media=b"img",
        media_filename="a.jpg",
    )
    await service.launch(ACTOR, mailing.id)
    storage = AsyncMock()
    storage.get.side_effect = StorageUnavailableError("minio down")
    owner = uuid.uuid4()
    with pytest.raises(StorageUnavailableError):
        await _process(session, mailing, FakeBot(), storage=storage, owner=owner)
    # After the cap the remainder PENDING -> FAILED and the mailing FAILED.
    report = AsyncMock()
    await worker._fail_exhausted(
        _factory(session),
        mailing.id,
        settings=Settings(_env_file=None),
        report_sender=report,
        metrics=None,
        owner=owner,
    )
    await session.refresh(mailing)
    assert mailing.status == MAILING_STATUS_FAILED
    assert await _pending_count(session, mailing.id) == 0
    # F4: the report carries real counters, not "0 out of N".
    report.assert_awaited_once()
    assert report.await_args is not None
    sent_mail = report.await_args.args[2]
    assert sent_mail.failed_count == 2
    assert sent_mail.total_recipients == 2


def _factory(session: AsyncSession) -> Any:
    from sqlalchemy.ext.asyncio import async_sessionmaker

    return async_sessionmaker(session.bind, expire_on_commit=False)


@pytest.mark.req("S-II.18")
async def test_report_failure_does_not_crash(session: AsyncSession, engine: AsyncEngine) -> None:
    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id)
    await service.launch(ACTOR, mailing.id)
    report = AsyncMock(side_effect=RuntimeError("telegram down"))
    result, _ = await _process(session, mailing, FakeBot(), report=report)
    assert result == MAILING_STATUS_COMPLETED


@pytest.mark.req("S-II.18")
async def test_distributed_limiter_real_redis(
    redis_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (await redis_client.client_info())["db"] == 15
    bot_id = uuid.uuid4().int % 10**9
    await redis_client.delete(f"ml:rate:{bot_id}")
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("app.entrypoints.bot_worker.mailings.asyncio.sleep", fake_sleep)
    # Two limiter instances (replicas) share one sliding window of rate 2.
    a = worker.MailingRateLimiter(redis_client, rate_per_second=2)
    b = worker.MailingRateLimiter(redis_client, rate_per_second=2)
    await a.acquire(bot_id)
    await b.acquire(bot_id)
    await a.acquire(bot_id)  # third within the window must wait
    assert sleeps and sleeps[0] > 0
    await redis_client.delete(f"ml:rate:{bot_id}")


@pytest.mark.req("S-II.18")
async def test_stale_owner_cannot_touch_takeover_claim(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """F2 fencing: a stale worker cannot heartbeat/release/finish another's live claim."""
    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id)
    await service.launch(ACTOR, mailing.id)
    repo = MailingRepository(session)
    stale, current = uuid.uuid4(), uuid.uuid4()
    await repo.claim(mailing.id, ttl_seconds=worker.CLAIM_TTL_SECONDS, owner=stale)
    await session.commit()
    await session.execute(
        update(Mailing)
        .where(Mailing.id == mailing.id)
        .values(claimed_at=datetime.now(UTC) - timedelta(seconds=worker.CLAIM_TTL_SECONDS + 5))
    )
    await session.commit()
    taken = await repo.claim(mailing.id, ttl_seconds=worker.CLAIM_TTL_SECONDS, owner=current)
    await session.commit()
    assert taken is not None and taken.claim_owner == current
    # Stale owner operations must be no-ops.
    await repo.heartbeat(mailing.id, stale)
    await repo.release_claim(mailing.id, stale)
    await repo.finish(mailing.id, MAILING_STATUS_FAILED, owner=stale)
    await session.commit()
    await session.refresh(mailing)
    assert mailing.claim_owner == current
    assert mailing.status == MAILING_STATUS_RUNNING
    assert mailing.claimed_at is not None


@pytest.mark.req("S-II.18")
async def test_stale_fail_exhausted_spares_live_claim(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """W1: a stale worker must not fail another's PENDING nor send a duplicate report."""
    from prometheus_client import CollectorRegistry

    from app.modules.mailings.metrics import MailingsMetrics

    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id)
    await service.launch(ACTOR, mailing.id)
    repo = MailingRepository(session)
    current = uuid.uuid4()
    await repo.claim(mailing.id, ttl_seconds=worker.CLAIM_TTL_SECONDS, owner=current)
    await session.commit()
    report = AsyncMock()
    metrics = MailingsMetrics(CollectorRegistry())
    await worker._fail_exhausted(
        _factory(session),
        mailing.id,
        settings=Settings(_env_file=None),
        report_sender=report,
        metrics=metrics,
        owner=uuid.uuid4(),  # stale owner, not the live claim holder
    )
    assert await _pending_count(session, mailing.id) == 2  # untouched
    report.assert_not_awaited()
    assert metrics.mailings_total.labels(result=MAILING_STATUS_FAILED)._value.get() == 0
    await session.refresh(mailing)
    assert mailing.status == MAILING_STATUS_RUNNING
    assert mailing.claim_owner == current
    # The live owner can still fail its own PENDING (fencing is owner-scoped, not a lock).
    assert await repo.fail_remaining_pending(mailing.id, "x", owner=current) == 2


@pytest.mark.req("S-II.18")
async def test_large_retry_after_defers_via_requeue(
    session: AsyncSession, engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F1: retry_after beyond the TTL margin raises a transient (requeue), never sleeps."""
    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id)
    await service.launch(ACTOR, mailing.id)

    async def no_sleep(_delay: float) -> None:
        raise AssertionError("must not sleep a long RetryAfter inside the batch")

    monkeypatch.setattr("app.entrypoints.bot_worker.mailings.asyncio.sleep", no_sleep)
    flood = TelegramRetryAfter(Mock(), "flood", worker.CLAIM_TTL_SECONDS + 50)
    fake = FakeBot({env.c1.telegram_user_id: flood})
    with pytest.raises(worker._RetryAfterTooLong):
        await _process(session, mailing, fake)


@pytest.mark.req("S-II.18")
async def test_handle_requeue_cap_fails_with_transient_metric(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """F8/F3: full handle -> bounded requeue -> cap -> FAILED, transient metric fed."""
    from prometheus_client import CollectorRegistry

    from app.modules.mailings.metrics import MailingsMetrics

    env = await _setup(session)
    service = _service(session, engine)
    mailing = await service.create_mailing(
        ACTOR,
        env.tenant.id,
        text="Hello",
        bot_id=env.bot.id,
        media_type="photo",
        media=b"img",
        media_filename="a.jpg",
    )
    await service.launch(ACTOR, mailing.id)
    storage = AsyncMock()
    storage.get.side_effect = StorageUnavailableError("minio down")
    published: list[dict[str, Any]] = []
    broker = Mock()
    broker.publish = AsyncMock(side_effect=lambda body, queue, headers: published.append(headers))
    metrics = MailingsMetrics(CollectorRegistry())
    report = AsyncMock()
    handle = worker.register_mailing_consumer(
        broker,
        session_factory=_factory(session),
        redis=AsyncMock(),
        settings=Settings(_env_file=None),
        storage=storage,
        report_sender=report,
        metrics=metrics,
    )
    body = {"mailing_id": str(mailing.id)}
    await handle(body, Mock(headers={}))  # attempt 0 -> requeue
    assert published[-1][worker.ATTEMPT_HEADER] == "1"
    await handle(body, Mock(headers={worker.ATTEMPT_HEADER: "1"}))  # attempt 1 -> requeue
    assert published[-1][worker.ATTEMPT_HEADER] == "2"
    await handle(body, Mock(headers={worker.ATTEMPT_HEADER: "2"}))  # attempt 2 -> cap
    await session.refresh(mailing)
    assert mailing.status == MAILING_STATUS_FAILED
    assert await _pending_count(session, mailing.id) == 0
    assert metrics.send_errors_total.labels(reason="transient")._value.get() == 3
    report.assert_awaited_once()
    assert report.await_args is not None
    assert report.await_args.args[2].failed_count == 2


@pytest.mark.req("R-II.19")
async def test_delete_mailing_draft_only_and_tenant_scope(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """Round 3 item 9: only DRAFT is deletable; foreign tenant is refused."""
    env = await _setup(session)
    service = _service(session, engine)
    draft = await service.create_mailing(ACTOR, env.tenant.id, text="Draft", bot_id=env.bot.id)
    queued = await service.create_mailing(ACTOR, env.tenant.id, text="Queued", bot_id=env.bot.id)
    await service.launch(ACTOR, queued.id)
    completed = await service.create_mailing(ACTOR, env.tenant.id, text="Done", bot_id=env.bot.id)
    await service.launch(ACTOR, completed.id)
    await _process(session, completed, FakeBot())
    draft_id, queued_id, completed_id = draft.id, queued.id, completed.id
    for mailing_id in (queued_id, completed_id):
        with pytest.raises(ValidationError) as exc:
            await service.delete_mailing(ACTOR, mailing_id)
        assert exc.value.code == "mailing_not_draft"
    foreign = Mailing(
        id=uuid.uuid4(),
        tenant_id=env.other.id,
        bot_id=env.bot.id,
        text="x",
        created_by=env.user.id,
    )
    session.add(foreign)
    await session.flush()
    foreign_id = foreign.id

    async def require(actor: int, slug: str, tenant_id: UUID | None = None) -> None:
        if tenant_id != env.tenant.id:
            raise PermissionDeniedError("denied", code="permission_denied")

    permissions = cast(AsyncMock, service.permissions)
    permissions.require.side_effect = require
    with pytest.raises(PermissionDeniedError):
        await service.delete_mailing(ACTOR, foreign_id)
    permissions.require.side_effect = None
    await service.delete_mailing(ACTOR, draft_id)
    with pytest.raises(EntityNotFoundError):
        await service.get_mailing(ACTOR, draft_id)


@pytest.mark.req("R-II.19")
async def test_update_button_persists_and_launched_snapshot_frozen(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """Round 3 item 10: template edit persists; mailing snapshots stay frozen (by design)."""
    env = await _setup(session)
    service = _service(session, engine)
    button = await service.create_button(
        ACTOR, env.tenant.id, label="Shop", button_type="link", target_value="https://old.example"
    )
    mailing = await service.create_mailing(
        ACTOR, env.tenant.id, text="Hello", bot_id=env.bot.id, button_ids=[button.id]
    )
    await service.launch(ACTOR, mailing.id)
    snapshot = list(mailing.buttons_snapshot)
    button_id = button.id
    with pytest.raises(ValidationError) as exc:
        await service.update_button(
            ACTOR,
            env.tenant.id,
            button_id,
            label="Shop",
            button_type="link",
            target_value="ftp://bad",
        )
    assert exc.value.code == "invalid_button_url"
    with pytest.raises(EntityNotFoundError):
        await service.update_button(
            ACTOR,
            env.other.id,
            button_id,
            label="X",
            button_type="link",
            target_value="https://x.example",
        )
    updated = await service.update_button(
        ACTOR,
        env.tenant.id,
        button_id,
        label="New",
        button_type="link",
        target_value="https://new.example",
    )
    assert (updated.label, updated.target_value) == ("New", "https://new.example")
    await session.refresh(mailing)
    assert mailing.buttons_snapshot == snapshot


@pytest.mark.req("R-II.19")
async def test_concurrent_delete_vs_launch_serialized_by_row_lock(engine: AsyncEngine) -> None:
    """Fix-wave C: FOR UPDATE serializes delete vs launch in both orders.

    Independent committed sessions (the savepoint ``session`` fixture is invisible to
    other connections); explicit cleanup in ``finally``.
    """
    tenant_id: UUID | None = None
    bot_id: UUID | None = None
    user_id: UUID | None = None
    id1: UUID | None = None
    id2: UUID | None = None
    try:
        async with AsyncSession(engine, expire_on_commit=False) as setup:
            tenant = Tenant(name="Race", slug=f"shop-{uuid.uuid4().hex[:8]}")
            user = User(telegram_user_id=ACTOR)
            setup.add_all([tenant, user])
            await setup.flush()
            bot = Bot(
                tenant_id=tenant.id,
                telegram_bot_id=uuid.uuid4().int % 10**12 + 1,
                encrypted_token="123456:token",  # noqa: S106 - test fixture
                token_hash=uuid.uuid4().hex,
            )
            setup.add(bot)
            await setup.flush()
            svc = _service(setup, engine)
            m1 = await svc.create_mailing(ACTOR, tenant.id, text="A", bot_id=bot.id)
            m2 = await svc.create_mailing(ACTOR, tenant.id, text="B", bot_id=bot.id)
            id1, id2 = m1.id, m2.id
            tenant_id, bot_id, user_id = tenant.id, bot.id, user.id
            await setup.commit()
        assert id1 is not None and id2 is not None

        async with (
            AsyncSession(engine, expire_on_commit=False) as holder,
            AsyncSession(engine, expire_on_commit=False) as racer,
        ):
            holder_svc = _service(holder, engine)
            racer_svc = _service(racer, engine)
            # Launch wins: delete blocks on the row lock, then sees QUEUED.
            assert await holder_svc.repo.get(id1, for_update=True) is not None
            delete_task = asyncio.create_task(racer_svc.delete_mailing(ACTOR, id1))
            await asyncio.sleep(0.2)
            assert not delete_task.done()
            await holder_svc.launch(ACTOR, id1)
            with pytest.raises(ValidationError) as exc:
                await delete_task
            assert exc.value.code == "mailing_not_draft"
            # Delete wins: launch blocks, then the row is gone (EvalPlanQual).
            assert await holder_svc.repo.get(id2, for_update=True) is not None
            launch_task = asyncio.create_task(racer_svc.launch(ACTOR, id2))
            await asyncio.sleep(0.2)
            assert not launch_task.done()
            await holder_svc.delete_mailing(ACTOR, id2)
            with pytest.raises(EntityNotFoundError):
                await launch_task
    finally:
        if id1 is not None and id2 is not None:
            async with AsyncSession(engine) as cleanup:
                await cleanup.execute(
                    delete(MailingDelivery).where(MailingDelivery.mailing_id.in_([id1, id2]))
                )
                await cleanup.execute(delete(Mailing).where(Mailing.id.in_([id1, id2])))
                await cleanup.execute(
                    text("DELETE FROM outbox_messages WHERE queue = 'bot.mailings'")
                )
                await cleanup.execute(delete(Bot).where(Bot.id == bot_id))
                await cleanup.execute(delete(User).where(User.id == user_id))
                await cleanup.execute(delete(Tenant).where(Tenant.id == tenant_id))
                await cleanup.commit()
