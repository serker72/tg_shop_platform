"""Unified text pager of the Master Bot (task 18, round 4).

Row: ``[В начало] [Назад] [N/M] [Далее] [В конец]`` — first/prev are hidden on the first
page, next/last on the last page, the whole row on a single page. ``N/M`` is a no-op
button: Telegram requires ``callback_data`` on every inline button, an inert one is
impossible.

* :class:`PagerScrollingGroup` — client-side ``ScrollingGroup``; the library hardcodes
  the row ``[1, <, cur, >, last]`` (aiogram-dialog 2.6 ``widgets/kbd/scrolling_group.py``),
  so it is replaced by a subclass override (the ``FutureCalendar`` pattern);
* :func:`pager_row` / :func:`pager_state` — the same row for server-side pagination.
  ``when`` only hides buttons: handlers/getters must validate forged transitions.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram.types import CallbackQuery, InlineKeyboardButton, KeyboardButton
from aiogram_dialog import DialogManager
from aiogram_dialog.api.internal import RawKeyboard
from aiogram_dialog.widgets.kbd import Button, Row, ScrollingGroup
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _

__all__ = [
    "PagerScrollingGroup",
    "pager_bounds",
    "pager_labels",
    "pager_noop",
    "pager_row",
    "pager_state",
]

PagerClick = Callable[[CallbackQuery, Button, DialogManager], Awaitable[None]]


def pager_labels() -> dict[str, str]:
    """Localized captions of the pager row (gettext of the current update)."""
    return {
        "pager_first": _("В начало"),
        "pager_prev": _("Назад"),
        "pager_next": _("Далее"),
        "pager_last": _("В конец"),
    }


def pager_bounds(page: int, pages: int) -> tuple[int, bool, bool, bool]:
    """Single source of truth for pager boundaries (0-based ``page``).

    Returns ``(current, backward, forward, visible)``: the clamped current page,
    first/prev shown, next/last shown, and the whole row shown (more than one page).
    """
    last = pages - 1
    current = max(0, min(last, page))
    return current, current > 0, current < last, pages > 1


def pager_state(page: int, pages: int) -> dict[str, Any]:
    """Render keys of :func:`pager_row` for a 1-based ``page`` out of ``pages``.

    ``has_*`` are defaults for plain offset pagination; keyset windows (logs)
    override them (and ``pager_visible`` for the stale-window recovery) after merging.
    """
    current, backward, forward, visible = pager_bounds(page - 1, pages)
    shown = current + 1 if pages else 0
    return {
        **pager_labels(),
        "pager_page": f"{shown}/{pages}",
        "pager_visible": visible,
        "has_first": backward,
        "has_prev": backward,
        "has_next": forward,
        "has_last": forward,
    }


async def pager_noop(*_args: Any) -> None:
    """The ``N/M`` caption button: inline buttons cannot be inert, so it does nothing."""


def pager_row(
    *,
    prefix: str = "",
    on_first: PagerClick,
    on_prev: PagerClick,
    on_next: PagerClick,
    on_last: PagerClick,
) -> Row:
    """The unified pager row; the getter supplies :func:`pager_state` keys."""
    return Row(
        Button(Format("{pager_first}"), id=f"{prefix}first", on_click=on_first, when="has_first"),
        Button(Format("{pager_prev}"), id=f"{prefix}prev", on_click=on_prev, when="has_prev"),
        Button(Format("{pager_page}"), id=f"{prefix}page", on_click=pager_noop),
        Button(Format("{pager_next}"), id=f"{prefix}next", on_click=on_next, when="has_next"),
        Button(Format("{pager_last}"), id=f"{prefix}last", on_click=on_last, when="has_last"),
        when="pager_visible",
    )


class PagerScrollingGroup(ScrollingGroup):
    """``ScrollingGroup`` with the unified text pager instead of ``[1, <, cur, >, last]``."""

    async def _render_pager(self, pages: int, manager: DialogManager) -> RawKeyboard:
        if self.hide_pager:
            return []
        if pages == 0 or (pages == 1 and self.hide_on_single_page):
            return []
        current, backward, forward, _visible = pager_bounds(await self.get_page(manager), pages)
        labels = pager_labels()

        def button(text: str, page: int) -> InlineKeyboardButton:
            return InlineKeyboardButton(text=text, callback_data=self._item_callback_data(page))

        row: list[InlineKeyboardButton | KeyboardButton] = []
        if backward:
            row.append(button(labels["pager_first"], 0))
            row.append(button(labels["pager_prev"], current - 1))
        row.append(button(f"{current + 1}/{pages}", current))
        if forward:
            row.append(button(labels["pager_next"], current + 1))
            row.append(button(labels["pager_last"], pages - 1))
        return [row]
