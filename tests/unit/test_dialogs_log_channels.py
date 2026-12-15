"""«Лог-каналы» dialog of the shop card (tenant-log-streams W4) through the Master Bot harness.

Services are fakes resolved through the stub Dishka container of ``tests/unit/_master_bot_env.py``;
forged callbacks rewrite ``callback_data`` of a rendered button (``when`` is render-only), and
``CheckedMessageManager`` fails any button longer than 64 bytes.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
)

from app.modules.iam.permissions import TENANTS_MANAGE
from app.modules.iam.presentation.tg_master import log_channels as lc
from app.modules.iam.presentation.tg_master.log_channels import parse_required_chat_id
from app.modules.iam.snapshot import PermissionSnapshot
from app.shared_kernel.domain.exceptions import PermissionDeniedError, ValidationError
from app.shared_kernel.presentation.tg_master.common import error_text
from tests.unit._master_bot_env import ACTOR, Env, Recorder, _tenant

CLIENTS = "✅ Клиенты — -1001234567890, топик #7"
CATALOG = "⛔ Каталог — -1001234567890"
OPS = "⚪ Операции — не настроен"
#: The clients stream without a topic.
PLAIN = "✅ Клиенты — -1001234567890"


def _channel(
    stream: str,
    chat_id: int = -1001234567890,
    thread: int | None = None,
    enabled: bool = True,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(), stream=stream, chat_id=chat_id, message_thread_id=thread, is_enabled=enabled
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
        actor: int, tenant_id: UUID, stream: str, chat_id: int, thread: int | None = None
    ) -> Any:
        row = next((c for c in rows if c.stream == stream), None)
        if row is None:
            row = _channel(stream, chat_id, thread)
            rows.append(row)
        else:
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

    env, fake, _ = _env(_manager([shop]), [shop])
    await _open_list(env, shop)
    assert env.text().startswith("<b>Лог-каналы магазина «Shop A»</b>")
    assert fake.calls[0][0] == "list_channels"

    deleted = _tenant("Gone", "gone", deleted=True)
    env, fake, _ = _env(_manager([deleted]), [deleted])
    await env.start()
    await env.press("Магазины")
    await env.press("Удалённые магазины")
    await env.press("Gone (gone)")
    assert "📋 Лог-каналы" not in env.buttons()


# --- list / stream windows --------------------------------------------------------------


async def test_list_shows_three_streams_with_states_and_back_returns_to_card() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, _, _ = _env(
        _manager([shop]),
        [shop],
        channels=[_channel("clients", thread=7), _channel("catalog", enabled=False)],
    )
    await _open_list(env, shop)
    env.assert_html_heading("<b>Лог-каналы магазина «Shop A»</b>")
    assert [b for b in env.buttons() if b not in ("Назад", "В меню")] == [CLIENTS, CATALOG, OPS]
    await env.press("Назад")
    assert env.text().startswith("<b>Магазин: Shop A</b>")


async def test_stream_window_edit_chat_id_topic_and_toggle() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, rows = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    await _open_list(env, shop)
    await env.press(CLIENTS)
    env.assert_html_heading("<b>Поток «Клиенты»</b>")
    assert "Состояние: ✅ включён" in env.text()
    assert "chat_id: -1001234567890" in env.text() and "Топик форума: #7" in env.text()
    assert env.buttons() == [
        "Задать chat_id",
        "Задать топик",
        "Убрать топик",
        "Выключить",
        "Тестовая отправка",
        "Назад",
        "В меню",
    ]

    # New chat id: the topic is kept, the stream stays on.
    await env.press("Задать chat_id")
    assert "Введите chat_id" in env.text()
    await env.send("-1009876543210")
    assert _writes(fake, "set_channel") == [
        ["set_channel", ACTOR, shop.id, "clients", -1009876543210, 7]
    ]
    assert "chat_id: -1009876543210" in env.text() and "Топик форума: #7" in env.text()

    # Topic: invalid value -> notice, no call; "-12" -> notice; "12" -> saved.
    await env.press("Задать топик")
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
    assert env.text().startswith("<b>Лог-каналы магазина «Shop A»</b>")
    assert "✅ Клиенты — -1009876543210" in env.buttons()


async def test_unconfigured_stream_chat_id_input_and_forged_toggle() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop])
    await _open_list(env, shop)
    await env.press(OPS)
    assert "Состояние: ⚪ не настроен" in env.text() and "chat_id:" not in env.text()
    assert env.buttons() == ["Задать chat_id", "Тестовая отправка", "Назад", "В меню"]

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
    assert _writes(fake, "set_channel") == [["set_channel", ACTOR, shop.id, "ops", -1005, None]]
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
    assert "Некорректный chat_id" in env.text() and "Введите chat_id" in env.text()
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


@pytest.mark.parametrize(
    ("error", "fragment"),
    [
        (
            TelegramForbiddenError(
                cast(Any, SimpleNamespace()),
                "Forbidden: bot is not a member of the channel chat",
            ),
            "Добавьте сервис-бота логов в группу",
        ),
        (
            TelegramBadRequest(
                cast(Any, SimpleNamespace()), "Bad Request: message thread not found"
            ),
            "Проверьте id темы форума.",
        ),
        (
            TelegramBadRequest(cast(Any, SimpleNamespace()), "Bad Request: chat not found"),
            "Проверьте chat_id и добавьте сервис-бота логов в чат.",
        ),
        (
            TelegramBadRequest(
                cast(Any, SimpleNamespace()), "Bad Request: have no rights to send a message"
            ),
            "Проверьте chat_id, топик и права сервис-бота логов в чате.",
        ),
        (
            TelegramNetworkError(cast(Any, SimpleNamespace()), "Connection reset"),
            "повторите позже",
        ),
    ],
)
async def test_test_send_telegram_errors_show_hint_and_keep_channel(
    monkeypatch: pytest.MonkeyPatch, error: BaseException, fragment: str
) -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, rows = _env(_manager([shop]), [shop], channels=[_channel("clients", thread=7)])
    bot = _bot(error)
    await _install_bot(monkeypatch, bot)
    await _open_list(env, shop)
    await env.press(CLIENTS)
    await env.press("Тестовая отправка")
    assert "❌ Не удалось отправить: " in env.text() and fragment in env.text()
    assert rows[0].is_enabled is True
    assert not _writes(fake, "set_enabled") and not _writes(fake, "set_channel")
    bot.session.close.assert_awaited_once()


async def test_test_send_login_failure_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    shop = _tenant("Shop A", "shop-a")
    env, _, _ = _env(_manager([shop]), [shop], channels=[_channel("clients")])

    async def build(settings: Any) -> Any:
        raise RuntimeError("Unauthorized")

    monkeypatch.setattr(lc, "build_log_bot_session", build)
    await _open_list(env, shop)
    await env.press(PLAIN)
    await env.press("Тестовая отправка")
    assert "❌ Не удалось отправить: Unauthorized" in env.text()


# --- server-side scope checks ---------------------------------------------------------------


async def test_forged_stream_id_and_lost_permission_are_refused() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients")])
    await _open_list(env, shop)
    await env.forge("lc_sel:clients", "clients", "bogus")
    assert env.text().startswith("<b>Лог-каналы магазина «Shop A»</b>")
    assert _touching(fake) == []  # only list reads; the stream window was not opened

    await env.press(PLAIN)
    assert "Поток «Клиенты»" in env.text()
    env.snapshot = PermissionSnapshot(user_id=uuid4())  # every right revoked mid-dialog
    await env.press("Тестовая отправка")
    assert env.text() == "Нет доступа." and env.buttons() == ["Назад", "В меню"]
    await env.forge("lc_back", "lc_back", "lc_toggle")
    assert _touching(fake) == ["get_channel"]  # nothing new after the revocation
    await env.press("Назад")
    assert env.text() == "Нет доступа." and env.buttons() == ["Назад", "В меню"]


async def test_stale_dialog_of_a_vanished_tenant_is_refused() -> None:
    shop = _tenant("Shop A", "shop-a")
    env, fake, _ = _env(_manager([shop]), [shop], channels=[_channel("clients")])
    await _open_list(env, shop)
    await env.press(PLAIN)
    assert _touching(fake) == ["get_channel"]
    del env.store[shop.id]  # deleted / foreign id: ``load_tenant`` answers None
    await env.press("Тестовая отправка")
    assert env.text() == "Магазин не найден." and env.buttons() == ["Назад", "В меню"]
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
    await env.press("📋 Лог-каналы")
    await env.press(PLAIN)
    await env.press("В меню")
    assert "Магазины" in env.buttons() and "Поток «Клиенты»" not in env.text()

    await env.press("Магазины")
    await env.press("Shop A (shop-a)")
    await env.press("📋 Лог-каналы")
    await env.press(PLAIN)
    await env.press("Задать chat_id")
    await env.press("В меню")
    assert "Магазины" in env.buttons() and "Введите chat_id" not in env.text()
