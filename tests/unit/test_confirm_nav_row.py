"""F27: ``confirm_nav_row`` - the shared ``[Нет][В меню]`` row of a confirm window."""

from __future__ import annotations

from typing import Any, cast

import pytest
from aiogram_dialog.widgets.kbd import Row, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.shared_kernel.presentation.tg_master.wizard_nav import (
    confirm_nav_row,
    nav_wizard_texts,
)
from tests.unit.test_menu_button import _FACTORIES, _children


class _States:
    card = "confirm_nav_row_test_card"


async def test_confirm_nav_row_is_no_then_menu() -> None:
    row = confirm_nav_row(_States.card, "t_no")
    assert isinstance(row, Row)
    no, menu = row.buttons
    assert isinstance(no, SwitchTo) and no.widget_id == "t_no"
    assert cast("Any", no.state) == _States.card
    assert menu.widget_id == "wiz_menu"  # the shared «В меню» button
    assert cast("Any", no.text).text == "{btn_no}"  # the label comes from ``nav_wizard_texts``
    assert nav_wizard_texts()["btn_no"] == "❌ Нет"


def _dialog(part: str) -> Any:
    return next(factory for name, factory in _FACTORIES.items() if part in name)()


def _texts(widget: Any) -> list[str]:
    """Every ``Format`` template of the widget tree (the window text and the button labels)."""
    out: list[str] = []
    label = getattr(widget, "text", None)
    if isinstance(label, Format):
        out.append(str(cast("Any", label).text))
    for child in _children(widget):
        out.extend(_texts(child))
    return out


@pytest.mark.parametrize(
    ("part", "state"),
    [
        ("tenants", "confirm"),
        ("userbot", "confirm_delete_session"),
        ("userbot", "confirm_delete_mailing"),
    ],
)
def test_confirm_windows_offer_no_and_menu_but_no_back(part: str, state: str) -> None:
    """F27: every confirm window renders ``[Да][Нет][В меню]`` - no «Назад»."""
    dialog = _dialog(part)
    window = next(
        w
        for w in dialog.windows.values()
        if str(getattr(w.state, "state", w.state)).endswith(f":{state}")
    )
    texts = _texts(window)
    assert "{btn_no}" in texts and "{wiz_menu}" in texts and "{btn_back}" not in texts, texts
