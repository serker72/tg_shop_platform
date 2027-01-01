"""«👥 Покупатели» window of the shop card (task-01d, ``accounting.view``).

Search by ``telegram_user_id`` / ``@username``, activity filters (purchased / topped),
server-side pagination through the shared text pager. Every getter/handler re-checks
``accounting.view`` AND the tenant scope: a forged ``tenant_id`` or callback is refused.
"""

from __future__ import annotations

import html
from typing import Any
from uuid import UUID

from aiogram.enums import ParseMode
from aiogram.fsm.state import State, StatesGroup
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, Group, SwitchTo
from aiogram_dialog.widgets.text import Format, Multi

from app.core.i18n import gettext as _
from app.modules.billing.buyers import BuyersService
from app.modules.iam.permissions import ACCOUNTING_VIEW
from app.modules.iam.presentation.tg_master.common import in_scope, snapshot_of
from app.shared_kernel.presentation.pager import pager_row, pager_state
from app.shared_kernel.presentation.tg_master.common import (
    answer_alert,
    notice_and_alert,
    resolve,
)
from app.shared_kernel.presentation.tg_master.shop_heading import make_shop_heading_getter
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    nav_menu_row,
    nav_texts_getter,
)

__all__ = [
    "BuyersSG",
    "buyers_dialog",
    "list_getter",
    "on_filter_all",
    "on_filter_purchased",
    "on_filter_topped",
    "on_first_page",
    "on_last_page",
    "on_next_page",
    "on_prev_page",
    "on_search_input",
    "on_search_prompt",
    "search_getter",
]


class BuyersSG(StatesGroup):
    """task-01d: «👥 Покупатели» - list and the search-input window."""

    list = State()
    search = State()


def _tenant_id(manager: DialogManager) -> UUID | None:
    data: Any = manager.start_data
    raw = data.get("tenant_id") if isinstance(data, dict) else None
    try:
        return UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _allowed(manager: DialogManager, tenant_id: UUID | None) -> bool:
    """``accounting.view`` AND shop scope: a forged tenant_id is rejected."""
    if tenant_id is None:
        return False
    snapshot = snapshot_of(manager)
    return snapshot.decide(ACCOUNTING_VIEW, tenant_id).allowed and in_scope(snapshot, tenant_id)


def _buyer_line(row: Any) -> str:
    telegram_id = getattr(row, "telegram_user_id", None)
    username = getattr(row, "username", None)
    line = str(telegram_id if telegram_id is not None else "—")
    if username:
        line = f"{line} @{username}"
    return line


def _page(manager: DialogManager) -> int:
    try:
        return max(0, int(manager.dialog_data.get("buyers_page", 0)))
    except (TypeError, ValueError):
        return 0


def _pages(manager: DialogManager) -> int:
    try:
        return max(0, int(manager.dialog_data.get("buyers_pages", 0)))
    except (TypeError, ValueError):
        return 0


async def list_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    tenant_id = _tenant_id(dialog_manager)
    if not _allowed(dialog_manager, tenant_id) or tenant_id is None:
        return {
            "text": _("Недостаточно прав для этого действия."),
            "can_view": False,
            "items": [],
            "pager_visible": False,
            **pager_state(0, 0),
        }
    query = dialog_manager.dialog_data.get("buyers_query") or None
    filter_value = dialog_manager.dialog_data.get("buyers_filter") or "all"
    service = await resolve(dialog_manager, BuyersService)
    result = await service.search(
        tenant_id, query=query, filter=filter_value, page=_page(dialog_manager)
    )
    dialog_manager.dialog_data["buyers_pages"] = result.pages
    items = [{"id": str(row.id), "line": _buyer_line(row)} for row in result.items]
    if items:
        # the window renders ``{text}``: the rows themselves are the message body.
        text = "\n".join(
            [_("Покупатели магазина:"), *(html.escape(item["line"]) for item in items)]
        )
    else:
        text = _("Покупатели не найдены.")
    return {
        "text": text,
        "can_view": True,
        "items": items,
        **pager_state(result.page + 1, result.pages),
    }


async def search_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager, _tenant_id(dialog_manager)):
        return {"text": _("Недостаточно прав для этого действия.")}
    return {"text": _("Введите Telegram ID или @username покупателя:")}


async def on_search_input(message: Any, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager, _tenant_id(manager)):
        await notice_and_alert(manager, _("Недостаточно прав для этого действия."))
        return
    manager.dialog_data["buyers_query"] = str(value or "").strip()
    manager.dialog_data["buyers_page"] = 0
    await manager.switch_to(BuyersSG.list)


async def on_search_prompt(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager, _tenant_id(manager)):
        await answer_alert(manager, _("Недостаточно прав для этого действия."))
        return
    await manager.switch_to(BuyersSG.search)


async def _set_filter(manager: DialogManager, value: str) -> None:
    if not _allowed(manager, _tenant_id(manager)):
        await answer_alert(manager, _("Недостаточно прав для этого действия."))
        return
    manager.dialog_data["buyers_filter"] = value
    manager.dialog_data["buyers_page"] = 0


async def on_filter_all(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _set_filter(manager, "all")


async def on_filter_purchased(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _set_filter(manager, "purchased")


async def on_filter_topped(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _set_filter(manager, "topped")


def _clamped(manager: DialogManager) -> int:
    pages = _pages(manager)
    if pages <= 0:
        return 0
    return min(_page(manager), pages - 1)


async def on_first_page(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager, _tenant_id(manager)):
        await answer_alert(manager, _("Недостаточно прав для этого действия."))
        return
    manager.dialog_data["buyers_page"] = 0


async def on_prev_page(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager, _tenant_id(manager)):
        await answer_alert(manager, _("Недостаточно прав для этого действия."))
        return
    manager.dialog_data["buyers_page"] = max(0, _clamped(manager) - 1)


async def on_next_page(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager, _tenant_id(manager)):
        await answer_alert(manager, _("Недостаточно прав для этого действия."))
        return
    pages = _pages(manager)
    current = _clamped(manager)
    manager.dialog_data["buyers_page"] = min(current + 1, pages - 1) if pages > 0 else 0


async def on_last_page(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager, _tenant_id(manager)):
        await answer_alert(manager, _("Недостаточно прав для этого действия."))
        return
    pages = _pages(manager)
    manager.dialog_data["buyers_page"] = pages - 1 if pages > 0 else 0


async def on_back(callback: Any, widget: Any, manager: DialogManager) -> None:
    """«Назад» closes the buyers dialog and returns to the caller («Оплата»)."""
    await manager.done()


_shop_heading_getter = make_shop_heading_getter(_tenant_id)


def buyers_dialog() -> Dialog:
    """New Dialog instance (a dialog router can be included only once)."""
    return Dialog(
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Group(
                Button(Format(_("🔍 Поиск")), id="buyers_search", on_click=on_search_prompt),
                Button(Format(_("Все")), id="buyers_all", on_click=on_filter_all),
                Button(
                    Format(_("Совершавшие покупки")),
                    id="buyers_purchased",
                    on_click=on_filter_purchased,
                ),
                Button(
                    Format(_("Пополнявшие баланс")),
                    id="buyers_topped",
                    on_click=on_filter_topped,
                ),
                width=2,
            ),
            pager_row(
                on_first=on_first_page,
                on_prev=on_prev_page,
                on_next=on_next_page,
                on_last=on_last_page,
            ),
            nav_menu_row(Button(Format(_("⬅️ Назад")), id="buyers_back", on_click=on_back)),
            state=BuyersSG.list,
            parse_mode=ParseMode.HTML,
            getter=[list_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            TextInput(id="buyers_query_in", type_factory=str, on_success=on_search_input),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="buyers_search_back", state=BuyersSG.list)
            ),
            state=BuyersSG.search,
            parse_mode=ParseMode.HTML,
            getter=[search_getter, _shop_heading_getter],
        ),
        getter=nav_texts_getter,
    )
