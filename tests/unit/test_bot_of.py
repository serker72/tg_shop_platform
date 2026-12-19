"""``bot_of``: the single bot accessor of the Master Bot dialogs (items / mailings / userbot).

On the real aiogram-dialog ``DialogManager`` the bot ALWAYS lives in ``middleware_data["bot"]``
(``Dispatcher.feed_update`` puts it into every update); ``manager.bot`` is a fallback for test
fakes (``SimpleNamespace``) only. A manager without any bot source resolves to ``None``.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.shared_kernel.presentation.tg_master.wizard_nav import bot_of

pytestmark = pytest.mark.req("R-II.4")


def test_bot_of_prefers_middleware_data() -> None:
    bot, other = AsyncMock(), AsyncMock()
    manager = SimpleNamespace(middleware_data={"bot": bot}, bot=other)
    assert bot_of(manager) is bot


def test_bot_of_falls_back_to_manager_bot_without_middleware_data() -> None:
    bot = AsyncMock()
    assert bot_of(SimpleNamespace(bot=bot)) is bot
    assert bot_of(SimpleNamespace(middleware_data=None, bot=bot)) is bot


def test_bot_of_falls_back_to_manager_bot_when_middleware_data_has_no_bot() -> None:
    bot = AsyncMock()
    manager = SimpleNamespace(middleware_data={"event_chat": SimpleNamespace(id=1)}, bot=bot)
    assert bot_of(manager) is bot


def test_bot_of_returns_none_without_any_source() -> None:
    assert bot_of(SimpleNamespace()) is None
    assert bot_of(SimpleNamespace(middleware_data={"event_chat": SimpleNamespace(id=1)})) is None
    assert bot_of(object()) is None


def test_bot_of_returns_none_when_both_sources_are_none() -> None:
    assert bot_of(SimpleNamespace(middleware_data={}, bot=None)) is None
