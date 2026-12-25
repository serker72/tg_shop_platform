"""F6/BF3 (owner's decision (a)): a REFUSAL on a text input of a Master Bot dialog is answered
with ONE reply to the user's message (a modal alert exists for ``answerCallbackQuery`` only)
plus the notice in the window; a valid input sends nothing."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

from aiogram.types import Chat, Message

from app.shared_kernel.presentation.tg_master.common import (
    NOTICE_KEY,
    NOTICE_POPUP_KEY,
    input_popup,
    notice_and_alert,
    popup_of_mutate,
)
from tests.unit._master_bot_env import _tenant
from tests.unit.test_notice_popups import _open_card


def _message(message_id: int = 42) -> Message:
    """A user's message whose ``reply`` is recorded (``Message`` methods can not be subclassed
    as fields, so the mock is set into the instance dictionary)."""
    message = Message.model_construct(
        message_id=message_id,
        date=datetime(2026, 12, 18, tzinfo=UTC),
        chat=Chat(id=1, type="private"),
    )
    object.__setattr__(message, "reply", AsyncMock())
    return message


def _manager(event: Any, data: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(
        event=event, middleware_data=data if data is not None else {}, dialog_data={}
    )


async def test_refusal_is_one_reply_to_the_users_message() -> None:
    message = _message()
    await input_popup(
        _manager(message), "Некорректный порядок: целое число.\nОт 0 до 1000000.", alert=True
    )
    cast("Any", message).reply.assert_awaited_once_with(
        "Некорректный порядок: целое число.\nОт 0 до 1000000.",
        allow_sending_without_reply=True,
    )


async def test_valid_input_sends_nothing() -> None:
    message = _message()
    await input_popup(_manager(message), "Готово.", alert=False)
    cast("Any", message).reply.assert_not_awaited()


async def test_one_reply_per_input_however_many_times_the_notice_is_written() -> None:
    manager = _manager(_message())
    await notice_and_alert(manager, "Некорректный chat_id.")
    await popup_of_mutate(manager, ok=False)  # the same notice once more within the update
    assert manager.dialog_data[NOTICE_KEY] == "Некорректный chat_id."  # the notice stays
    assert manager.middleware_data[NOTICE_POPUP_KEY] == 42
    cast("Any", manager.event).reply.assert_awaited_once()


async def test_every_new_input_is_answered_again() -> None:
    data: dict[str, Any] = {}  # one aiogram-dialog update -> the next one has its own data
    first, second = _message(42), _message(43)
    await notice_and_alert(_manager(first, data), "Первый отказ.")
    await notice_and_alert(_manager(second, data), "Второй отказ.")
    cast("Any", first).reply.assert_awaited_once_with(
        "Первый отказ.", allow_sending_without_reply=True
    )
    cast("Any", second).reply.assert_awaited_once_with(
        "Второй отказ.", allow_sending_without_reply=True
    )


async def test_helpers_tolerate_a_manager_without_a_message_event() -> None:
    for event in (None, SimpleNamespace(message_id=1), SimpleNamespace(id="cb")):
        manager = _manager(event)
        await input_popup(manager, "x", alert=True)
        await notice_and_alert(manager, "x")
        assert manager.middleware_data == {}


async def test_invalid_text_input_in_the_dialog_gets_one_reply_and_the_notice() -> None:
    """The real path (``Env.send`` -> ``TextInput`` handler -> ``Message.reply`` recorded by the
    harness bot): a refused input - one reply quoting the input + the notice in the window, a
    repeated refusal - one more reply, a valid input - no message at all."""
    shop = cast("Any", _tenant("Shop A", "shop-a"))
    env, bot, _control = await _open_card(shop)
    await env.press(f"{shop.name} ({shop.slug})")
    await env.press(".*Управление.*", regex=True)  # task-01b: inside «⚙️ Управление»
    await env.press("Имя")
    await env.send("x" * 200)  # longer than the limit of the name
    assert len(bot.replies) == 1, bot.replies
    assert "от 1 до 128" in bot.replies[0][0] and bot.replies[0][1] is not None  # quotes the input
    assert "от 1 до 128" in env.text()  # the notice in the window stays
    await env.send("x" * 200)
    assert len(bot.replies) == 2
    await env.send("Shop B")  # a valid input
    assert shop.name == "Shop B" and len(bot.replies) == 2 and bot.popups == []


async def test_success_does_not_spend_the_reply_of_the_update() -> None:
    """TP-5: ``alert=False`` sends nothing for a message and must not remember the event - a
    later refusal within the same update still gets its reply."""
    message = _message()
    manager = _manager(message)
    await notice_and_alert(manager, "Готово.", alert=False)  # a valid input: no message
    cast("Any", message).reply.assert_not_awaited()
    assert NOTICE_POPUP_KEY not in manager.middleware_data
    await notice_and_alert(manager, "Некорректное значение.")
    cast("Any", message).reply.assert_awaited_once_with(
        "Некорректное значение.", allow_sending_without_reply=True
    )


async def test_reply_keeps_lines_up_to_the_message_limit() -> None:
    from app.shared_kernel.presentation.tg_master.common import REPLY_LIMIT, reply_text

    assert reply_text("a\nb") == "a\nb"
    assert len(reply_text("x" * (REPLY_LIMIT + 10))) == REPLY_LIMIT
