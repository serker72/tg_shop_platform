"""Strict labels of the Master Bot navigation (stage A of the compact-grid task).

The emoji anchors of ``wizard_nav.py`` are asserted as EXACT strings (no Env normalization):
the texts getter, the rendered rows of ``nav_menu_row``/``wizard_nav_row``/``confirm_row``
and the ``strip_button_emoji`` helper of the test environment. ``confirm_row`` is imported
inside its test: before stage B the helper does not exist and must not break collection.
"""

from __future__ import annotations

from typing import Any

import pytest
from aiogram import Dispatcher
from aiogram.filters import CommandStart
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import InlineKeyboardMarkup, Message
from aiogram_dialog import Dialog, DialogManager, Window, setup_dialogs
from aiogram_dialog.test_tools import BotClient, MockMessageManager
from aiogram_dialog.widgets.kbd import Button
from aiogram_dialog.widgets.text import Format

from app.shared_kernel.presentation.tg_master.wizard_nav import (
    nav_menu_row,
    nav_wizard_texts,
    wizard_back,
    wizard_nav_row,
)
from tests.unit._master_bot_env import strip_button_emoji

pytestmark = pytest.mark.req("R-II.4")

EXPECTED_TEXTS = {
    "wiz_back": "⬅️ Назад",
    "wiz_list": "📋 В список",
    "wiz_menu": "🏠 В меню",
    "btn_no": "❌ Нет",
    "btn_yes": "✅ Да",
}


class _TestSG(StatesGroup):
    """States of the test-only dialog."""

    main = State()
    other = State()


async def _getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, str]:
    return {**nav_wizard_texts(), "btn_yes": "✅ Да"}


async def _noop(callback: Any, widget: Button, manager: DialogManager) -> None:
    return None


async def _render(*widgets: Any) -> list[list[str]]:
    """Render a ``Window`` with the given widgets in a test-only Dialog; button rows as is."""
    dispatcher = Dispatcher(storage=MemoryStorage())
    manager = MockMessageManager()  # type: ignore[no-untyped-call]
    dialog = Dialog(Window(*widgets, state=_TestSG.main, getter=_getter))

    async def start(_: Message, dialog_manager: DialogManager) -> None:
        await dialog_manager.start(_TestSG.main)

    dispatcher.message.register(start, CommandStart())
    dispatcher.include_router(dialog)
    setup_dialogs(dispatcher, message_manager=manager)
    await BotClient(dispatcher).send("/start")
    markup = manager.last_message().reply_markup
    assert isinstance(markup, InlineKeyboardMarkup), "window without an inline keyboard"
    return [[b.text for b in row] for row in markup.inline_keyboard]


def test_nav_wizard_texts_are_emoji_anchored() -> None:
    assert nav_wizard_texts() == EXPECTED_TEXTS


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("🏠 В меню", "В меню"),
        ("В меню", "В меню"),
        ("➕ Добавить", "Добавить"),
        ("…", ""),
        ("♾ Бесконечный: вкл/выкл", "Бесконечный: вкл/выкл"),
        ("✅ 12.12 00:00 · 4/5", "12.12 00:00 · 4/5"),
        ("Shop (shop)", "Shop (shop)"),
    ],
)
def test_strip_button_emoji(label: str, expected: str) -> None:
    assert strip_button_emoji(label) == expected


async def test_nav_menu_row_renders_back_and_menu() -> None:
    rows = await _render(nav_menu_row(wizard_back(_TestSG.other, id="t_back")))
    assert rows == [["⬅️ Назад", "🏠 В меню"]]


async def test_nav_menu_row_without_back_is_menu_only() -> None:
    rows = await _render(nav_menu_row())
    assert rows == [["🏠 В меню"]]


async def test_wizard_nav_row_renders_back_list_menu() -> None:
    rows = await _render(wizard_nav_row(wizard_back(_TestSG.other), list_state=_TestSG.other))
    assert rows == [["⬅️ Назад", "📋 В список", "🏠 В меню"]]


async def test_wizard_nav_row_first_step_has_no_list() -> None:
    rows = await _render(
        wizard_nav_row(wizard_back(_TestSG.other), list_state=_TestSG.other, show_list=False)
    )
    assert rows == [["⬅️ Назад", "🏠 В меню"]]


async def test_confirm_row_renders_yes_no_menu_in_one_row() -> None:
    from app.shared_kernel.presentation.tg_master.wizard_nav import confirm_row

    yes = Button(Format("{btn_yes}"), id="t_yes", on_click=_noop)
    rows = await _render(confirm_row(yes, _TestSG.other))
    assert rows == [["✅ Да", "❌ Нет", "🏠 В меню"]]
    assert not any(row == ["✅ Да"] for row in rows)
