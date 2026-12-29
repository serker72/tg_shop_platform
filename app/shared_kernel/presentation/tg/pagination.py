"""Shared manual pagination for aiogram-dialog windows (task-01i).

A window keeps its 0-based page number in ``dialog_data[page_key]`` and renders the
``page``-th slice of its rows itself (``page_slice``); this module only holds the
arithmetic, the «Записи N–M из K» line and the prev/next button row so that
``category_move`` and ``products_sort`` do not duplicate it.

The page height is ALWAYS passed by the caller (``PAGE_HEIGHT`` of the catalog) -
no magic numbers here. The texts reuse the ``category_move`` msgids.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from aiogram.types import CallbackQuery
from aiogram_dialog import DialogManager
from aiogram_dialog.widgets.kbd import Button, Row
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _

PageClick = Callable[[CallbackQuery, Button, DialogManager], Awaitable[None]]


def total_pages(total: int, page_height: int) -> int:
    """Number of pages for ``total`` rows; an empty list is one (empty) page."""
    if total <= 0:
        return 1
    return -(-total // page_height)


def has_prev(page: int) -> bool:
    return page > 0


def has_next(page: int, total_pages_: int) -> bool:
    return page < total_pages_ - 1


def clamp_page(page: int, total_pages_: int) -> int:
    """Clamp a (possibly stale or negative) page number into ``0..total_pages_-1``."""
    if total_pages_ <= 0:
        return 0
    return max(0, min(page, total_pages_ - 1))


def page_slice(items: Sequence[Any], page: int, page_height: int) -> list[Any]:
    start = max(0, page) * page_height
    return list(items[start : start + page_height])


def records_info(page: int, total: int, page_height: int, *, total_is_exact: bool = True) -> str:
    """«Записи N–M из K» for the ``page``-th slice; ``""`` when there is nothing or the
    arguments are out of range (review A4). ``total_is_exact=False`` renders
    «Записи N–M из K+» (a capped list whose real size is unknown)."""
    if page_height <= 0 or total <= 0 or page < 0 or page >= total_pages(total, page_height):
        return ""
    first = page * page_height + 1
    last = min(total, first + page_height - 1)
    total_text = f"{total}+" if not total_is_exact else str(total)
    return _("Записи {first}–{last} из {total}").format(first=first, last=last, total=total_text)


def page_nav_row(
    prefix: str,
    *,
    on_prev: PageClick,
    on_next: PageClick,
    when_prev: str = "can_prev",
    when_next: str = "can_next",
) -> Row:
    """«⬅️ Назад»/«➡️ Далее» row; the window supplies ``btn_prev``/``btn_next`` texts
    and the ``when`` flags from its getter. Ids: ``{prefix}_prev``/``{prefix}_next``."""
    return Row(
        Button(
            Format("{btn_prev}"),
            id=f"{prefix}_prev",
            on_click=on_prev,
            when=when_prev,
        ),
        Button(
            Format("{btn_next}"),
            id=f"{prefix}_next",
            on_click=on_next,
            when=when_next,
        ),
    )


def make_page_handler(page_key: str, *, step: int) -> PageClick:
    """Build a prev/next click handler stepping ``dialog_data[page_key]`` by ``step``.

    The page is clamped at 0; the current window is re-rendered (``ShowMode.EDIT``).
    Use ``step=-1`` for ``{prefix}_prev`` and ``step=1`` for ``{prefix}_next``.
    """
    from aiogram_dialog import ShowMode

    async def _handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        page_no = int(manager.dialog_data.get(page_key) or 0) + step
        manager.dialog_data[page_key] = max(0, page_no)
        manager.show_mode = ShowMode.EDIT

    return _handler
