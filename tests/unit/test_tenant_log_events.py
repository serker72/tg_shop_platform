"""Unit tests of the tenant log contract (tenant-log-streams W1): publisher gate and envelope,
log bot session factory, chat / thread id rules shared with the Master Bot dialogs."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

import app.shared_kernel.infrastructure.telegram_session as telegram_session
import app.shared_kernel.infrastructure.tenant_log_events as events
from app.core.config import Settings
from app.modules.iam.chat_ids import parse_chat_id, parse_thread_id
from app.shared_kernel.infrastructure.telegram_session import build_log_bot_session
from app.shared_kernel.infrastructure.tenant_log_events import (
    EVENT_STREAMS,
    TENANT_LOG_DLQ_QUEUE,
    TENANT_LOG_QUEUE,
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    build_envelope,
    stream_of,
    tenant_log_idempotency_key,
)

pytestmark = pytest.mark.req("R-III.7")

# --- publisher -------------------------------------------------------------------------


@pytest.fixture(name="session")
def session_fixture() -> AsyncSession:
    return cast(AsyncSession, object())


@pytest.fixture(name="append")
def append_fixture(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    mock = AsyncMock(return_value=1)
    monkeypatch.setattr(events, "append_outbox", mock)
    return mock


async def test_publish_without_enabled_channel_appends_nothing(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession, append: AsyncMock
) -> None:
    gate = AsyncMock(return_value=False)
    monkeypatch.setattr(events, "channel_enabled", gate)
    tenant_id = uuid4()

    ok = await TenantLogPublisher(object()).publish(
        session,
        tenant_id=tenant_id,
        stream=LogStream.CLIENTS,
        event_type=TenantLogEventType.PURCHASE,
        payload={"order_id": "o-1"},
        idempotency_key="purchase:o-1",
    )

    assert ok is False
    gate.assert_awaited_once_with(session, tenant_id, LogStream.CLIENTS)
    append.assert_not_called()


async def test_publish_appends_envelope_to_tenant_logs(
    monkeypatch: pytest.MonkeyPatch, session: AsyncSession, append: AsyncMock
) -> None:
    gate = AsyncMock(return_value=True)
    monkeypatch.setattr(events, "channel_enabled", gate)
    occurred = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
    publisher = TenantLogPublisher(object(), clock=lambda: occurred)
    tenant_id = uuid4()
    payload = {"product_id": "p-1", "media_keys": ["catalog/items/a/1.jpg"]}

    ok = await publisher.publish(
        session,
        tenant_id=tenant_id,
        stream="stock",
        event_type=TenantLogEventType.STOCK_UPLOAD,
        payload=payload,
        idempotency_key="stock_upload:p-1",
    )

    assert ok is True
    gate.assert_awaited_once_with(session, tenant_id, LogStream.STOCK)
    append.assert_awaited_once()
    call = append.await_args
    assert call is not None
    assert call.args[1] is session
    kwargs = call.kwargs
    assert kwargs["queue"] == TENANT_LOG_QUEUE
    assert kwargs["idempotency_key"] == "stock_upload:p-1"
    assert kwargs["payload"] == {
        "v": 1,
        "tenant_id": str(tenant_id),
        "stream": "stock",
        "type": "stock_upload",
        "occurred_at": "2026-12-30T12:00:00+00:00",
        "payload": payload,
    }
    assert kwargs["headers"]["content-type"] == "application/json"
    assert kwargs["headers"]["x-event-type"] == "stock_upload"


@pytest.mark.parametrize("stream", ["", "other", "CLIENTS"])
async def test_publish_rejects_unknown_stream(stream: str, append: AsyncMock) -> None:
    with pytest.raises(ValueError, match="stream"):
        await TenantLogPublisher(object()).publish(
            cast(AsyncSession, object()),
            tenant_id=uuid4(),
            stream=stream,
            event_type=TenantLogEventType.PURCHASE,
            payload={},
            idempotency_key="k",
        )
    append.assert_not_called()


async def test_publish_rejects_unknown_event_type(append: AsyncMock) -> None:
    with pytest.raises(ValueError, match="event type"):
        await TenantLogPublisher(object()).publish(
            cast(AsyncSession, object()),
            tenant_id=uuid4(),
            stream=LogStream.CLIENTS,
            event_type="refund",
            payload={},
            idempotency_key="k",
        )
    append.assert_not_called()


async def test_publish_rejects_event_type_of_another_stream(append: AsyncMock) -> None:
    with pytest.raises(ValueError, match="belongs to the stream"):
        await TenantLogPublisher(object()).publish(
            cast(AsyncSession, object()),
            tenant_id=uuid4(),
            stream=LogStream.OPS,
            event_type=TenantLogEventType.PURCHASE,
            payload={},
            idempotency_key="k",
        )
    append.assert_not_called()


def test_contract_constants_and_routing() -> None:
    assert TENANT_LOG_QUEUE == "tenant.logs"
    assert TENANT_LOG_DLQ_QUEUE == "tenant.logs.dlq"
    assert set(EVENT_STREAMS) == set(TenantLogEventType)
    assert {stream_of("purchase"), stream_of("topup")} == {LogStream.CLIENTS}
    # task-01c: uploads / approvals / pins go to the 4th stream, catalog keeps catalog_change only
    assert stream_of("catalog_change") is LogStream.CATALOG
    assert {stream_of("stock_upload"), stream_of("stock_item_change")} == {LogStream.STOCK}
    assert stream_of("mailing_finished") is LogStream.OPS
    assert stream_of("balance_adjustment") is LogStream.OPS
    # task-01c: the 4th stream (uploads + approvals / rejects / pins)
    assert [member.value for member in LogStream] == ["clients", "catalog", "ops", "stock"]


def test_idempotency_key_and_envelope() -> None:
    assert tenant_log_idempotency_key("topup", "abc") == "topup:abc"
    occurred = datetime(2026, 12, 30, 15, 0, tzinfo=UTC)
    envelope = build_envelope(
        tenant_id="00000000-0000-0000-0000-000000000001",  # type: ignore[arg-type]
        stream=LogStream.OPS,
        event_type=TenantLogEventType.SETTINGS_CHANGE,
        payload={"changes": {"is_store_open": True}},
        occurred_at=occurred,
    )
    assert envelope == {
        "v": 1,
        "tenant_id": "00000000-0000-0000-0000-000000000001",
        "stream": "ops",
        "type": "settings_change",
        "occurred_at": "2026-12-30T15:00:00+00:00",
        "payload": {"changes": {"is_store_open": True}},
    }
    with pytest.raises(ValueError, match="timezone-aware"):
        build_envelope(
            tenant_id="00000000-0000-0000-0000-000000000001",  # type: ignore[arg-type]
            stream=LogStream.OPS,
            event_type=TenantLogEventType.SETTINGS_CHANGE,
            payload={},
            occurred_at=datetime(2026, 12, 30, 15, 0),
        )


# --- log bot session factory ------------------------------------------------------------


class _FakeBot:
    instances: list[_FakeBot] = []

    def __init__(self, token: str, session: Any = None) -> None:
        self.token = token
        self.session = session
        self.get_me = AsyncMock(return_value=SimpleNamespace(id=42))
        _FakeBot.instances.append(self)


@pytest.fixture(name="fake_bot")
def fake_bot_fixture(monkeypatch: pytest.MonkeyPatch) -> type[_FakeBot]:
    _FakeBot.instances = []
    monkeypatch.setattr(telegram_session, "Bot", _FakeBot)
    return _FakeBot


def _settings(**telegram: str) -> Settings:
    return Settings(_env_file=None, telegram=telegram)


def _capture(sessions: list[str | None]) -> Callable[[str | None], str]:
    """``build_bot_session`` stand-in: records the proxy URL, returns a fake session."""

    def build(url: str | None) -> str:
        sessions.append(url)
        return "session"

    return build


async def test_log_bot_session_is_none_without_token(
    fake_bot: type[_FakeBot], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LOG_BOT_TOKEN", raising=False)

    assert await build_log_bot_session(_settings()) is None
    assert fake_bot.instances == []


async def test_log_bot_session_logs_in_with_master_bot_proxy(
    fake_bot: type[_FakeBot], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions: list[str | None] = []
    monkeypatch.setattr(telegram_session, "build_bot_session", _capture(sessions))
    settings = Settings(
        _env_file=None,
        telegram={"log_bot_token": "123456789:TEST-log-bot"},
        proxy={"master_bot_use_proxy": True, "master_bot_proxy_url": "socks5://127.0.0.1:1080"},
    )

    bot = await build_log_bot_session(settings)

    assert isinstance(bot, _FakeBot)
    assert bot.token == "123456789:TEST-log-bot"
    assert bot.get_me.await_count == 1
    assert sessions == ["socks5://127.0.0.1:1080"]


async def test_log_bot_session_is_direct_without_master_proxy(
    fake_bot: type[_FakeBot], monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions: list[str | None] = []
    monkeypatch.setattr(telegram_session, "build_bot_session", _capture(sessions))

    bot = await build_log_bot_session(_settings(log_bot_token="123456789:TEST-log-bot"))

    assert isinstance(bot, _FakeBot)
    assert sessions == [None]


async def test_log_bot_session_closes_session_when_login_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created: list[_FakeBot] = []

    class _FailingBot(_FakeBot):
        def __init__(self, token: str, session: Any = None) -> None:
            super().__init__(token, session)
            self.session = SimpleNamespace(close=AsyncMock())
            self.get_me = AsyncMock(side_effect=RuntimeError("login failed"))
            created.append(self)

    monkeypatch.setattr(telegram_session, "Bot", _FailingBot)
    monkeypatch.setattr(telegram_session, "build_bot_session", lambda url: None)

    with pytest.raises(RuntimeError, match="login failed"):
        await build_log_bot_session(_settings(log_bot_token="123456789:TEST-log-bot"))
    created[0].session.close.assert_awaited_once()


# --- chat / thread id rules (service and dialogs share them) ----------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("-1001234567890", -1001234567890),
        (" 42 ", 42),
        ("-", None),
        ("9223372036854775807", 2**63 - 1),
    ],
)
def test_parse_chat_id(text: str, expected: int | None) -> None:
    assert parse_chat_id(text) == expected


@pytest.mark.parametrize("text", ["0", "abc", "-0", "12345678901234567890", "1e5", ""])
def test_parse_chat_id_rejects(text: str) -> None:
    with pytest.raises(ValueError):
        parse_chat_id(text)


@pytest.mark.parametrize(("text", "expected"), [("-", None), ("7", 7), (" 12 ", 12)])
def test_parse_thread_id(text: str, expected: int | None) -> None:
    assert parse_thread_id(text) == expected


@pytest.mark.parametrize("text", ["0", "-5", "x", "9223372036854775808", ""])
def test_parse_thread_id_rejects(text: str) -> None:
    with pytest.raises(ValueError):
        parse_thread_id(text)
