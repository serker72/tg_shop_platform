"""Tests for the shared manual-pagination helpers (task-01i).

Target module: ``app/shared_kernel/presentation/tg/pagination.py``. Pure helpers never
touch ``dialog_data``; the page size is always passed by the caller (no magic numbers
inside the helper).

Contracts fixed here for Stage B:

* ``total_pages(total, page_height)``: ``total == 0`` → ``1`` page (an empty list still
  renders one empty page), ``1..page_height`` → ``1``, ``page_height + 1`` → ``2``.
* ``has_prev(page)``: ``page <= 0`` → ``False``.
* ``has_next(page, total_pages)``: ``page >= total_pages - 1`` → ``False``.
* ``clamp_page(page, total_pages)``: negative → ``0``, above max → ``max(total_pages - 1, 0)``,
  ``total_pages == 0`` → ``0``.
* ``page_slice(items, page, page_height)``: the ``page``-th slice of ``items``.
* ``records_info(page, total, page_height)`` → ``"Записи N–M из K"`` (1-based, inclusive);
  ``total == 0`` → ``""``.
* ``page_nav_row(prefix, *, on_prev, on_next)`` → ``Row`` with ``Button`` ids
  ``f"{prefix}_prev"`` / ``f"{prefix}_next"``, texts «⬅️ Назад» / «➡️ Далее», shown via
  ``when="can_prev"`` / ``when="can_next"``.
"""

from __future__ import annotations

import pytest

from app.shared_kernel.presentation.tg.pagination import (
    clamp_page,
    has_next,
    has_prev,
    page_nav_row,
    page_slice,
    records_info,
    total_pages,
)

H = 8  # page height as passed by the caller (catalog PAGE_HEIGHT is the production value)


@pytest.mark.parametrize(
    ("total", "expected"),
    [(0, 1), (1, 1), (H, 1), (H + 1, 2), (2 * H, 2), (2 * H + 1, 3)],
)
def test_total_pages(total: int, expected: int) -> None:
    assert total_pages(total, H) == expected


@pytest.mark.parametrize(("page", "expected"), [(0, False), (1, True), (-1, False), (5, True)])
def test_has_prev(page: int, expected: bool) -> None:
    assert has_prev(page) is expected


@pytest.mark.parametrize(
    ("page", "pages", "expected"),
    [(0, 1, False), (0, 2, True), (1, 2, False), (3, 2, False), (0, 0, False)],
)
def test_has_next(page: int, pages: int, expected: bool) -> None:
    assert has_next(page, pages) is expected


@pytest.mark.parametrize(
    ("page", "pages", "expected"),
    [(-5, 3, 0), (0, 3, 0), (2, 3, 2), (7, 3, 2), (7, 0, 0), (0, 1, 0)],
)
def test_clamp_page(page: int, pages: int, expected: int) -> None:
    assert clamp_page(page, pages) == expected


def test_page_slice_boundaries() -> None:
    items = list(range(20))
    assert page_slice(items, 0, H) == list(range(H))
    assert page_slice(items, 1, H) == list(range(H, 2 * H))
    assert page_slice(items, 2, H) == list(range(2 * H, 20))
    assert page_slice(items, 3, H) == []  # beyond the last page → empty
    assert page_slice([], 0, H) == []


@pytest.mark.parametrize(
    ("page", "total", "expected"),
    [
        (0, 0, ""),
        (0, 1, "Записи 1–1 из 1"),
        (0, H, f"Записи 1–{H} из {H}"),
        (0, H + 2, f"Записи 1–{H} из {H + 2}"),
        (1, H + 2, f"Записи {H + 1}–{H + 2} из {H + 2}"),
        (2, 2 * H + 1, f"Записи {2 * H + 1}–{2 * H + 1} из {2 * H + 1}"),
    ],
)
def test_records_info(page: int, total: int, expected: str) -> None:
    assert records_info(page, total, H) == expected


async def _noop(*_args: object) -> None:  # pragma: no cover - click handler stub
    return None


def test_page_nav_row_ids_texts_and_conditions() -> None:
    row = page_nav_row("ps", on_prev=_noop, on_next=_noop)
    buttons = list(getattr(row, "buttons", []))
    assert len(buttons) == 2
    assert [getattr(b, "widget_id", None) for b in buttons] == ["ps_prev", "ps_next"]
    texts = [str(getattr(getattr(b, "text", None), "text", "")) for b in buttons]
    assert texts == ["{btn_prev}", "{btn_next}"]  # the getter supplies the texts
    # `when="can_prev"` becomes a predicate over the window data
    # aiogram-dialog `when="can_prev"` -> when_field(data, widget, manager)
    flags = [bool(b.condition({"can_prev": True, "can_next": False}, b, None)) for b in buttons]
    assert flags == [True, False]


def test_page_nav_row_texts_come_from_getter() -> None:
    """The row texts are Format placeholders filled by the window getter («⬅️ Назад»/«➡️ Далее»)."""
    row = page_nav_row("cm", on_prev=_noop, on_next=_noop)
    texts = [
        str(getattr(getattr(b, "text", None), "text", "")) for b in getattr(row, "buttons", [])
    ]
    assert texts == ["{btn_prev}", "{btn_next}"]


# --- task-01i Stage E (review A4/B5) -------------------------------------------------------


@pytest.mark.parametrize(
    ("page", "total", "height"),
    [(0, 0, H), (0, 5, 0), (-1, 5, H), (1, 5, H), (3, 2 * H, H)],
)
def test_records_info_guard_returns_empty_for_out_of_range(
    page: int, total: int, height: int
) -> None:
    assert records_info(page, total, height) == ""


def test_records_info_total_is_exact_false_appends_plus() -> None:
    assert records_info(0, H, H, total_is_exact=False) == f"Записи 1–{H} из {H}+"
    assert records_info(0, H, H, total_is_exact=True) == f"Записи 1–{H} из {H}"
