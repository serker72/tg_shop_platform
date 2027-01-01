"""Billing settings dialog in the shop card (task-09 + task-01a, accounting.manage).

Provider switch btcpay/cryptobot (task-01a). Every getter/handler re-checks
``accounting.manage`` on the server (forged callbacks reach hidden buttons).
Secrets are shown masked and never stored in FSM/dialog data beyond the single
input message; the DB column is encrypted.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from html import escape
from typing import Any, Final
from uuid import UUID

import structlog
from aiogram.enums import ParseMode
from aiogram.types import Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, Group, Start, SwitchTo
from aiogram_dialog.widgets.text import Format, Multi

from app.core.i18n import gettext as _
from app.modules.billing.presentation.tg_master.buyers import BuyersSG
from app.modules.billing.presentation.tg_master.states import (
    BillingSG,
    BinanceOpsSG,
    BinancePlatformSG,
)
from app.modules.billing.providers.cryptobot import DEFAULT_BASE_URL
from app.modules.billing.topup import PaymentSettingsService
from app.modules.iam.admin_service import TenantAdminService, validate_tenant_settings
from app.modules.iam.permissions import ACCOUNTING_MANAGE, ACCOUNTING_VIEW
from app.modules.iam.presentation.tg_master.common import in_scope, snapshot_of
from app.shared_kernel.domain.exceptions import (
    PermissionDeniedError,
    ValidationError,
)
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

_log = structlog.get_logger(__name__)

_PROVIDERS: Final = ("btcpay", "cryptobot", "binance")
_PROVIDER_LABELS: Final = {
    "btcpay": "⚡️ BTCPay",
    "cryptobot": "💠 CryptoBot",
    "binance": "🟡 Binance",
}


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


def _snapshot_or_none(manager: DialogManager) -> Any:
    try:
        return snapshot_of(manager)
    except (AttributeError, KeyError, TypeError):
        return None


def _can_buyers(manager: DialogManager, tenant_id: UUID | None) -> bool:
    """task-01d: «👥 Покупатели» needs accounting.view AND the shop scope."""
    if tenant_id is None:
        return False
    snapshot = _snapshot_or_none(manager)
    if snapshot is None:
        return False
    return snapshot.decide(ACCOUNTING_VIEW, tenant_id).allowed and in_scope(snapshot, tenant_id)


def _is_superuser(manager: DialogManager) -> bool:
    snapshot = _snapshot_or_none(manager)
    return bool(getattr(snapshot, "is_superuser", False))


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
        "btcpay_fields": can_edit and provider == "btcpay",
        "cred_fields": can_edit and provider in ("btcpay", "cryptobot"),
        "key_label": _("🔑 API-ключ") if provider == "btcpay" else _("🔑 API-токен"),
    }
    is_superuser = _is_superuser(dialog_manager)
    if not can_edit:
        return {
            "text": _("Недостаточно прав для этого действия."),
            "can_edit": False,
            "toggle": "",
            "is_superuser": is_superuser,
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
        return {
            "text": texts[provider],
            "can_edit": True,
            "toggle": _("▶️ Включить"),
            "is_superuser": is_superuser,
            **switch,
        }
    lines = [
        _("{provider}: {state}").format(
            provider=label, state=_("включён") if row.is_enabled else _("выключен")
        ),
    ]
    if provider == "btcpay":
        lines += [
            f"URL: {escape(str(row.url)) if row.url else '—'}",
            f"Store ID: {escape(str(row.store_id)) if row.store_id else '—'}",
            f"API key: {'••••' if row.api_key else '—'}",
        ]
    elif provider == "cryptobot":
        lines += [
            f"URL: {escape(str(row.url or DEFAULT_BASE_URL))}",
            f"API token: {'••••' if row.api_key else '—'}",
        ]
    else:
        lines.append(_("Ключи Binance — в платформенных настройках (суперадмин)."))
    lines.append(_("Комиссия: {fee}%").format(fee=row.fee_percent))
    notice = dialog_manager.dialog_data.pop("billing_error", None)
    if notice:
        lines.append(escape(str(notice)))
    return {
        "text": "\n".join(lines),
        "can_edit": True,
        "toggle": _("⏸ Выключить") if row.is_enabled else _("▶️ Включить"),
        "is_superuser": is_superuser,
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


async def _open_buyers(callback: Any, widget: Any, manager: DialogManager) -> None:
    """task-01d: «👥 Покупатели» (``accounting.view`` + shop scope, re-checked here)."""
    tenant_id = _tenant_id(manager)
    if tenant_id is None:
        return
    snapshot = snapshot_of(manager)
    if not (snapshot.decide(ACCOUNTING_VIEW, tenant_id).allowed and in_scope(snapshot, tenant_id)):
        await answer_alert(manager, _("Недостаточно прав для этого действия."))
        return
    await manager.start(BuyersSG.list, data={"tenant_id": str(tenant_id)})


def _parse_amounts(value: str) -> list[int | float] | None:
    """«50, 100, 200» -> [50, 100, 200]; garbage / NaN / >2 decimals -> ``None``."""
    result: list[int | float] = []
    for token in (value or "").replace(";", ",").split(","):
        raw = token.strip().replace(" ", "")
        if not raw:
            continue
        try:
            number = Decimal(raw)
            if not number.is_finite():
                return None
            if number != number.quantize(Decimal("0.01")):
                return None
            integral = number == number.to_integral_value()
        except InvalidOperation:
            return None
        result.append(int(number) if integral else float(number))
    return result


async def on_quick_amounts(message: Any, widget: Any, manager: DialogManager, value: str) -> None:
    """task-01d: saves ``quick_topup_amounts`` of the shop (client-bot presets)."""
    tenant_id = _tenant_id(manager)
    if not _allowed(manager, tenant_id) or tenant_id is None:
        return
    amounts = _parse_amounts(value)
    try:
        if amounts is None:
            raise ValidationError("Invalid quick top-up amounts", code="invalid_settings")
        validated = validate_tenant_settings({"quick_topup_amounts": amounts})
    except ValidationError:
        manager.dialog_data["billing_error"] = _(
            "Некорректные суммы: введите положительные числа через запятую (до 5 значений)."
        )
        await manager.switch_to(BillingSG.menu)
        return
    service = await resolve(manager, TenantAdminService)
    try:
        await service.update_settings(actor_id(manager), tenant_id, validated)
    except PermissionDeniedError:
        text = _("Недостаточно прав для этого действия.")
        manager.dialog_data["billing_error"] = text
        await notice_and_alert(manager, text)
        await manager.switch_to(BillingSG.menu)
        return
    except ValidationError as error:
        manager.dialog_data["billing_error"] = _refusal_text(error)
        await manager.switch_to(BillingSG.menu)
        return
    manager.dialog_data.pop("billing_error", None)
    await manager.switch_to(BillingSG.menu)


async def quick_amounts_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    tenant_id = _tenant_id(dialog_manager)
    if not _allowed(dialog_manager, tenant_id) or tenant_id is None:
        return {"text": _("Недостаточно прав для этого действия.")}
    service = await resolve(dialog_manager, PaymentSettingsService)
    current = await service.get_quick_topup_amounts(tenant_id)
    current_text = ", ".join(str(v) for v in current)
    return {
        "text": _(
            "Текущие суммы: {current}\n"
            "Суммы быстрого пополнения (через запятую, до 5 значений, например: 50, 100, 200):"
        ).format(current=current_text)
    }


async def providers_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    """F20 5b: the intermediate choice of the payment system, its state on the same line."""
    labels = {f"prov_{provider}": label for provider, label in _PROVIDER_LABELS.items()}
    tenant_id = _tenant_id(dialog_manager)
    can_view_buyers = _can_buyers(dialog_manager, tenant_id)
    if not _allowed(dialog_manager, tenant_id) or tenant_id is None:
        return {
            "text": _("Недостаточно прав для этого действия."),
            "can_edit": False,
            "can_view_buyers": can_view_buyers,
            **labels,
        }
    service = await resolve(dialog_manager, PaymentSettingsService)
    lines = [_("Платежные системы магазина (выберите провайдера):")]
    for provider in _PROVIDERS:
        row = await service.get(tenant_id, provider)
        if row is None:
            state = _("не настроен")
        else:
            state = _("включён") if row.is_enabled else _("выключен")
        lines.append(f"{_PROVIDER_LABELS[provider]}: {state}")
    return {
        "text": "\n".join(lines),
        "can_edit": True,
        "can_view_buyers": can_view_buyers,
        **labels,
    }


def _pick_provider(provider: str) -> Any:
    """Button of the provider list: selects the tab and opens the parameters window."""

    async def on_click(callback: Any, widget: Any, manager: DialogManager) -> None:
        await _switch_provider(manager, provider)
        await manager.switch_to(BillingSG.menu)

    return on_click


_shop_heading_getter = make_shop_heading_getter(_tenant_id)


def _input_window(state: Any, widget_id: str, on_success: Any) -> Window:
    return Window(
        Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
        TextInput(id=widget_id, type_factory=str, on_success=on_success),
        nav_menu_row(SwitchTo(Format(_("⬅️ Назад")), id=f"{widget_id}_back", state=BillingSG.menu)),
        state=state,
        parse_mode=ParseMode.HTML,
        getter=[input_getter, _shop_heading_getter],
    )


def billing_dialog() -> Dialog:
    """New Dialog instance (a dialog router can be included only once)."""
    return Dialog(
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Group(
                *(
                    Button(
                        Format(f"{{prov_{provider}}}"),
                        id=f"b_pick_{provider}",
                        on_click=_pick_provider(provider),
                        when="can_edit",
                    )
                    for provider in _PROVIDERS
                ),
                width=2,
            ),
            Button(
                Format(_("👥 Покупатели")),
                id="b_buyers",
                on_click=_open_buyers,
                when="can_view_buyers",
            ),
            nav_menu_row(Button(Format(_("⬅️ Назад")), id="b_prov_back", on_click=_back_to_tenant)),
            state=BillingSG.providers,
            parse_mode=ParseMode.HTML,
            getter=[providers_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Group(
                SwitchTo(
                    Format(_("🔗 URL")), id="b_url", state=BillingSG.url_input, when="cred_fields"
                ),
                SwitchTo(
                    Format(_("🆔 Store ID")),
                    id="b_store",
                    state=BillingSG.store_input,
                    when="btcpay_fields",
                ),
                SwitchTo(
                    Format("{key_label}"), id="b_key", state=BillingSG.key_input, when="cred_fields"
                ),
                SwitchTo(
                    Format(_("🔐 Webhook secret")),
                    id="b_secret",
                    state=BillingSG.secret_input,
                    when="btcpay_fields",
                ),
                SwitchTo(
                    Format(_("💲 Комиссия %")),
                    id="b_fee",
                    state=BillingSG.fee_input,
                    when="can_edit",
                ),
                Button(Format("{toggle}"), id="b_toggle", on_click=on_toggle, when="can_edit"),
                SwitchTo(
                    Format(_("💲 Суммы пополнения")),
                    id="b_quick",
                    state=BillingSG.quick_amounts,
                    when="can_edit",
                ),
                Start(
                    Format(_("💱 Операции")),
                    id="b_ops",
                    state=BinanceOpsSG.menu,
                    when="is_superuser",
                ),
                Start(
                    Format(_("🟡 Бинанс")),
                    id="b_binance",
                    state=BinancePlatformSG.menu,
                    when="is_superuser",
                ),
                width=2,
            ),
            # F20 5b: «Назад» of the parameters -> the provider list, not the shop card.
            nav_menu_row(SwitchTo(Format(_("⬅️ Назад")), id="b_back", state=BillingSG.providers)),
            state=BillingSG.menu,
            parse_mode=ParseMode.HTML,
            getter=[menu_getter, _shop_heading_getter],
        ),
        _input_window(BillingSG.url_input, "b_url_in", on_url),
        _input_window(BillingSG.store_input, "b_store_in", on_store),
        _input_window(BillingSG.key_input, "b_key_in", on_key),
        _input_window(BillingSG.secret_input, "b_secret_in", on_secret),
        _input_window(BillingSG.fee_input, "b_fee_in", on_fee),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            TextInput(id="b_quick_in", type_factory=str, on_success=on_quick_amounts),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="b_quick_in_back", state=BillingSG.menu)
            ),
            state=BillingSG.quick_amounts,
            parse_mode=ParseMode.HTML,
            getter=[quick_amounts_getter, _shop_heading_getter],
        ),
        getter=nav_texts_getter,
    )
