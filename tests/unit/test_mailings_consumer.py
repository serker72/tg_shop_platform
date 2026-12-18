"""Unit tests of the bot.mailings consumer policies (task 13b fix-wave, S-II.18).

Transport/DI through TestRabbitBroker with an isolated ``logging.Logger``; error
classification, the retry cap, the R1-a Forbidden narrowing and the sliding-window
limiter with fakes (DB effects in tests/integration/test_mailings_delivery.py).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.types import BufferedInputFile
from faststream.exceptions import RejectMessage
from faststream.rabbit import RabbitBroker, RabbitMessage

from app.core.config import Settings
from app.entrypoints.bot_worker import mailings as worker
from app.modules.mailings.models import (
    DELIVERY_STATUS_BLOCKED,
    DELIVERY_STATUS_FAILED,
    DELIVERY_STATUS_SENT,
)
from app.modules.mailings.publisher import MAILING_QUEUE
from app.modules.mailings.repository import MailingRepository

pytestmark = pytest.mark.req("S-II.18")


class _SessionCtx:
    async def __aenter__(self) -> AsyncMock:
        return AsyncMock()

    async def __aexit__(self, *_args: object) -> bool:
        return False


async def test_registered_consumer_receives_published_command_with_trace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from logging import Logger

    from faststream.rabbit import TestRabbitBroker
    from structlog.testing import capture_logs

    process = AsyncMock(return_value="COMPLETED")
    monkeypatch.setattr(worker, "process_mailing", process)
    broker = RabbitBroker(logger=Logger(__name__))
    worker.register_mailing_consumer(
        broker,
        session_factory=cast(Any, lambda: _SessionCtx()),
        redis=AsyncMock(),
        settings=Settings(_env_file=None),
        storage=AsyncMock(),
    )
    mailing_id = uuid4()
    traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    with capture_logs() as logs:
        async with TestRabbitBroker(broker) as test_broker:
            await test_broker.publish(
                {"mailing_id": str(mailing_id)},
                queue=MAILING_QUEUE,
                headers={"traceparent": traceparent},
            )
    assert process.await_count == 1
    assert process.await_args is not None
    assert process.await_args.args[1] == mailing_id
    assert [
        (event["mailing_id"], event["traceparent"])
        for event in logs
        if event["event"] == "mailing_done"
    ] == [(str(mailing_id), traceparent)]


async def test_invalid_payload_is_rejected_without_requeue() -> None:
    from logging import Logger

    broker = RabbitBroker(logger=Logger(__name__))
    handle = worker.register_mailing_consumer(
        broker,
        session_factory=cast(Any, lambda: _SessionCtx()),
        redis=AsyncMock(),
        settings=Settings(_env_file=None),
        storage=AsyncMock(),
    )
    message = cast(RabbitMessage, Mock(headers={}))
    with pytest.raises(RejectMessage):
        await handle({}, message)
    with pytest.raises(RejectMessage):
        await handle({"mailing_id": "not-a-uuid"}, message)


def _kwargs(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "delivery_id": uuid4(),
        "mailing_id": uuid4(),
        "telegram_bot_id": 111,
        "text": "Hi",
        "media_type": "text",
        "media_bytes": None,
        "media_filename": "file",
        "file_id": None,
        "keyboard": None,
        "limiter": AsyncMock(spec=worker.MailingRateLimiter),
        "repo": AsyncMock(spec=MailingRepository),
        "session": AsyncMock(),
        "owner": uuid4(),
        "metrics": None,
    }
    kwargs.update(overrides)
    return kwargs


def _customer() -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), telegram_user_id=1001)


async def test_retry_after_pauses_and_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("app.entrypoints.bot_worker.mailings.asyncio.sleep", sleep)
    bot = AsyncMock()
    bot.send_message.side_effect = [TelegramRetryAfter(Mock(), "flood", 3), Mock()]
    kwargs = _kwargs()
    await worker.send_to_customer(bot, _customer(), **kwargs)
    sleep.assert_awaited_with(3)
    assert bot.send_message.await_count == 2
    assert kwargs["repo"].settle_delivery.await_args.args[1] == DELIVERY_STATUS_SENT


async def test_retry_after_cap_marks_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("app.entrypoints.bot_worker.mailings.asyncio.sleep", sleep)
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramRetryAfter(Mock(), "flood", 1)
    kwargs = _kwargs()
    await worker.send_to_customer(bot, _customer(), **kwargs)
    assert bot.send_message.await_count == worker.RETRY_AFTER_MAX_ATTEMPTS
    assert kwargs["repo"].settle_delivery.await_args.args[1] == DELIVERY_STATUS_FAILED


async def test_forbidden_confirmed_blocks_and_deactivates() -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramForbiddenError(Mock(), "bot was blocked by the user")
    kwargs = _kwargs()
    customer = _customer()
    await worker.send_to_customer(bot, customer, **kwargs)
    repo = kwargs["repo"]
    assert repo.settle_delivery.await_args.args[1] == DELIVERY_STATUS_BLOCKED
    repo.deactivate_customer.assert_awaited_once_with(customer.id)


async def test_forbidden_other_fails_without_deactivation() -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramForbiddenError(Mock(), "Forbidden: bot can't send")
    kwargs = _kwargs()
    await worker.send_to_customer(bot, _customer(), **kwargs)
    repo = kwargs["repo"]
    assert repo.settle_delivery.await_args.args[1] == DELIVERY_STATUS_FAILED
    repo.deactivate_customer.assert_not_awaited()


async def test_bad_request_fails_without_deactivation() -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramBadRequest(Mock(), "message is too long")
    kwargs = _kwargs()
    await worker.send_to_customer(bot, _customer(), **kwargs)
    repo = kwargs["repo"]
    assert repo.settle_delivery.await_args.args[1] == DELIVERY_STATUS_FAILED
    repo.deactivate_customer.assert_not_awaited()


@pytest.mark.parametrize(
    "error",
    [TelegramNetworkError(Mock(), "reset"), TelegramServerError(Mock(), "500")],
)
async def test_transient_propagates_without_settle(error: Exception) -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = error
    kwargs = _kwargs()
    with pytest.raises(type(error)):
        await worker.send_to_customer(bot, _customer(), **kwargs)
    kwargs["repo"].settle_delivery.assert_not_awaited()


async def test_unauthorized_is_fatal() -> None:
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramUnauthorizedError(Mock(), "Unauthorized")
    with pytest.raises(TelegramUnauthorizedError):
        await worker.send_to_customer(bot, _customer(), **_kwargs())


async def test_file_id_cached_per_batch_and_bot() -> None:
    bot = AsyncMock()
    bot.send_photo.side_effect = [
        SimpleNamespace(photo=[SimpleNamespace(file_id="store-fid")]),
        SimpleNamespace(photo=[SimpleNamespace(file_id="store-fid")]),
    ]
    kwargs = _kwargs(media_type="photo", media_bytes=b"img", media_filename="a.jpg")
    first = await worker.send_to_customer(bot, _customer(), **kwargs)
    assert first == "store-fid"
    assert isinstance(bot.send_photo.await_args_list[0].args[1], BufferedInputFile)
    await worker.send_to_customer(bot, _customer(), **{**kwargs, "file_id": first})
    assert bot.send_photo.await_args_list[1].args[1] == "store-fid"


async def test_limiter_sliding_window_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("app.entrypoints.bot_worker.mailings.asyncio.sleep", sleep)
    redis = AsyncMock()
    script = AsyncMock(side_effect=[500, 0])
    redis.register_script = Mock(return_value=script)
    limiter = worker.MailingRateLimiter(redis, rate_per_second=20)
    await limiter.acquire(111)
    assert script.await_count == 2
    sleep.assert_awaited_once()
    assert all("ml:rate:111" in call.kwargs["keys"][0] for call in script.await_args_list)


async def test_heartbeat_after_each_retry_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    """W2: two sequential ~99s sleeps refresh the claim so it never expires mid-delivery."""
    sleep = AsyncMock()
    monkeypatch.setattr("app.entrypoints.bot_worker.mailings.asyncio.sleep", sleep)
    bot = AsyncMock()
    wait = worker.RETRY_AFTER_REQUEUE_THRESHOLD - 1  # just under the requeue threshold
    bot.send_message.side_effect = [
        TelegramRetryAfter(Mock(), "flood", wait),
        TelegramRetryAfter(Mock(), "flood", wait),
        Mock(),
    ]
    kwargs = _kwargs()
    await worker.send_to_customer(bot, _customer(), **kwargs)
    assert sleep.await_count == 2
    repo = kwargs["repo"]
    assert repo.heartbeat.await_count == 2
    for call in repo.heartbeat.await_args_list:
        assert call.args == (kwargs["mailing_id"], kwargs["owner"])
    assert repo.settle_delivery.await_args.args[1] == DELIVERY_STATUS_SENT


async def test_large_retry_after_raises_transient_without_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F1: a RetryAfter beyond the TTL margin defers via requeue, never sleeps."""
    sleep = AsyncMock()
    monkeypatch.setattr("app.entrypoints.bot_worker.mailings.asyncio.sleep", sleep)
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramRetryAfter(
        Mock(), "flood", worker.RETRY_AFTER_REQUEUE_THRESHOLD + 10
    )
    with pytest.raises(worker._RetryAfterTooLong):
        await worker.send_to_customer(bot, _customer(), **_kwargs())
    sleep.assert_not_awaited()


async def test_keyboard_link_only_and_invalid_catalog_skipped() -> None:
    """task-10: a non-UUID catalog target is skipped; link buttons are unchanged."""
    keyboard, skipped = await worker.mailing_keyboard(
        [
            {"label": "Shop", "button_type": "link", "target_value": "https://x"},
            {"label": "Cat", "button_type": "category", "target_value": "1"},
        ]
    )
    assert keyboard is not None
    assert skipped == 1
    assert len(keyboard.inline_keyboard) == 1
    assert keyboard.inline_keyboard[0][0].url == "https://x"


def _tombstone_mailing() -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        created_by=uuid4(),
        text="Привет",
        status="RUNNING",
        buttons_snapshot=[
            {
                "id": str(uuid4()),
                "label": "gone",
                "button_type": "link",
                "target_value": "https://gone",
                "dropped": True,
            },
            {"id": str(uuid4()), "label": "ok", "button_type": "link", "target_value": "https://x"},
        ],
    )


def _creator_session() -> AsyncMock:
    session = AsyncMock()
    session.execute.return_value = Mock(first=Mock(return_value=(4242, "ru")))
    return session


async def test_notify_creator_derives_dropped_buttons_from_the_snapshot() -> None:
    """TP-2: the 6th report argument is derived from the snapshot tombstones in one place."""
    report = AsyncMock()
    await worker._notify_creator(
        _creator_session(),
        cast(Any, _tombstone_mailing()),
        settings=Settings(_env_file=None),
        report_sender=report,
        skipped_buttons=2,
    )
    assert report.await_args is not None
    assert report.await_args.args[4:] == (2, 1)


async def test_fail_exhausted_report_carries_dropped_buttons(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TP-2: the FAILED branch (transient cap) reports the launch-time tombstones too."""
    owner = uuid4()
    mailing = _tombstone_mailing()
    mailing.claim_owner = owner
    repo = AsyncMock(spec=MailingRepository)
    repo.get.return_value = mailing
    repo.finish.return_value = ({"FAILED": 3}, True)
    monkeypatch.setattr(worker, "MailingRepository", lambda _s: repo)
    session = _creator_session()

    class _Ctx:
        async def __aenter__(self) -> Any:
            return session

        async def __aexit__(self, *_args: object) -> bool:
            return False

    report = AsyncMock()
    await worker._fail_exhausted(
        cast(Any, Mock(return_value=_Ctx())),
        mailing.id,
        settings=Settings(_env_file=None),
        report_sender=report,
        metrics=None,
        owner=owner,
    )
    assert mailing.status == "FAILED"
    assert report.await_args is not None
    assert report.await_args.args[4:] == (0, 1)
