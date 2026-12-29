"""Unit tests of the ``tenant.logs`` consumer (tenant-log-streams W3): envelope parsing, rendering,
split / caption policy, the token-aware limiter, RetryAfter wait, bounded requeue / dead-letter,
error classification, chat isolation and the FastStream DI wiring (fakes only)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import BufferedInputFile, InputMediaPhoto, InputMediaVideo
from faststream import AckPolicy
from faststream.exceptions import RejectMessage
from faststream.rabbit import RabbitBroker, TestRabbitBroker
from pydantic import SecretStr
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError
from structlog.testing import capture_logs

from app.entrypoints.bot_worker import tenant_logs as consumer
from app.entrypoints.bot_worker.rate_limit import MailingRateLimiter, SlidingWindowRateLimiter
from app.shared_kernel.domain.storage import StorageObjectNotFoundError
from app.shared_kernel.infrastructure.tenant_log_events import (
    TENANT_LOG_QUEUE,
    LogStream,
    TenantLogEventType,
    build_envelope,
)
from app.shared_kernel.presentation.telegram_text import TEXT_MAX_CHARS, split_text, utf16_len

pytestmark = pytest.mark.req("R-III.7")

TENANT = UUID("11111111-1111-1111-1111-111111111111")
OTHER_TENANT = UUID("22222222-2222-2222-2222-222222222222")
OCCURRED = datetime(2026, 12, 30, 2, 0, tzinfo=UTC)
PURCHASE: dict[str, Any] = {
    "order_id": "o-1",
    "customer_id": "c-1",
    "customer_display": "@alice",
    "product_id": "p-1",
    "product_title": "Ключ",
    "quantity": 2,
    "amount": "5.00",
    "currency": "USD",
    "balance_after": "15.00",
    "purchase_number": 3,
}
_UNSET: Any = object()
_MASTER_TOKEN = "master-token"


class _SessionCtx:
    def __init__(self, session: Any) -> None:
        self._session = session

    async def __aenter__(self) -> Any:
        return self._session

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _FakeBroker:
    def __init__(self) -> None:
        self.subscriptions: list[tuple[Any, dict[str, Any], Any]] = []
        self.published: list[dict[str, Any]] = []

    def subscriber(self, queue: Any, **options: Any) -> Any:
        def register(handler: Any) -> Any:
            self.subscriptions.append((queue, options, handler))
            return handler

        return register

    async def publish(
        self, body: Any, *, queue: str, headers: dict[str, Any], persist: bool
    ) -> None:
        self.published.append(
            {"body": body, "queue": queue, "headers": headers, "persist": persist}
        )


def _redis(*delays: int) -> AsyncMock:
    """Fake redis of the limiter (pattern of test_mailings_consumer): scripted ``delays``."""
    redis = AsyncMock()
    script = AsyncMock(side_effect=list(delays)) if delays else AsyncMock(return_value=0)
    redis.register_script = Mock(return_value=script)
    redis.script = script
    return redis


def _settings(master_token: str | None = _MASTER_TOKEN) -> Any:
    return SimpleNamespace(
        telegram=SimpleNamespace(
            master_bot_token=SecretStr(master_token) if master_token else None, log_bot_token=None
        ),
        proxy=SimpleNamespace(master_bot_use_proxy=False, master_bot_proxy_url=None),
    )


def _message(attempt: int | None = None) -> Any:
    headers: dict[str, Any] = {"traceparent": "00-abc-def-01"}
    if attempt is not None:
        headers[consumer.ATTEMPT_HEADER] = str(attempt)
    return SimpleNamespace(headers=headers)


def _channel(chat_id: int = -1001, thread_id: int | None = 7) -> Any:
    return SimpleNamespace(chat_id=chat_id, message_thread_id=thread_id)


def _envelope(
    event: TenantLogEventType = TenantLogEventType.PURCHASE,
    stream: LogStream = LogStream.CLIENTS,
    payload: dict[str, Any] | None = None,
    tenant: UUID = TENANT,
) -> dict[str, Any]:
    return build_envelope(
        tenant_id=tenant,
        stream=stream,
        event_type=event,
        payload=payload if payload is not None else PURCHASE,
        occurred_at=OCCURRED,
    )


def _register(
    monkeypatch: pytest.MonkeyPatch,
    *,
    bot: Any = _UNSET,
    settings: Any = None,
    storage: Any = None,
) -> Any:
    """The production ``register_tenant_log_consumer`` over fakes (DB lookups substituted)."""
    fake_bot = AsyncMock() if bot is _UNSET or bot is None else bot
    session = AsyncMock()
    session.scalar.return_value = "Logs shop"
    channels: dict[UUID, Any] = {}

    async def enabled(session: Any, tenant_id: UUID, stream: LogStream) -> Any:
        return channels.get(tenant_id)

    async def context(session: Any, tenant_id: UUID) -> tuple[str, str]:
        return "ru", "Europe/Moscow"

    async def factory(settings: Any) -> Any:
        return fake_bot if bot is not None else None

    monkeypatch.setattr(consumer, "_enabled_channel", enabled)
    monkeypatch.setattr(consumer, "_render_context", context)
    broker = _FakeBroker()
    registered = consumer.register_tenant_log_consumer(
        broker,  # type: ignore[arg-type]
        session_factory=lambda: _SessionCtx(session),  # type: ignore[arg-type]
        storage=storage if storage is not None else AsyncMock(),
        redis=_redis(),
        settings=settings if settings is not None else _settings(),
        bot_factory=factory,
    )
    return SimpleNamespace(
        handle=registered.handle,
        aclose=registered.aclose,
        broker=broker,
        bot=fake_bot,
        channels=channels,
        session=session,
    )


def _texts(translation: Any = None) -> Any:
    import gettext

    return (translation or gettext.NullTranslations()).gettext


# --- wiring / envelope --------------------------------------------------------------------


def test_subscriber_declares_production_queue_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _register(monkeypatch)
    queue, options, handler = h.broker.subscriptions[0]
    assert queue.name == TENANT_LOG_QUEUE
    assert queue.durable is True
    for key, value in consumer.TENANT_LOG_QUEUE_ARGUMENTS.items():
        assert queue.arguments[key] == value
    assert options["ack_policy"] == AckPolicy.REJECT_ON_ERROR
    assert options["channel"].prefetch_count == consumer.TENANT_LOG_PREFETCH  # B1 (OOM)
    assert handler is h.handle


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"v": 2},
        "not-a-dict",
        {**_envelope(), "type": "unknown_event"},
        {**_envelope(), "stream": "ops"},
        {**_envelope(), "payload": "flat"},
        {**_envelope(), "occurred_at": "yesterday"},
    ],
)
async def test_invalid_envelope_is_dead_lettered(
    monkeypatch: pytest.MonkeyPatch, body: Any
) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    with capture_logs() as logs, pytest.raises(RejectMessage) as rejected:
        await h.handle(body, _message())
    assert rejected.value.extra_options == {"requeue": False}
    assert [e["event"] for e in logs] == ["tenant_log_dead_letter"]
    h.bot.send_message.assert_not_awaited()


def test_parse_envelope_accepts_naive_timestamp_as_utc() -> None:
    envelope = consumer.parse_envelope({**_envelope(), "occurred_at": "2026-12-30T02:00:00"})
    assert envelope.occurred_at == OCCURRED
    assert envelope.tenant_id == TENANT
    assert envelope.stream is LogStream.CLIENTS
    assert envelope.event_type is TenantLogEventType.PURCHASE


# --- skips ---------------------------------------------------------------------------------


async def test_disabled_channel_is_acked_without_send(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _register(monkeypatch)
    with capture_logs() as logs:
        await h.handle(_envelope(), _message())
    skipped = [e for e in logs if e["event"] == "tenant_log_skipped_disabled"]
    assert skipped
    # R33 (task-06): info, not debug - a debug event never passes the INFO root level.
    assert all(e["log_level"] == "info" for e in skipped)
    h.bot.send_message.assert_not_awaited()


async def test_empty_token_is_acked_with_hourly_warning(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _register(monkeypatch, bot=None)
    h.channels[TENANT] = _channel()
    with capture_logs() as logs:
        await h.handle(_envelope(), _message())
        await h.handle(_envelope(), _message())
    warnings = [e for e in logs if e["event"] == "tenant_log_skipped_no_token"]
    assert len(warnings) == 1
    assert h.broker.published == []
    assert not h.bot.send_message.called


# --- rendering -----------------------------------------------------------------------------


async def test_purchase_is_rendered_in_tenant_timezone_and_sent_to_topic(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    with capture_logs() as logs:
        await h.handle(_envelope(), _message())
    args, kwargs = h.bot.send_message.await_args
    assert args[0] == -1001
    assert kwargs == {"message_thread_id": 7, "parse_mode": "HTML"}
    text = args[1]
    for expected in (
        "Покупка #3",
        "@alice",
        "Ключ",
        "2",
        "5.00 USD",
        "15.00 USD",
        "2026-12-30 05:00:00",
    ):
        assert expected in text
    sent = [e for e in logs if e["event"] == "tenant_log_sent"]
    assert len(sent) == 1 and sent[0]["chat_id"] == -1001 and sent[0]["parts"] == 1
    assert "payload" not in sent[0]


@pytest.mark.parametrize(
    ("event", "stream", "payload", "expected"),
    [
        (
            TenantLogEventType.TOPUP,
            LogStream.CLIENTS,
            {
                "provider": "btcpay",
                "customer_display": "Bob",
                "amount": "10.00",
                "currency": "USD",
                "balance_after": "25.00",
                "txid": "abc123",
            },
            ["btcpay", "Bob", "10.00 USD", "25.00 USD", "abc123"],
        ),
        (
            TenantLogEventType.TOPUP,
            LogStream.CLIENTS,
            {"provider": "binance", "customer_display": "Bob", "amount": "1.00", "currency": "USD"},
            ["binance", "1.00 USD"],
        ),
        (
            TenantLogEventType.BALANCE_ADJUSTMENT,
            LogStream.OPS,
            {
                "customer_display": "@bob",
                "amount": "-3.50",
                "currency": "USD",
                "reason": "refund",
                "new_balance": "11.50",
            },
            ["@bob", "-3.50 USD", "refund", "11.50 USD"],
        ),
        (
            TenantLogEventType.SETTINGS_CHANGE,
            LogStream.OPS,
            {
                "changes": {
                    "is_store_open": {"before": True, "after": False},
                    "currency": {"before": "RUB", "after": "USD"},
                },
                "actor_display": "@admin",
            },
            ["Магазин открыт: да → нет", "Валюта: RUB → USD", "@admin"],
        ),
        (
            TenantLogEventType.ROLE_CHANGE,
            LogStream.OPS,
            {
                "action": "set_permissions",
                "entity_type": "role",
                "entity_title": "Модератор",
                "details": {"granted": ["catalog.view"], "revoked": []},
                "actor_display": "@admin",
            },
            ["Модератор", "catalog.view", "Выданы", "Отозваны"],
        ),
        (
            TenantLogEventType.STAFF_CHANGE,
            LogStream.OPS,
            {
                "action": "add",
                "staff_display": "@staff",
                "details": {"is_active": True},
                "actor_display": "@admin",
            },
            ["@staff", "Активен: да"],
        ),
        (
            TenantLogEventType.CATALOG_CHANGE,
            LogStream.CATALOG,
            {
                "action": "bulk_set_active",
                "entity_type": "product",
                "entity_title": "Ключ",
                "details": {"count": 4, "entity_ids": ["a", "b"], "is_active": False},
                "actor_display": "@admin",
            },
            ["Позиция: Ключ", "Затронуто: 4", "Активен: нет"],
        ),
        (
            TenantLogEventType.CATALOG_CHANGE,
            LogStream.CATALOG,
            {
                "action": "create",
                "entity_type": "category",
                "entity_title": "Игры",
                "details": {"name": "Игры"},
            },
            ["Категория: Игры", "Название: Игры"],
        ),
        (
            # BF1 (4): a placement sort change and its detail label
            TenantLogEventType.CATALOG_CHANGE,
            LogStream.CATALOG,
            {
                "action": "set_sort_order",
                "entity_type": "product_placement",
                "entity_title": "Ключ",
                "details": {"prices": {"rub": "1.00"}, "sort_order": 5},
                "actor_display": "@admin",
            },
            ["изменение порядка размещения", "Размещение позиции: Ключ", "Порядок: 5"],
        ),
        (
            TenantLogEventType.STOCK_UPLOAD,
            LogStream.STOCK,
            {
                "product_title": "Ключ",
                "items_count": 1,
                "media_keys": ["k1", "k2"],
                "actor_display": "@staff",
            },
            ["Ключ", "Товаров: 1", "Медиа: 2"],
        ),
        (
            TenantLogEventType.STOCK_ITEM_CHANGE,
            LogStream.STOCK,
            {
                "action": "reject",
                "item_id": "i",
                "product_title": "Ключ",
                "details": {"rejected": True},
                "actor_display": "@staff",
            },
            ["Ключ", "Отклонено: да"],
        ),
        (
            TenantLogEventType.MAILING_STARTED,
            LogStream.OPS,
            {"mailing_id": "m", "title": "Акция", "audience_count": 10},
            ["Акция", "10"],
        ),
        (
            TenantLogEventType.MAILING_FINISHED,
            LogStream.OPS,
            {
                "mailing_id": "m",
                "title": "Акция",
                "sent": 8,
                "failed": 1,
                "blocked": 1,
                "status": "COMPLETED",
            },
            ["завершена", "Акция", "8", "1"],
        ),
        (
            TenantLogEventType.MAILING_FINISHED,
            LogStream.OPS,
            {
                "mailing_id": "m",
                "title": "Акция",
                "sent": 0,
                "failed": 5,
                "blocked": 0,
                "status": "FAILED",
            },
            ["провалена"],
        ),
    ],
)
def test_render_all_event_types(
    event: TenantLogEventType, stream: LogStream, payload: dict[str, Any], expected: list[str]
) -> None:
    text = consumer.render_event(
        event, payload, gettext=_texts(), occurred_at=OCCURRED, timezone_id="Europe/Moscow"
    )
    for fragment in expected:
        assert fragment in text
    assert text.endswith("2026-12-30 05:00:00 MSK")
    assert utf16_len(text) <= TEXT_MAX_CHARS


def test_catalog_bulk_skips_entity_ids_and_unknown_detail_key_keeps_name() -> None:
    text = consumer.render_event(
        TenantLogEventType.CATALOG_CHANGE,
        {
            "action": "bulk_set_prices",
            "entity_type": "product",
            "details": {"count": 3, "entity_ids": ["x"], "custom": 7},
        },
        gettext=_texts(),
        occurred_at=OCCURRED,
        timezone_id="UTC",
    )
    assert "entity_ids" not in text and '"x"' not in text
    assert "custom: 7" in text


# --- split / caption policy ---------------------------------------------------------------


def test_split_text_hard_limit_without_whitespace() -> None:
    parts = split_text("a" * 5000)
    assert [len(p) for p in parts] == [4096, 904]
    assert "".join(parts) == "a" * 5000


def test_split_text_prefers_paragraphs_and_keeps_content() -> None:
    paragraphs = [f"Абзац {i} " + "x" * 90 for i in range(120)]
    text = "\n\n".join(paragraphs)
    parts = split_text(text)
    assert len(parts) > 1
    assert all(utf16_len(p) <= 4096 for p in parts)
    assert "".join(parts).replace("\n", "") == text.replace("\n", "")
    assert all(part.startswith("Абзац") for part in parts)


def test_split_text_never_breaks_surrogate_pair() -> None:
    text = "😀" * 3000
    parts = split_text(text)
    assert [utf16_len(p) for p in parts] == [4096, 1904]
    assert "".join(parts) == text


def test_split_text_lines_words_and_empty() -> None:
    assert split_text("") == []
    assert split_text("short") == ["short"]
    words = " ".join(["w" * 50] * 200)
    parts = split_text(words, limit=1000)
    assert all(utf16_len(p) <= 1000 for p in parts)
    assert "".join(parts).replace(" ", "") == words.replace(" ", "")
    lines = "\n".join(["l" * 40] * 50)
    parts = split_text(lines, limit=512)
    assert "".join(parts).replace("\n", "") == lines.replace("\n", "")
    with pytest.raises(ValueError):
        split_text("x", limit=0)


def test_build_plan_caption_policy() -> None:
    media = [consumer.Media("photo", BufferedInputFile(b"x", filename="a.jpg"))]
    short = consumer.build_plan("короткий текст", media)
    assert short.caption == "короткий текст" and short.texts == []
    long_text = "строка\n" * 300
    plan = consumer.build_plan(long_text, media)
    assert plan.caption is None
    assert len(plan.texts) >= 1
    # Content is preserved across the parts (newlines may be dropped only at part boundaries)
    # and every part fits ONE Telegram text message (UTF-16 units).
    assert "".join(plan.texts).replace("\n", "") == "строка" * 300
    assert all(utf16_len(part) <= TEXT_MAX_CHARS for part in plan.texts)
    assert plan.media is media
    no_media = consumer.build_plan("текст", [])
    assert no_media.texts == ["текст"] and no_media.caption is None


def test_build_plan_caption_limit_is_utf16_units() -> None:
    media = [consumer.Media("photo", BufferedInputFile(b"x", filename="a.jpg"))]
    assert consumer.build_plan("😀" * 512, media).caption is not None  # 1024 units
    assert consumer.build_plan("😀" * 513, media).caption is None  # 1026 units -> text + media


# --- limiter ------------------------------------------------------------------------------


async def test_limiter_charges_album_tokens_and_clips_to_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("app.entrypoints.bot_worker.rate_limit.asyncio.sleep", sleep)
    redis = _redis(500, 0, 0)
    limiter = SlidingWindowRateLimiter(redis, 15, window_seconds=60.0, key_prefix="log:rate")
    await limiter.acquire(-1001234, tokens=3)
    first, second = redis.script.await_args_list
    assert first.kwargs["keys"] == ["log:rate:-1001234"]
    assert first.kwargs["args"][:4] == [first.kwargs["args"][0], 60.0, 15, 3]
    assert len(first.kwargs["args"]) == 4 + 3  # one ZADD member per token
    assert second.kwargs["args"][3] == 3
    sleep.assert_awaited_once()
    assert 0 < sleep.await_args_list[0].args[0] <= 60.5
    await limiter.acquire(5, tokens=40)  # above the limit -> clipped
    assert redis.script.await_args_list[-1].kwargs["args"][3] == 15
    assert len(redis.script.await_args_list[-1].kwargs["args"]) == 4 + 15


def test_mailing_limiter_keeps_key_and_single_token() -> None:
    redis = _redis()
    limiter = MailingRateLimiter(redis, rate_per_second=20)
    assert isinstance(limiter, SlidingWindowRateLimiter)


async def test_mailing_limiter_behaviour_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("app.entrypoints.bot_worker.rate_limit.asyncio.sleep", sleep)
    redis = _redis(500, 0)
    limiter = MailingRateLimiter(redis, rate_per_second=20)
    await limiter.acquire(111)
    assert redis.script.await_count == 2
    sleep.assert_awaited_once()
    for call in redis.script.await_args_list:
        assert call.kwargs["keys"] == ["ml:rate:111"]
        assert len(call.kwargs["args"]) == 5 and call.kwargs["args"][3] == 1
        assert call.kwargs["args"][1] == 1.0 and call.kwargs["args"][2] == 20


# --- RetryAfter / transient ----------------------------------------------------------------


async def test_retry_after_waits_retry_after_plus_one_then_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    h.bot.send_message.side_effect = [TelegramRetryAfter(Mock(), "flood", 5), Mock()]
    with capture_logs() as logs:
        await h.handle(_envelope(), _message())
    assert sleeps == [6.0]
    assert h.bot.send_message.await_count == 2
    assert [e["event"] for e in logs if e["event"] == "tenant_log_retry_after_wait"] == [
        "tenant_log_retry_after_wait"
    ]
    assert h.broker.published == []


async def test_retry_after_exhausted_requeues_with_attempt_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    h.bot.send_message.side_effect = TelegramRetryAfter(Mock(), "flood", 899)
    body = _envelope()
    with capture_logs() as logs:
        await h.handle(body, _message())
    assert sleeps == [120.0, 2.0]  # the RetryAfter wait, then the transient backoff (B2)
    assert h.broker.published == [
        {
            "body": body,
            "queue": TENANT_LOG_QUEUE,
            "headers": {"traceparent": "00-abc-def-01", consumer.ATTEMPT_HEADER: "1"},
            "persist": True,
        }
    ]
    assert any(e["event"] == "tenant_log_requeue_transient" for e in logs)


async def test_network_error_requeues_with_incremented_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    h.bot.send_message.side_effect = TelegramNetworkError(Mock(), "connection reset")
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())  # B2 backoff
    with capture_logs() as logs:
        await h.handle(_envelope(), _message(attempt=1))
    assert h.broker.published[0]["headers"][consumer.ATTEMPT_HEADER] == "2"
    assert h.broker.published[0]["persist"] is True
    assert [e["next_attempt"] for e in logs if e["event"] == "tenant_log_requeue_transient"] == [2]


async def test_transient_attempts_capped_at_three_then_dead_letter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    h.bot.send_message.side_effect = TelegramNetworkError(Mock(), "connection reset")
    with capture_logs() as logs, pytest.raises(RejectMessage) as rejected:
        await h.handle(_envelope(), _message(attempt=2))
    assert rejected.value.extra_options == {"requeue": False}
    assert h.broker.published == []
    assert any(
        e["event"] == "tenant_log_dead_letter" and e["reason"] == "transient_exhausted"
        for e in logs
    )


async def test_failed_requeue_publish_falls_back_to_plain_nack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    h.bot.send_message.side_effect = TelegramNetworkError(Mock(), "connection reset")

    async def broken_publish(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("rabbit down")

    h.broker.publish = broken_publish
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())  # B2 backoff
    from faststream.exceptions import NackMessage

    with pytest.raises(NackMessage) as nacked:
        await h.handle(_envelope(), _message())
    assert nacked.value.extra_options == {"requeue": True}


# --- permanent errors -----------------------------------------------------------------------


async def test_forbidden_disables_channel_and_notifies_admins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    h.bot.send_message.side_effect = TelegramForbiddenError(
        Mock(), "Forbidden: bot was blocked by the user"
    )
    disabled: list[tuple[Any, str, str]] = []

    class _Service:
        def __init__(self, session: Any) -> None:
            pass

        async def disable_by_system(self, tenant_id: UUID, stream: str, reason: str) -> object:
            disabled.append((tenant_id, stream, reason))
            return object()

    async def holders(session: Any, permissions: Any) -> list[int]:
        return [111, 222]

    master = AsyncMock()
    monkeypatch.setattr(consumer, "TenantLogChannelService", _Service)
    monkeypatch.setattr(consumer, "_manage_holders", holders)
    monkeypatch.setattr(consumer, "Bot", lambda token, session=None: master)
    monkeypatch.setattr(consumer, "build_bot_session", lambda url: object())
    with capture_logs() as logs:
        await h.handle(_envelope(), _message())
    assert len(disabled) == 1
    assert disabled[0][0] == TENANT and disabled[0][1] == "clients"
    assert "bot was blocked by the user" in disabled[0][2]
    assert [c.args[0] for c in master.send_message.await_args_list] == [111, 222]
    text = master.send_message.await_args_list[0].args[1]
    for expected in ("Клиенты", "Logs shop", "Лог-каналы", "bot was blocked by the user"):
        assert expected in text
    master.session.close.assert_awaited_once()
    events = [e for e in logs if e["event"] == "tenant_log_channel_disabled"]
    assert len(events) == 1 and events[0]["changed"] is True and events[0]["holders"] == 2
    assert h.broker.published == []


@pytest.mark.parametrize(
    "description", ["Bad Request: chat not found", "Bad Request: message thread not found"]
)
async def test_lost_chat_or_topic_is_permanent(
    monkeypatch: pytest.MonkeyPatch, description: str
) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    h.bot.send_message.side_effect = TelegramBadRequest(Mock(), description)
    disabled: list[str] = []

    class _Service:
        def __init__(self, session: Any) -> None:
            pass

        async def disable_by_system(self, tenant_id: UUID, stream: str, reason: str) -> None:
            disabled.append(reason)
            return None

    monkeypatch.setattr(consumer, "TenantLogChannelService", _Service)
    with capture_logs() as logs:
        await h.handle(_envelope(), _message())
    assert disabled and description in disabled[0]
    assert any(e["event"] == "tenant_log_channel_disabled" for e in logs)
    assert h.broker.published == []


async def test_other_bad_request_is_dead_lettered_without_disable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    h.bot.send_message.side_effect = TelegramBadRequest(
        Mock(), "Bad Request: file must be non-empty"
    )

    class _Service:
        def __init__(self, session: Any) -> None:
            raise AssertionError("the channel must not be disabled")

    monkeypatch.setattr(consumer, "TenantLogChannelService", _Service)
    with capture_logs() as logs, pytest.raises(RejectMessage) as rejected:
        await h.handle(_envelope(), _message())
    assert rejected.value.extra_options == {"requeue": False}
    assert any(
        e["event"] == "tenant_log_dead_letter" and e["reason"] == "telegram_api_error" for e in logs
    )


async def test_no_holders_or_master_token_logs_warning_only() -> None:
    with capture_logs() as logs:
        await consumer._notify_admins(
            [],
            stream=LogStream.CLIENTS,
            shop="S",
            reason="r",
            gettext=_texts(),
            settings=_settings(),
        )
        await consumer._notify_admins(
            [1],
            stream=LogStream.CLIENTS,
            shop="S",
            reason="r",
            gettext=_texts(),
            settings=_settings(None),
        )
    assert [e["reason"] for e in logs if e["event"] == "tenant_log_admin_notify_failed"] == [
        "no_holders",
        "master_bot_token_unset",
    ]


# --- isolation / media ----------------------------------------------------------------------


async def test_slow_chat_does_not_block_another_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel(-1001, None)
    h.channels[OTHER_TENANT] = _channel(-2002, None)
    calls: list[int] = []

    async def send_message(chat_id: int, text: str, **kwargs: Any) -> None:
        calls.append(chat_id)
        if chat_id == -1001 and calls.count(-1001) == 1:
            raise TelegramRetryAfter(Mock(), "flood", 5)

    h.bot.send_message.side_effect = send_message
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds: float) -> None:
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await asyncio.gather(
        h.handle(_envelope(), _message()), h.handle(_envelope(tenant=OTHER_TENANT), _message())
    )
    assert calls == [-1001, -2002, -1001]


async def test_stock_upload_album_with_caption_and_thread_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = AsyncMock()

    async def get(key: str) -> bytes:
        return b"img:" + key.encode()

    storage.get.side_effect = get
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT] = _channel()
    payload = {
        "product_title": "Ключ",
        "items_count": 1,
        "media_keys": ["catalog/items/t/0.jpg", "catalog/items/t/1.mp4", "catalog/items/t/2.png"],
        "actor_display": "@staff",
    }
    await h.handle(_envelope(TenantLogEventType.STOCK_UPLOAD, LogStream.STOCK, payload), _message())
    args, kwargs = h.bot.send_media_group.await_args
    # parse_mode lives on every InputMedia* of the group (task-01c Stage E, HTML text)
    assert args[0] == -1001 and kwargs == {"message_thread_id": 7}
    inputs = args[1]
    assert all(getattr(item, "parse_mode", None) == "HTML" for item in inputs)
    assert [type(i) for i in inputs] == [InputMediaPhoto, InputMediaVideo, InputMediaPhoto]
    assert inputs[0].caption is not None and inputs[0].caption.startswith("📥 Загрузка стока")
    assert "📎 Медиа: 3" in inputs[0].caption and inputs[1].caption is None
    assert isinstance(inputs[0].media, BufferedInputFile)
    assert storage.get.await_count == 3
    h.bot.send_message.assert_not_awaited()


async def test_stock_upload_media_is_capped_at_ten(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = AsyncMock()
    storage.get.return_value = b"x"
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT] = _channel(-1001, None)
    payload = {
        "product_title": "Ключ",
        "items_count": 1,
        "media_keys": [f"k/{i}.jpg" for i in range(12)],
    }
    await h.handle(_envelope(TenantLogEventType.STOCK_UPLOAD, LogStream.STOCK, payload), _message())
    assert storage.get.await_count == 10
    assert len(h.bot.send_media_group.await_args_list[0].args[1]) == 10
    assert h.bot.send_media_group.await_args_list[0].kwargs == {"message_thread_id": None}


async def test_long_text_goes_in_parts_before_single_photo_without_caption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = AsyncMock()
    storage.get.return_value = b"x"
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT] = _channel()
    payload = {"product_title": "Ключ " * 1000, "items_count": 1, "media_keys": ["k/a.jpg"]}
    await h.handle(_envelope(TenantLogEventType.STOCK_UPLOAD, LogStream.STOCK, payload), _message())
    parts = [c.args[1] for c in h.bot.send_message.await_args_list]
    assert len(parts) >= 2 and all(utf16_len(p) <= TEXT_MAX_CHARS for p in parts)
    assert "Ключ" in "".join(parts).replace("\n", "")
    args, kwargs = h.bot.send_photo.await_args
    assert args[0] == -1001 and isinstance(args[1], BufferedInputFile)
    assert kwargs == {"caption": None, "message_thread_id": 7, "parse_mode": "HTML"}


# --- DI through TestRabbitBroker -----------------------------------------------------------


async def test_di_flat_payload_reaches_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    broker = RabbitBroker(logger=logging.Logger(__name__))

    async def factory(settings: Any) -> Any:
        return h.bot

    consumer.register_tenant_log_consumer(
        broker,
        session_factory=lambda: _SessionCtx(h.session),  # type: ignore[arg-type]
        storage=AsyncMock(),
        redis=_redis(),
        settings=_settings(),
        bot_factory=factory,
    )
    async with TestRabbitBroker(broker) as br:
        await br.publish(_envelope(), queue=TENANT_LOG_QUEUE)
        for _ in range(100):
            if h.bot.send_message.await_count:
                break
            await asyncio.sleep(0.02)
    h.bot.send_message.assert_awaited_once()
    assert h.bot.send_message.await_args.args[0] == -1001


# --- fix-plan 1: FIFO lock, login order, 401, disable transient, backoff, media ------------


def _register_custom(monkeypatch: pytest.MonkeyPatch, factory: Any) -> tuple[Any, _FakeBroker]:
    """The production ``register_tenant_log_consumer`` with a custom ``bot_factory``."""

    async def enabled(session: Any, tenant_id: UUID, stream: LogStream) -> Any:
        return _channel()

    async def context(session: Any, tenant_id: UUID) -> tuple[str, str]:
        return "ru", "UTC"

    monkeypatch.setattr(consumer, "_enabled_channel", enabled)
    monkeypatch.setattr(consumer, "_render_context", context)
    broker = _FakeBroker()
    registered = consumer.register_tenant_log_consumer(
        broker,  # type: ignore[arg-type]
        session_factory=lambda: _SessionCtx(AsyncMock()),  # type: ignore[arg-type]
        storage=AsyncMock(),
        redis=_redis(),
        settings=_settings(),
        bot_factory=factory,
    )
    return registered, broker


async def test_stream_lock_is_first_await_and_keeps_fifo_without_interleaving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B4: three concurrent deliveries of ONE stream are sent in arrival order, never
    interleaved (the ``(tenant_id, stream)`` lock is the first await of ``deliver``)."""
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    sends: list[str] = []
    active = 0
    max_active = 0

    async def send_message(chat_id: int, text: str, **kwargs: Any) -> None:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        sends.append(text)
        await asyncio.sleep(0.02)
        active -= 1

    h.bot.send_message.side_effect = send_message
    bodies = [_envelope(payload={**PURCHASE, "purchase_number": number}) for number in (1, 2, 3)]
    await asyncio.gather(*(h.handle(body, _message()) for body in bodies))
    assert [text.split("\n", 1)[0] for text in sends] == [
        "🛒 Покупка #1",
        "🛒 Покупка #2",
        "🛒 Покупка #3",
    ]
    assert max_active == 1


async def test_media_is_loaded_inside_the_stream_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    """B1: the stock media bytes are read from the storage only AFTER the stream lock is taken
    (a delivery waiting for the lock loads nothing)."""
    storage = AsyncMock()
    loads: list[str] = []
    snapshots: list[list[str]] = []

    async def get(key: str) -> bytes:
        loads.append(key)
        return b"img:" + key.encode()

    storage.get.side_effect = get
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT] = _channel()

    async def send_media_group(chat_id: int, inputs: Any, **kwargs: Any) -> None:
        await asyncio.sleep(0.05)  # the second delivery waits for the lock meanwhile
        snapshots.append(list(loads))

    h.bot.send_media_group.side_effect = send_media_group

    def body(prefix: str) -> dict[str, Any]:
        payload = {
            "product_title": "Ключ",
            "items_count": 1,
            "media_keys": [f"{prefix}/1.jpg", f"{prefix}/2.jpg"],
        }
        return _envelope(TenantLogEventType.STOCK_UPLOAD, LogStream.STOCK, payload)

    await asyncio.gather(h.handle(body("first"), _message()), h.handle(body("second"), _message()))
    assert snapshots == [
        ["first/1.jpg", "first/2.jpg"],
        ["first/1.jpg", "first/2.jpg", "second/1.jpg", "second/2.jpg"],
    ]


async def test_log_bot_login_precedes_the_db_session_and_retry_after_requeues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A4/A8: ``log_bot.get()`` runs BEFORE the session is opened; ``TelegramRetryAfter`` raised
    by the login follows the transient policy (backoff + requeue, attempt +1)."""
    order: list[str] = []

    class _Session(_SessionCtx):
        async def __aenter__(self) -> Any:
            order.append("session")
            return await super().__aenter__()

    bot = AsyncMock()

    async def factory(settings: Any) -> Any:
        order.append("bot")
        return bot

    async def enabled(session: Any, tenant_id: UUID, stream: LogStream) -> Any:
        return _channel()

    async def context(session: Any, tenant_id: UUID) -> tuple[str, str]:
        return "ru", "UTC"

    monkeypatch.setattr(consumer, "_enabled_channel", enabled)
    monkeypatch.setattr(consumer, "_render_context", context)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    broker = _FakeBroker()
    common: dict[str, Any] = dict(
        session_factory=lambda: _Session(AsyncMock()),
        storage=AsyncMock(),
        redis=_redis(),
        settings=_settings(),
    )
    registered = consumer.register_tenant_log_consumer(
        broker,  # type: ignore[arg-type]
        bot_factory=factory,
        **common,
    )
    await registered.handle(_envelope(), _message())
    assert order == ["bot", "session"]
    assert bot.send_message.await_count == 1 and broker.published == []

    login = AsyncMock(side_effect=TelegramRetryAfter(Mock(), "flood", 3))
    registered = consumer.register_tenant_log_consumer(
        broker,  # type: ignore[arg-type]
        bot_factory=login,
        **common,
    )
    await registered.handle(_envelope(), _message())
    assert order == ["bot", "session"]  # the login failed: no session was opened
    assert broker.published[0]["headers"][consumer.ATTEMPT_HEADER] == "1"
    assert sleep.await_args_list[0].args[0] == 2.0  # the B2 backoff before the re-publish


async def test_unauthorized_log_bot_token_is_acked_with_hourly_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B7: a 401 on ``get_me`` = "the log bot is not configured": ACK-skip + one warning per
    hour, the login is not repeated per delivery, nothing is dead-lettered."""
    login = AsyncMock(side_effect=TelegramUnauthorizedError(Mock(), "Unauthorized"))
    registered, broker = _register_custom(monkeypatch, login)
    with capture_logs() as logs:
        await registered.handle(_envelope(), _message())
        await registered.handle(_envelope(), _message())
    warnings = [e for e in logs if e["event"] == "tenant_log_skipped_misconfigured_token"]
    assert len(warnings) == 1
    assert login.await_count == 1
    assert broker.published == []
    assert not any(e["event"] == "tenant_log_dead_letter" for e in logs)


async def test_transient_failure_inside_disable_is_requeued_not_dead_lettered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A3 / D2: a DB failure BEFORE the commit of the disable (the channel is still on) is
    requeued with the attempt header instead of a dead letter."""
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    h.bot.send_message.side_effect = TelegramForbiddenError(Mock(), "Forbidden: bot kicked")
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())

    class _Service:
        def __init__(self, session: Any) -> None:
            pass

        async def disable_by_system(self, tenant_id: UUID, stream: str, reason: str) -> None:
            raise SQLAlchemyError("db down")

    monkeypatch.setattr(consumer, "TenantLogChannelService", _Service)
    body = _envelope()
    with capture_logs() as logs:
        await h.handle(body, _message())
    assert h.broker.published[0]["body"] is body
    assert h.broker.published[0]["headers"][consumer.ATTEMPT_HEADER] == "1"
    assert any(e["event"] == "tenant_log_requeue_transient" for e in logs)
    assert not any(
        e["event"] in ("tenant_log_channel_disabled", "tenant_log_dead_letter") for e in logs
    )


async def test_transient_failure_before_disable_commit_is_requeued_and_channel_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D2 (a): a ``RedisError`` while the holders are read (BEFORE the commit of the disable) ->
    requeue, ``disable_by_system`` is not called (the channel stays on), no dead letter."""
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    h.bot.send_message.side_effect = TelegramForbiddenError(Mock(), "Forbidden: bot kicked")
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    disabled: list[str] = []

    class _Service:
        def __init__(self, session: Any) -> None:
            pass

        async def disable_by_system(self, tenant_id: UUID, stream: str, reason: str) -> object:
            disabled.append(stream)
            return object()

    async def holders(session: Any, permissions: Any) -> list[int]:
        raise RedisError("redis down")

    monkeypatch.setattr(consumer, "TenantLogChannelService", _Service)
    monkeypatch.setattr(consumer, "_manage_holders", holders)
    body = _envelope()
    with capture_logs() as logs:
        await h.handle(body, _message())
    assert disabled == []  # nothing is switched off: the redelivery repeats the whole disable
    assert h.broker.published[0]["body"] is body
    assert h.broker.published[0]["headers"][consumer.ATTEMPT_HEADER] == "1"
    assert any(e["event"] == "tenant_log_requeue_transient" for e in logs)
    assert not any(
        e["event"] in ("tenant_log_channel_disabled", "tenant_log_dead_letter") for e in logs
    )


async def test_transient_failure_after_disable_commit_is_acked_with_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D2 (b): a transient failure AFTER the commit of the disable (the personal message path)
    -> warning ``tenant_log_channel_disable_post_commit_failed`` + ACK, no requeue (the
    redelivery would skip the switched-off channel without the DM or dead-letter it)."""
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    h.bot.send_message.side_effect = TelegramForbiddenError(Mock(), "Forbidden: bot kicked")
    disabled: list[str] = []

    class _Service:
        def __init__(self, session: Any) -> None:
            pass

        async def disable_by_system(self, tenant_id: UUID, stream: str, reason: str) -> object:
            disabled.append(stream)
            return object()

    async def holders(session: Any, permissions: Any) -> list[int]:
        return [111]

    async def notify(*args: Any, **kwargs: Any) -> None:
        raise RedisError("redis down")

    monkeypatch.setattr(consumer, "TenantLogChannelService", _Service)
    monkeypatch.setattr(consumer, "_manage_holders", holders)
    monkeypatch.setattr(consumer, "_notify_admins", notify)
    with capture_logs() as logs:
        await h.handle(_envelope(), _message())  # returns normally = ACK
    assert disabled == ["clients"]  # the channel is switched off already
    assert h.broker.published == []
    warnings = [e for e in logs if e["event"] == "tenant_log_channel_disable_post_commit_failed"]
    assert len(warnings) == 1 and warnings[0]["error"] == "RedisError"
    assert (warnings[0]["tenant_id"], warnings[0]["message_id"], warnings[0]["traceparent"]) == (
        str(TENANT),
        None,
        "00-abc-def-01",
    )
    assert any(e["event"] == "tenant_log_channel_disabled" for e in logs)
    assert not any(
        e["event"] in ("tenant_log_requeue_transient", "tenant_log_dead_letter") for e in logs
    )


async def test_holder_permission_check_redis_error_skips_the_holder() -> None:
    """A3: a Redis error on ONE holder check is a warning + the holder is skipped."""
    session = AsyncMock()
    session.scalar.return_value = 7  # the ``admin`` role id
    session.scalars.side_effect = [[111, 222], []]  # role holders, superusers
    permissions = AsyncMock()
    permissions.check.side_effect = [RedisError("redis down"), SimpleNamespace(allowed=True)]
    with capture_logs() as logs:
        assert await consumer._manage_holders(session, permissions) == [222]
    assert [e["event"] for e in logs if e["event"] == "tenant_log_holder_check_failed"] == [
        "tenant_log_holder_check_failed"
    ]


@pytest.mark.parametrize(("attempt", "expected"), [(None, 2.0), (1, 4.0)])
async def test_transient_requeue_backs_off_before_republish(
    monkeypatch: pytest.MonkeyPatch, attempt: int | None, expected: float
) -> None:
    """B2: ``sleep(min(2 * 2 ** attempts, 10))`` per task before the transient re-publish."""
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    h.bot.send_message.side_effect = TelegramNetworkError(Mock(), "connection reset")
    with capture_logs() as logs:
        await h.handle(_envelope(), _message(attempt))
    assert sleeps == [expected]
    assert [e["backoff"] for e in logs if e["event"] == "tenant_log_requeue_transient"] == [
        expected
    ]
    assert h.broker.published[0]["headers"][consumer.ATTEMPT_HEADER] == str((attempt or 0) + 1)


async def test_missing_stock_media_is_sent_as_text_without_media(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5: ``StorageObjectNotFoundError`` -> warning + the text without the media; the warning
    carries the delivery context (D5: tenant, stream, message id, trace parent)."""
    storage = AsyncMock()
    storage.get.side_effect = StorageObjectNotFoundError("object missing")
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT] = _channel()
    payload = {"product_title": "Ключ", "items_count": 1, "media_keys": ["k/1.jpg"]}
    message = SimpleNamespace(headers={"traceparent": "00-abc-def-01"}, message_id="amqp-1")
    with capture_logs() as logs:
        await h.handle(
            _envelope(TenantLogEventType.STOCK_UPLOAD, LogStream.STOCK, payload), message
        )
    warnings = [e for e in logs if e["event"] == "tenant_log_media_missing"]
    assert len(warnings) == 1
    assert (
        warnings[0]["key"],
        warnings[0]["tenant_id"],
        warnings[0]["stream"],
        warnings[0]["type"],
    ) == ("k/1.jpg", str(TENANT), "stock", "stock_upload")
    assert (warnings[0]["message_id"], warnings[0]["traceparent"]) == ("amqp-1", "00-abc-def-01")
    h.bot.send_message.assert_awaited_once()
    assert "📥 Загрузка стока" in h.bot.send_message.await_args.args[1]
    h.bot.send_media_group.assert_not_awaited()
    h.bot.send_photo.assert_not_awaited()


async def test_log_bot_session_aclose_is_idempotent_and_reopens() -> None:
    """A7/B9: ``aclose`` closes the session once, is safe to repeat, ``get`` reopens."""
    bot = SimpleNamespace(session=SimpleNamespace(close=AsyncMock()))
    factory = AsyncMock(return_value=bot)
    session = consumer._LogBotSession(factory, _settings())
    assert await session.get() is bot
    await session.aclose()
    await session.aclose()
    assert bot.session.close.await_count == 1
    assert await session.get() is bot
    assert factory.await_count == 2


async def test_sent_and_dead_letter_logs_carry_message_id_and_traceparent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B10: ``message_id`` + ``traceparent`` on ``tenant_log_sent`` and the dead letters."""
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    message = SimpleNamespace(headers={"traceparent": "00-abc-def-01"}, message_id="amqp-1")
    with capture_logs() as logs:
        await h.handle(_envelope(), message)
        with pytest.raises(RejectMessage):
            await h.handle({"v": 2}, message)
    sent = next(e for e in logs if e["event"] == "tenant_log_sent")
    dead = next(e for e in logs if e["event"] == "tenant_log_dead_letter")
    assert (sent["message_id"], sent["traceparent"]) == ("amqp-1", "00-abc-def-01")
    assert (dead["message_id"], dead["traceparent"], dead["reason"]) == (
        "amqp-1",
        "00-abc-def-01",
        "invalid_envelope",
    )
    assert "payload" not in sent and "payload" not in dead


async def test_retry_after_decreasing_sequence_fits_within_total_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B3 (optional): a real RetryAfter sequence decreases 899 -> 59: 7 x 120 s + 60 s = 900 s,
    the send succeeds on the 8th call, nothing is requeued."""
    h = _register(monkeypatch)
    h.channels[TENANT] = _channel()
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    h.bot.send_message.side_effect = [
        *(TelegramRetryAfter(Mock(), "flood", value) for value in range(899, 0, -120)),
        Mock(),
    ]
    with capture_logs() as logs:
        await h.handle(_envelope(), _message())
    assert sleeps == [120.0] * 7 + [60.0]
    assert sum(sleeps) == 900.0
    assert h.broker.published == []
    assert any(e["event"] == "tenant_log_sent" for e in logs)
