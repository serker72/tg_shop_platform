"""Billing settings dialog in the shop card (task-09 + task-01a, accounting.manage).

Provider switch btcpay/cryptobot (task-01a). Every getter/handler re-checks
``accounting.manage`` on the server (forged callbacks reach hidden buttons).
Secrets are shown masked and never stored in FSM/dialog data beyond the single
input message; the DB column is encrypted.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Final
from uuid import UUID

import structlog
from aiogram.enums import ParseMode
from aiogram.types import Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, Column, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _
from app.modules.billing.presentation.tg_master.states import BillingSG
from app.modules.billing.providers.cryptobot import DEFAULT_BASE_URL
from app.modules.billing.topup import PaymentSettingsService
from app.modules.iam.permissions import ACCOUNTING_MANAGE
from app.modules.iam.presentation.tg_master.common import in_scope, snapshot_of
from app.shared_kernel.domain.exceptions import ValidationError
from app.shared_kernel.presentation.tg_master.common import resolve
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    nav_menu_row,
    nav_texts_getter,
)

_log = structlog.get_logger(__name__)

_PROVIDERS: Final = ("btcpay", "cryptobot", "binance")
_PROVIDER_LABELS: Final = {"btcpay": "BTCPay", "cryptobot": "CryptoBot", "binance": "Binance"}


def _tenant_id(manager: DialogManager) -> UUID | None:
    data: Any = manager.start_data
    raw = data.get("tenant_id") if isinstance(data, dict) else None
    try:
        return UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _allowed(manager: DialogManager, tenant_id: UUID | None) -> bool:
    """accounting.manage AND shop scope (D9): a forged tenant_id is rejected."""
    if tenant_id is None:
        return False
    snapshot = snapshot_of(manager)
    return snapshot.decide(ACCOUNTING_MANAGE, tenant_id).allowed and in_scope(snapshot, tenant_id)


def _provider(manager: DialogManager) -> str:
    """Selected provider tab; only the display choice lives in dialog data."""
    value = manager.dialog_data.get("billing_provider", "btcpay")
    return value if value in _PROVIDERS else "btcpay"


def _missing_text(provider: str) -> str:
    if provider == "btcpay":
        return _("BTCPay не настроен: заполните URL, Store ID и API-ключ.")
    if provider == "binance":
        return _("Binance: сохраните комиссию, затем включите шлюз.")
    return _("CryptoBot не настроен: заполните API-токен.")


async def menu_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    tenant_id = _tenant_id(dialog_manager)
    can_edit = _allowed(dialog_manager, tenant_id)
    provider = _provider(dialog_manager)
    switch = {
        "btcpay_label": "BTCPay ✓" if provider == "btcpay" else "BTCPay",
        "cryptobot_label": "CryptoBot ✓" if provider == "cryptobot" else "CryptoBot",
        "binance_label": "Binance ✓" if provider == "binance" else "Binance",
        "btcpay_fields": can_edit and provider == "btcpay",
        "cred_fields": can_edit and provider in ("btcpay", "cryptobot"),
        "key_label": _("API-ключ") if provider == "btcpay" else _("API-токен"),
    }
    if not can_edit:
        return {
            "text": _("Недостаточно прав для этого действия."),
            "can_edit": False,
            "toggle": "",
            **switch,
        }
    label = _PROVIDER_LABELS[provider]
    service = await resolve(dialog_manager, PaymentSettingsService)
    row = await service.get(tenant_id, provider) if tenant_id is not None else None
    if row is None:
        texts = {
            "btcpay": _("BTCPay не настроен. Заполните URL, Store ID и API-ключ."),
            "cryptobot": _(
                "CryptoBot не настроен. Заполните API-токен (URL — опционально, testnet)."
            ),
            "binance": _("Binance не настроен. Сохраните комиссию и включите шлюз."),
        }
        return {"text": texts[provider], "can_edit": True, "toggle": _("Включить"), **switch}
    lines = [
        _("{provider}: {state}").format(
            provider=label, state=_("включён") if row.is_enabled else _("выключен")
        ),
    ]
    if provider == "btcpay":
        lines += [
            f"URL: {row.url or '—'}",
            f"Store ID: {row.store_id or '—'}",
            f"API key: {'••••' if row.api_key else '—'}",
        ]
    elif provider == "cryptobot":
        lines += [
            f"URL: {row.url or DEFAULT_BASE_URL}",
            f"API token: {'••••' if row.api_key else '—'}",
        ]
    else:
        lines.append(_("Ключи Binance — в платформенных настройках (суперадмин)."))
    lines.append(_("Комиссия: {fee}%").format(fee=row.fee_percent))
    notice = dialog_manager.dialog_data.pop("billing_error", None)
    if notice:
        lines.append(str(notice))
    return {
        "text": "\n".join(lines),
        "can_edit": True,
        "toggle": _("Выключить") if row.is_enabled else _("Включить"),
        **switch,
    }


async def input_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager, _tenant_id(dialog_manager)):
        return {"text": _("Недостаточно прав для этого действия.")}
    if (
        dialog_manager.current_context().state == BillingSG.url_input
        and _provider(dialog_manager) == "cryptobot"
    ):
        # fix-wave P6: the allowlist of the CryptoBot URL is stated before the input
        return {
            "text": _(
                "Введите URL CryptoBot (https://pay.crypt.bot/api или "
                "https://testnet-pay.crypt.bot/api):"
            )
        }
    return {"text": _("Введите значение сообщением:")}


def _refusal_text(error: ValidationError) -> str:
    """User text of a refused save (fix-wave P6): the CryptoBot URL allowlist has its own
    Russian message; other validations keep the service message."""
    if error.code == "invalid_url":
        return _(
            "Некорректный URL CryptoBot: укажите https://pay.crypt.bot/api или "
            "https://testnet-pay.crypt.bot/api."
        )
    return str(error)


async def _save(manager: DialogManager, **fields: Any) -> None:
    tenant_id = _tenant_id(manager)
    if not _allowed(manager, tenant_id) or tenant_id is None:
        return
    service = await resolve(manager, PaymentSettingsService)
    try:
        await service.upsert(tenant_id, provider=_provider(manager), **fields)
    except ValidationError as error:
        # fix-1 TP3: a rejected CryptoBot URL surfaces as a readable menu notice.
        manager.dialog_data["billing_error"] = _refusal_text(error)
    await manager.switch_to(BillingSG.menu)


async def _switch_provider(manager: DialogManager, provider: str) -> None:
    if not _allowed(manager, _tenant_id(manager)):
        return
    manager.dialog_data["billing_provider"] = provider
    manager.dialog_data.pop("billing_error", None)


async def on_provider_btcpay(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _switch_provider(manager, "btcpay")


async def on_provider_cryptobot(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _switch_provider(manager, "cryptobot")


async def on_provider_binance(callback: Any, widget: Any, manager: DialogManager) -> None:
    await _switch_provider(manager, "binance")


async def on_url(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    await _save(manager, url=value.strip())


async def on_store(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    await _save(manager, store_id=value.strip())


async def on_key(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    await _save(manager, api_key=value.strip())
    try:
        await message.delete()  # D16: the secret message must not stay in the chat
    except Exception as error:  # noqa: BLE001 - deletion is best-effort
        _log.debug("secret_message_delete_failed", error_type=type(error).__name__)


async def on_secret(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    await _save(manager, webhook_secret=value.strip())
    try:
        await message.delete()
    except Exception as error:  # noqa: BLE001
        _log.debug("secret_message_delete_failed", error_type=type(error).__name__)


async def on_fee(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    try:
        fee = Decimal(value.strip().replace(",", "."))
    except InvalidOperation:
        return
    if not Decimal("0") <= fee <= Decimal("100"):
        return
    await _save(manager, fee_percent=fee)


async def on_toggle(callback: Any, widget: Any, manager: DialogManager) -> None:
    tenant_id = _tenant_id(manager)
    if not _allowed(manager, tenant_id) or tenant_id is None:
        return
    provider = _provider(manager)
    service = await resolve(manager, PaymentSettingsService)
    row = await service.get(tenant_id, provider)
    if row is None:
        manager.dialog_data["billing_error"] = _missing_text(provider)
        return
    if not row.is_enabled:
        incomplete = (
            (not row.url or not row.store_id or not row.api_key)
            if provider == "btcpay"
            else (not row.api_key)  # cryptobot: url is optional (production default)
            if provider == "cryptobot"
            else False  # binance: per-tenant row is only is_enabled + fee
        )
        if incomplete:
            manager.dialog_data["billing_error"] = _missing_text(provider)
            return
    manager.dialog_data.pop("billing_error", None)
    await service.upsert(tenant_id, provider=provider, is_enabled=not row.is_enabled)


async def _back_to_tenant(callback: Any, widget: Any, manager: DialogManager) -> None:
    """«Назад» of the provider list: back to the shop card (the Start caller)."""
    await manager.done()


async def providers_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    """F20 5b: the intermediate choice of the payment system, its state on the same line."""
    labels = {f"prov_{provider}": label for provider, label in _PROVIDER_LABELS.items()}
    tenant_id = _tenant_id(dialog_manager)
    if not _allowed(dialog_manager, tenant_id) or tenant_id is None:
        return {"text": _("Недостаточно прав для этого действия."), "can_edit": False, **labels}
    service = await resolve(dialog_manager, PaymentSettingsService)
    lines = [_("Платежные системы магазина (выберите провайдера):")]
    for provider in _PROVIDERS:
        row = await service.get(tenant_id, provider)
        if row is None:
            state = _("не настроен")
        else:
            state = _("включён") if row.is_enabled else _("выключен")
        lines.append(f"{_PROVIDER_LABELS[provider]}: {state}")
    return {"text": "\n".join(lines), "can_edit": True, **labels}


def _pick_provider(provider: str) -> Any:
    """Button of the provider list: selects the tab and opens the parameters window."""

    async def on_click(callback: Any, widget: Any, manager: DialogManager) -> None:
        await _switch_provider(manager, provider)
        await manager.switch_to(BillingSG.menu)

    return on_click


def _input_window(state: Any, widget_id: str, on_success: Any) -> Window:
    return Window(
        Format("{text}"),
        TextInput(id=widget_id, type_factory=str, on_success=on_success),
        nav_menu_row(SwitchTo(Format(_("Назад")), id=f"{widget_id}_back", state=BillingSG.menu)),
        state=state,
        parse_mode=ParseMode.HTML,
        getter=input_getter,
    )


def billing_dialog() -> Dialog:
    """New Dialog instance (a dialog router can be included only once)."""
    return Dialog(
        Window(
            Format("{text}"),
            Column(
                *(
                    Button(
                        Format(f"{{prov_{provider}}}"),
                        id=f"b_pick_{provider}",
                        on_click=_pick_provider(provider),
                        when="can_edit",
                    )
                    for provider in _PROVIDERS
                )
            ),
            nav_menu_row(Button(Format(_("Назад")), id="b_prov_back", on_click=_back_to_tenant)),
            state=BillingSG.providers,
            parse_mode=ParseMode.HTML,
            getter=providers_getter,
        ),
        Window(
            Format("{text}"),
            Column(
                Button(
                    Format("{btcpay_label}"),
                    id="b_prov_btcpay",
                    on_click=on_provider_btcpay,
                    when="can_edit",
                ),
                Button(
                    Format("{cryptobot_label}"),
                    id="b_prov_cryptobot",
                    on_click=on_provider_cryptobot,
                    when="can_edit",
                ),
                Button(
                    Format("{binance_label}"),
                    id="b_prov_binance",
                    on_click=on_provider_binance,
                    when="can_edit",
                ),
                SwitchTo(
                    Format(_("URL")), id="b_url", state=BillingSG.url_input, when="cred_fields"
                ),
                SwitchTo(
                    Format(_("Store ID")),
                    id="b_store",
                    state=BillingSG.store_input,
                    when="btcpay_fields",
                ),
                SwitchTo(
                    Format("{key_label}"), id="b_key", state=BillingSG.key_input, when="cred_fields"
                ),
                SwitchTo(
                    Format(_("Webhook secret")),
                    id="b_secret",
                    state=BillingSG.secret_input,
                    when="btcpay_fields",
                ),
                SwitchTo(
                    Format(_("Комиссия %")), id="b_fee", state=BillingSG.fee_input, when="can_edit"
                ),
                Button(Format("{toggle}"), id="b_toggle", on_click=on_toggle, when="can_edit"),
            ),
            # F20 5b: «Назад» of the parameters -> the provider list, not the shop card.
            nav_menu_row(SwitchTo(Format(_("Назад")), id="b_back", state=BillingSG.providers)),
            state=BillingSG.menu,
            parse_mode=ParseMode.HTML,
            getter=menu_getter,
        ),
        _input_window(BillingSG.url_input, "b_url_in", on_url),
        _input_window(BillingSG.store_input, "b_store_in", on_store),
        _input_window(BillingSG.key_input, "b_key_in", on_key),
        _input_window(BillingSG.secret_input, "b_secret_in", on_secret),
        _input_window(BillingSG.fee_input, "b_fee_in", on_fee),
        getter=nav_texts_getter,
    )
