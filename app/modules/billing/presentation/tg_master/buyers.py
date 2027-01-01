"""«👥 Покупатели» windows of the shop card (task-01d, task-02).

List with ``ListGroup`` rows opening a buyer card, search by ``telegram_user_id`` /
``@username``, 4 activity/sanction filters in one ``Row``, server-side pagination,
mute/unmute workflow and sanction history.

Every getter/handler re-checks permissions AND tenant scope:
* view list / search / card / sanctions history — ``accounting.view``;
* mute / unmute — ``sanctions.manage``.
"""

from __future__ import annotations

import html
from datetime import UTC, datetime, timedelta
from operator import itemgetter
from typing import Any
from uuid import UUID

from aiogram.enums import ParseMode
from aiogram.fsm.state import State, StatesGroup
from aiogram_dialog import Dialog, DialogManager, ShowMode, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, ListGroup, Row, SwitchTo
from aiogram_dialog.widgets.text import Format, Multi
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.i18n import gettext as _
from app.modules.billing.buyers import BuyersService
from app.modules.bot_manager.sanctions import CustomerSanctionService
from app.modules.iam.permissions import ACCOUNTING_VIEW, SANCTIONS_MANAGE
from app.modules.iam.presentation.tg_master.common import in_scope, snapshot_of
from app.shared_kernel.presentation.pager import pager_row, pager_state
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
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
    "card_getter",
    "list_getter",
    "mute_getter",
    "on_filter_all",
    "on_filter_muted",
    "on_filter_purchased",
    "on_filter_topped",
    "on_first_page",
    "on_last_page",
    "on_mute_1h",
    "on_mute_7d",
    "on_mute_24h",
    "on_mute_confirm",
    "on_mute_perm",
    "on_mute_reason_input",
    "on_next_page",
    "on_open_buyer",
    "on_open_mute",
    "on_open_sanctions",
    "on_prev_page",
    "on_search_input",
    "on_search_prompt",
    "on_unmute",
    "sanctions_getter",
    "search_getter",
]

_MUTE_PRESETS: dict[str, timedelta | None] = {
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "perm": None,
}
_DEFAULT_MUTE_PRESET = "24h"
_MAX_BUTTON_LABEL_LEN = 64
_MAX_REASON_LEN = 500


class BuyersSG(StatesGroup):
    """task-01d / task-02: «👥 Покупатели» — list, search, card, mute and sanctions history."""

    list = State()
    search = State()
    card = State()
    mute = State()
    sanctions = State()


def _tenant_id(manager: DialogManager) -> UUID | None:
    data: Any = manager.start_data
    raw = data.get("tenant_id") if isinstance(data, dict) else None
    try:
        return UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _customer_id(manager: DialogManager) -> UUID | None:
    raw = manager.dialog_data.get("buyers_customer_id")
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


def _can_manage(manager: DialogManager, tenant_id: UUID | None) -> bool:
    """``sanctions.manage`` AND shop scope: forged mute/unmute callbacks are rejected."""
    if tenant_id is None:
        return False
    snapshot = snapshot_of(manager)
    return snapshot.decide(SANCTIONS_MANAGE, tenant_id).allowed and in_scope(snapshot, tenant_id)


def _is_muted(row: Any) -> bool:
    return bool(getattr(row, "is_muted", False))


def _buyer_line(row: Any) -> str:
    telegram_id = getattr(row, "telegram_user_id", None)
    username = getattr(row, "username", None)
    line = str(telegram_id if telegram_id is not None else "—")
    if username:
        line = f"{line} · @{username}"
    if _is_muted(row):
        return f"🚫 {line}"
    return line


def _format_dt(value: datetime | None) -> str:
    if value is None:
        return _("бессрочно")
    dt = value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _preset_label(preset: str) -> str:
    if preset == "1h":
        return _("1ч")
    if preset == "7d":
        return _("7д")
    if preset == "perm":
        return _("бессрочно")
    return _("24ч")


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
    items = []
    for row in result.items:
        line = _buyer_line(row)
        raw_id = row.id
        cid = raw_id.hex if isinstance(raw_id, UUID) else str(raw_id)
        items.append(
            {"id": str(raw_id), "cid": cid, "line": line, "label": line[:_MAX_BUTTON_LABEL_LEN]}
        )
    text = _("Покупатели магазина:") if items else _("Покупатели не найдены.")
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


async def card_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    tenant_id = _tenant_id(dialog_manager)
    customer_id = _customer_id(dialog_manager)
    if not _allowed(dialog_manager, tenant_id) or tenant_id is None or customer_id is None:
        return {
            "text": _("Недостаточно прав для этого действия."),
            "can_view": False,
            "can_mute": False,
            "can_unmute": False,
        }
    buyers = await resolve(dialog_manager, BuyersService)
    customer = await buyers.get_customer(tenant_id, customer_id)
    if customer is None:
        return {
            "text": _("Покупатель не найден."),
            "can_view": False,
            "can_mute": False,
            "can_unmute": False,
        }
    sanctions = await resolve(dialog_manager, CustomerSanctionService)
    active = await sanctions.get_active(tenant_id, customer_id)
    telegram_id = getattr(customer, "telegram_user_id", None)
    username = getattr(customer, "username", None)
    header = str(telegram_id if telegram_id is not None else "—")
    if username:
        header = f"{header} · @{username}"
    lines = [f"<b>{html.escape(_('Покупатель'))}:</b> {html.escape(header[:128])}"]
    if active is not None:
        until = _format_dt(getattr(active, "expires_at", None))
        lines.append(f"🚫 {html.escape(_('Мут активен до:'))} {html.escape(until)}")
        reason = getattr(active, "reason", None)
        if reason:
            lines.append(
                f"{html.escape(_('Причина:'))} {html.escape(str(reason)[:_MAX_REASON_LEN])}"
            )
    else:
        lines.append(html.escape(_("Статус: активен")))
    can_manage = _can_manage(dialog_manager, tenant_id)
    return {
        "text": "\n".join(lines),
        "can_view": True,
        "can_mute": can_manage,
        "can_unmute": can_manage and active is not None,
    }


async def mute_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    tenant_id = _tenant_id(dialog_manager)
    customer_id = _customer_id(dialog_manager)
    if not _can_manage(dialog_manager, tenant_id) or tenant_id is None or customer_id is None:
        return {
            "text": _("Недостаточно прав для этого действия."),
            "can_manage": False,
        }
    preset = str(dialog_manager.dialog_data.get("buyers_mute_preset") or _DEFAULT_MUTE_PRESET)
    if preset not in _MUTE_PRESETS:
        preset = _DEFAULT_MUTE_PRESET
    reason = dialog_manager.dialog_data.get("buyers_mute_reason")
    reason_text = html.escape(str(reason)[:_MAX_REASON_LEN]) if reason else _("не указана")
    text = "\n".join(
        [
            f"<b>{html.escape(_('Выдача мута покупателю'))}</b>",
            f"{html.escape(_('Срок:'))} {html.escape(_preset_label(preset))}",
            f"{html.escape(_('Причина:'))} {reason_text}",
            html.escape(_("Выберите срок и при необходимости отправьте причину текстом.")),
        ]
    )
    return {"text": text, "can_manage": True}


async def sanctions_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    tenant_id = _tenant_id(dialog_manager)
    customer_id = _customer_id(dialog_manager)
    if not _allowed(dialog_manager, tenant_id) or tenant_id is None or customer_id is None:
        return {
            "text": _("Недостаточно прав для этого действия."),
            "can_view": False,
        }
    sanctions = await resolve(dialog_manager, CustomerSanctionService)
    rows = await sanctions.list_for_customer(tenant_id, customer_id)
    if not rows:
        if not await sanctions.customer_exists(tenant_id, customer_id):
            return {"text": _("Покупатель не найден."), "can_view": True}
        return {"text": _("История санкций пуста."), "can_view": True}
    now = datetime.now(UTC)
    lines = [f"<b>{html.escape(_('История санкций'))}</b>"]
    for row in rows:
        revoked_at = getattr(row, "revoked_at", None)
        expires_at = getattr(row, "expires_at", None)
        created_at = getattr(row, "created_at", None)
        if revoked_at is not None:
            status = _("снята")
        elif expires_at is not None and (
            (expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=UTC)) <= now
        ):
            status = _("истекла")
        else:
            status = f"🚫 {_('активна')}"
        entry = (
            f"• {html.escape(status)} | "
            f"{html.escape(_format_dt(created_at))} → {html.escape(_format_dt(expires_at))}"
        )
        reason = getattr(row, "reason", None)
        if reason:
            entry += f" | {html.escape(str(reason)[:160])}"
        created_by = getattr(row, "created_by_user_id", None)
        if created_by is not None:
            entry += f" | {html.escape(_('выдал:'))} {html.escape(str(created_by)[:8])}"
        revoked_by = getattr(row, "revoked_by_user_id", None)
        if revoked_at is not None:
            revoked_info = _format_dt(revoked_at)
            if revoked_by is not None:
                revoked_info = f"{revoked_info}, {str(revoked_by)[:8]}"
            entry += f" | {html.escape(_('снял:'))} {html.escape(revoked_info)}"
        lines.append(entry)
    return {"text": "\n".join(lines), "can_view": True}


async def on_search_input(message: Any, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager, _tenant_id(manager)):
        await notice_and_alert(manager, _("Недостаточно прав для этого действия."))
        return
    manager.dialog_data["buyers_query"] = str(value or "").strip()
    manager.dialog_data["buyers_page"] = 0
    manager.show_mode = ShowMode.DELETE_AND_SEND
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


async def on_filter_muted(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _set_filter(manager, "muted")


async def on_open_buyer(
    callback: Any,
    widget: Any,
    manager: DialogManager,
    item_id: str | None = None,
) -> None:
    tenant_id = _tenant_id(manager)
    if not _allowed(manager, tenant_id):
        await answer_alert(manager, _("Недостаточно прав для этого действия."))
        return
    raw_id = item_id or getattr(manager, "item_id", None)
    try:
        customer_id = UUID(str(raw_id))
    except (TypeError, ValueError):
        await answer_alert(manager, _("Покупатель не найден."))
        return
    manager.dialog_data["buyers_customer_id"] = str(customer_id)
    await manager.switch_to(BuyersSG.card)


async def on_open_mute(callback: Any, widget: Any, manager: DialogManager) -> None:
    tenant_id = _tenant_id(manager)
    if not _can_manage(manager, tenant_id):
        await notice_and_alert(manager, _("Недостаточно прав для этого действия."))
        return
    if _customer_id(manager) is None:
        await answer_alert(manager, _("Покупатель не найден."))
        return
    manager.dialog_data["buyers_mute_preset"] = _DEFAULT_MUTE_PRESET
    manager.dialog_data["buyers_mute_reason"] = None
    await manager.switch_to(BuyersSG.mute)


async def on_open_sanctions(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager, _tenant_id(manager)):
        await answer_alert(manager, _("Недостаточно прав для этого действия."))
        return
    if _customer_id(manager) is None:
        await answer_alert(manager, _("Покупатель не найден."))
        return
    await manager.switch_to(BuyersSG.sanctions)


async def _set_mute_preset(manager: DialogManager, preset: str) -> None:
    if not _can_manage(manager, _tenant_id(manager)):
        await notice_and_alert(manager, _("Недостаточно прав для этого действия."))
        return
    manager.dialog_data["buyers_mute_preset"] = preset


async def on_mute_1h(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _set_mute_preset(manager, "1h")


async def on_mute_24h(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _set_mute_preset(manager, "24h")


async def on_mute_7d(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _set_mute_preset(manager, "7d")


async def on_mute_perm(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _set_mute_preset(manager, "perm")


async def on_mute_reason_input(
    message: Any, widget: Any, manager: DialogManager, value: str
) -> None:
    if not _can_manage(manager, _tenant_id(manager)):
        await notice_and_alert(manager, _("Недостаточно прав для этого действия."))
        return
    cleaned = str(value or "").strip()[:_MAX_REASON_LEN]
    manager.dialog_data["buyers_mute_reason"] = cleaned or None
    manager.show_mode = ShowMode.DELETE_AND_SEND


async def on_mute_confirm(callback: Any, widget: Any, manager: DialogManager) -> None:
    tenant_id = _tenant_id(manager)
    if not _can_manage(manager, tenant_id) or tenant_id is None:
        await notice_and_alert(manager, _("Недостаточно прав для этого действия."))
        return
    customer_id = _customer_id(manager)
    if customer_id is None:
        await answer_alert(manager, _("Покупатель не найден."))
        return
    preset = str(manager.dialog_data.get("buyers_mute_preset") or _DEFAULT_MUTE_PRESET)
    delta = _MUTE_PRESETS.get(preset, _MUTE_PRESETS[_DEFAULT_MUTE_PRESET])
    expires_at = datetime.now(UTC) + delta if delta is not None else None
    reason = manager.dialog_data.get("buyers_mute_reason") or None
    sanctions = await resolve(manager, CustomerSanctionService)
    session = await resolve(manager, AsyncSession)
    try:
        await sanctions.mute(
            actor_id(manager) or 0,
            tenant_id,
            customer_id,
            expires_at=expires_at,
            reason=reason,
        )
        await session.commit()
    except LookupError:
        await notice_and_alert(manager, _("Покупатель не найден."))
        return
    except IntegrityError:
        await session.rollback()
        await notice_and_alert(manager, _("Не удалось выдать мут, попробуйте ещё раз."))
        return
    await sanctions.invalidate_customer_cache(tenant_id, customer_id)
    manager.dialog_data["buyers_mute_reason"] = None
    await answer_alert(manager, _("Мут выдан."))
    await manager.switch_to(BuyersSG.card)


async def on_unmute(callback: Any, widget: Any, manager: DialogManager) -> None:
    tenant_id = _tenant_id(manager)
    if not _can_manage(manager, tenant_id) or tenant_id is None:
        await notice_and_alert(manager, _("Недостаточно прав для этого действия."))
        return
    customer_id = _customer_id(manager)
    if customer_id is None:
        await answer_alert(manager, _("Покупатель не найден."))
        return
    sanctions = await resolve(manager, CustomerSanctionService)
    session = await resolve(manager, AsyncSession)
    try:
        revoked = await sanctions.unmute(actor_id(manager) or 0, tenant_id, customer_id)
        if revoked is None:
            await answer_alert(manager, _("Активный мут не найден."))
            return
        await session.commit()
    except IntegrityError:
        await session.rollback()
        await notice_and_alert(manager, _("Не удалось снять мут, попробуйте ещё раз."))
        return
    await sanctions.invalidate_customer_cache(tenant_id, customer_id)
    await answer_alert(manager, _("Мут снят."))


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
            ListGroup(
                Row(
                    Button(
                        Format("{item[label]}"),
                        id="b_open",
                        on_click=on_open_buyer,
                    ),
                ),
                id="buyers_list",
                items="items",
                item_id_getter=itemgetter("cid"),
                when="can_view",
            ),
            Button(Format(_("🔍 Поиск")), id="buyers_search", on_click=on_search_prompt),
            Row(
                Button(Format(_("👥 Все")), id="buyers_all", on_click=on_filter_all),
                Button(
                    Format(_("🛍 Совершавшие покупки")),
                    id="buyers_purchased",
                    on_click=on_filter_purchased,
                ),
                Button(
                    Format(_("💰 Пополнявшие баланс")),
                    id="buyers_topped",
                    on_click=on_filter_topped,
                ),
                Button(Format(_("🚫 В муте")), id="buyers_muted", on_click=on_filter_muted),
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
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Button(
                Format(_("🚫 Выдать мут")),
                id="buyers_card_mute",
                on_click=on_open_mute,
                when="can_mute",
            ),
            Button(
                Format(_("✅ Снять мут")),
                id="buyers_card_unmute",
                on_click=on_unmute,
                when="can_unmute",
            ),
            Button(
                Format(_("📜 История санкций")),
                id="buyers_card_sanctions",
                on_click=on_open_sanctions,
                when="can_view",
            ),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="buyers_card_back", state=BuyersSG.list)
            ),
            state=BuyersSG.card,
            parse_mode=ParseMode.HTML,
            getter=[card_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Row(
                Button(Format(_("1ч")), id="buyers_mute_1h", on_click=on_mute_1h),
                Button(Format(_("24ч")), id="buyers_mute_24h", on_click=on_mute_24h),
                Button(Format(_("7д")), id="buyers_mute_7d", on_click=on_mute_7d),
                Button(Format(_("бессрочно")), id="buyers_mute_perm", on_click=on_mute_perm),
                when="can_manage",
            ),
            TextInput(
                id="buyers_mute_reason_in", type_factory=str, on_success=on_mute_reason_input
            ),
            Button(
                Format(_("✅ Подтвердить мут")),
                id="buyers_mute_confirm",
                on_click=on_mute_confirm,
                when="can_manage",
            ),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="buyers_mute_back", state=BuyersSG.card)
            ),
            state=BuyersSG.mute,
            parse_mode=ParseMode.HTML,
            getter=[mute_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="buyers_sanctions_back", state=BuyersSG.card)
            ),
            state=BuyersSG.sanctions,
            parse_mode=ParseMode.HTML,
            getter=[sanctions_getter, _shop_heading_getter],
        ),
        getter=nav_texts_getter,
    )
