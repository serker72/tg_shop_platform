"""Owner-only manual balance correction dialog (follow-up W2).

EVERY getter/handler re-checks ``is_superuser`` on the server (forged
callbacks reach hidden buttons); the confirm handler additionally re-checks
the actor against the DB (the userbot platform pattern). The wizard: shop ->
customer (telegram_user_id or UUID) -> sign -> amount -> reason -> optional
payment_id -> a SEPARATE confirmation window -> result with the new balance.
One ``adj_op`` UUID per attempt: a double click never produces a second
ledger row (context is dropped on success + UNIQUE ``(tenant_id, reference)``).
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from html import escape as html_escape
from typing import Any
from uuid import UUID, uuid4

from aiogram.enums import ParseMode
from aiogram.types import Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Row, Select, SwitchTo
from aiogram_dialog.widgets.text import Format, Multi
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.i18n import gettext as _
from app.modules.billing.adjustments import (
    AdjustmentService,
    validate_adjustment_amount,
    validate_adjustment_reason,
)
from app.modules.billing.presentation.tg_master.states import AdjustmentSG
from app.modules.iam.models import User as IamUser
from app.modules.iam.presentation.tg_master.common import snapshot_of
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    resolve,
)
from app.shared_kernel.presentation.tg_master.shop_heading import make_shop_heading_getter
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    nav_menu_row,
    nav_texts_getter,
)

_DENY = "Недостаточно прав для этого действия."
_LOST = "Контекст операции потерян, начните заново."


def _allowed(manager: DialogManager) -> bool:
    return bool(snapshot_of(manager).is_superuser)


async def _service(manager: DialogManager) -> AdjustmentService:
    return await resolve(manager, AdjustmentService)


def _err_text(exc: DomainError) -> str:
    code = exc.code or ""
    if code == "invalid_amount":
        return _("Некорректная сумма.")
    if code == "invalid_reason":
        return _("Укажите причину (до 500 символов).")
    if code == "tenant_not_found":
        return _("Магазин не найден.")
    if code == "customer_not_found":
        return _("Покупатель не найден.")
    if code == "insufficient_funds":
        return _("Недостаточно средств покупателя.")
    if code == "invalid_payment":
        return _("Платёж не найден.")
    if code == "duplicate_reference":
        return _("Корректировка уже выполнена (дубль отклонён).")
    if code == "adjustment_failed":
        return _("Корректировка не выполнена: ошибка записи.")
    return _("Корректировка отклонена.")


def _notice(manager: DialogManager, fallback: str) -> str:
    notice = manager.dialog_data.pop("adj_notice", None)
    return f"{html_escape(str(notice))}\n{fallback}" if notice else fallback


async def tenants_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False, "items": []}
    rows = await (await _service(dialog_manager)).list_tenants()
    items = [{"id": r.id.hex, "line": html_escape(r.name)} for r in rows]
    dialog_manager.dialog_data["adj_tenants"] = items
    text = _("Выберите магазин:") if items else _("Магазинов нет.")
    return {"text": text, "can_edit": True, "items": items}


async def on_tenant_pick(callback: Any, widget: Any, manager: DialogManager, item_id: str) -> None:
    if not _allowed(manager):
        return
    picked = next(
        (i for i in manager.dialog_data.get("adj_tenants", []) if i["id"] == item_id), None
    )
    if picked is None:
        return
    manager.dialog_data["adj_tenant"] = item_id
    manager.dialog_data["adj_tenant_name"] = picked["line"]
    await manager.switch_to(AdjustmentSG.customer_input)


async def customer_input_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY)}
    return {"text": _notice(dialog_manager, _("Введите telegram_user_id или UUID покупателя:"))}


async def on_customer_input(
    message: Message, widget: Any, manager: DialogManager, value: str
) -> None:
    if not _allowed(manager):
        return
    data = manager.dialog_data
    if not data.get("adj_tenant"):
        data["adj_notice"] = _(_LOST)
        await manager.switch_to(AdjustmentSG.tenants)
        return
    service = await _service(manager)
    tenant_id = UUID(data["adj_tenant"])
    customer = await service.find_customer(tenant_id, value)
    if customer is None:
        data["adj_notice"] = _("Покупатель не найден.")
        await manager.switch_to(AdjustmentSG.customer_input)
        return
    # a re-picked customer must never inherit the previous payment reference
    data.pop("adj_payment", None)
    data["adj_customer"] = customer.id.hex
    data["adj_customer_tg"] = str(customer.telegram_user_id)
    data["adj_currency"] = await service.get_currency(tenant_id)
    data["adj_balance"] = format(await service.get_balance_amount(tenant_id, customer.id), "f")
    await manager.switch_to(AdjustmentSG.direction)


async def direction_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False}
    data = dialog_manager.dialog_data
    if not data.get("adj_customer"):
        return {"text": _(_LOST), "can_edit": False}
    text = _("Покупатель {tg}: баланс {balance} {currency}").format(
        tg=data.get("adj_customer_tg"),
        balance=data.get("adj_balance"),
        currency=data.get("adj_currency"),
    )
    return {"text": text + "\n" + _("Выберите тип корректировки:"), "can_edit": True}


async def _pick_sign(manager: DialogManager, sign: str) -> None:
    if not _allowed(manager):
        return
    if not manager.dialog_data.get("adj_customer"):
        manager.dialog_data["adj_notice"] = _(_LOST)
        await manager.switch_to(AdjustmentSG.tenants)
        return
    manager.dialog_data["adj_sign"] = sign
    manager.dialog_data["adj_op"] = uuid4().hex
    await manager.switch_to(AdjustmentSG.amount_input)


async def on_credit(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _pick_sign(manager, "+")


async def on_debit(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _pick_sign(manager, "-")


async def amount_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY)}
    return {"text": _notice(dialog_manager, _("Введите сумму сообщением:"))}


async def on_amount(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager):
        return
    try:
        amount = Decimal(value.strip().replace(",", "."))
    except InvalidOperation:
        amount = Decimal("NaN")
    try:
        validate_adjustment_amount(amount)
    except DomainError:
        manager.dialog_data["adj_notice"] = _("Некорректная сумма.")
        await manager.switch_to(AdjustmentSG.amount_input)
        return
    if amount < 0:
        manager.dialog_data["adj_notice"] = _("Некорректная сумма.")
        await manager.switch_to(AdjustmentSG.amount_input)
        return
    manager.dialog_data["adj_amount"] = format(amount, "f")
    await manager.switch_to(AdjustmentSG.reason_input)


async def reason_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY)}
    return {"text": _notice(dialog_manager, _("Введите причину корректировки (обязательно):"))}


async def on_reason(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    if not _allowed(manager):
        return
    try:
        validate_adjustment_reason(value)
    except DomainError:
        manager.dialog_data["adj_notice"] = _("Укажите причину (до 500 символов).")
        await manager.switch_to(AdjustmentSG.reason_input)
        return
    manager.dialog_data["adj_reason"] = value.strip()
    await manager.switch_to(AdjustmentSG.payment_input)


async def payment_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY)}
    return {
        "text": _notice(dialog_manager, _("Введите payment_id (UUID) или нажмите «Пропустить»:"))
    }


async def on_payment_input(
    message: Message, widget: Any, manager: DialogManager, value: str
) -> None:
    if not _allowed(manager):
        return
    data = manager.dialog_data
    try:
        payment_id = UUID(value.strip())
    except ValueError:
        data["adj_notice"] = _("Некорректный payment_id.")
        await manager.switch_to(AdjustmentSG.payment_input)
        return
    if not data.get("adj_tenant"):
        data["adj_notice"] = _(_LOST)
        await manager.switch_to(AdjustmentSG.tenants)
        return
    service = await _service(manager)
    if not await service.payment_exists(UUID(data["adj_tenant"]), payment_id):
        data["adj_notice"] = _("Платёж не найден.")
        await manager.switch_to(AdjustmentSG.payment_input)
        return
    data["adj_payment"] = payment_id.hex
    await manager.switch_to(AdjustmentSG.confirm)


async def on_payment_skip(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    manager.dialog_data.pop("adj_payment", None)
    await manager.switch_to(AdjustmentSG.confirm)


def _wizard_ready(data: dict[str, Any]) -> bool:
    return all(
        data.get(k)
        for k in ("adj_tenant", "adj_customer", "adj_sign", "adj_amount", "adj_reason", "adj_op")
    )


async def confirm_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False}
    data = dialog_manager.dialog_data
    if not _wizard_ready(data):
        return {"text": _(_LOST), "can_edit": False}
    return {
        "text": _(
            "Подтвердите корректировку: {sign}{amount} {currency}\n"
            "Покупатель: {tg}\nПричина: {reason}\nПлатёж: {payment}"
        ).format(
            sign=data.get("adj_sign"),
            amount=data.get("adj_amount"),
            currency=data.get("adj_currency"),
            tg=data.get("adj_customer_tg"),
            reason=html_escape(str(data.get("adj_reason"))),
            payment=data.get("adj_payment") or "—",
        ),
        "can_edit": True,
    }


async def _db_superuser_ok(manager: DialogManager) -> bool:
    """Server-side re-check against the DB, not only the snapshot (userbot pattern)."""
    session = await resolve(manager, AsyncSession)
    row = await session.scalar(
        select(IamUser).where(
            IamUser.telegram_user_id == actor_id(manager),
            IamUser.is_superuser.is_(True),
            IamUser.is_active.is_(True),
            IamUser.is_deleted.is_(False),
        )
    )
    return row is not None


async def on_confirm(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    data = manager.dialog_data
    if not await _db_superuser_ok(manager):
        data["adj_result"] = _(_DENY)
        await manager.switch_to(AdjustmentSG.result)
        return
    if not _wizard_ready(data):
        # keep a previous success/error text: a double click must not erase it
        if not data.get("adj_result"):
            data["adj_result"] = _(_LOST)
        await manager.switch_to(AdjustmentSG.result)
        return
    amount = Decimal(data["adj_amount"])
    if data["adj_sign"] == "-":
        amount = -amount
    try:
        new_balance = await (await _service(manager)).adjust(
            tenant_id=UUID(data["adj_tenant"]),
            customer_id=UUID(data["adj_customer"]),
            amount=amount,
            reason=data["adj_reason"],
            actor=actor_id(manager),
            payment_id=UUID(data["adj_payment"]) if data.get("adj_payment") else None,
            operation_id=UUID(data["adj_op"]),
        )
        data["adj_result"] = _(
            "Корректировка выполнена. Новый баланс: {balance} {currency}"
        ).format(balance=format(new_balance, "f"), currency=data.get("adj_currency"))
        # drop the attempt context: a second click is a polite no-op, never a second row
        for key in (
            "adj_op",
            "adj_sign",
            "adj_amount",
            "adj_reason",
            "adj_payment",
            "adj_customer",
        ):
            data.pop(key, None)
    except DomainError as exc:
        data["adj_result"] = _err_text(exc)
    await manager.switch_to(AdjustmentSG.result)


async def result_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY)}
    return {"text": str(dialog_manager.dialog_data.get("adj_result", ""))}


_shop_heading_getter = make_shop_heading_getter(
    lambda manager: manager.dialog_data.get("adj_tenant") if _allowed(manager) else None
)


def adjustment_dialog() -> Dialog:
    """New Dialog instance (a dialog router can be included only once)."""
    return Dialog(
        Window(
            Format("{text}"),
            Select(
                Format("{item[line]}"),
                id="adj_tenant",
                item_id_getter=lambda i: i["id"],
                items="items",
                on_click=on_tenant_pick,
                when="can_edit",
            ),
            nav_menu_row(Cancel(Format(_("⬅️ Назад")))),
            state=AdjustmentSG.tenants,
            parse_mode=ParseMode.HTML,
            getter=tenants_getter,
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            TextInput(id="adj_customer_in", type_factory=str, on_success=on_customer_input),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="adj_cust_back", state=AdjustmentSG.tenants)
            ),
            state=AdjustmentSG.customer_input,
            parse_mode=ParseMode.HTML,
            getter=[customer_input_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Row(
                Button(
                    Format(_("💳 Пополнить")), id="adj_plus", on_click=on_credit, when="can_edit"
                ),
                Button(Format(_("💸 Списать")), id="adj_minus", on_click=on_debit, when="can_edit"),
            ),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="adj_dir_back", state=AdjustmentSG.customer_input)
            ),
            state=AdjustmentSG.direction,
            parse_mode=ParseMode.HTML,
            getter=[direction_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            TextInput(id="adj_amount_in", type_factory=str, on_success=on_amount),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="adj_amt_back", state=AdjustmentSG.direction)
            ),
            state=AdjustmentSG.amount_input,
            parse_mode=ParseMode.HTML,
            getter=[amount_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            TextInput(id="adj_reason_in", type_factory=str, on_success=on_reason),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="adj_rsn_back", state=AdjustmentSG.amount_input)
            ),
            state=AdjustmentSG.reason_input,
            parse_mode=ParseMode.HTML,
            getter=[reason_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            TextInput(id="adj_payment_in", type_factory=str, on_success=on_payment_input),
            Button(Format(_("⏭ Пропустить")), id="adj_pay_skip", on_click=on_payment_skip),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="adj_pay_back", state=AdjustmentSG.reason_input)
            ),
            state=AdjustmentSG.payment_input,
            parse_mode=ParseMode.HTML,
            getter=[payment_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Button(
                Format(_("✅ Подтвердить")),
                id="adj_ok",
                on_click=on_confirm,
                when="can_edit",
            ),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="adj_cf_back", state=AdjustmentSG.payment_input)
            ),
            state=AdjustmentSG.confirm,
            parse_mode=ParseMode.HTML,
            getter=[confirm_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="adj_res_back", state=AdjustmentSG.tenants)
            ),
            state=AdjustmentSG.result,
            parse_mode=ParseMode.HTML,
            getter=[result_getter, _shop_heading_getter],
        ),
        getter=nav_texts_getter,
    )
