"""Platform Binance settings dialog - SUPERUSER ONLY (task-01b, decision 4a).

Every getter/handler re-checks ``is_superuser`` on the server (the system
settings pattern). Secrets are masked, the input message is deleted, the DB
columns are EncryptedString; nothing secret enters FSM/dialog data or logs.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

import structlog
from aiogram.enums import ParseMode
from aiogram.types import Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Group, Start, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _
from app.modules.billing.presentation.tg_master.states import (
    AdjustmentSG,
    BinancePlatformSG,
)
from app.modules.billing.topup import BinancePlatformService
from app.modules.iam.presentation.tg_master.common import snapshot_of
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    answer_alert,
    compose,
    notice_and_alert,
    resolve,
)
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    nav_menu_row,
    nav_texts_getter,
)

_log = structlog.get_logger(__name__)


def _allowed(manager: DialogManager) -> bool:
    """Server-side superuser gate on EVERY action (decision 6a pattern)."""
    return bool(snapshot_of(manager).is_superuser)


async def menu_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {
            "text": _("Недостаточно прав для этого действия."),
            "can_edit": False,
            "toggle": "",
        }
    service = await resolve(dialog_manager, BinancePlatformService)
    row = await service.get()
    if row is None:
        # review TP-C: a refusal of «Включить» (no row) is not re-shown after the keys are saved.
        dialog_manager.dialog_data.pop("binance_error", None)
        return {
            "text": _("Binance (платформа) не настроен. Заполните API key и API secret."),
            "can_edit": True,
            "toggle": _("▶️ Включить"),
        }
    lines = [
        _("Binance (платформа): {state}").format(
            state=_("включён") if row.is_enabled else _("выключен")
        ),
        f"API key: {'••••' if row.api_key else '—'}",
        f"API secret: {'••••' if row.api_secret else '—'}",
    ]
    rates = row.fiat_rates or {}
    lines += [
        _("Курс RUB (за 1 USD): {rate}").format(rate=rates.get("RUB") or "—"),
        _("Курс EUR (за 1 USD): {rate}").format(rate=rates.get("EUR") or "—"),
    ]
    notice = dialog_manager.dialog_data.pop("binance_error", None)
    if notice:
        lines.append(str(notice))
    return {
        # review TP-6: a pending notice of the shared helpers (a success of a text input) is
        # shown once here and never leaks into a later window of this dialog.
        "text": compose(dialog_manager, "\n".join(lines)),
        "can_edit": True,
        "toggle": _("⏸ Выключить") if row.is_enabled else _("▶️ Включить"),
    }


async def input_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _("Недостаточно прав для этого действия.")}
    return {"text": _("Введите значение сообщением:")}


async def _save(manager: DialogManager, **fields: Any) -> None:
    if not _allowed(manager):
        return
    service = await resolve(manager, BinancePlatformService)
    await service.upsert(**fields)
    await manager.switch_to(BinancePlatformSG.menu)


async def on_key(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    try:
        await _save(manager, api_key=value.strip())
    finally:
        # fix-1 TP10: the secret message is deleted even when the save fails.
        try:
            await message.delete()
        except Exception as error:  # noqa: BLE001 - deletion is best-effort
            _log.debug("secret_message_delete_failed", error_type=type(error).__name__)


async def on_secret(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    try:
        await _save(manager, api_secret=value.strip())
    finally:
        try:
            await message.delete()
        except Exception as error:  # noqa: BLE001
            _log.debug("secret_message_delete_failed", error_type=type(error).__name__)


async def _on_rate(message: Message, manager: DialogManager, currency: str, value: str) -> None:
    """Variant A: the superuser sets units of the shop currency per 1 USD."""
    if not _allowed(manager):
        return
    try:
        rate = Decimal(value.strip().replace(",", "."))
    except InvalidOperation:
        rate = Decimal("NaN")
    if not rate.is_finite() or rate <= 0:
        # F20 note 4: a refusal is a modal alert, not the last line of the status text.
        refusal = _("Некорректный курс: нужно конечное число больше нуля.")
        manager.dialog_data["binance_error"] = refusal
        await answer_alert(manager, refusal)  # the window text keeps the status-line copy
        await manager.switch_to(BinancePlatformSG.menu)
        return
    service = await resolve(manager, BinancePlatformService)
    await service.set_fiat_rate(currency, rate, actor=actor_id(manager))
    manager.dialog_data.pop("binance_error", None)
    await notice_and_alert(manager, _("Курс сохранён."), alert=False)  # review TP-2
    await manager.switch_to(BinancePlatformSG.menu)


async def on_rub(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    await _on_rate(message, manager, "RUB", value)


async def on_eur(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    await _on_rate(message, manager, "EUR", value)


async def on_toggle(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    service = await resolve(manager, BinancePlatformService)
    row = await service.get()
    if row is None or (not row.is_enabled and (not row.api_key or not row.api_secret)):
        # F20 note 4: «Включить» without keys is refused with an alert (F5/F6 convention).
        refusal = _("Binance не настроен: заполните API key и API secret.")
        manager.dialog_data["binance_error"] = refusal
        await answer_alert(manager, refusal)  # the window text keeps the status-line copy
        return
    manager.dialog_data.pop("binance_error", None)
    await service.upsert(is_enabled=not row.is_enabled)
    await notice_and_alert(manager, _("Готово."), alert=False)


def _input_window(state: Any, widget_id: str, on_success: Any) -> Window:
    return Window(
        Format("{text}"),
        TextInput(id=widget_id, type_factory=str, on_success=on_success),
        nav_menu_row(
            SwitchTo(Format(_("⬅️ Назад")), id=f"{widget_id}_back", state=BinancePlatformSG.menu)
        ),
        state=state,
        parse_mode=ParseMode.HTML,
        getter=input_getter,
    )


def binance_platform_dialog() -> Dialog:
    """New Dialog instance (a dialog router can be included only once)."""
    return Dialog(
        Window(
            Format("{text}"),
            Group(
                SwitchTo(
                    Format(_("🔑 API key")),
                    id="bp_key",
                    state=BinancePlatformSG.key_input,
                    when="can_edit",
                ),
                SwitchTo(
                    Format(_("🔐 API secret")),
                    id="bp_secret",
                    state=BinancePlatformSG.secret_input,
                    when="can_edit",
                ),
                SwitchTo(
                    Format(_("💱 Курс RUB")),
                    id="bp_rub",
                    state=BinancePlatformSG.rub_input,
                    when="can_edit",
                ),
                SwitchTo(
                    Format(_("💱 Курс EUR")),
                    id="bp_eur",
                    state=BinancePlatformSG.eur_input,
                    when="can_edit",
                ),
                Button(Format("{toggle}"), id="bp_toggle", on_click=on_toggle, when="can_edit"),
                # IA menu A (F20): «Операции» is a top-level superuser section of the main menu.
                Start(
                    Format(_("💳 Корректировка")),
                    id="bp_adj",
                    state=AdjustmentSG.tenants,
                    when="can_edit",
                ),
                width=2,
            ),
            nav_menu_row(Cancel(Format(_("⬅️ Назад")))),
            state=BinancePlatformSG.menu,
            parse_mode=ParseMode.HTML,
            getter=menu_getter,
        ),
        _input_window(BinancePlatformSG.key_input, "bp_key_in", on_key),
        _input_window(BinancePlatformSG.secret_input, "bp_secret_in", on_secret),
        _input_window(BinancePlatformSG.rub_input, "bp_rub_in", on_rub),
        _input_window(BinancePlatformSG.eur_input, "bp_eur_in", on_eur),
        getter=nav_texts_getter,
    )
