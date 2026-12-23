"""Owner-only Binance operations dialog (task-01c, decision 6a).

EVERY getter/handler re-checks ``is_superuser`` on the server (forged
callbacks reach hidden buttons). Withdraw goes ONLY to an allowlist address
picked server-side; every operation has a separate confirmation window and a
local UUID guard (double click never issues a second API call). Secrets are
never shown. Networks are the fixed 01b map: the allowlist accepts only the
supported coin/network pairs (F20 defect 2, validated by the service) and a
coin is offered for withdrawal only when it has an allowlist address.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from html import escape as html_escape
from typing import Any
from uuid import UUID

import structlog
from aiogram.enums import ParseMode
from aiogram.types import Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Group, Row, Select, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _
from app.modules.billing.binance_ops import (
    BinanceOpsService,
    new_operation_id,
    quantize_amount,
)
from app.modules.billing.presentation.tg_master.states import BinanceOpsSG
from app.modules.billing.providers.base import ProviderError
from app.modules.billing.providers.binance import COIN_NETWORKS, BinanceManagementProvider
from app.modules.billing.topup import BinancePlatformService
from app.modules.iam.presentation.tg_master.common import snapshot_of
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    compose,
    denied_text,
    notice_and_alert,
    resolve,
)
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    nav_menu_row,
    nav_texts_getter,
)

_log = structlog.get_logger(__name__)

_DENY = "Недостаточно прав для этого действия."


def _allowed(manager: DialogManager) -> bool:
    return bool(snapshot_of(manager).is_superuser)


async def _service(manager: DialogManager) -> BinanceOpsService:
    return await resolve(manager, BinanceOpsService)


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
    code = exc.code or ""
    if code == "duplicate_operation":
        return _("Операция уже выполняется или завершена (дубль отклонён).")
    if code == "address_not_allowed":
        return _("Адрес не входит в allowlist.")
    if code == "below_minimum":
        return _("Сумма меньше минималки сети.")
    if code == "duplicate_address":
        return _("Адрес уже в allowlist.")
    if code == "invalid_amount":
        return _("Некорректная сумма.")
    if code == "invalid_address":
        return _("Заполните coin, network и address.")
    if code == "invalid_asset":
        return _("Целевой актив: USDT или USDC.")
    if code == "memo_required":
        return _("Для этой монеты обязателен memo/tag адреса.")
    if code == "reconciled":
        return _("Операция найдена на Binance: статус обновлён, повторный вывод запрещён.")
    if code == "unreconciled":
        return _("Предыдущая операция ERROR не сверена: выполните сверку/повтор прежней операции.")
    if code == "in_progress":
        return _("Вывод на этот адрес уже выполняется. Дождитесь завершения.")
    if code == "address_tag_changed":
        return _("Memo/tag адреса изменился с момента операции. Создайте новую операцию.")
    if code == "not_found":
        return _("Операция не найдена.")
    if code == "unsupported_coin":
        return _("Монета не поддерживается. Доступны: {coins}.").format(
            coins=", ".join(sorted(COIN_NETWORKS))
        )
    if code == "network_mismatch":
        return _("Сеть не соответствует монете. Доступны пары: {pairs}.").format(
            pairs=", ".join(f"{c} {n}" for c, n in sorted(COIN_NETWORKS.items()))
        )
    if code == "address_format":
        return _(
            "Адрес не соответствует формату сети (TRON — T…, Stellar — G…, EVM — 0x…)."
            " Проверьте адрес и сеть."
        )
    return _("Операция отклонена.")


def _status_text(status: str) -> str:
    labels = {
        "CREATED": _("Создана (не отправлена)"),
        "SUBMITTED": _("Отправлена"),
        "EMAIL_SENT": _("Email-подтверждение отправлено"),
        "AWAITING_APPROVAL": _("Ожидает подтверждения"),
        "REJECTED": _("Отклонена Binance"),
        "PROCESSING": _("В обработке"),
        "COMPLETED": _("Завершена"),
        "ERROR": _("Ошибка (требует сверки)"),
        "RETRYING": _("Повтор выполняется (или завис)"),
        "UNKNOWN": _("Неизвестен"),
    }
    return labels.get(status, status)


async def menu_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False}
    # review TP-6: ``bo_notice`` is gone (every handler reports through the shared notice
    # helpers); ``compose`` shows a pending notice once, so it never leaks into another window.
    text = compose(dialog_manager, _("Binance операции (Owner): вывод, redeem, convert."))
    return {"text": text, "can_edit": True}


async def allowlist_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False, "items": []}
    rows = await (await _service(dialog_manager)).list_allowlist()
    items = [
        {
            "id": str(r.id),
            "line": (
                f"{r.coin}/{r.network} {html_escape(r.address)} ({html_escape(r.label or '—')})"
            ),
        }
        for r in rows
    ]
    # F20 5c: the list lives in the buttons only; the heading never duplicates it.
    text = (
        _("Allowlist — вывод возможен только на эти адресы:")
        if items
        else _("Allowlist пуст. Добавьте адрес кнопкой ниже — без него вывод недоступен.")
    )
    return {"text": compose(dialog_manager, text), "can_edit": True, "items": items}


async def _entry_uuid(manager: DialogManager) -> UUID | None:
    """``bo_al_id`` as a UUID (review TP-1). ``Select`` does not check a forged ``item_id``
    against the rendered list, so a non-UUID id is refused in place (notice + alert) and the
    window returns to the list; ``None`` tells the caller to stop."""
    try:
        return UUID(str(manager.dialog_data.get("bo_al_id") or ""))
    except ValueError:
        manager.dialog_data.pop("bo_al_id", None)  # review TP-B: a forged id never lingers
        await notice_and_alert(manager, _("Контекст операции потерян. Выберите адрес заново."))
        await manager.switch_to(BinanceOpsSG.allowlist)
        return None


async def on_allowlist_open(
    callback: Any, widget: Any, manager: DialogManager, item_id: str
) -> None:
    """F20 defect 3: a click opens the address card; deletion is a separate deliberate click."""
    if not _allowed(manager):
        return
    manager.dialog_data["bo_al_id"] = item_id
    if await _entry_uuid(manager) is None:
        return  # a forged non-UUID item_id: refused in place
    await manager.switch_to(BinanceOpsSG.allowlist_entry)


async def allowlist_entry_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False}
    entry_id = dialog_manager.dialog_data.get("bo_al_id")
    row: Any = None
    if entry_id:
        try:
            row = await (await _service(dialog_manager)).get_allowlist_entry(UUID(str(entry_id)))
        except ValueError:
            row = None
    if row is None:
        return {
            "text": compose(dialog_manager, _("Адрес не найден в allowlist.")),
            "can_edit": False,
        }
    text = compose(
        dialog_manager,
        _("Адрес allowlist:"),
        f"{html_escape(row.coin)}/{html_escape(row.network)}",
        html_escape(row.address),
        _("Memo/tag: {tag}").format(tag=html_escape(row.address_tag or "—")),
        _("Метка: {label}").format(label=html_escape(row.label or "—")),
    )
    return {"text": text, "can_edit": True}


async def on_allowlist_entry_delete(callback: Any, widget: Any, manager: DialogManager) -> None:
    """«Удалить» of the card is the confirmation step of the deletion: a toast, back to the list."""
    if not _allowed(manager):
        return
    entry_id = await _entry_uuid(manager)
    manager.dialog_data.pop("bo_al_id", None)
    if entry_id is None:
        return
    deleted = await (await _service(manager)).delete_allowlist(
        entry_id, actor=actor_id(manager) or 0
    )
    await notice_and_alert(
        manager,
        _("Адрес удалён из allowlist.") if deleted else _("Адрес не найден в allowlist."),
        alert=not deleted,
    )
    await manager.switch_to(BinanceOpsSG.allowlist)


async def on_allowlist_add(
    message: Message, widget: Any, manager: DialogManager, value: str
) -> None:
    if not _allowed(manager):
        return
    refusal: str | None = None
    parts = value.split()
    if len(parts) < 4:
        refusal = _("Формат: COIN NETWORK ADDRESS LABEL [TAG]")
    else:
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
            refusal = _err_text(exc)
    if refusal:
        # F20 defect 1: the refusal is visible at once (notice in the window + alert) and
        # the operator stays in the allowlist context.
        await notice_and_alert(manager, refusal)
    else:
        # review TP-2: a text input has no callback to toast - the success is a notice of the
        # next window (and a toast when the event is a callback).
        await notice_and_alert(manager, _("Адрес добавлен в allowlist."), alert=False)
    await manager.switch_to(BinanceOpsSG.allowlist)


def coin_label(coin: str, network: str) -> str:
    """Full button name (F20 5c): ``USDT TRX`` for a token, ``XLM`` for a coin of its own chain."""
    return coin if network == coin else f"{coin} {network}"


async def withdraw_coin_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False, "items": []}
    # F20 defect 3: only the coins having an allowlist address on the fixed network are
    # offered (a coin without one was a dead end).
    rows = await (await _service(dialog_manager)).list_allowlist()
    pairs = sorted({(r.coin, r.network) for r in rows if COIN_NETWORKS.get(r.coin) == r.network})
    items = [{"id": coin, "line": coin_label(coin, network)} for coin, network in pairs]
    text = (
        _("Монета вывода:")
        if items
        else _("Нет адресов в allowlist. Добавьте адрес в allowlist, затем выберите монету.")
    )
    # review TP-A: ``compose`` - the refusal of a forged ``bo_wc`` is seen here and consumed,
    # so it never leaks into the next compose window.
    return {"text": compose(dialog_manager, text), "can_edit": True, "items": items}


async def on_withdraw_coin(
    callback: Any, widget: Any, manager: DialogManager, item_id: str
) -> None:
    if not _allowed(manager):
        return
    if item_id not in COIN_NETWORKS:  # a forged item_id of a hidden / unknown coin
        await notice_and_alert(manager, denied_text())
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
        {"id": str(r.id), "line": f"{html_escape(r.address)} ({html_escape(r.label or '—')})"}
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
    return {"text": compose(dialog_manager, _("Введите сумму сообщением:"))}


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
        # F20 defect 3: the operator stays in the amount context (alert + re-render).
        await notice_and_alert(manager, _("Некорректная сумма."))
        await manager.switch_to(BinanceOpsSG.withdraw_amount)
        return
    try:
        amount = quantize_amount(str(manager.dialog_data.get("bo_coin", "")), amount)
    except InvalidOperation:
        # F20 defect 3: the operator stays in the amount context (alert + re-render).
        await notice_and_alert(manager, _("Некорректная сумма."))
        await manager.switch_to(BinanceOpsSG.withdraw_amount)
        return
    manager.dialog_data["bo_amount"] = format(amount, "f")
    manager.dialog_data["bo_op"] = new_operation_id().hex
    await manager.switch_to(BinanceOpsSG.withdraw_confirm)


async def withdraw_confirm_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False}
    data = dialog_manager.dialog_data
    address_id = data.get("bo_address_id")
    if not address_id:
        return {"text": _("Контекст операции потерян, начните заново."), "can_edit": False}
    row = await (await _service(dialog_manager)).get_allowlist_entry(UUID(address_id))
    if row is None:
        return {"text": _("Адрес не найден в allowlist."), "can_edit": False}
    return {
        "text": _("Подтвердите вывод: {amount} {coin} ({network}) на {address}").format(
            amount=data.get("bo_amount"),
            coin=row.coin,
            network=row.network,
            address=html_escape(row.address),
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
    if not data.get("bo_address_id") or not data.get("bo_op") or not data.get("bo_amount"):
        data["bo_result"] = _("Контекст операции потерян, начните заново.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    service = await _service(manager)
    row = await service.get_allowlist_entry(UUID(data["bo_address_id"]))
    if row is None:
        data["bo_result"] = _("Адрес не входит в allowlist.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    actor = actor_id(manager) or 0
    prev = data.get("bo_error_op")
    if prev and prev != data["bo_op"]:
        # B2: reconcile the previous ERROR attempt BEFORE submitting a NEW id.
        try:
            prev_status = await service.refresh_withdraw_status(
                UUID(prev), actor=actor, provider=provider
            )
        except DomainError:
            prev_status = "ERROR"  # no registry row: nothing ever reached the guard
        except ProviderError:
            _log.warning("binance_prev_op_reconcile_failed", op_id=prev)
            data["bo_result"] = _(
                "Не удалось сверить предыдущую операцию (ERROR)."
                " Новый вывод заблокирован до сверки."
            )
            await manager.switch_to(BinanceOpsSG.result)
            return
        if prev_status != "ERROR":
            data["bo_op"] = prev
            data["bo_last_type"] = "withdraw"
            # the confirm screen would show the NEW attempt's params while the
            # stored ones execute: never offer retry from this screen
            data["bo_can_retry"] = False
            data.pop("bo_error_op", None)
            if prev_status in ("RETRYING", "CREATED"):
                data["bo_result"] = _(
                    "Предыдущая операция ещё в работе ({status}). Новый вывод заблокирован."
                ).format(status=_status_text(prev_status))
            else:
                data["bo_result"] = _(
                    "Предыдущая операция найдена на Binance: {status}. Новый вывод заблокирован."
                ).format(status=_status_text(prev_status))
            await manager.switch_to(BinanceOpsSG.result)
            return
        data.pop("bo_error_op", None)  # not on Binance -> a new id is safe
    try:
        op = await service.withdraw(
            operation_id=UUID(data["bo_op"]),
            coin=row.coin,
            network=row.network,
            address=row.address,
            amount=Decimal(data["bo_amount"]),
            actor=actor,
            provider=provider,
        )
        data["bo_result"] = _("Вывод отправлен: {id}").format(id=op.external_id)
        data.pop("bo_error_op", None)
        data["bo_can_retry"] = False
    except DomainError as exc:
        data["bo_result"] = _err_text(exc)
        data["bo_can_retry"] = False
        if exc.code == "reconciled":
            data.pop("bo_error_op", None)
    except ProviderError:
        _log.warning("binance_withdraw_dialog_error", op_id=data.get("bo_op"))
        data["bo_result"] = _("Ошибка Binance. Событие записано в журнал.")
        data["bo_error_op"] = data["bo_op"]
        data["bo_can_retry"] = True
    data["bo_last_type"] = "withdraw"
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
    ops = dialog_manager.dialog_data.setdefault("bo_redeem_ops", {})
    for item in items:
        ops.setdefault(item["id"], new_operation_id().hex)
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
    ops = manager.dialog_data.setdefault("bo_redeem_ops", {})
    manager.dialog_data["bo_op"] = ops.setdefault(item_id, new_operation_id().hex)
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
        _log.warning("binance_redeem_dialog_error", product_id=product_id)
        # redeemAll is position-idempotent on Binance: retrying with a FRESH op
        # id is safe; unpin so the next click is not a PK duplicate forever.
        manager.dialog_data.get("bo_redeem_ops", {}).pop(product_id, None)
        return _("Ошибка Binance. Событие записано в журнал.")


async def on_redeem_confirm(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    data = manager.dialog_data
    if not data.get("bo_product") or not data.get("bo_op"):
        data["bo_result"] = _("Контекст операции потерян, начните заново.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    data["bo_result"] = await _do_redeem(
        manager, data["bo_product"], data["bo_asset"], data["bo_op"]
    )
    data["bo_last_type"] = "redeem"
    await manager.switch_to(BinanceOpsSG.result)


async def on_redeem_all(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    await manager.switch_to(BinanceOpsSG.redeem_all_confirm)


async def redeem_all_confirm_getter(
    dialog_manager: DialogManager, **_kwargs: Any
) -> dict[str, Any]:
    if not _allowed(dialog_manager):
        return {"text": _(_DENY), "can_edit": False}
    positions = dialog_manager.dialog_data.get("bo_positions", [])
    text = _("Подтвердите redeem ВСЕХ позиций ({count}) → Spot.").format(count=len(positions))
    if positions:
        text += "\n" + "\n".join(html_escape(str(i["line"])) for i in positions)
    return {"text": text, "can_edit": True}


async def on_redeem_all_confirm(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    data = manager.dialog_data
    ops = data.setdefault("bo_redeem_ops", {})
    results = []
    for item in data.get("bo_positions", []):
        op_hex = ops.setdefault(item["id"], new_operation_id().hex)
        results.append(await _do_redeem(manager, item["id"], item["asset"], op_hex))
    data["bo_result"] = "\n".join(results) or _("Позиций Simple Earn нет.")
    data["bo_last_type"] = "redeem"
    await manager.switch_to(BinanceOpsSG.result)


async def on_status_refresh(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    data = manager.dialog_data
    if not data.get("bo_op"):
        data["bo_result"] = _("Контекст операции потерян, начните заново.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    provider = await _provider(manager)
    if provider is None:
        data["bo_result"] = _("Binance не настроен или выключен.")
    else:
        try:
            status = await (await _service(manager)).refresh_withdraw_status(
                UUID(data["bo_op"]), actor=actor_id(manager) or 0, provider=provider
            )
            data["bo_result"] = _("Статус операции: {status}").format(status=_status_text(status))
            if status != "ERROR":
                data.pop("bo_error_op", None)
                data["bo_can_retry"] = False
        except DomainError as exc:
            data["bo_result"] = _err_text(exc)
        except ProviderError:
            _log.warning("binance_status_refresh_failed", op_id=data.get("bo_op"))
            data["bo_result"] = _("Не удалось получить статус из Binance. Попробуйте позже.")
    await manager.switch_to(BinanceOpsSG.result)


async def on_retry_withdraw(callback: Any, widget: Any, manager: DialogManager) -> None:
    if not _allowed(manager):
        return
    data = manager.dialog_data
    if not data.get("bo_op") or not data.get("bo_address_id") or not data.get("bo_amount"):
        data["bo_result"] = _("Контекст операции потерян, начните заново.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    # keeps bo_op/bo_amount/bo_address_id: retry reuses the SAME withdrawOrderId
    await manager.switch_to(BinanceOpsSG.withdraw_confirm)


async def on_reclaim_withdraw(callback: Any, widget: Any, manager: DialogManager) -> None:
    """C3-6: UI re-claim of a hung RETRYING withdraw (stale lease, worker crash).

    Restores the STORED operation params (never the screen's current ones -
    cycle-2 Gr.3 invariant) and reuses the SAME withdrawOrderId; the service
    claim stays stale-only (a fresh RETRYING is refused as a duplicate).
    """
    if not _allowed(manager):
        return
    data = manager.dialog_data
    if not data.get("bo_op"):
        data["bo_result"] = _("Контекст операции потерян, начните заново.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    try:
        op_uuid = UUID(data["bo_op"])
    except (TypeError, ValueError):
        data["bo_result"] = _("Контекст операции потерян, начните заново.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    service = await _service(manager)
    op = await service.get_operation(op_uuid)
    if op is None or op.op_type != "withdraw" or op.status != "RETRYING":
        data["bo_result"] = _("Операция не найдена.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    stored = dict(op.params or {})
    entry = next(
        (
            r
            for r in await service.list_allowlist()
            if r.coin == stored.get("coin")
            and r.network == stored.get("network")
            and r.address == stored.get("address")
        ),
        None,
    )
    if entry is None:
        data["bo_result"] = _("Адрес не входит в allowlist.")
        await manager.switch_to(BinanceOpsSG.result)
        return
    # the confirm screen must show exactly the STORED params that execute
    data["bo_op"] = op.id.hex
    data["bo_coin"] = stored.get("coin")
    data["bo_network"] = stored.get("network")
    data["bo_amount"] = stored.get("amount")
    data["bo_address_id"] = str(entry.id)
    data.pop("bo_error_op", None)
    data["bo_can_retry"] = False
    _log.info("binance_withdraw_reclaim", op_id=data["bo_op"], actor=actor_id(manager) or 0)
    await manager.switch_to(BinanceOpsSG.withdraw_confirm)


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
        # F20 defect 3: the operator stays in the amount context (alert + re-render).
        await notice_and_alert(manager, _("Некорректная сумма."))
        await manager.switch_to(BinanceOpsSG.convert_amount)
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
            _log.warning(
                "binance_convert_dialog_error",
                from_asset=data.get("bo_from"),
                to_asset=to_asset,
            )
            data["bo_result"] = _("Ошибка Binance. Событие записано в журнал.")
    data["bo_last_type"] = "convert"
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
        return {"text": _(_DENY), "can_status": False, "can_retry": False, "can_reclaim": False}
    data = dialog_manager.dialog_data
    can_reclaim = False
    if data.get("bo_op") and data.get("bo_last_type") == "withdraw":
        try:
            can_reclaim = await (await _service(dialog_manager)).is_reclaimable(UUID(data["bo_op"]))
        except (TypeError, ValueError):
            can_reclaim = False
    return {
        "text": str(data.get("bo_result", "")),
        "can_status": bool(data.get("bo_op")) and data.get("bo_last_type") == "withdraw",
        "can_retry": bool(data.get("bo_can_retry")) and bool(data.get("bo_op")),
        "can_reclaim": can_reclaim,
    }


def binance_ops_dialog() -> Dialog:
    """New Dialog instance (a dialog router can be included only once)."""
    back = SwitchTo(Format(_("⬅️ Назад")), id="bo_back", state=BinanceOpsSG.menu)
    return Dialog(
        Window(
            Format("{text}"),
            Group(
                SwitchTo(
                    Format(_("💸 Вывод")),
                    id="bo_w",
                    state=BinanceOpsSG.withdraw_coin,
                    when="can_edit",
                ),
                SwitchTo(
                    Format(_("🔁 Redeem")),
                    id="bo_r",
                    state=BinanceOpsSG.redeem_list,
                    when="can_edit",
                ),
                SwitchTo(
                    Format(_("🔄 Convert")),
                    id="bo_c",
                    state=BinanceOpsSG.convert_coin,
                    when="can_edit",
                ),
                SwitchTo(
                    Format(_("💰 Балансы")), id="bo_b", state=BinanceOpsSG.balances, when="can_edit"
                ),
                SwitchTo(
                    Format(_("📋 Allowlist")),
                    id="bo_a",
                    state=BinanceOpsSG.allowlist,
                    when="can_edit",
                ),
                width=2,
            ),
            nav_menu_row(Cancel(Format(_("⬅️ Назад")))),
            state=BinanceOpsSG.menu,
            parse_mode=ParseMode.HTML,
            getter=menu_getter,
        ),
        Window(
            Format("{text}"),
            Select(
                Format("{item[line]}"),
                id="bo_al_pick",
                item_id_getter=lambda i: i["id"],
                items="items",
                on_click=on_allowlist_open,
                when="can_edit",
            ),
            SwitchTo(
                Format(_("➕ Адрес")),
                id="bo_al_add",
                state=BinanceOpsSG.allowlist_input,
                when="can_edit",
            ),
            nav_menu_row(back),
            state=BinanceOpsSG.allowlist,
            parse_mode=ParseMode.HTML,
            getter=allowlist_getter,
        ),
        Window(
            Format("{text}"),
            Button(
                Format("{btn_delete}"),
                id="bo_al_del",
                on_click=on_allowlist_entry_delete,
                when="can_edit",
            ),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="bo_al_card_back", state=BinanceOpsSG.allowlist)
            ),
            state=BinanceOpsSG.allowlist_entry,
            parse_mode=ParseMode.HTML,
            getter=allowlist_entry_getter,
        ),
        Window(
            Format(_("Формат: COIN NETWORK ADDRESS LABEL [TAG]")),
            TextInput(id="bo_al_in", type_factory=str, on_success=on_allowlist_add),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="bo_al_back", state=BinanceOpsSG.allowlist)
            ),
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
            nav_menu_row(back),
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
            nav_menu_row(back),
            state=BinanceOpsSG.withdraw_address,
            parse_mode=ParseMode.HTML,
            getter=withdraw_address_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(id="bo_w_amt", type_factory=str, on_success=on_withdraw_amount),
            nav_menu_row(back),
            state=BinanceOpsSG.withdraw_amount,
            parse_mode=ParseMode.HTML,
            getter=amount_getter,
        ),
        Window(
            Format("{text}"),
            Button(
                Format(_("✅ Вывести")),
                id="bo_w_ok",
                on_click=on_withdraw_confirm,
                when="can_edit",
            ),
            nav_menu_row(back),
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
                Format(_("🔁 Redeem все")),
                id="bo_r_all",
                on_click=on_redeem_all,
                when="can_edit",
            ),
            nav_menu_row(back),
            state=BinanceOpsSG.redeem_list,
            parse_mode=ParseMode.HTML,
            getter=redeem_list_getter,
        ),
        Window(
            Format("{text}"),
            Button(
                Format(_("✅ Подтвердить")),
                id="bo_r_ok",
                on_click=on_redeem_confirm,
                when="can_edit",
            ),
            nav_menu_row(back),
            state=BinanceOpsSG.redeem_confirm,
            parse_mode=ParseMode.HTML,
            getter=redeem_confirm_getter,
        ),
        Window(
            Format("{text}"),
            Button(
                Format(_("Подтвердить redeem всех")),
                id="bo_r_all_ok",
                on_click=on_redeem_all_confirm,
                when="can_edit",
            ),
            nav_menu_row(
                SwitchTo(Format(_("⬅️ Назад")), id="bo_r_all_back", state=BinanceOpsSG.redeem_list)
            ),
            state=BinanceOpsSG.redeem_all_confirm,
            parse_mode=ParseMode.HTML,
            getter=redeem_all_confirm_getter,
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
            nav_menu_row(back),
            state=BinanceOpsSG.convert_coin,
            parse_mode=ParseMode.HTML,
            getter=convert_coin_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(id="bo_c_amt", type_factory=str, on_success=on_convert_amount),
            nav_menu_row(back),
            state=BinanceOpsSG.convert_amount,
            parse_mode=ParseMode.HTML,
            getter=amount_getter,
        ),
        Window(
            Format("{text}"),
            Row(
                Button(
                    Format(_("💱 → USDT")),
                    id="bo_c_usdt",
                    on_click=on_convert_usdt,
                    when="can_edit",
                ),
                Button(
                    Format(_("💱 → USDC")),
                    id="bo_c_usdc",
                    on_click=on_convert_usdc,
                    when="can_edit",
                ),
            ),
            nav_menu_row(back),
            state=BinanceOpsSG.convert_confirm,
            parse_mode=ParseMode.HTML,
            getter=convert_confirm_getter,
        ),
        Window(
            Format("{text}"),
            nav_menu_row(back),
            state=BinanceOpsSG.balances,
            parse_mode=ParseMode.HTML,
            getter=balances_getter,
        ),
        Window(
            Format("{text}"),
            Button(
                Format(_("ℹ️ Статус")),
                id="bo_status",
                on_click=on_status_refresh,
                when="can_status",
            ),
            Button(
                Format(_("🔄 Повторить")),
                id="bo_retry",
                on_click=on_retry_withdraw,
                when="can_retry",
            ),
            Button(
                Format(_("🔁 Re-claim вывода")),
                id="bo_reclaim",
                on_click=on_reclaim_withdraw,
                when="can_reclaim",
            ),
            nav_menu_row(back),
            state=BinanceOpsSG.result,
            parse_mode=ParseMode.HTML,
            getter=result_getter,
        ),
        getter=nav_texts_getter,
    )
