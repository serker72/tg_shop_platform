"""«Лог-каналы» dialog of the shop card (tenant-log-streams W4) through the Master Bot harness.

Services are fakes resolved through the stub Dishka container of ``tests/unit/_master_bot_env.py``;
forged callbacks rewrite ``callback_data`` of a rendered button (``when`` is render-only), and
``CheckedMessageManager`` fails any button longer than 64 bytes.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramNotFound,
    TelegramUnauthorizedError,
)

from app.core.i18n import gettext as _
from app.modules.iam.log_channel_service import UNSET, UnsetTopic
from app.modules.iam.permissions import TENANTS_MANAGE
from app.modules.iam.presentation.tg_master import log_channels as lc
from app.modules.iam.presentation.tg_master.log_channels import parse_required_chat_id
from app.modules.iam.snapshot import PermissionSnapshot
from app.shared_kernel.domain.exceptions import PermissionDeniedError, ValidationError
from app.shared_kernel.presentation.tg_master.common import (
    ALERT_LIMIT,
    NOTICE_KEY,
    alert_text,
    error_text,
    notice_and_alert,
    popup_of_mutate,
)
from tests.unit._master_bot_env import (
    ACTOR,
    Env,
    MutePopupRecorderBot,
    PopupRecorderBot,
    Recorder,
    _tenant,
)

pytestmark = pytest.mark.req("R-III.7")

CLIENTS = "✅ Клиенты — -1001234567890, топик #7"
CATALOG = "⛔ Каталог — -1001234567890"
OPS = "⚪ Операции — не настроен"
#: task-01c: the 4th stream (uploads + approvals) is listed after the three.
STOCK = "⚪ Загрузки и одобрения товара — не настроен"
#: The clients stream without a topic.
PLAIN = "✅ Клиенты — -1001234567890"


def _channel(
    stream: str,
    chat_id: int = -1001234567890,
    thread: int | None | UnsetTopic = None,
    enabled: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        stream=stream,
        chat_id=chat_id,
        message_thread_id=None if thread is UNSET else thread,
        is_enabled=enabled,
    )


def _manager(tenants: list[SimpleNamespace], *, manage: bool = True) -> PermissionSnapshot:
    perms = {TENANTS_MANAGE: frozenset({"manager"})} if manage else {}
    return PermissionSnapshot(
        user_id=uuid4(), tenants=frozenset(t.id for t in tenants), role_permissions=perms
    )


def _env(
    snapshot: PermissionSnapshot,
    tenants: list[SimpleNamespace],
    *,
    channels: list[SimpleNamespace] | None = None,
) -> tuple[Env, Recorder, list[SimpleNamespace]]:
    rows = list(channels or [])

    def upsert(
        actor: int,
        tenant_id: UUID,
        stream: str,
        chat_id: int,
        thread: int | None | UnsetTopic = None,
    ) -> Any:
        row = next((c for c in rows if c.stream == stream), None)
        if row is None:
            row = _channel(stream, chat_id, thread)
            rows.append(row)
        else:
            if row.chat_id != chat_id:  # a new chat: the topic of the old one is dropped
                thread = None if thread is UNSET else thread
            elif thread is UNSET:  # the same chat: the topic is kept (F26)
                thread = row.message_thread_id
            row.chat_id, row.message_thread_id, row.is_enabled = chat_id, thread, True
        return row

    def toggle(actor: int, tenant_id: UUID, stream: str, is_enabled: bool) -> Any:
        row = next(c for c in rows if c.stream == stream)
        row.is_enabled = is_enabled
        return row

    def get(actor: int, tenant_id: UUID, stream: str) -> Any:
        return next((c for c in rows if c.stream == stream), None)

    fake = Recorder(
        list_channels=lambda actor, tenant_id: list(rows),
        get_channel=get,
        set_channel=upsert,
        set_enabled=toggle,
    )
    env = Env(snapshot, tenants, log_channel_service=fake, settings=SimpleNamespace())
    return env, fake, rows


def _writes(fake: Recorder, name: str) -> list[list[Any]]:
    """Recorded mutations of one method (window re-renders add ``get_channel`` reads in between)."""
    return [list(c) for c in fake.calls if c[0] == name]


def _touching(fake: Recorder) -> list[str]:
    """Names of the calls that touch a channel (reads of one stream + mutations)."""
    return [str(c[0]) for c in fake.calls if c[0] in ("get_channel", "set_channel", "set_enabled")]


async def _open_list(env: Env, shop: SimpleNamespace) -> None:
    await env.start()
    await env.press("Магазины")
    await env.press(f"{shop.name} ({shop.slug})")
    await env.press(".*Управление.*", regex=True)  # task-01b: inside «⚙️ Управление»
    await env.press("📋 Лог-каналы")


def _bot(send_error: BaseException | None = None) -> SimpleNamespace:
    send = AsyncMock()
    if send_error is not None:
        send.side_effect = send_error
    return SimpleNamespace(send_message=send, session=SimpleNamespace(close=AsyncMock()))


async def _install_bot(monkeypatch: pytest.MonkeyPatch, bot: Any) -> None:
    async def build(settings: Any) -> Any:
        return bot

    monkeypatch.setattr(lc, "build_log_bot_session", build)


class _LogRecorder:
    """``lc._log`` replacement: structlog ``capture_logs`` is unreliable in a full unit run."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def _record(self, event: str, **fields: Any) -> None:
        self.events.append((event, fields))

    info = _record
    warning = _record


@pytest.fixture
def log_recorder(monkeypatch: pytest.MonkeyPatch) -> _LogRecorder:
    recorder = _LogRecorder()
    monkeypatch.setattr(lc, "_log", recorder)
    return recorder


def _failed_events(recorder: _LogRecorder) -> list[dict[str, Any]]:
    return [fields for event, fields in recorder.events if event == "tenant_log_test_send_failed"]


_ToastBot = PopupRecorderBot
#: Historical alias of the shared «Telegram refuses the popup» fake (BF1 F5-A tests below).
_MuteAnswerBot = MutePopupRecorderBot


# --- card button --------------------------------------------------------------------------


async def test_card_button_is_visible_only_with_tenants_manage_and_a_live_shop() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop], manage=False), [shop])
    await env.start()
    await env.press("Магазины")
    await env.press("Shop A (shop-a)")
    assert "📋 Лог-каналы" not in env.buttons()
    await env.forge("t_card_back", "t_card_back", "t_log_channels")
    assert fake.calls == []

    shop_b = _tenant("Shop B", "shop-b")
    toast_bot = _ToastBot()
    env, fake, _ = _env(_manager([shop_b], manage=False), [shop_b])
    env.client.bot = toast_bot
    await env.start()
    await env.press("Магазины")
    await env.press("Shop B (shop-b)")
    # task-01b: without a management right «⚙️ Управление» (and its log-channels button) is not
    # rendered at all, so a forged id of that window reaches no handler - no service call.
    assert "Управление" not in env.buttons()
    await env.forge("t_card_back", "t_card_back", "t_log_channels")
    assert fake.calls == []

    env, fake, _ = _env(_manager([shop]), [shop])
    await _open_list(env, shop)
    assert env.text().startswith("<b>Магазин: Shop A</b>\n<b>Лог-каналы</b>")
    assert fake.calls[0][0] == "list_channels"

    deleted = _tenant("Gone", "gone", deleted=True)
    env, fake, _ = _env(_manager([deleted]), [deleted])
    await env.start()
    await env.press("Магазины")
    await env.press("Удалённые")
    await env.press("Gone (gone)")
    assert "📋 Лог-каналы" not in env.buttons()


# --- list / stream windows --------------------------------------------------------------


async def test_list_shows_four_streams_with_states_and_back_returns_to_card() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, _, _ = _env(
        _manager([shop]),
        [shop],
        channels=[_channel("clients", thread=7), _channel("catalog", enabled=False)],
    )
    await _open_list(env, shop)
    assert env.text().startswith("<b>Магазин: Shop A</b>\n<b>Лог-каналы</b>")
    assert env.messages.last_parse_mode == ParseMode.HTML
    assert [b for b in env.buttons() if b not in ("⬅️ Назад", "🏠 В меню")] == [
        CLIENTS,
        CATALOG,
        OPS,
        STOCK,
    ]
    await env.press("Назад")
    assert env.text().startswith("<b>Магазин: Shop A</b>")


async def test_stream_window_edit_chat_id_topic_and_toggle() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, rows = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    await _open_list(env, shop)
    await env.press(CLIENTS)
    assert env.text().startswith("<b>Магазин: Shop A</b>\n<b>Поток «Клиенты»</b>")
    assert env.messages.last_parse_mode == ParseMode.HTML
    expected_hint = (
        "Подсказка:\n"
        "• chat_id — отрицательное число вида -100…\n"
        "• топик — id темы форума (для обычных чатов не задаётся)\n"
        "• смена chat_id или топика включает поток\n"
        "Сообщения отправляет сервис-бот логов — он должен быть участником чата с правом "
        "отправки (для форума — управления темами)."
    )
    assert "Состояние: ✅ включён" in env.text()
    assert "chat_id: -1001234567890" in env.text() and "Топик форума: #7" in env.text()
    assert expected_hint in env.text()
    # stage B (buttons-emoji): «🆔 / #️⃣ / ❌ / ⏸ / 📤» anchors; the state goes to the text.
    assert env.buttons() == [
        "🆔 Задать chat_id",
        "#️⃣ Задать топик",
        "❌ Убрать топик",
        "⏸ Выключить",
        "📤 Тестовая отправка",
        "⬅️ Назад",
        "🏠 В меню",
    ]

    # New chat id: the topic of the old chat is dropped (W4-B3), the stream stays on.
    await env.press("Задать chat_id")
    assert env.text() == "<b>Магазин: Shop A</b>\n" + CHAT_ID_PROMPT  # F25: HTML-formatted
    await env.send("-1009876543210")
    assert _writes(fake, "set_channel") == [
        ["set_channel", ACTOR, shop.id, "clients", -1009876543210, UNSET]
    ]
    assert "chat_id: -1009876543210" in env.text() and "Топик форума" not in env.text()
    assert "Состояние: ✅ включён" in env.text()

    # Topic: invalid value -> notice, no call; "-12" -> notice; "12" -> saved.
    await env.press("Задать топик")
    assert "Изменение топика включает поток" in env.text()
    await env.send("abc")
    assert "Некорректный id топика" in env.text()
    await env.send("-12")
    assert "Некорректный id топика" in env.text()
    assert len(_writes(fake, "set_channel")) == 1
    await env.send("12")
    assert _writes(fake, "set_channel")[-1] == [
        "set_channel",
        ACTOR,
        shop.id,
        "clients",
        -1009876543210,
        12,
    ]
    assert "Топик форума: #12" in env.text()

    # Remove the topic: chat id kept, topic None; «Убрать топик» disappears.
    await env.press("Убрать топик")
    assert _writes(fake, "set_channel")[-1] == [
        "set_channel",
        ACTOR,
        shop.id,
        "clients",
        -1009876543210,
        None,
    ]
    assert "Топик форума" not in env.text() and "Убрать топик" not in env.buttons()

    # Off / on.
    await env.press("Выключить")
    assert _writes(fake, "set_enabled")[-1] == ["set_enabled", ACTOR, shop.id, "clients", False]
    assert "Состояние: ⛔ выключен" in env.text() and "Включить" in env.buttons()
    assert rows[0].is_enabled is False
    await env.press("Включить")
    assert _writes(fake, "set_enabled")[-1] == ["set_enabled", ACTOR, shop.id, "clients", True]
    assert "Состояние: ✅ включён" in env.text()

    await env.press("Назад")
    assert env.text().startswith("<b>Магазин: Shop A</b>\n<b>Лог-каналы</b>")
    assert "✅ Клиенты — -1009876543210" in env.buttons()


async def test_unconfigured_stream_chat_id_input_and_forged_toggle() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop])
    await _open_list(env, shop)
    await env.press(OPS)
    assert "Состояние: ⚪ не настроен" in env.text() and "chat_id:" not in env.text()
    assert env.buttons() == [
        "🆔 Задать chat_id",
        "📤 Тестовая отправка",
        "⬅️ Назад",
        "🏠 В меню",
    ]

    await env.press("Тестовая отправка")
    assert "Сначала задайте chat_id." in env.text()
    await env.forge("lc_test", "lc_test", "lc_toggle")
    assert "Лог-канал не настроен — сначала задайте chat_id." in env.text()
    await env.forge("lc_test", "lc_test", "lc_thread")
    assert "Состояние: ⚪ не настроен" in env.text()  # a toast, the window is not changed
    # only reads of the stream (handlers + re-renders), no mutation of any kind
    assert set(_touching(fake)) == {"get_channel"}
    assert not _writes(fake, "set_enabled") and not _writes(fake, "set_channel")

    # chat_id input: "-" keeps the channel (no clear), 0 is invalid, a valid id enables it.
    await env.press("Задать chat_id")
    await env.send("-")
    assert "chat_id нельзя очистить" in env.text()
    await env.send("0")
    assert "Некорректный chat_id" in env.text()
    assert not _writes(fake, "set_channel")
    await env.send("-1005")
    assert _writes(fake, "set_channel") == [["set_channel", ACTOR, shop.id, "ops", -1005, UNSET]]
    assert "Состояние: ✅ включён" in env.text() and "chat_id: -1005" in env.text()


def test_parse_required_chat_id_rules() -> None:
    assert parse_required_chat_id(" -1001234567890 ") == -1001234567890
    assert parse_required_chat_id("123") == 123
    with pytest.raises(lc.ChatIdClearNotAllowed):
        parse_required_chat_id("-")
    with pytest.raises(ValueError):
        parse_required_chat_id("0")
    with pytest.raises(ValueError):
        parse_required_chat_id("abc")


# --- service errors ------------------------------------------------------------------------


async def test_service_errors_are_shown_without_crashing() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients")])
    await _open_list(env, shop)
    await env.press(PLAIN)
    fake.errors["set_channel"] = ValidationError("bad", code="invalid_chat_id")
    await env.press("Задать chat_id")
    await env.send("-1009")
    assert env.text() == (
        "<b>Магазин: Shop A</b>\n"
        "Некорректный chat_id: введите целое число, например -1001234567890.\n\n" + CHAT_ID_PROMPT
    )
    await env.press("Назад")
    assert "Поток «Клиенты»" in env.text()
    fake.errors["set_enabled"] = PermissionDeniedError("no", code="permission_denied")
    await env.press("Выключить")
    assert error_text("permission_denied") in env.text()
    assert "Состояние: ✅ включён" in env.text()


# --- test send -----------------------------------------------------------------------------


async def test_test_send_without_token_reports_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    seen: list[Any] = []

    async def no_bot(settings: Any) -> None:
        seen.append(settings)
        return None

    monkeypatch.setattr(lc, "build_log_bot_session", no_bot)
    await _open_list(env, shop)
    await env.press(CLIENTS)
    await env.press("Тестовая отправка")
    assert seen == [env.container_settings]
    assert "⚠️ Сервис-бот логов не настроен (LOG_BOT_TOKEN пуст)" in env.text()
    assert not _writes(fake, "set_enabled") and not _writes(fake, "set_channel")


async def test_test_send_success_uses_log_bot_and_closes_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    bot = _bot()
    await _install_bot(monkeypatch, bot)
    await _open_list(env, shop)
    await env.press(CLIENTS)
    await env.press("Тестовая отправка")
    assert "✅ Тестовое сообщение отправлено" in env.text()
    bot.send_message.assert_awaited_once()
    args, kwargs = bot.send_message.await_args
    assert args[0] == -1001234567890 and kwargs == {"message_thread_id": 7}
    assert "🧪 Тестовое сообщение лог-канала" in args[1]
    assert "🏪 Магазин: Shop A" in args[1] and "📋 Поток: Клиенты" in args[1]
    assert "🕐 " in args[1] and "UTC" in args[1]
    bot.session.close.assert_awaited_once()
    assert not _writes(fake, "set_enabled") and not _writes(fake, "set_channel")


_METHOD: Any = cast(Any, SimpleNamespace())


@pytest.mark.parametrize(
    ("error", "fragment", "hidden", "description"),
    [
        (
            TelegramForbiddenError(_METHOD, "Forbidden: bot is not a member of the channel chat"),
            "Добавьте сервис-бота логов в группу",
            None,
            "Forbidden: bot is not a member of the channel chat",
        ),
        (
            TelegramBadRequest(_METHOD, "Bad Request: message thread not found"),
            "Проверьте id темы форума.",
            None,
            "Bad Request: message thread not found",
        ),
        (
            TelegramBadRequest(_METHOD, "Bad Request: chat not found"),
            "Проверьте chat_id и добавьте сервис-бота логов в чат.",
            None,
            "Bad Request: chat not found",
        ),
        (
            TelegramBadRequest(_METHOD, "Bad Request: have no rights to send a message"),
            "Проверьте chat_id, топик и права сервис-бота логов в чате.",
            None,
            "Bad Request: have no rights to send a message",
        ),
        (
            # W4-A2: the aiohttp text (host:port of the platform proxy) stays in the log only
            TelegramNetworkError(_METHOD, "Cannot connect to host proxy.internal:3128"),
            "Telegram недоступен: сетевая ошибка, повторите позже",
            "proxy.internal",
            "Cannot connect to host proxy.internal:3128",
        ),
        (
            TelegramNotFound(_METHOD, "Not Found: chat not found"),  # the generic APIError branch
            "повторите позже",
            None,
            "Not Found: chat not found",
        ),
        (
            TelegramUnauthorizedError(_METHOD, "Unauthorized"),  # the token revoked after the login
            "Токен сервис-бота логов невалиден — обратитесь к администратору платформы.",
            "Проверьте права сервис-бота логов",
            "Unauthorized",
        ),
        (RuntimeError("boom"), "RuntimeError", "boom", "boom"),  # the unexpected branch
    ],
)
async def test_test_send_failures_show_hint_keep_channel_and_are_logged(
    monkeypatch: pytest.MonkeyPatch,
    log_recorder: _LogRecorder,
    error: BaseException,
    fragment: str,
    hidden: str | None,
    description: str,
) -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, rows = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    bot = _bot(error)
    await _install_bot(monkeypatch, bot)
    await _open_list(env, shop)
    await env.press(CLIENTS)
    await env.press("Тестовая отправка")
    assert "❌ Не удалось отправить: " in env.text() and fragment in env.text()
    if hidden is not None:
        assert hidden not in env.text()
    assert rows[0].is_enabled is True
    assert not _writes(fake, "set_enabled") and not _writes(fake, "set_channel")
    bot.session.close.assert_awaited_once()
    # (f) / W4-A1≡B1: every branch of the refusal writes the warning, nothing else is logged
    assert _failed_events(log_recorder) == [
        {
            "tenant_id": str(shop.id),
            "stream": "clients",
            "chat_id": -1001234567890,
            "message_thread_id": 7,
            "error_type": type(error).__name__,
            "description": description,
        }
    ]
    assert [event for event, _ in log_recorder.events] == ["tenant_log_test_send_failed"]


@pytest.mark.parametrize(
    ("error", "shown", "hidden", "hint"),
    [
        (RuntimeError("Unauthorized"), "RuntimeError", "Unauthorized", None),
        (
            TelegramUnauthorizedError(_METHOD, "Unauthorized"),
            "Unauthorized",
            None,
            "Токен сервис-бота логов невалиден — обратитесь к администратору платформы.",
        ),
    ],
)
async def test_test_send_login_failure_is_reported_and_logged(
    monkeypatch: pytest.MonkeyPatch,
    log_recorder: _LogRecorder,
    error: BaseException,
    shown: str,
    hidden: str | None,
    hint: str | None,
) -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients")])

    async def build(settings: Any) -> Any:
        raise error

    monkeypatch.setattr(lc, "build_log_bot_session", build)
    await _open_list(env, shop)
    await env.press(PLAIN)
    await env.press("Тестовая отправка")
    assert f"❌ Не удалось отправить: {shown}" in env.text()
    if hidden is not None:  # W4-A2: the raw text of a non-Telegram error goes to the log only
        assert hidden not in env.text()
    if hint is not None:  # W4-B11: an invalid token is the platform administrator's matter
        assert hint in env.text()
    assert not _writes(fake, "set_enabled") and not _writes(fake, "set_channel")
    assert _failed_events(log_recorder) == [
        {
            "tenant_id": str(shop.id),
            "stream": "clients",
            "chat_id": -1001234567890,
            "message_thread_id": None,
            "error_type": type(error).__name__,
            "description": "Unauthorized",
        }
    ]


def test_describe_hides_internal_details_and_keeps_them_for_the_log() -> None:
    """W4-A2: a non-Telegram error is shown by its type, a network error by a fixed text; the raw
    description goes to the log."""
    network = TelegramNetworkError(_METHOD, "Cannot connect to host proxy.internal:3128")
    assert lc._describe(RuntimeError("host:port")) == "RuntimeError"
    assert lc._describe(TimeoutError()) == "TimeoutError"
    assert lc._describe(network) == "Telegram недоступен: сетевая ошибка, повторите позже"
    assert lc._detail(network) == "Cannot connect to host proxy.internal:3128"
    assert lc._detail(RuntimeError("host:port")) == "host:port"
    assert lc._detail(TimeoutError()) == "TimeoutError"
    assert lc._describe(TelegramForbiddenError(_METHOD, "Forbidden: x")) == "Forbidden: x"
    long = TelegramBadRequest(_METHOD, "Bad Request: " + "x" * 300)
    assert len(lc._describe(long)) == 200 and lc._describe(long).endswith("…")


async def test_test_send_timeout_reports_unanswered_telegram_and_closes_session(
    monkeypatch: pytest.MonkeyPatch, log_recorder: _LogRecorder
) -> None:
    """W4-B4: the send is bounded by ``_TEST_TIMEOUT``; the session is closed, the channel kept."""
    monkeypatch.setattr(lc, "_TEST_TIMEOUT", 0.01)
    shop = _tenant("Shop A", "shop-a")
    env, fake, rows = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    bot = _bot()

    async def slow(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(1)

    bot.send_message = slow
    await _install_bot(monkeypatch, bot)
    await _open_list(env, shop)
    await env.press(CLIENTS)
    await env.press("Тестовая отправка")
    assert "❌ Не удалось отправить: TimeoutError" in env.text()
    assert "Telegram не отвечает, повторите позже" in env.text()
    bot.session.close.assert_awaited_once()
    assert rows[0].is_enabled is True
    assert not _writes(fake, "set_enabled") and not _writes(fake, "set_channel")
    assert _failed_events(log_recorder) == [
        {
            "tenant_id": str(shop.id),
            "stream": "clients",
            "chat_id": -1001234567890,
            "message_thread_id": 7,
            "error_type": "TimeoutError",
            "description": "TimeoutError",
        }
    ]


async def test_test_send_login_timeout_is_reported(
    monkeypatch: pytest.MonkeyPatch, log_recorder: _LogRecorder
) -> None:
    """W4-B4: the login (``get_me``) is bounded by ``_TEST_TIMEOUT`` as well."""
    monkeypatch.setattr(lc, "_TEST_TIMEOUT", 0.01)
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients")])

    async def slow_build(settings: Any) -> Any:
        await asyncio.sleep(1)  # ``get_me()`` does not answer
        return _bot()

    monkeypatch.setattr(lc, "build_log_bot_session", slow_build)
    await _open_list(env, shop)
    await env.press(PLAIN)
    await env.press("Тестовая отправка")
    assert "❌ Не удалось отправить: TimeoutError" in env.text()
    assert "Telegram не отвечает, повторите позже" in env.text()
    assert not _writes(fake, "set_enabled") and not _writes(fake, "set_channel")
    assert [fields["error_type"] for fields in _failed_events(log_recorder)] == ["TimeoutError"]


async def test_test_send_on_switched_off_channel_sends_and_keeps_it_off(
    monkeypatch: pytest.MonkeyPatch, log_recorder: _LogRecorder
) -> None:
    """W4-B6 (a): «Тест» works for a switched-off channel and leaves it ⛔; (f): the sent event."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, rows = _env(_manager([shop]), [shop], channels=[_channel("catalog", enabled=False)])
    bot = _bot()
    await _install_bot(monkeypatch, bot)
    await _open_list(env, shop)
    await env.press(CATALOG)
    assert "Состояние: ⛔ выключен" in env.text() and "Тестовая отправка" in env.buttons()
    await env.press("Тестовая отправка")
    assert "✅ Тестовое сообщение отправлено" in env.text()
    args, kwargs = bot.send_message.await_args
    assert args[0] == -1001234567890 and kwargs == {"message_thread_id": None}
    assert rows[0].is_enabled is False
    assert not _writes(fake, "set_enabled") and not _writes(fake, "set_channel")
    bot.session.close.assert_awaited_once()
    assert log_recorder.events == [
        (
            "tenant_log_test_sent",
            {
                "tenant_id": str(shop.id),
                "stream": "catalog",
                "chat_id": -1001234567890,
                "thread_id": None,
            },
        )
    ]


async def test_topic_change_of_a_switched_off_stream_switches_it_on() -> None:
    """W4-B6 (b) / W4-A3≡B2: documented W1 semantics - «Убрать топик» and a new topic go through
    ``set_channel`` and switch the stream on; the prompt tells about it."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, rows = _env(
        _manager([shop]), [shop], channels=[_channel("clients", thread=7, enabled=False)]
    )
    await _open_list(env, shop)
    await env.press("⛔ Клиенты — -1001234567890, топик #7")
    assert "Состояние: ⛔ выключен" in env.text() and "Убрать топик" in env.buttons()
    await env.press("Убрать топик")
    assert _writes(fake, "set_channel") == [
        ["set_channel", ACTOR, shop.id, "clients", -1001234567890, None]
    ]
    assert "Состояние: ✅ включён" in env.text() and rows[0].is_enabled is True

    await env.press("Выключить")
    assert rows[0].is_enabled is False
    await env.press("Задать топик")
    assert "Изменение топика включает поток" in env.text()
    await env.send("9")
    assert _writes(fake, "set_channel")[-1] == [
        "set_channel",
        ACTOR,
        shop.id,
        "clients",
        -1001234567890,
        9,
    ]
    assert "Состояние: ✅ включён" in env.text() and rows[0].is_enabled is True
    assert _writes(fake, "set_enabled") == [["set_enabled", ACTOR, shop.id, "clients", False]]


async def test_topic_handlers_of_a_vanished_channel_report_not_configured() -> None:
    """W4-B6 (c): the channel disappeared between the window and the input / the button."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, rows = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    await _open_list(env, shop)
    await env.press(CLIENTS)
    await env.press("Задать топик")
    rows.clear()
    await env.send("12")
    assert "Лог-канал не настроен — сначала задайте chat_id." in env.text()
    assert "Введите id темы форума" in env.text()  # stays in the input window
    assert not _writes(fake, "set_channel")

    rows.append(_channel("clients", thread=7))
    await env.press("Назад")
    assert "Убрать топик" in env.buttons()
    rows.clear()
    await env.press("Убрать топик")
    assert "Лог-канал не настроен — сначала задайте chat_id." in env.text()
    assert "Состояние: ⚪ не настроен" in env.text()
    assert not _writes(fake, "set_channel")


async def test_service_refusal_on_read_renders_the_refusal_window() -> None:
    """W4-B5 / (e): a refused ``get_channel`` is not shown as «not configured»; «Тест» keeps the
    refusal instead of «Сначала задайте chat_id.», nothing is mutated."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    await _open_list(env, shop)
    await env.press(CLIENTS)
    assert "Тестовая отправка" in env.buttons()
    # the permission is refused (e.g. cache desync) while the dialog is open
    fake.errors["get_channel"] = PermissionDeniedError("no", code="permission_denied")
    await env.forge("lc_back", "lc_back", "lc_thread")
    assert env.text() == "<b>Магазин: Shop A</b>\n" + error_text("permission_denied")
    assert env.buttons() == ["⬅️ Назад", "🏠 В меню"]
    await env.forge("lc_back", "lc_back", "lc_test")
    assert env.text() == "<b>Магазин: Shop A</b>\n" + error_text("permission_denied")
    assert "Сначала задайте chat_id" not in env.text()
    assert set(_touching(fake)) == {"get_channel"}  # reads only, nothing was changed


@pytest.mark.parametrize("button", ["lc_toggle", "lc_thread_clear"])
async def test_service_refusal_on_read_is_kept_by_toggle_and_thread_clear(button: str) -> None:
    """W4-B5 / (e) for the mutations (fix-plan 3): a refused ``get_channel`` in ``on_toggle`` /
    ``on_thread_clear`` keeps the refusal notice - «Лог-канал не настроен» must not replace it;
    nothing is mutated."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    await _open_list(env, shop)
    await env.press(CLIENTS)
    fake.errors["get_channel"] = PermissionDeniedError("no", code="permission_denied")
    await env.forge("lc_test", "lc_test", button)
    assert env.text() == "<b>Магазин: Shop A</b>\n" + error_text("permission_denied")
    assert "Лог-канал не настроен" not in env.text()
    assert set(_touching(fake)) == {"get_channel"}  # reads only, nothing was changed


# --- server-side scope checks ---------------------------------------------------------------


async def test_forged_stream_id_and_lost_permission_are_refused() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients")])
    await _open_list(env, shop)
    await env.forge("lc_sel:clients", "clients", "bogus")
    assert env.text().startswith("<b>Магазин: Shop A</b>\n<b>Лог-каналы</b>")
    assert _touching(fake) == []  # only list reads; the stream window was not opened

    await env.press(PLAIN)
    assert "Поток «Клиенты»" in env.text()
    env.snapshot = PermissionSnapshot(user_id=uuid4())  # every right revoked mid-dialog
    await env.press("Тестовая отправка")
    assert env.text() == "Нет доступа." and env.buttons() == ["⬅️ Назад", "🏠 В меню"]
    await env.forge("lc_back", "lc_back", "lc_toggle")
    assert _touching(fake) == ["get_channel"]  # nothing new after the revocation
    await env.press("Назад")
    assert env.text() == "Нет доступа." and env.buttons() == ["⬅️ Назад", "🏠 В меню"]


async def test_stale_dialog_of_a_vanished_tenant_is_refused() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients")])
    await _open_list(env, shop)
    await env.press(PLAIN)
    assert _touching(fake) == ["get_channel"]
    del env.store[shop.id]  # deleted / foreign id: ``load_tenant`` answers None
    await env.press("Тестовая отправка")
    assert env.text() == "Магазин не найден." and env.buttons() == ["⬅️ Назад", "🏠 В меню"]
    await env.forge("lc_back", "lc_back", "lc_toggle")
    assert _touching(fake) == ["get_channel"]  # no read / mutation of the stale shop
    await env.press("Назад")
    assert env.text() == "Магазин не найден."

    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients")])
    await _open_list(env, shop)
    await env.press(PLAIN)
    await env.press("Задать топик")
    del env.store[shop.id]
    await env.send("12")
    assert "Магазин не найден." in env.text()
    # (stream window render + «Задать топик» check) - nothing after the shop vanished
    assert not _writes(fake, "set_channel")
    assert _touching(fake) == ["get_channel", "get_channel"]
    await env.press("Назад")
    assert env.text() == "Магазин не найден."


# --- «В меню» of every new window ----------------------------------------------------------


async def test_menu_button_in_list_stream_and_input_windows() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, _, _ = _env(_manager([shop]), [shop], channels=[_channel("clients")])
    await _open_list(env, shop)
    await env.press("В меню")
    assert "Магазины" in env.buttons() and "Лог-каналы" not in env.text()

    await env.press("Магазины")
    await env.press("Shop A (shop-a)")
    await env.press(".*Управление.*", regex=True)  # task-01b: inside «⚙️ Управление»
    await env.press("📋 Лог-каналы")
    await env.press(PLAIN)
    await env.press("В меню")
    assert "Магазины" in env.buttons() and "Поток «Клиенты»" not in env.text()

    await env.press("Магазины")
    await env.press("Shop A (shop-a)")
    await env.press(".*Управление.*", regex=True)  # task-01b: inside «⚙️ Управление»
    await env.press("📋 Лог-каналы")
    await env.press(PLAIN)
    await env.press("Задать chat_id")
    await env.press("В меню")
    assert "Магазины" in env.buttons() and "Введите chat_id" not in env.text()

    await env.press("Магазины")
    await env.press("Shop A (shop-a)")
    await env.press(".*Управление.*", regex=True)  # task-01b: inside «⚙️ Управление»
    await env.press("📋 Лог-каналы")
    await env.press(PLAIN)
    await env.press("Задать топик")  # (d): «В меню» from the topic input
    assert "Введите id темы форума" in env.text()
    await env.press("В меню")
    assert "Магазины" in env.buttons() and "Введите id темы форума" not in env.text()


# --- F5-A: button outcomes are repeated as callback popups --------------------------------


def _toast(env: Env) -> _ToastBot:
    """The master bot fake keeping the popups (alerts / toasts) of the ``Env``."""
    bot = _ToastBot()
    env.client.bot = bot
    return bot


async def test_popup_helpers_tolerate_a_manager_without_event() -> None:
    """Integration handler-level tests pass a manager stub without ``event``: the notice is
    still written, nothing is answered, no ``AttributeError`` (BF1 fix-wave)."""
    manager = SimpleNamespace(dialog_data={})
    await notice_and_alert(cast(Any, manager), "Готово.", alert=False)
    assert manager.dialog_data == {NOTICE_KEY: "Готово."}
    await popup_of_mutate(cast(Any, manager), ok=True)  # nothing to answer: no raise


async def test_test_send_without_chat_id_alerts() -> None:
    """«Сначала задайте chat_id.» stays as the notice and is repeated as an alert."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop])  # no channel configured
    toast_bot = _toast(env)
    await _open_list(env, shop)
    await env.press(OPS)
    await env.press("Тестовая отправка")
    assert "Сначала задайте chat_id." in env.text()
    assert toast_bot.popups == [("Сначала задайте chat_id.", True)]
    assert not _writes(fake, "set_enabled") and not _writes(fake, "set_channel")


async def test_test_send_failure_alerts_with_one_line_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed test send: the notice keeps its two lines, the alert is the same text on one
    line (no newlines, <= 200 characters)."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    await _install_bot(
        monkeypatch,
        _bot(TelegramForbiddenError(_METHOD, "Forbidden: bot is not a member of the channel chat")),
    )
    toast_bot = _toast(env)
    await _open_list(env, shop)
    await env.press(CLIENTS)
    await env.press("Тестовая отправка")
    assert (
        "❌ Не удалось отправить: Forbidden: bot is not a member of the channel chat\n"
        "Добавьте сервис-бота логов в группу"
    ) in env.text()
    assert len(toast_bot.popups) == 1
    text, alert = toast_bot.popups[0]
    assert alert is True and "\n" not in text and len(text) <= ALERT_LIMIT
    assert text == (  # B5: the hint goes first, the result line follows
        "Добавьте сервис-бота логов в группу с правом отправки сообщений (для форума — управления "
        "темами). ❌ Не удалось отправить: Forbidden: bot is not a member of the channel chat"
    )


async def test_test_send_without_token_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    """«Сервис-бот логов не настроен» - the notice and an alert with the same msgid."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])

    async def no_bot(settings: Any) -> None:
        return None

    monkeypatch.setattr(lc, "build_log_bot_session", no_bot)
    toast_bot = _toast(env)
    await _open_list(env, shop)
    await env.press(CLIENTS)
    await env.press("Тестовая отправка")
    notice = (
        "⚠️ Сервис-бот логов не настроен (LOG_BOT_TOKEN пуст) — "
        "обратитесь к администратору платформы."
    )
    assert notice in env.text()
    assert toast_bot.popups == [(notice, True)]
    assert not _writes(fake, "set_enabled")


async def test_test_send_success_toasts(monkeypatch: pytest.MonkeyPatch) -> None:
    """A successful test send: the notice and a toast (``show_alert=False``)."""
    shop = _tenant("Shop A", "shop-a")
    env, _, _ = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    await _install_bot(monkeypatch, _bot())
    toast_bot = _toast(env)
    await _open_list(env, shop)
    await env.press(CLIENTS)
    await env.press("Тестовая отправка")
    assert "✅ Тестовое сообщение отправлено" in env.text()
    assert toast_bot.popups == [("✅ Тестовое сообщение отправлено", False)]


async def test_toggle_refusal_alerts_and_success_toasts() -> None:
    """A refused toggle is an alert, a successful one a toast (the whole popup list, B7)."""
    """«Включить»/«Выключить»: a refused service -> notice + alert (the window stays); a success
    -> a toast; a vanished channel -> the «не настроен» notice + alert."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, rows = _env(_manager([shop]), [shop], channels=[_channel("clients")])
    toast_bot = _toast(env)
    await _open_list(env, shop)
    await env.press(PLAIN)
    fake.errors["set_enabled"] = PermissionDeniedError("no", code="permission_denied")
    await env.press("Выключить")
    assert error_text("permission_denied") in env.text()
    assert toast_bot.popups == [(error_text("permission_denied"), True)]
    assert "Состояние: ✅ включён" in env.text()

    fake.errors.pop("set_enabled")
    await env.press("Выключить")
    assert toast_bot.popups == [
        (error_text("permission_denied"), True),
        ("Готово.", False),
    ]
    assert "Готово." in env.text() and "Состояние: ⛔ выключен" in env.text()

    rows.clear()  # the channel vanished: «Лог-канал не настроен» as the notice and the alert
    await env.forge("lc_back", "lc_back", "lc_toggle")
    assert error_text("log_channel_not_found") in env.text()
    assert toast_bot.popups == [
        (error_text("permission_denied"), True),
        ("Готово.", False),
        (error_text("log_channel_not_found"), True),
    ]
    assert not _writes(fake, "set_channel")


async def test_thread_clear_keeps_the_service_refusal_as_notice_and_alert() -> None:
    """«Убрать топик» with a refused ``get_channel``: the refusal is the notice AND the alert
    (not «Лог-канал не настроен»), nothing is mutated."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    toast_bot = _toast(env)
    await _open_list(env, shop)
    await env.press(CLIENTS)
    fake.errors["get_channel"] = PermissionDeniedError("no", code="permission_denied")
    await env.forge("lc_test", "lc_test", "lc_thread_clear")
    assert env.text() == "<b>Магазин: Shop A</b>\n" + error_text("permission_denied")
    assert "Лог-канал не настроен" not in env.text()
    assert toast_bot.popups == [(error_text("permission_denied"), True)]
    assert set(_touching(fake)) == {"get_channel"}


async def test_failed_popup_answer_does_not_break_handler() -> None:
    """Telegram refusing the popup (an expired callback) must not fail the handler - the
    notice is still rendered and the window stays."""
    shop = _tenant("Shop A", "shop-a")
    env, _, _ = _env(_manager([shop]), [shop])
    env.client.bot = _MuteAnswerBot()
    await _open_list(env, shop)
    await env.press(OPS)
    await env.press("Тестовая отправка")
    assert "Сначала задайте chat_id." in env.text()
    assert "Поток «Операции»" in env.text()


def test_alert_text_is_one_plain_line_and_cut() -> None:
    assert alert_text("a\n\nb   c") == "a b c"
    assert alert_text(" " + "x" * 150 + " ") == "x" * 150
    cut = alert_text("a" * 250)
    assert cut == "a" * 199 + "…" and len(cut) == ALERT_LIMIT == 200


async def test_test_send_alert_keeps_hint_with_long_description(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5 / should-9: a 200-character Telegram description must not push the hint out of the
    alert - the popup starts with the hint, the notice keeps the result first."""
    shop = _tenant("Shop A", "shop-a")
    env, _, _ = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    await _install_bot(monkeypatch, _bot(TelegramBadRequest(_METHOD, "Bad Request: " + "x" * 190)))
    toast_bot = _toast(env)
    await _open_list(env, shop)
    await env.press(CLIENTS)
    await env.press("Тестовая отправка")
    assert "❌ Не удалось отправить: Bad Request: xxxx" in env.text()
    text, alert = toast_bot.popups[-1]
    assert alert is True and len(text) <= ALERT_LIMIT
    assert text.startswith("Проверьте chat_id, топик и права сервис-бота логов в чате.")
    assert "❌ Не удалось отправить: Bad Request: xxxx" in text


CHAT_ID_PROMPT = "\n".join(
    (
        _("Введите <b>chat_id</b> группы или канала числом, например <code>-1001234567890</code>."),
        _("Сервис-бот логов должен быть участником чата."),
        _("При смене <b>chat_id</b> топик сбрасывается — задайте его заново при необходимости."),
        _("<b>chat_id</b> нельзя очистить — поток отключается кнопкой «Выключить»."),
    )
)


async def test_dash_in_the_topic_input_resets_the_topic_with_an_explicit_none() -> None:
    """TP-1: «-» in the topic input is an explicit reset (``None``, not ``UNSET``)."""
    shop = _tenant("Shop A", "shop-a")
    env, fake, rows = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    await _open_list(env, shop)
    await env.press(r".*Клиенты.*", regex=True)
    await env.press("Задать топик")
    await env.send("-")
    assert _writes(fake, "set_channel") == [
        ["set_channel", ACTOR, shop.id, "clients", -1001234567890, None]
    ]
    assert rows[0].message_thread_id is None and rows[0].is_enabled is True
