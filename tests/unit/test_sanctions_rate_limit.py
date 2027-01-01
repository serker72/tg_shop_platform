"""Unit tests of task-02 (milestone IV): customer sanctions, rate limiting and BuyersSG UI.

Stage A contract (fixed here for Stage B implementation):
- ``SlidingWindowRateLimiter.try_acquire(key, *, tokens=1, limit=None,
  window_seconds=None) -> bool``
  uses the same Lua ZSET script, never sleeps, and fails open (returns ``True`` + warning log)
  on ``RedisError`` / ``OSError``.
- ``resolve_rate_limit(tenant_limit, tenant_window, *, default_limit, default_window)`` resolves
  per-tenant overrides from ``TenantSettings`` falling back to ``BotWorkerSettings`` defaults.
- ``ClientSanctionMiddleware`` / ``ClientRateLimitMiddleware`` block updates with ``send_stub`` and
  set ``MUTED_BLOCKED_KEY`` / ``RATE_LIMITED_BLOCKED_KEY`` so ``ClientClickLogMiddleware`` logs
  ``result="muted"`` / ``result="rate_limited"``.
- ``SANCTIONS_MANAGE = "sanctions.manage"`` granted to ``admin``, ``senior_moderator``,
  ``moderator`` and NOT to ``seller``.
- ``TenantLogEventType.CUSTOMER_MUTED`` / ``CUSTOMER_UNMUTED`` map to ``LogStream.CLIENTS``.
- ``BuyersSG`` adds ``card``, ``mute``, ``sanctions`` windows, puts all 4 filters in one row
  (``👥 Все``, ``🛍 Совершавшие покупки``, ``💰 Пополнявшие баланс``, ``🚫 В муте``), hides
  mute/unmute buttons without ``sanctions.manage`` and rejects forged callbacks.
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Row
from pydantic import ValidationError
from redis.exceptions import RedisError
from sqlalchemy.dialects import postgresql
from structlog.testing import capture_logs

from app.core.config import BotWorkerSettings
from app.entrypoints.bot_worker.rate_limit import (
    SlidingWindowRateLimiter,
    resolve_rate_limit,
)
from app.entrypoints.master_bot.middlewares import SNAPSHOT_KEY
from app.modules.billing.buyers import BUYERS_FILTERS, BuyersService
from app.modules.billing.presentation.tg_master import buyers as buyers_ui
from app.modules.billing.presentation.tg_master.buyers import BuyersSG, buyers_dialog
from app.modules.bot_manager.models import CustomerSanction
from app.modules.iam.models import TenantSettings
from app.modules.iam.permissions import (
    ACCOUNTING_VIEW,
    ROLE_ADMIN,
    ROLE_MODERATOR,
    ROLE_SELLER,
    ROLE_SENIOR_MODERATOR,
    SANCTIONS_MANAGE,
    SEED_PERMISSION_SLUGS,
    SEED_ROLE_PERMISSIONS,
)
from app.modules.logging.events import ActivityEvent
from app.modules.storefront.presentation.tg_client.middlewares import (
    MUTED_BLOCKED_KEY,
    MUTED_RESULT,
    RATE_LIMITED_BLOCKED_KEY,
    RATE_LIMITED_RESULT,
    ClientClickLogMiddleware,
    ClientRateLimitMiddleware,
    ClientSanctionMiddleware,
)
from app.shared_kernel.infrastructure.tenant_log_events import (
    EVENT_STREAMS,
    LogStream,
    TenantLogEventType,
)

pytestmark = pytest.mark.req("R-IV.2")

USER = User(id=421, is_bot=False, first_name="Buyer", username="buyer", language_code="ru")
PRIVATE = Chat(id=USER.id, type="private")
TENANT_ID = uuid4()
TELEGRAM_BOT_ID = 777000


def _message_update(text: str = "hello") -> Update:
    message = Message(message_id=1, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text=text)
    return Update(update_id=1, message=message)


def _callback_update(data: str = "sf:menu") -> Update:
    message = Message(message_id=1, date=datetime.now(UTC), chat=PRIVATE, text="menu")
    callback = CallbackQuery(
        id="cb1", from_user=USER, chat_instance="ci", data=data, message=message
    )
    return Update(update_id=2, callback_query=callback)


def _update_data(**extra: Any) -> dict[str, Any]:
    return {
        "event_from_user": USER,
        "event_chat": PRIVATE,
        "tenant_id": TENANT_ID,
        "telegram_bot_id": TELEGRAM_BOT_ID,
        **extra,
    }


class _Handler:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, event: Any, data: dict[str, Any]) -> str:
        self.calls.append(data)
        return "handled"


class _Activity:
    def __init__(self) -> None:
        self.events: list[ActivityEvent] = []

    def log(self, event: ActivityEvent) -> None:
        self.events.append(event)


class _FakeSlidingRedis:
    """In-memory fake implementing the Lua ZSET sliding-window contract for unit tests."""

    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.now_fn = lambda: 1000.0
        self._buckets: dict[str, list[tuple[float, str]]] = {}

    def register_script(self, script: str) -> Any:
        assert "ZREMRANGEBYSCORE" in script and "ZCARD" in script

        async def _eval(*, keys: list[str], args: list[Any]) -> int:
            if self.error is not None:
                raise self.error
            key = keys[0]
            now = float(args[0])
            window = float(args[1])
            limit = int(args[2])
            tokens = min(int(args[3]), limit)
            members = list(args[4:])
            bucket = [(ts, m) for ts, m in self._buckets.get(key, []) if ts > now - window]
            if len(bucket) + tokens > limit:
                need = len(bucket) + tokens - limit
                bucket.sort(key=lambda item: item[0])
                oldest_ts = bucket[need - 1][0]
                self._buckets[key] = bucket
                import math

                return math.ceil((oldest_ts + window - now) * 1000)
            for member in members:
                bucket.append((now, str(member)))
            self._buckets[key] = bucket
            return 0

        return _eval


# --- 1. SlidingWindowRateLimiter.try_acquire -----------------------------------------------


async def test_try_acquire_allows_within_limit_and_denies_without_sleeping(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_redis = _FakeSlidingRedis()
    clock = [1000.0]
    monkeypatch.setattr("app.entrypoints.bot_worker.rate_limit.time.time", lambda: clock[0])
    sleep_mock = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep_mock)

    limiter = SlidingWindowRateLimiter(fake_redis, 2, window_seconds=10.0, key_prefix="sf:rl")  # type: ignore[arg-type]

    assert await limiter.try_acquire("t1:u1") is True
    assert await limiter.try_acquire("t1:u1") is True
    assert await limiter.try_acquire("t1:u1") is False
    sleep_mock.assert_not_awaited()

    # Sliding window releases once old entries expire.
    clock[0] = 1010.1
    assert await limiter.try_acquire("t1:u1") is True
    sleep_mock.assert_not_awaited()


async def test_try_acquire_supports_per_tenant_limit_and_window_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_redis = _FakeSlidingRedis()
    clock = [2000.0]
    monkeypatch.setattr("app.entrypoints.bot_worker.rate_limit.time.time", lambda: clock[0])
    limiter = SlidingWindowRateLimiter(fake_redis, 10, window_seconds=60.0, key_prefix="sf:rl")  # type: ignore[arg-type]

    assert await limiter.try_acquire("t2:u1", limit=1, window_seconds=5.0) is True
    assert await limiter.try_acquire("t2:u1", limit=1, window_seconds=5.0) is False
    clock[0] = 2005.1
    assert await limiter.try_acquire("t2:u1", limit=1, window_seconds=5.0) is True


@pytest.mark.parametrize("error", [RedisError("redis down"), OSError("conn refused")])
async def test_try_acquire_fails_open_with_warning_on_redis_error(error: Exception) -> None:
    fake_redis = _FakeSlidingRedis(error=error)
    limiter = SlidingWindowRateLimiter(fake_redis, 1, window_seconds=10.0, key_prefix="sf:rl")  # type: ignore[arg-type]

    with capture_logs() as logs:
        allowed = await limiter.try_acquire("t1:u1")

    assert allowed is True
    warnings = [entry for entry in logs if entry.get("log_level") == "warning"]
    assert warnings
    assert warnings[0]["event"] == "rate_limit_redis_failed"


async def test_try_acquire_rejects_invalid_override_values() -> None:
    fake_redis = _FakeSlidingRedis()
    limiter = SlidingWindowRateLimiter(fake_redis, 5, window_seconds=10.0, key_prefix="sf:rl")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await limiter.try_acquire("k", limit=0)
    with pytest.raises(ValueError):
        await limiter.try_acquire("k", window_seconds=0)


# --- 2. Rate-limit settings (global defaults + TenantSettings overrides) --------------------


def test_bot_worker_rate_limit_defaults_and_validation() -> None:
    cfg = BotWorkerSettings(_env_file=None)  # type: ignore[call-arg]
    assert cfg.rate_limit_max_requests == 20
    assert cfg.rate_limit_window_seconds == 10.0

    with pytest.raises(ValidationError):
        BotWorkerSettings(_env_file=None, rate_limit_max_requests=0)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        BotWorkerSettings(_env_file=None, rate_limit_window_seconds=0)  # type: ignore[call-arg]


def test_resolve_rate_limit_uses_tenant_overrides_or_global_defaults() -> None:
    assert resolve_rate_limit(None, None, default_limit=20, default_window=10.0) == (20, 10.0)
    assert resolve_rate_limit(5, None, default_limit=20, default_window=10.0) == (5, 10.0)
    assert resolve_rate_limit(None, 30.0, default_limit=20, default_window=10.0) == (20, 30.0)
    assert resolve_rate_limit(3, 15.0, default_limit=20, default_window=10.0) == (3, 15.0)
    with pytest.raises(ValueError):
        resolve_rate_limit(0, 10.0, default_limit=20, default_window=10.0)
    with pytest.raises(ValueError):
        resolve_rate_limit(5, -1.0, default_limit=20, default_window=10.0)


def test_tenant_settings_and_customer_sanction_model_columns() -> None:
    ts_cols = set(TenantSettings.__table__.columns.keys())
    assert {"rate_limit_max_requests", "rate_limit_window_seconds"} <= ts_cols

    cs_cols = set(CustomerSanction.__table__.columns.keys())
    assert CustomerSanction.__tablename__ == "customer_sanctions"
    assert {
        "tenant_id",
        "customer_id",
        "expires_at",
        "reason",
        "created_by_user_id",
        "revoked_at",
        "revoked_by_user_id",
        "created_at",
    } <= cs_cols


# --- 3. Client sanction & rate-limit middlewares --------------------------------------------


class _SanctionGate:
    def __init__(self, *, muted: bool = False, error: Exception | None = None) -> None:
        self.muted = muted
        self.error = error
        self.calls: list[tuple[Any, int]] = []

    async def is_muted(self, tenant_id: Any, telegram_user_id: int) -> bool:
        self.calls.append((tenant_id, telegram_user_id))
        if self.error is not None:
            raise self.error
        return self.muted


async def test_sanction_middleware_blocks_muted_customer_and_logs_muted_result() -> None:
    activity = _Activity()
    bot = AsyncMock()
    handler = _Handler()
    gate = _SanctionGate(muted=True)
    click_log = ClientClickLogMiddleware(activity)
    sanction_mw = ClientSanctionMiddleware(gate)

    async def inner(event: Any, data: dict[str, Any]) -> Any:
        return await sanction_mw(handler, event, data)

    data = _update_data(bot=bot)
    result = await click_log(inner, _message_update(), data)

    assert result is None
    assert handler.calls == []
    assert data[MUTED_BLOCKED_KEY] is True
    assert gate.calls == [(TENANT_ID, USER.id)]
    bot.send_message.assert_awaited_once()
    assert len(activity.events) == 1
    assert activity.events[0].result == MUTED_RESULT


async def test_sanction_middleware_blocks_callback_with_alert() -> None:
    bot = AsyncMock()
    handler = _Handler()
    data = _update_data(bot=bot)
    result = await ClientSanctionMiddleware(_SanctionGate(muted=True))(
        handler, _callback_update(), data
    )
    assert result is None
    assert handler.calls == []
    bot.answer_callback_query.assert_awaited_once()
    assert bot.answer_callback_query.await_args.kwargs["show_alert"] is True


async def test_sanction_middleware_allows_active_or_expired_or_revoked_customer() -> None:
    handler = _Handler()
    data = _update_data(bot=AsyncMock())
    result = await ClientSanctionMiddleware(_SanctionGate(muted=False))(
        handler, _message_update(), data
    )
    assert result == "handled"
    assert len(handler.calls) == 1
    assert MUTED_BLOCKED_KEY not in data


async def test_rate_limit_middleware_blocks_excess_and_logs_rate_limited_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_redis = _FakeSlidingRedis()
    monkeypatch.setattr("app.entrypoints.bot_worker.rate_limit.time.time", lambda: 500.0)
    limiter = SlidingWindowRateLimiter(fake_redis, 1, window_seconds=10.0, key_prefix="sf:rl")  # type: ignore[arg-type]
    mw = ClientRateLimitMiddleware(limiter, default_limit=1, default_window_seconds=10.0)
    activity = _Activity()
    click_log = ClientClickLogMiddleware(activity)
    bot = AsyncMock()
    handler = _Handler()

    async def inner(event: Any, data: dict[str, Any]) -> Any:
        return await mw(handler, event, data)

    first_data = _update_data(bot=bot)
    assert await click_log(inner, _message_update(), first_data) == "handled"
    assert len(handler.calls) == 1
    assert activity.events[-1].result is None

    second_data = _update_data(bot=bot)
    assert await click_log(inner, _message_update(), second_data) is None
    assert len(handler.calls) == 1
    assert second_data[RATE_LIMITED_BLOCKED_KEY] is True
    assert activity.events[-1].result == RATE_LIMITED_RESULT
    bot.send_message.assert_awaited_once()


async def test_rate_limit_middleware_fails_open_when_redis_is_down() -> None:
    fake_redis = _FakeSlidingRedis(error=RedisError("timeout"))
    limiter = SlidingWindowRateLimiter(fake_redis, 1, window_seconds=10.0, key_prefix="sf:rl")  # type: ignore[arg-type]
    mw = ClientRateLimitMiddleware(limiter, default_limit=1, default_window_seconds=10.0)
    handler = _Handler()
    data = _update_data(bot=AsyncMock())

    with capture_logs() as logs:
        result = await mw(handler, _message_update(), data)

    assert result == "handled"
    assert len(handler.calls) == 1
    assert RATE_LIMITED_BLOCKED_KEY not in data
    assert any(entry.get("log_level") == "warning" for entry in logs)


# --- 4. IAM RBAC & tenant log event mapping -------------------------------------------------


def test_sanctions_manage_permission_rbac_matrix() -> None:
    assert SANCTIONS_MANAGE == "sanctions.manage"
    assert SANCTIONS_MANAGE in SEED_PERMISSION_SLUGS
    assert SANCTIONS_MANAGE in SEED_ROLE_PERMISSIONS[ROLE_ADMIN]
    assert SANCTIONS_MANAGE in SEED_ROLE_PERMISSIONS[ROLE_SENIOR_MODERATOR]
    assert SANCTIONS_MANAGE in SEED_ROLE_PERMISSIONS[ROLE_MODERATOR]
    assert SANCTIONS_MANAGE not in SEED_ROLE_PERMISSIONS[ROLE_SELLER]


def test_sanction_log_events_route_to_clients_stream() -> None:
    assert EVENT_STREAMS[TenantLogEventType.CUSTOMER_MUTED] is LogStream.CLIENTS
    assert EVENT_STREAMS[TenantLogEventType.CUSTOMER_UNMUTED] is LogStream.CLIENTS


# --- 5. BuyersService muted filter SQL ------------------------------------------------------


def test_buyers_service_muted_filter_targets_active_sanctions_of_tenant() -> None:
    assert "muted" in BUYERS_FILTERS
    tenant_id = uuid4()
    other_id = uuid4()
    svc = BuyersService(None)
    stmt = svc.build_query(tenant_id, filter="muted")
    sql = str(
        stmt.compile(
            dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
            compile_kwargs={"literal_binds": True},
        )
    )
    assert "customer_sanctions" in sql
    assert str(tenant_id) in sql
    assert str(other_id) not in sql
    assert "revoked_at IS NULL" in sql
    assert "expires_at IS NULL" in sql


# --- 6. Master Bot BuyersSG structure, filters, card, mute, history, RBAC -------------------


def _walk(widget: Any) -> list[Any]:
    out: list[Any] = []
    seen: set[int] = {id(widget)}
    stack = [widget]
    while stack:
        current = stack.pop()
        out.append(current)
        for attr in (
            "text",
            "keyboard",
            "widgets",
            "buttons",
            "rows",
            "columns",
            "on_message",
            "texts",
        ):
            value = getattr(current, attr, None)
            if value is None:
                continue
            children = (
                list(value)
                if isinstance(value, (list, tuple))
                else [value]
                if hasattr(value, "__dict__") and not isinstance(value, (str, int, bool))
                else []
            )
            for child in children:
                if id(child) not in seen:
                    seen.add(id(child))
                    stack.append(child)
    return out


def _widget_ids(window: Any) -> set[str]:
    return {w.widget_id for w in _walk(window) if isinstance(getattr(w, "widget_id", None), str)}


def _find_rows(window: Any) -> list[Row]:
    return [w for w in _walk(window) if isinstance(w, Row)]


def _button_text(button: Any) -> str:
    txt = getattr(button, "text", None)
    inner = getattr(txt, "text", "")
    return str(inner)


def test_buyers_filters_are_in_one_row_with_exact_emojis_and_labels() -> None:
    dialog = buyers_dialog()
    list_win = dialog.windows[BuyersSG.list]
    expected_ids = {"buyers_all", "buyers_purchased", "buyers_topped", "buyers_muted"}
    filter_rows = [
        row
        for row in _find_rows(list_win)
        if expected_ids <= {getattr(b, "widget_id", None) for b in getattr(row, "buttons", ())}
    ]
    assert len(filter_rows) == 1, "all 4 buyer filters must sit in a single Row"
    buttons = {b.widget_id: _button_text(b) for b in filter_rows[0].buttons}
    assert buttons["buyers_all"] == "👥 Все"
    assert buttons["buyers_purchased"] == "🛍 Совершавшие покупки"
    assert buttons["buyers_topped"] == "💰 Пополнявшие баланс"
    assert buttons["buyers_muted"] == "🚫 В муте"


def test_buyers_dialog_declares_card_mute_and_sanctions_windows() -> None:
    dialog = buyers_dialog()
    assert {
        BuyersSG.list,
        BuyersSG.search,
        BuyersSG.card,
        BuyersSG.mute,
        BuyersSG.sanctions,
    } <= set(dialog.windows)
    card_ids = _widget_ids(dialog.windows[BuyersSG.card])
    assert {"buyers_card_mute", "buyers_card_unmute", "buyers_card_sanctions"} <= card_ids

    mute_ids = _widget_ids(dialog.windows[BuyersSG.mute])
    assert {
        "buyers_mute_1h",
        "buyers_mute_24h",
        "buyers_mute_7d",
        "buyers_mute_perm",
        "buyers_mute_confirm",
        "buyers_mute_back",
    } <= mute_ids
    assert any(isinstance(w, TextInput) for w in _walk(dialog.windows[BuyersSG.mute]))

    sanctions_ids = _widget_ids(dialog.windows[BuyersSG.sanctions])
    assert "buyers_sanctions_back" in sanctions_ids

    # Every new window renders the unified shop heading.
    for state in (BuyersSG.card, BuyersSG.mute, BuyersSG.sanctions):
        rendered = " ".join(
            str(w.text)
            for w in _walk(dialog.windows[state])
            if isinstance(getattr(w, "text", None), str)
        )
        assert "{shop_heading}" in rendered


class _Snapshot:
    def __init__(self, *, granted: set[str], scoped: bool = True) -> None:
        self.granted = granted
        self.scoped = scoped
        self.is_superuser = False

    def decide(self, slug: str, tenant_id: Any = None) -> Any:
        return SimpleNamespace(allowed=slug in self.granted)

    def has_tenant_access(self, tenant_id: Any) -> bool:
        return self.scoped


def _manager(
    tenant_id: Any,
    *,
    granted: set[str] | None = None,
    dialog_data: dict[str, Any] | None = None,
) -> Any:
    perms = granted if granted is not None else {ACCOUNTING_VIEW, SANCTIONS_MANAGE}
    return SimpleNamespace(
        dialog_data=dialog_data if dialog_data is not None else {},
        start_data={"tenant_id": str(tenant_id)},
        middleware_data={SNAPSHOT_KEY: _Snapshot(granted=perms)},
        event=SimpleNamespace(from_user=SimpleNamespace(id=501)),
        switch_to=AsyncMock(),
        done=AsyncMock(),
    )


async def test_filter_muted_switches_filter_and_resets_page() -> None:
    manager = _manager(uuid4(), dialog_data={"buyers_page": 4, "buyers_filter": "all"})
    await buyers_ui.on_filter_muted(None, None, manager)
    assert manager.dialog_data["buyers_filter"] == "muted"
    assert manager.dialog_data["buyers_page"] == 0


async def test_list_getter_marks_muted_buyers_with_ban_emoji(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = uuid4()
    muted_customer = SimpleNamespace(
        id=uuid4(), telegram_user_id=111, username="spammer", is_muted=True
    )
    ok_customer = SimpleNamespace(
        id=uuid4(), telegram_user_id=222, username="alice", is_muted=False
    )

    class _FakeBuyers:
        async def search(self, *_args: Any, **_kwargs: Any) -> Any:
            return SimpleNamespace(items=[muted_customer, ok_customer], pages=1, page=0)

    async def _resolve(_manager: Any, _kind: Any) -> Any:
        return _FakeBuyers()

    monkeypatch.setattr(buyers_ui, "resolve", _resolve)
    data = await buyers_ui.list_getter(_manager(tenant_id))
    by_id = {item["id"]: item["line"] for item in data["items"]}
    assert "🚫" in by_id[str(muted_customer.id)]
    assert "🚫" not in by_id[str(ok_customer.id)]
    by_label = {item["id"]: item["label"] for item in data["items"]}
    assert "🚫" in by_label[str(muted_customer.id)]
    assert "🚫" not in by_label[str(ok_customer.id)]
    assert "🚫" not in data["text"]


async def test_card_getter_hides_mute_unmute_without_sanctions_manage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = uuid4()
    customer_id = uuid4()
    active_sanction = SimpleNamespace(
        id=uuid4(),
        expires_at=datetime.now(UTC) + timedelta(hours=2),
        reason="flood",
        revoked_at=None,
    )

    class _FakeSanctions:
        async def get_active(self, _t: Any, _c: Any) -> Any:
            return active_sanction

    class _FakeBuyers:
        async def get_customer(self, _t: Any, _c: Any) -> Any:
            return SimpleNamespace(id=customer_id, telegram_user_id=111, username="alice")

    async def _resolve(_manager: Any, kind: Any) -> Any:
        return _FakeBuyers() if kind is BuyersService else _FakeSanctions()

    monkeypatch.setattr(buyers_ui, "resolve", _resolve)
    manager = _manager(
        tenant_id,
        granted={ACCOUNTING_VIEW},
        dialog_data={"buyers_customer_id": str(customer_id)},
    )
    data = await buyers_ui.card_getter(manager)
    assert data["can_mute"] is False
    assert data["can_unmute"] is False
    assert "🚫" in data["text"]


async def test_forged_mute_and_unmute_callbacks_are_rejected_without_sanctions_manage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_id = uuid4()
    customer_id = uuid4()
    sanctions_mock = SimpleNamespace(mute=AsyncMock(), unmute=AsyncMock())

    async def _resolve(_manager: Any, _kind: Any) -> Any:
        return sanctions_mock

    alerts: list[str] = []
    notices: list[str] = []

    async def _alert(_manager: Any, text: str) -> None:
        alerts.append(text)

    async def _notice(_manager: Any, text: str) -> None:
        notices.append(text)

    monkeypatch.setattr(buyers_ui, "resolve", _resolve)
    monkeypatch.setattr(buyers_ui, "answer_alert", _alert)
    monkeypatch.setattr(buyers_ui, "notice_and_alert", _notice)

    manager = _manager(
        tenant_id,
        granted={ACCOUNTING_VIEW},
        dialog_data={"buyers_customer_id": str(customer_id)},
    )
    await buyers_ui.on_open_mute(None, None, manager)
    await buyers_ui.on_unmute(None, None, manager)
    await buyers_ui.on_mute_confirm(None, None, manager)

    sanctions_mock.mute.assert_not_awaited()
    sanctions_mock.unmute.assert_not_awaited()
    manager.switch_to.assert_not_awaited()
    assert alerts or notices


def test_denied_branches_of_new_buyers_windows_preserve_format_keys() -> None:
    required = {
        "card_getter": {"text", "can_view", "can_mute", "can_unmute"},
        "mute_getter": {"text", "can_manage"},
        "sanctions_getter": {"text", "can_view"},
    }
    for name, keys in required.items():
        src = inspect.getsource(getattr(buyers_ui, name))
        for key in keys:
            assert f'"{key}"' in src or f"{key}=" in src, (name, key)


def test_resolve_rate_limit_rejects_non_finite_window() -> None:
    import math

    with pytest.raises(ValueError):
        resolve_rate_limit(5, math.inf, default_limit=10, default_window=1.0)
    with pytest.raises(ValueError):
        resolve_rate_limit(5, math.nan, default_limit=10, default_window=1.0)


def test_tenant_settings_has_positive_rate_limit_check_constraints() -> None:
    from typing import cast

    from sqlalchemy import CheckConstraint, Table

    table = cast(Table, TenantSettings.__table__)
    checks = {
        c.name: str(c.sqltext)
        for c in table.constraints
        if isinstance(c, CheckConstraint) and c.name
    }
    assert "ck_tenant_settings_rate_limit_max_requests_pos" in checks
    assert "ck_tenant_settings_rate_limit_window_seconds_pos" in checks


def test_render_event_escapes_html_for_customer_muted_and_unmuted() -> None:
    from app.entrypoints.bot_worker.tenant_logs import render_event

    payload = {
        "username": "bad<b>name</b>&x",
        "expires_at": None,
        "reason": "<script>alert(1)</script>",
    }
    muted_text = render_event(
        TenantLogEventType.CUSTOMER_MUTED,
        payload,
        gettext=lambda s: s,
        occurred_at=datetime(2026, 1, 7, 12, 0, tzinfo=UTC),
        timezone_id="UTC",
    )
    assert "bad&lt;b&gt;name&lt;/b&gt;&amp;x" in muted_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in muted_text
    assert "<script>" not in muted_text
    assert "бессрочно" in muted_text

    unmuted_text = render_event(
        TenantLogEventType.CUSTOMER_UNMUTED,
        {"username": "u<x>", "reason": "r&<y>"},
        gettext=lambda s: s,
        occurred_at=datetime(2026, 1, 7, 12, 0, tzinfo=UTC),
        timezone_id="UTC",
    )
    assert "u&lt;x&gt;" in unmuted_text
    assert "r&amp;&lt;y&gt;" in unmuted_text
    assert "<x>" not in unmuted_text


async def test_successful_payment_bypasses_mute_and_rate_limit_while_pre_checkout_blocked() -> None:
    from aiogram.types import Chat as TgChat
    from aiogram.types import Message as TgMessage
    from aiogram.types import PreCheckoutQuery, SuccessfulPayment
    from aiogram.types import Update as TgUpdate
    from aiogram.types import User as TgUser

    tg_user = TgUser(id=101, is_bot=False, first_name="Buyer")
    chat = TgChat(id=101, type="private")
    payment = SuccessfulPayment(
        currency="XTR",
        total_amount=10,
        invoice_payload="inv:1",
        telegram_payment_charge_id="tg1",
        provider_payment_charge_id="pr1",
    )
    msg = TgMessage(
        message_id=1,
        date=datetime(2026, 1, 7, 12, 0, tzinfo=UTC),
        chat=chat,
        from_user=tg_user,
        successful_payment=payment,
    )
    sp_update = TgUpdate(update_id=1, message=msg)
    pcq_update = TgUpdate(
        update_id=2,
        pre_checkout_query=PreCheckoutQuery(
            id="pcq1",
            from_user=tg_user,
            currency="XTR",
            total_amount=10,
            invoice_payload="inv:1",
        ),
    )

    class _AlwaysMuted:
        async def is_muted(self, tenant_id: Any, telegram_user_id: int) -> bool:
            return True

    class _AlwaysLimited:
        async def try_acquire(
            self,
            key: int | str,
            *,
            tokens: int = 1,
            limit: int | None = None,
            window_seconds: float | None = None,
        ) -> bool:
            return False

    called: list[int] = []

    async def _handler(event: Any, data: dict[str, Any]) -> str:
        called.append(event.update_id)
        return "ok"

    sanction_mw = ClientSanctionMiddleware(_AlwaysMuted())
    rate_mw = ClientRateLimitMiddleware(_AlwaysLimited(), default_limit=1, default_window_seconds=1)
    data = {"event_from_user": tg_user, "event_chat": chat, "tenant_id": uuid4(), "bot": None}

    assert await sanction_mw(_handler, sp_update, dict(data)) == "ok"
    assert await rate_mw(_handler, sp_update, dict(data)) == "ok"
    assert called == [1, 1]

    assert await sanction_mw(_handler, pcq_update, dict(data)) is None
    assert await rate_mw(_handler, pcq_update, dict(data)) is None
    assert called == [1, 1]


def test_build_dispatcher_registers_rate_limit_before_sanction_middleware() -> None:
    import inspect as _inspect

    from app.entrypoints.bot_worker.app import build_dispatcher

    src = _inspect.getsource(build_dispatcher)
    assert src.index("ClientRateLimitMiddleware(") < src.index("ClientSanctionMiddleware(")


async def test_on_mute_confirm_integrity_error_rolls_back_and_sanctions_getter_foreign(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy.exc import IntegrityError

    tenant_id = uuid4()
    customer_id = uuid4()
    sanctions_mock = SimpleNamespace(
        mute=AsyncMock(),
        unmute=AsyncMock(return_value=SimpleNamespace(id=uuid4())),
        invalidate_customer_cache=AsyncMock(),
        list_for_customer=AsyncMock(return_value=[]),
        customer_exists=AsyncMock(return_value=False),
    )
    session_mock = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())

    from app.modules.bot_manager.sanctions import CustomerSanctionService

    async def _resolve(_manager: Any, kind: Any) -> Any:
        if kind is CustomerSanctionService:
            return sanctions_mock
        return session_mock

    alerts: list[str] = []
    notices: list[str] = []

    async def _alert(_m: Any, text: str) -> None:
        alerts.append(text)

    async def _notice(_m: Any, text: str) -> None:
        notices.append(text)

    monkeypatch.setattr(buyers_ui, "resolve", _resolve)
    monkeypatch.setattr(buyers_ui, "answer_alert", _alert)
    monkeypatch.setattr(buyers_ui, "notice_and_alert", _notice)
    monkeypatch.setattr(buyers_ui, "_can_manage", lambda _m, _t: True)
    monkeypatch.setattr(buyers_ui, "_allowed", lambda _m, _t: True)
    monkeypatch.setattr(buyers_ui, "actor_id", lambda _m: 42)

    manager = SimpleNamespace(
        dialog_data={"buyers_customer_id": str(customer_id), "buyers_mute_preset": "1h"},
        start_data={"tenant_id": str(tenant_id)},
        middleware_data={},
        switch_to=AsyncMock(),
    )

    # Foreign/missing customer in sanctions_getter.
    got = await buyers_ui.sanctions_getter(manager)
    assert got == {"text": "Покупатель не найден.", "can_view": True}

    # IntegrityError triggers rollback and skips cache invalidation/switch.
    sanctions_mock.mute.side_effect = IntegrityError("stmt", {}, Exception("dup"))
    await buyers_ui.on_mute_confirm(None, None, manager)
    session_mock.rollback.assert_awaited_once()
    sanctions_mock.invalidate_customer_cache.assert_not_awaited()
    manager.switch_to.assert_not_awaited()
    assert notices

    # Success path commits and invalidates cache.
    sanctions_mock.mute.side_effect = None
    await buyers_ui.on_mute_confirm(None, None, manager)
    session_mock.commit.assert_awaited_once()
    sanctions_mock.invalidate_customer_cache.assert_awaited_once_with(tenant_id, customer_id)
    manager.switch_to.assert_awaited_once()
    assert alerts

    # on_unmute commits and invalidates cache.
    await buyers_ui.on_unmute(None, None, manager)
    assert session_mock.commit.await_count == 2
    assert sanctions_mock.invalidate_customer_cache.await_count == 2


@pytest.mark.parametrize("bad_window", [float("inf"), float("-inf"), float("nan"), 0.0, -1.0])
def test_sliding_window_limiter_rejects_invalid_window(bad_window: float) -> None:
    fake_redis = _FakeSlidingRedis()
    with pytest.raises(ValueError, match="window_seconds"):
        SlidingWindowRateLimiter(fake_redis, 5, window_seconds=bad_window)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_payload", ["{not-json", '{"a": 1}', "[1]", "[1, 2, 3]", "null"])
async def test_tenant_rate_limit_loader_falls_back_on_invalid_cache_payload(
    bad_payload: str,
) -> None:
    from app.entrypoints.bot_worker.app import _TenantRateLimitLoader

    tenant_id = uuid4()
    redis = SimpleNamespace(
        get=AsyncMock(return_value=bad_payload),
        set=AsyncMock(),
    )
    execute_result = SimpleNamespace(one_or_none=lambda: (15, 30.0))
    session = SimpleNamespace(execute=AsyncMock(return_value=execute_result))

    class _SessionCM:
        async def __aenter__(self) -> Any:
            return session

        async def __aexit__(self, *_exc: object) -> None:
            return None

    loader = _TenantRateLimitLoader(lambda: _SessionCM(), redis)  # type: ignore[arg-type]
    assert await loader.get_limits(tenant_id) == (15, 30.0)
    session.execute.assert_awaited_once()
    redis.set.assert_awaited_once()
