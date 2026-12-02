"""Unified pager (task 18, round 4): row shape, boundaries, forged transitions."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from aiogram.types import InlineKeyboardButton
from aiogram_dialog import DialogManager

from app.modules.bot_manager.presentation.tg_master import bots
from app.modules.iam.presentation.tg_master import effective
from app.modules.mailings.presentation.tg_master import mailings
from app.shared_kernel.presentation.tg_master.pager import (
    PagerScrollingGroup,
    pager_bounds,
    pager_state,
)


@pytest.mark.parametrize(
    ("pages", "current", "expected"),
    [
        (3, 0, ["1/3", "Далее", "В конец"]),
        (3, 1, ["В начало", "Назад", "2/3", "Далее", "В конец"]),
        (3, 2, ["В начало", "Назад", "3/3"]),
        (3, 99, ["В начало", "Назад", "3/3"]),  # forged page clamps to the last one
        (3, -1, ["1/3", "Далее", "В конец"]),  # forged negative page clamps to the first one
        (1, 0, []),  # single page: the pager is hidden entirely
        (0, 0, []),
    ],
)
async def test_scrolling_subclass_pager_row(
    pages: int, current: int, expected: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    group = PagerScrollingGroup(id="g", height=2, hide_on_single_page=True)
    monkeypatch.setattr(group, "get_page", AsyncMock(return_value=current))
    rows = await group._render_pager(pages, cast(DialogManager, SimpleNamespace()))
    buttons = [b for row in rows for b in row]
    assert [b.text for b in buttons] == expected
    for b in buttons:
        assert isinstance(b, InlineKeyboardButton)
        assert len((b.callback_data or "").encode()) <= 64


async def test_scrolling_subclass_hide_pager() -> None:
    group = PagerScrollingGroup(id="g", height=2, hide_pager=True)
    assert await group._render_pager(5, cast(DialogManager, SimpleNamespace())) == []


def test_pager_state_boundaries() -> None:
    first = pager_state(1, 3)
    assert first["pager_page"] == "1/3" and first["pager_visible"]
    assert not first["has_first"] and not first["has_prev"]
    assert first["has_next"] and first["has_last"]
    last = pager_state(3, 3)
    assert not last["has_next"] and not last["has_last"]
    assert last["has_first"] and last["has_prev"]
    assert not pager_state(1, 1)["pager_visible"]
    assert not pager_state(0, 0)["pager_visible"]


def test_pager_bounds_single_source() -> None:
    assert pager_bounds(-1, 3) == (0, False, True, True)
    assert pager_bounds(99, 3) == (2, True, False, True)
    assert pager_bounds(1, 3) == (1, True, True, True)
    assert pager_bounds(0, 1) == (0, False, False, False)
    assert pager_bounds(0, 0) == (0, False, False, False)


async def test_effective_first_last_and_forged_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(effective, "_allowed", lambda manager: True)
    manager: Any = SimpleNamespace(dialog_data={"page": 1, "pages": 3})
    btn: Any = None
    await effective.on_last(AsyncMock(), btn, manager)
    assert manager.dialog_data["page"] == 2
    await effective.on_first(AsyncMock(), btn, manager)
    assert manager.dialog_data["page"] == 0
    # Forged «pages»/«page»: the render clamps to the real last page.
    body = ["x" * 2000] * 4
    pages = len(effective.paginate(body))
    assert pages > 1
    manager.dialog_data.update(page=10**6, pages=10**6)
    await effective.on_last(AsyncMock(), btn, manager)
    result = effective._paged(manager, ["header"], body)
    assert manager.dialog_data["page"] == pages - 1
    assert result["pager_page"] == f"{pages}/{pages}"
    assert not result["has_next"] and not result["has_last"]


@pytest.mark.parametrize("module", [bots, mailings])
async def test_server_last_page_forged_pages(module: Any) -> None:
    manager: Any = SimpleNamespace(dialog_data={})
    await module._last_page(AsyncMock(), None, manager)
    assert manager.dialog_data["page"] == 0
    manager.dialog_data["pages"] = 3
    await module._last_page(AsyncMock(), None, manager)
    assert manager.dialog_data["page"] == 2
    await module._first_page(AsyncMock(), None, manager)
    assert manager.dialog_data["page"] == 0
