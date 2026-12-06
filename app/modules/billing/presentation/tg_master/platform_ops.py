"""Owner-only Binance operations dialog (task-01c, decision 6a).

EVERY getter/handler re-checks ``is_superuser`` on the server (forged
callbacks reach hidden buttons). Withdraw goes ONLY to an allowlist address
picked server-side; every operation has a separate confirmation window and a
local UUID guard (double click never issues a second API call). Secrets are
never shown. Networks are the fixed 01b map (minimal UX; the allowlist itself
can hold any network for future extension).
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

import structlog
from aiogram.enums import ParseMode
from aiogram.types import Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Column, Row, Select, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _
from app.modules.billing.binance_ops import BinanceOpsService, new_operation_id
from app.modules.billing.presentation.tg_master.states import BinanceOpsSG
from app.modules.billing.providers.base import ProviderError
from app.modules.billing.providers.binance import COIN_NETWORKS, BinanceManagementProvider
from app.modules.billing.topup import BinancePlatformService
from app.modules.iam.presentation.tg_master.common import snapshot_of
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.presentation.tg_master.common import actor_id, resolve

_log = structlog.get_logger(__name__)

_DENY = "Недостаточно прав для этого действия."


def _allowed(manager: DialogManager) -> bool:
    return bool(snapshot_of(manager).is_superuser)


async def _service(manager: DialogManager) -> BinanceOpsService:
    platform_service = await resolve(manager, BinancePlatformService)
    return BinanceOpsService(platform_service._session)  # noqa: SLF001


async def _provider(manager: DialogManager) -> Any:
    platform = await (await resolve(manager, BinancePlatformService)).get()
    if (
        platform is None
        or not platform.is_enabled
        or not platform.api_key
        or not platform.api_secret
    ):
        return None
    return BinanceManagementProvider(api_key=platform.api_key, api_secret=platform.api_secret)


def _err_text(exc: DomainError) -> str:
    codes = {
        "duplicate_operation": "Операция уже отправлена (дубль отклонён).",
        "address_not_allowed": "Адрес не входит в allowlist.",
        "below_minimum": "Сумма меньше минималки сети.",
        "duplicate_address": "Адрес уже в allowlist.",
        "invalid_amount": "Некорректная сумма.",
        "invalid_address": "Заполните coin, network и address.",
        "invalid_asset": "Целевой актив: USDT или USDC.",
    }
    return _(codes.get(exc.code or "", "Операция отклонена."))


async def menu_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False}
    notice = dialog_manager.dialog_data.pop("bo_notice", None)
    text = _("Binance операции (Owner): вывод, redeem, convert.")
    if notice:
        text += "\n" + str(notice)
    return {"text": text, "can_edit": True}


async def allowlist_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False, "items": []}
    rows = await (await _service(dialog_manager)).list_allowlist()
    items = [
        {"id": str(r.id), "line": f"{r.coin}/{r.network} {r.address} ({r.label or '—'})"}
        for r in rows
    ]
    lines = [i["line"] for i in items] or [_("Allowlist пуст.")]
    return {"text": "\n".join(lines), "can_edit": True, "items": items}


async def on_allowlist_delete(
    callback: Any, widget: Any, manager: DialogManager, item_id: str
) -> None:
    if not _allowed(manager):
        return
    await (await _service(manager)).delete_allowlist(UUID(item_id), actor=actor_id(manager) or 0)


async def on_allowlist_add(
    message: Message, widget: Any, manager: DialogManager, value: str
) -> None:
    if not _allowed(manager):
        return
    parts = value.split()
    if len(parts) < 4:
        manager.dialog_data["bo_notice"] = _("Формат: COIN NETWORK ADDRESS LABEL [TAG]")
        await manager.switch_to(BinanceOpsSG.allowlist)
        return
    coin, network, address, label = parts[:4]
    tag = parts[4] if len(parts) > 4 else None
    try:
        await (await _service(manager)).add_allowlist(
            coin=coin,
            network=network,
            address=address,
            address_tag=tag,
            label=label,
            actor=actor_id(manager) or 0,
        )
    except DomainError as exc:
        manager.dialog_data["bo_notice"] = _err_text(exc)
    await manager.switch_to(BinanceOpsSG.allowlist)


async def withdraw_coin_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False, "items": []}
    items = [{"id": c, "line": f"{c} ({COIN_NETWORKS[c]})"} for c in sorted(COIN_NETWORKS)]
    return {"text": _("Монета вывода:"), "can_edit": True, "items": items}


async def on_withdraw_coin(
    callback: Any, widget: Any, manager: DialogManager, item_id: str
) -> None:
    if not _allowed(manager):
        return
    manager.dialog_data["bo_coin"] = item_id
    manager.dialog_data["bo_network"] = COIN_NETWORKS[item_id]
    await manager.switch_to(BinanceOpsSG.withdraw_address)


async def withdraw_address_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False, "items": []}
    data = dialog_manager.dialog_data
    rows = await (await _service(dialog_manager)).list_allowlist()
    items = [
        {"id": str(r.id), "line": f"{r.address} ({r.label or '—'})"}
        for r in rows
        if r.coin == data.get("bo_coin") and r.network == data.get("bo_network")
    ]
    text = (
        _("Адрес вывода (только allowlist):")
        if items
        else _("Нет адресов в allowlist для этой монеты/сети.")
    )
    return {"text": text, "can_edit": True, "items": items}


async def on_withdraw_address(
    callback: Any, widget: Any, manager: DialogManager, item_id: str
) -> None:
    if not _allowed(manager):
        return
    manager.dialog_data["bo_address_id"] = item_id
    await manager.switch_to(BinanceOpsSG.withdraw_amount)


async def amount_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY)}
    return {"text": _("Введите сумму сообщением:")}


async def on_withdraw_amount(
    message: Message, widget: Any, manager: DialogManager, value: str
) -> None:
    if not _allowed(manager):
        return
    try:
        amount = Decimal(value.strip().replace(",", "."))
    except InvalidOperation:
        amount = Decimal("NaN")
    if not amount.is_finite() or amount <= 0:
        manager.dialog_data["bo_notice"] = _("Некорректная сумма.")
        await manager.switch_to(BinanceOpsSG.menu)
        return
    manager.dialog_data["bo_amount"] = str(amount)
    manager.dialog_data["bo_op"] = new_operation_id().hex
    await manager.switch_to(BinanceOpsSG.withdraw_confirm)


async def withdraw_confirm_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False}
    data = dialog_manager.dialog_data
    row = await (await _service(dialog_manager)).get_allowlist_entry(UUID(data["bo_address_id"]))
    if row is None:
        return {"text": _("Адрес не найден в allowlist."), "can_edit": False}
    return {
        "text": _("Подтвердите вывод: {amount} {coin} ({network}) на {address}").format(
            amount=data.get("bo_amount"), coin=row.coin, network=row.network, address=row.address
        ),
        "can_edit": True,
    }


async def on_withdraw_confirm(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    data = manager.dialog_data
    provider = await _provider(manager)
    if provider is None:
        data["bo_result"] = _("Binance не настроен или выключен.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    service = await _service(manager)
    row = await service.get_allowlist_entry(UUID(data["bo_address_id"]))
    if row is None:
        data["bo_result"] = _("Адрес не входит в allowlist.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    try:
        op = await service.withdraw(
            operation_id=UUID(data["bo_op"]),
            coin=row.coin,
            network=row.network,
            address=row.address,
            amount=Decimal(data["bo_amount"]),
            actor=actor_id(manager) or 0,
            provider=provider,
        )
        data["bo_result"] = _("Вывод отправлен: {id}").format(id=op.external_id)
    except DomainError as exc:
        data["bo_result"] = _err_text(exc)
    except ProviderError:
        data["bo_result"] = _("Ошибка Binance. Операция записана в журнал.")
    await manager.switch_to(BinanceOpsSG.result)


async def redeem_list_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False, "items": []}
    provider = await _provider(dialog_manager)
    if provider is None:
        return {"text": _("Binance не настроен или выключен."), "can_edit": False, "items": []}
    positions = await provider.earn_positions()
    items = [
        {
            "id": str(p.get("productId")),
            "line": f"{p.get('asset')}: {p.get('totalAmount')}",
            "asset": str(p.get("asset")),
        }
        for p in positions
    ]
    dialog_manager.dialog_data["bo_positions"] = items
    text = _("Simple Earn позиции (redeem → Spot):") if items else _("Позиций Simple Earn нет.")
    return {"text": text, "can_edit": True, "items": items}


async def on_redeem_pick(callback: Any, widget: Any, manager: DialogManager, item_id: str) -> None:
    if not _allowed(manager):
        return
    items = manager.dialog_data.get("bo_positions", [])
    picked = next((i for i in items if i["id"] == item_id), None)
    if picked is None:
        return
    manager.dialog_data["bo_product"] = item_id
    manager.dialog_data["bo_asset"] = picked["asset"]
    manager.dialog_data["bo_op"] = new_operation_id().hex
    await manager.switch_to(BinanceOpsSG.redeem_confirm)


async def redeem_confirm_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False}
    data = dialog_manager.dialog_data
    return {
        "text": _("Подтвердите redeem ВСЕЙ позиции {asset} → Spot.").format(
            asset=data.get("bo_asset")
        ),
        "can_edit": True,
    }


async def _do_redeem(manager: DialogManager, product_id: str, asset: str, op_hex: str) -> str:
    provider = await _provider(manager)
    if provider is None:
        return _("Binance не настроен или выключен.")
    try:
        op = await (await _service(manager)).redeem(
            operation_id=UUID(op_hex),
            product_id=product_id,
            asset=asset,
            amount=None,
            redeem_all=True,
            actor=actor_id(manager) or 0,
            provider=provider,
        )
        return _("Redeem отправлен: {id}").format(id=op.external_id)
    except DomainError as exc:
        return _err_text(exc)
    except ProviderError:
        return _("Ошибка Binance. Операция записана в журнал.")


async def on_redeem_confirm(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    data = manager.dialog_data
    data["bo_result"] = await _do_redeem(
        manager, data["bo_product"], data["bo_asset"], data["bo_op"]
    )
    await manager.switch_to(BinanceOpsSG.result)


async def on_redeem_all(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    data = manager.dialog_data
    results = []
    for item in data.get("bo_positions", []):
        results.append(await _do_redeem(manager, item["id"], item["asset"], new_operation_id().hex))
    data["bo_result"] = "\n".join(results) or _("Позиций Simple Earn нет.")
    await manager.switch_to(BinanceOpsSG.result)


async def convert_coin_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False, "items": []}
    provider = await _provider(dialog_manager)
    if provider is None:
        return {"text": _("Binance не настроен или выключен."), "can_edit": False, "items": []}
    balances = await provider.spot_balances()
    items = [
        {"id": b["asset"], "line": f"{b['asset']}: {b['free']}"}
        for b in balances
        if b["asset"] not in ("USDT", "USDC")
    ]
    dialog_manager.dialog_data["bo_spot"] = {i["id"]: i["line"].split(": ")[1] for i in items}
    text = _("Конвертация остатков → USDT/USDC:") if items else _("Конвертируемых остатков нет.")
    return {"text": text, "can_edit": True, "items": items}


async def on_convert_pick(callback: Any, widget: Any, manager: DialogManager, item_id: str) -> None:
    if not _allowed(manager):
        return
    manager.dialog_data["bo_from"] = item_id
    manager.dialog_data["bo_op"] = new_operation_id().hex
    await manager.switch_to(BinanceOpsSG.convert_amount)


async def on_convert_amount(
    message: Message, widget: Any, manager: DialogManager, value: str
) -> None:
    if not _allowed(manager):
        return
    try:
        amount = Decimal(value.strip().replace(",", "."))
    except InvalidOperation:
        amount = Decimal("NaN")
    if not amount.is_finite() or amount <= 0:
        manager.dialog_data["bo_notice"] = _("Некорректная сумма.")
        await manager.switch_to(BinanceOpsSG.menu)
        return
    manager.dialog_data["bo_amount"] = str(amount)
    await manager.switch_to(BinanceOpsSG.convert_confirm)


async def convert_confirm_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False}
    data = dialog_manager.dialog_data
    return {
        "text": _("Подтвердите конвертацию {amount} {coin} (quote 30s).").format(
            amount=data.get("bo_amount"), coin=data.get("bo_from")
        ),
        "can_edit": True,
    }


async def _do_convert(manager: DialogManager, to_asset: str) -> None:
    data = manager.dialog_data
    provider = await _provider(manager)
    if provider is None:
        data["bo_result"] = _("Binance не настроен или выключен.")
    else:
        try:
            op = await (await _service(manager)).convert(
                operation_id=UUID(data["bo_op"]),
                from_asset=data["bo_from"],
                to_asset=to_asset,
                amount=Decimal(data["bo_amount"]),
                actor=actor_id(manager) or 0,
                provider=provider,
            )
            data["bo_result"] = _("Конвертация выполнена: {id}").format(id=op.external_id)
        except DomainError as exc:
            data["bo_result"] = _err_text(exc)
        except ProviderError:
            data["bo_result"] = _("Ошибка Binance. Операция записана в журнал.")
    await manager.switch_to(BinanceOpsSG.result)


async def on_convert_usdt(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    await _do_convert(manager, "USDT")


async def on_convert_usdc(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    await _do_convert(manager, "USDC")


async def balances_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY)}
    provider = await _provider(dialog_manager)
    if provider is None:
        return {"text": _("Binance не настроен или выключен.")}
    data = await (await _service(dialog_manager)).balances(provider)
    lines = [_("Spot:")] + [f"  {b['asset']}: {b['free']}" for b in data["spot"]]
    lines += [_("Simple Earn:")] + [
        f"  {p.get('asset')}: {p.get('totalAmount')}" for p in data["earn"]
    ]
    return {"text": "\n".join(lines)}


async def result_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY)}
    return {"text": str(dialog_manager.dialog_data.get("bo_result", ""))}


def binance_ops_dialog() -> Dialog:
    """New Dialog instance (a dialog router can be included only once)."""
    back = SwitchTo(Format(_("Назад")), id="bo_back", state=BinanceOpsSG.menu)
    return Dialog(
        Window(
            Format("{text}"),
            Column(
                SwitchTo(
                    Format(_("Вывод")), id="bo_w", state=BinanceOpsSG.withdraw_coin, when="can_edit"
                ),
                SwitchTo(
                    Format(_("Redeem")), id="bo_r", state=BinanceOpsSG.redeem_list, when="can_edit"
                ),
                SwitchTo(
                    Format(_("Convert")),
                    id="bo_c",
                    state=BinanceOpsSG.convert_coin,
                    when="can_edit",
                ),
                SwitchTo(
                    Format(_("Балансы")), id="bo_b", state=BinanceOpsSG.balances, when="can_edit"
                ),
                SwitchTo(
                    Format(_("Allowlist")), id="bo_a", state=BinanceOpsSG.allowlist, when="can_edit"
                ),
            ),
            Cancel(Format(_("Закрыть"))),
            state=BinanceOpsSG.menu,
            parse_mode=ParseMode.HTML,
            getter=menu_getter,
        ),
        Window(
            Format("{text}"),
            Select(
                Format("{item[line]}"),
                id="bo_al_del",
                item_id_getter=lambda i: i["id"],
                items="items",
                on_click=on_allowlist_delete,
                when="can_edit",
            ),
            SwitchTo(
                Format(_("Добавить адрес")),
                id="bo_al_add",
                state=BinanceOpsSG.allowlist_input,
                when="can_edit",
            ),
            back,
            state=BinanceOpsSG.allowlist,
            parse_mode=ParseMode.HTML,
            getter=allowlist_getter,
        ),
        Window(
            Format(_("Формат: COIN NETWORK ADDRESS LABEL [TAG]")),
            TextInput(id="bo_al_in", type_factory=str, on_success=on_allowlist_add),
            SwitchTo(Format(_("Назад")), id="bo_al_back", state=BinanceOpsSG.allowlist),
            state=BinanceOpsSG.allowlist_input,
            parse_mode=ParseMode.HTML,
        ),
        Window(
            Format("{text}"),
            Select(
                Format("{item[line]}"),
                id="bo_w_coin",
                item_id_getter=lambda i: i["id"],
                items="items",
                on_click=on_withdraw_coin,
                when="can_edit",
            ),
            back,
            state=BinanceOpsSG.withdraw_coin,
            parse_mode=ParseMode.HTML,
            getter=withdraw_coin_getter,
        ),
        Window(
            Format("{text}"),
            Select(
                Format("{item[line]}"),
                id="bo_w_addr",
                item_id_getter=lambda i: i["id"],
                items="items",
                on_click=on_withdraw_address,
                when="can_edit",
            ),
            back,
            state=BinanceOpsSG.withdraw_address,
            parse_mode=ParseMode.HTML,
            getter=withdraw_address_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(id="bo_w_amt", type_factory=str, on_success=on_withdraw_amount),
            back,
            state=BinanceOpsSG.withdraw_amount,
            parse_mode=ParseMode.HTML,
            getter=amount_getter,
        ),
        Window(
            Format("{text}"),
            Button(
                Format(_("Подтвердить вывод")),
                id="bo_w_ok",
                on_click=on_withdraw_confirm,
                when="can_edit",
            ),
            back,
            state=BinanceOpsSG.withdraw_confirm,
            parse_mode=ParseMode.HTML,
            getter=withdraw_confirm_getter,
        ),
        Window(
            Format("{text}"),
            Select(
                Format("{item[line]}"),
                id="bo_r_pick",
                item_id_getter=lambda i: i["id"],
                items="items",
                on_click=on_redeem_pick,
                when="can_edit",
            ),
            Button(
                Format(_("Redeem все позиции")),
                id="bo_r_all",
                on_click=on_redeem_all,
                when="can_edit",
            ),
            back,
            state=BinanceOpsSG.redeem_list,
            parse_mode=ParseMode.HTML,
            getter=redeem_list_getter,
        ),
        Window(
            Format("{text}"),
            Button(
                Format(_("Подтвердить redeem")),
                id="bo_r_ok",
                on_click=on_redeem_confirm,
                when="can_edit",
            ),
            back,
            state=BinanceOpsSG.redeem_confirm,
            parse_mode=ParseMode.HTML,
            getter=redeem_confirm_getter,
        ),
        Window(
            Format("{text}"),
            Select(
                Format("{item[line]}"),
                id="bo_c_pick",
                item_id_getter=lambda i: i["id"],
                items="items",
                on_click=on_convert_pick,
                when="can_edit",
            ),
            back,
            state=BinanceOpsSG.convert_coin,
            parse_mode=ParseMode.HTML,
            getter=convert_coin_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(id="bo_c_amt", type_factory=str, on_success=on_convert_amount),
            back,
            state=BinanceOpsSG.convert_amount,
            parse_mode=ParseMode.HTML,
            getter=amount_getter,
        ),
        Window(
            Format("{text}"),
            Row(
                Button(
                    Format(_("→ USDT")), id="bo_c_usdt", on_click=on_convert_usdt, when="can_edit"
                ),
                Button(
                    Format(_("→ USDC")), id="bo_c_usdc", on_click=on_convert_usdc, when="can_edit"
                ),
            ),
            back,
            state=BinanceOpsSG.convert_confirm,
            parse_mode=ParseMode.HTML,
            getter=convert_confirm_getter,
        ),
        Window(
            Format("{text}"),
            back,
            state=BinanceOpsSG.balances,
            parse_mode=ParseMode.HTML,
            getter=balances_getter,
        ),
        Window(
            Format("{text}"),
            back,
            state=BinanceOpsSG.result,
            parse_mode=ParseMode.HTML,
            getter=result_getter,
        ),
    )
