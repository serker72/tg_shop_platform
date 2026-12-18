"""Global proxy-pool management in the Master Bot."""

import re
from datetime import UTC, datetime
from hashlib import sha256
from html import escape
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import structlog
from aiogram.enums import ParseMode
from aiogram.exceptions import ClientDecodeError, TelegramAPIError
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, Message
from aiogram.utils.markdown import hbold
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.common import ManagedScroll
from aiogram_dialog.widgets.input import ManagedTextInput, MessageInput, TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Column, Select, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.config import Settings
from app.core.i18n import gettext as _
from app.core.proxy_url import PROXY_URL_SCHEMES
from app.modules.bot_manager.models import (
    PROXY_PURPOSE_STORE_BOT,
    PROXY_PURPOSE_USERBOT,
    PROXY_PURPOSES,
    PROXY_STATUS_ACTIVE,
    PROXY_STATUS_BANNED,
    PROXY_STATUS_QUARANTINE,
)
from app.modules.bot_manager.presentation.tg_master.states import ProxiesSG
from app.modules.bot_manager.proxy_service import (
    INVALID_PROXY_CAPACITY,
    INVALID_PROXY_PURPOSE,
    INVALID_PROXY_URL,
    PROXY_CAPACITY_BELOW_LOAD,
    PROXY_EXISTS,
    PROXY_IN_USE,
    PROXY_NOT_FOUND,
    PROXY_STATUS_CHANGED,
    ProxyPoolService,
    ProxySummary,
    ProxyVersion,
)
from app.modules.iam.permissions import PROXIES_MANAGE
from app.modules.iam.snapshot import PermissionSnapshot
from app.shared_kernel.domain.exceptions import DomainError, PermissionDeniedError
from app.shared_kernel.presentation.pager import PagerScrollingGroup
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    compose,
    compose_heading,
    notice_and_alert,
    resolve,
)
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    list_handler,
    nav_menu_row,
    nav_wizard_texts,
    wizard_back,
    wizard_back_button,
    wizard_nav_row,
)

_log = structlog.get_logger(__name__)


def _label(value: str) -> str:
    # TextInput calls this BEFORE storing the original. In particular, ':', '/', '@',
    # '%' and control characters are forbidden, not stripped from a pasted URL.
    if not 1 <= len(value) <= 60 or not all(c.isalnum() or c in " _-" for c in value):
        raise ValueError("Invalid proxy label")
    if not any(c.isalnum() for c in value):
        raise ValueError("Invalid proxy label")
    return value.strip()


def _capacity(value: str) -> int:
    # ASCII digits only (like the settings dialog); positive, bounded length.
    if not value.isascii() or not value.isdigit() or len(value) > 4:
        raise ValueError("Invalid proxy capacity")
    number = int(value)
    if number < 1:
        raise ValueError("Invalid proxy capacity")
    return number


class _CanEnterLabel(Filter):
    async def __call__(self, message: Message, **data: Any) -> bool:
        from app.entrypoints.master_bot.middlewares import SNAPSHOT_KEY

        snapshot: PermissionSnapshot | None = data.get(SNAPSHOT_KEY)
        return snapshot is not None and snapshot.decide(PROXIES_MANAGE).allowed


async def _service(manager: DialogManager) -> ProxyPoolService:
    return await resolve(manager, ProxyPoolService)


def _error(error: DomainError) -> str:
    if isinstance(error, PermissionDeniedError):
        return _("Нет доступа.")
    return {
        INVALID_PROXY_URL: _("Неверный адрес прокси. Допустимые схемы: socks5, socks4 и http."),
        PROXY_EXISTS: _("Такой прокси уже добавлен."),
        PROXY_NOT_FOUND: _("Прокси не найден."),
        PROXY_STATUS_CHANGED: _("Карточка прокси устарела. Повторите действие."),
        PROXY_IN_USE: _("Нельзя сменить назначение занятого прокси."),
        PROXY_CAPACITY_BELOW_LOAD: _("Нельзя уменьшить ёмкость ниже текущей занятости."),
        INVALID_PROXY_CAPACITY: _(
            "Ёмкость должна быть положительным числом; для аккаунта Telegram — 1 сессия."
        ),
        INVALID_PROXY_PURPOSE: _("Неизвестное назначение прокси."),
    }.get(error.code or "", _("Не удалось выполнить действие."))


def _status(status: str) -> str:
    return {
        PROXY_STATUS_ACTIVE: _("Активен"),
        PROXY_STATUS_BANNED: _("Заблокирован"),
        PROXY_STATUS_QUARANTINE: _("На карантине"),
    }[status]


def _purpose_name(purpose: str) -> str:
    return {
        PROXY_PURPOSE_STORE_BOT: _("Боты магазина"),
        PROXY_PURPOSE_USERBOT: _("Подключение аккаунта Telegram (1 сессия)"),
    }[purpose]


def _row(proxy: ProxySummary) -> str:
    activity = "🟢" if proxy.status == PROXY_STATUS_ACTIVE else "⚪"
    ban = {PROXY_STATUS_ACTIVE: "—", PROXY_STATUS_BANNED: "⛔", PROXY_STATUS_QUARANTINE: "⚠️"}[
        proxy.status
    ]
    label = _display_label(proxy)
    if len(label) > 24:
        label = f"{label[:17]}…{label[-6:]}"
    return f"{activity} {ban} {label} ⚡{proxy.strike_count} {proxy.bot_count}/{proxy.bot_limit}"


def _display_label(proxy: ProxySummary) -> str:
    try:
        return _label(proxy.label or "")
    except ValueError:
        # Don't echo unsafe legacy labels (which might have been supplied by another caller).
        return "—"


def _summary_lines(proxy: ProxySummary) -> str:
    """Card lines without the ban moment: reused by the ban confirmation window."""
    userbot = proxy.purpose == PROXY_PURPOSE_USERBOT
    activity = "🟢" if proxy.status == PROXY_STATUS_ACTIVE else "⚪"
    return _(
        "{purpose}\n{activity} {label}\n{address}\nштрафы: {strikes}\n{kind}: {load}/{limit}"
    ).format(
        purpose=escape(_purpose_name(proxy.purpose)),
        activity=activity,
        label=escape(_display_label(proxy)),
        address=escape(proxy.masked_url),
        strikes=proxy.strike_count,
        kind=_("сессии") if userbot else _("боты"),
        load=proxy.bot_count,
        limit=proxy.bot_limit,
    )


def _details(proxy: ProxySummary) -> str:
    moment = proxy.last_ban_at
    return (
        _summary_lines(proxy)
        + "\n"
        + _("бан: {ban}").format(
            ban=moment.astimezone(UTC).strftime("%d.%m.%Y %H:%M UTC") if moment else "—"
        )
    )


async def _labels(**_kwargs: Any) -> dict[str, str]:
    return {
        **nav_wizard_texts(),
        "back": _("Назад"),
        "add": _("➕ Добавить прокси"),
        "edit": _("✏️ Изменить"),
        "yes": _("Да"),
        "no": _("Нет"),
    }


async def _list(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    purpose = manager.dialog_data.get("pool_purpose")
    if purpose not in PROXY_PURPOSES:
        # Legacy lists may have a stale add draft, but no selected pool type.
        return {**await _types_view(manager), "items": [], "can_add": False}
    try:
        proxies = await (await _service(manager)).list_proxies(actor_id(manager))
    except DomainError as error:
        return {
            "text": escape(compose(manager, _error(error))),
            "items": [],
            "purposes": [],
            "can_add": False,
        }
    items = [(proxy.id.hex, _row(proxy)) for proxy in proxies if proxy.purpose == purpose]
    return {
        "text": compose(
            manager, hbold(_purpose_name(purpose)), "" if items else _("Пул прокси пуст.")
        ),
        "items": items,
        "purposes": [],
        "can_add": True,
    }


async def _current(manager: DialogManager) -> ProxySummary:
    service = await _service(manager)
    return await service.get_proxy(UUID(hex=manager.dialog_data["proxy_id"]), actor_id(manager))


async def _choose(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str
) -> None:
    if manager.dialog_data.get("pool_purpose") not in PROXY_PURPOSES:
        await manager.switch_to(ProxiesSG.types)
        return
    try:
        proxy_id = UUID(hex=item_id)
        proxy = await (await _service(manager)).get_proxy(proxy_id, actor_id(manager))
        if proxy.purpose != manager.dialog_data.get("pool_purpose"):
            return
    except ValueError:
        return
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data.pop("pending", None)
    manager.dialog_data.pop("edit", None)
    manager.dialog_data["proxy_id"] = proxy_id.hex
    await manager.switch_to(ProxiesSG.card)


def _actions(proxy: ProxySummary) -> dict[str, str]:
    def key(action: str) -> str:
        value = f"{proxy.id.hex}:{proxy.status}:{proxy.version.updated_at.isoformat()}:{action}"
        return sha256(value.encode()).hexdigest()[:32]

    actions = {}
    if proxy.status != PROXY_STATUS_BANNED:
        actions[key("ban")] = "ban"
    if proxy.status != PROXY_STATUS_ACTIVE:
        actions[key("activate")] = "activate"
    return actions


async def _card(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        proxy = await _current(manager)
    except DomainError as error:
        return {"text": escape(compose(manager, _error(error))), "actions": []}
    return {
        "text": compose(manager, hbold(_("Прокси")), _details(proxy)),
        "actions": [
            (key, _("Заблокировать") if action == "ban" else _("Активировать"))
            for key, action in _actions(proxy).items()
        ],
    }


async def _arm(callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str) -> None:
    try:
        proxy = await _current(manager)
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    action = _actions(proxy).get(item_id)
    if action is None:
        await callback.answer(_("Карточка прокси устарела. Повторите действие."), show_alert=True)
        return
    manager.dialog_data["pending"] = {
        "token": uuid4().hex,
        "id": proxy.id.hex,
        "action": action,
        "status": proxy.status,
        "updated_at": proxy.version.updated_at.isoformat(),
    }
    await manager.switch_to(ProxiesSG.confirm)


async def _confirmation(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    pending = manager.dialog_data.get("pending")
    try:
        proxy = await _current(manager)
    except DomainError as error:
        return {"text": compose(manager, _error(error)), "confirmation": []}
    if (
        not pending
        or pending["id"] != proxy.id.hex
        or pending["status"] != proxy.status
        or pending["updated_at"] != proxy.version.updated_at.isoformat()
    ):
        return {"text": _("Карточка прокси устарела. Повторите действие."), "confirmation": []}
    if pending["action"] == "ban":
        lines = [hbold(_("Заблокировать прокси?")), _summary_lines(proxy)]
        if proxy.bot_count:
            lines.append(_("⚠️ После блокировки прокси все назначенные боты будут отвязаны!"))
    else:
        lines = [_("Вернуть прокси в активный пул?"), _details(proxy)]
    return {
        "text": compose(manager, *lines),
        "confirmation": [(pending["token"], _("Да"))],
    }


async def _apply(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str
) -> None:
    pending = manager.dialog_data.get("pending")
    if (
        not pending
        or pending["token"] != item_id
        or pending["id"] != manager.dialog_data.get("proxy_id")
        or pending["action"] not in {"ban", "activate"}
    ):
        await callback.answer(_("Карточка прокси устарела. Повторите действие."), show_alert=True)
        return
    manager.dialog_data.pop("pending")
    service = await _service(manager)
    proxy_id = UUID(hex=pending["id"])
    expected = ProxyVersion(pending["status"], datetime.fromisoformat(pending["updated_at"]))
    try:
        action = service.ban if pending["action"] == "ban" else service.activate
        await action(proxy_id, actor_id(manager), expected=expected)
    except DomainError as error:
        await notice_and_alert(manager, _error(error))
    else:
        await notice_and_alert(manager, _("Статус прокси обновлён."), alert=False)
    await manager.switch_to(ProxiesSG.card)


async def _add(callback: CallbackQuery, widget: Button, manager: DialogManager) -> None:
    try:
        await (await _service(manager)).require_manage(actor_id(manager))
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    if manager.dialog_data.get("pool_purpose") not in PROXY_PURPOSES:
        await manager.switch_to(ProxiesSG.types)
        return
    for key in ("label", "capacity"):
        manager.dialog_data.pop(key, None)
    manager.dialog_data["purpose"] = manager.dialog_data["pool_purpose"]
    await manager.switch_to(ProxiesSG.add_label)


def _purpose_items() -> list[tuple[str, str]]:
    return [
        ("store", _purpose_name(PROXY_PURPOSE_STORE_BOT)),
        ("userbot", _purpose_name(PROXY_PURPOSE_USERBOT)),
    ]


async def _types_view(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        await (await _service(manager)).require_manage(actor_id(manager))
    except DomainError as error:
        return {"text": compose(manager, _error(error)), "purposes": []}
    return {
        "text": compose(manager, hbold(_("Прокси")), _("Выберите назначение прокси.")),
        "purposes": _purpose_items(),
    }


async def _pick_purpose(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str
) -> None:
    # `when`/items are render-only: re-validate the item and the permission server-side.
    if item_id not in {"store", "userbot"}:
        return
    if (
        manager.current_context().state == ProxiesSG.list
        and manager.dialog_data.get("pool_purpose") in PROXY_PURPOSES
    ):
        return
    try:
        await (await _service(manager)).require_manage(actor_id(manager))
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data["pool_purpose"] = (
        PROXY_PURPOSE_STORE_BOT if item_id == "store" else PROXY_PURPOSE_USERBOT
    )
    await manager.switch_to(ProxiesSG.list)
    await _reset_pool_page(manager)


async def _reset_pool_page(manager: DialogManager) -> None:
    pool = cast("ManagedScroll", manager.find("pool"))
    await pool.set_page(0)


async def _back_from_card(callback: CallbackQuery, widget: Button, manager: DialogManager) -> None:
    purpose = manager.dialog_data.get("pool_purpose")
    await manager.switch_to(ProxiesSG.list if purpose in PROXY_PURPOSES else ProxiesSG.types)


async def _back_from_url(callback: CallbackQuery, widget: Button, manager: DialogManager) -> None:
    purpose = manager.dialog_data.get("purpose")
    if purpose == PROXY_PURPOSE_STORE_BOT:
        await manager.switch_to(ProxiesSG.add_capacity)
    elif purpose == PROXY_PURPOSE_USERBOT:
        await manager.switch_to(ProxiesSG.add_label)
    else:
        await manager.switch_to(ProxiesSG.types)


async def _cleanup_create(manager: DialogManager) -> None:
    for key in ("label", "capacity", "purpose"):
        manager.dialog_data.pop(key, None)


async def _global_capacity(manager: DialogManager) -> int:
    return (await resolve(manager, Settings)).proxy.proxy_max_bots_per_ip


def _capacity_prompt(limit: int) -> str:
    return _(
        "Введите максимум ботов на прокси (только цифры, ≥ 1). "
        "Действует также глобальный лимит PROXY_MAX_BOTS_PER_IP={limit}."
    ).format(limit=limit)


async def _prompt(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, str]:
    manager = dialog_manager
    try:
        await (await _service(manager)).require_manage(actor_id(manager))
    except DomainError as error:
        return {"text": compose(manager, _error(error)), "use_global_capacity": ""}
    use_global_capacity = ""
    if manager.current_context().state == ProxiesSG.add_label:
        text = _(
            "Введите название прокси (до 60 символов: буквы, цифры, пробел, дефис, подчёркивание)."
        )
    elif manager.current_context().state == ProxiesSG.add_capacity:
        limit = await _global_capacity(manager)
        text = _capacity_prompt(limit)
        if manager.dialog_data.get("purpose") == PROXY_PURPOSE_STORE_BOT:
            use_global_capacity = _("Использовать {limit}").format(limit=limit)
    else:
        text = _(
            "Отправьте URL прокси:\n"
            "http://login:password@ip:port\n"
            "socks5://login:password@ip:port\n"
            "\n"
            "Сообщение будет удалено перед сохранением."
        )
    return {"text": compose(manager, text), "use_global_capacity": use_global_capacity}


async def _save_label(
    message: Message, widget: ManagedTextInput[str], manager: DialogManager, value: str
) -> None:
    try:
        await (await _service(manager)).require_manage(actor_id(manager))
    except DomainError as error:
        await notice_and_alert(manager, _error(error))
        return
    manager.dialog_data["label"] = value
    if manager.dialog_data.get("purpose") == PROXY_PURPOSE_USERBOT:
        await manager.switch_to(ProxiesSG.add_url)  # userbot capacity is strictly 1
    else:
        await manager.switch_to(ProxiesSG.add_capacity)


async def _save_capacity(
    message: Message, widget: ManagedTextInput[int], manager: DialogManager, value: int
) -> None:
    try:
        await (await _service(manager)).require_manage(actor_id(manager))
    except DomainError as error:
        await notice_and_alert(manager, _error(error))
        return
    await _advance_with_capacity(manager, value)


async def _use_global_capacity(
    callback: CallbackQuery, widget: Button, manager: DialogManager
) -> None:
    if (
        manager.current_context().state != ProxiesSG.add_capacity
        or manager.dialog_data.get("purpose") != PROXY_PURPOSE_STORE_BOT
    ):
        return
    try:
        await (await _service(manager)).require_manage(actor_id(manager))
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    await _advance_with_capacity(manager, await _global_capacity(manager))


async def _advance_with_capacity(manager: DialogManager, value: int) -> None:
    manager.dialog_data["capacity"] = value
    await manager.switch_to(ProxiesSG.add_url)


async def _bad_capacity(
    message: Message, widget: ManagedTextInput[int], manager: DialogManager, error: ValueError
) -> None:
    await notice_and_alert(
        manager, _("Введите положительное число: только цифры, без пробелов и знаков.")
    )


def _looks_like_proxy_or_credential_url(text: str) -> bool:
    try:
        parts = urlsplit(text)
        return bool(
            parts.hostname
            and (
                parts.scheme in PROXY_URL_SCHEMES
                or parts.username is not None
                or parts.password is not None
            )
        )
    except ValueError:
        # Recognize a malformed URL for deletion only, not for saving. Limit the
        # credential marker to the authority so ordinary labels are not deleted.
        # Like urlsplit, discard embedded TAB, CR and LF before recognizing the URL.
        normalized = text.replace("\t", "").replace("\r", "").replace("\n", "")
        match = re.match(
            r"(?:(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*):)?//(?P<authority>[^/?#\s]+)",
            normalized.strip(),
        )
        if not match:
            return False
        if (match["scheme"] or "").lower() in PROXY_URL_SCHEMES:
            return True
        userinfo, separator, host = match["authority"].rpartition("@")
        return bool(separator and userinfo and host)


async def _bad_label(
    message: Message, widget: ManagedTextInput[str], manager: DialogManager, error: ValueError
) -> None:
    notice = _("Некорректное название прокси. Не вводите здесь URL.")
    if _looks_like_proxy_or_credential_url(message.text or ""):
        try:
            deleted = await message.delete()
        except Exception:
            # Do not propagate exceptions that could contain the rejected input.
            deleted = False
        if not deleted:
            notice += "\n" + _("Не удалось удалить сообщение. Удалите его вручную.")
    await notice_and_alert(manager, notice)


async def _receive_url(message: Message, widget: MessageInput, manager: DialogManager) -> None:
    try:
        if not await message.delete():
            raise ValueError("Message not deleted")
    except (ClientDecodeError, TelegramAPIError, ValueError):
        await notice_and_alert(
            manager, _("Не удалось удалить сообщение. Удалите его вручную и повторите ввод.")
        )
        return
    try:
        # Do not cross the secret boundary with an exception or the original URL.
        service = await _service(manager)
        purpose = manager.dialog_data["purpose"]
        proxy_id = await service.add(
            message.text or "",
            _label(manager.dialog_data["label"]),
            actor_id(manager),
            purpose=purpose,
            # userbot is strictly 1 even if a stale capacity value survived the flow.
            max_bindings=(
                1
                if purpose == PROXY_PURPOSE_USERBOT
                else int(manager.dialog_data.get("capacity", 1))
            ),
        )
    except DomainError as error:
        await notice_and_alert(manager, _error(error))
        return
    except Exception:
        _log.warning("proxy_url_input_failed")
        await notice_and_alert(manager, _("Не удалось выполнить действие."))
        return
    for key in ("label", "capacity", "purpose"):
        manager.dialog_data.pop(key, None)
    manager.dialog_data["proxy_id"] = proxy_id.hex
    await manager.switch_to(ProxiesSG.card)


async def _edit_purpose_view(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        proxy = await _current(manager)
    except DomainError as error:
        return {"text": compose(manager, _error(error)), "purposes": []}
    return {
        "text": compose_heading(
            manager,
            _("Назначение прокси"),
            _purpose_name(proxy.purpose),
            _("Выберите новое назначение."),
            _("Смена назначения занятого прокси запрещена."),
        ),
        "purposes": _purpose_items(),
    }


async def _apply_edit(manager: DialogManager, *, max_bindings: int) -> None:
    edit = manager.dialog_data.pop("edit", None)
    if not edit or edit.get("purpose") not in PROXY_PURPOSES:
        await notice_and_alert(manager, _("Карточка прокси устарела. Повторите действие."))
        await manager.switch_to(ProxiesSG.card)
        return
    service = await _service(manager)
    expected = ProxyVersion(edit["status"], datetime.fromisoformat(edit["updated_at"]))
    proxy_id = UUID(hex=manager.dialog_data["proxy_id"])
    actor = actor_id(manager)
    original = edit.get("original_purpose", manager.dialog_data.get("pool_purpose"))
    try:
        if original not in PROXY_PURPOSES:
            # Legacy drafts stored only the target purpose. Keep their original version.
            original = (await service.get_proxy(proxy_id, actor)).purpose
        # The service re-checks proxies.manage, the version and the busy/capacity bans.
        await service.update_proxy(
            proxy_id,
            actor,
            purpose=edit["purpose"],
            max_bindings=max_bindings,
            expected=expected,
        )
    except DomainError as error:
        await notice_and_alert(manager, _error(error))
    else:
        if original in PROXY_PURPOSES and original != edit["purpose"]:
            manager.dialog_data["pool_purpose"] = edit["purpose"]
            await _reset_pool_page(manager)
        await notice_and_alert(manager, _("Параметры прокси обновлены."), alert=False)
    await manager.switch_to(ProxiesSG.card)


async def _edit_purpose(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item_id: str
) -> None:
    if item_id not in {"store", "userbot"}:
        return
    try:
        proxy = await _current(manager)
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    purpose = PROXY_PURPOSE_STORE_BOT if item_id == "store" else PROXY_PURPOSE_USERBOT
    manager.dialog_data["edit"] = {
        "purpose": purpose,
        "original_purpose": proxy.purpose,
        "status": proxy.status,
        "updated_at": proxy.version.updated_at.isoformat(),
    }
    if purpose == PROXY_PURPOSE_USERBOT:
        await _apply_edit(manager, max_bindings=1)  # userbot capacity is strictly 1
        return
    await manager.switch_to(ProxiesSG.edit_capacity)


async def _edit_capacity_view(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, str]:
    manager = dialog_manager
    try:
        await (await _service(manager)).require_manage(actor_id(manager))
        proxy = await _current(manager)
        limit = await _global_capacity(manager)
    except DomainError as error:
        return {"text": compose(manager, _error(error)), "use_global_capacity": ""}
    edit = manager.dialog_data.get("edit", {})
    # The button follows the TARGET type of the edit draft (userbot -> store included);
    # the service still rejects changing a busy proxy or dropping below the live load.
    use_global = (
        _("Использовать {limit}").format(limit=limit)
        if edit.get("purpose") == PROXY_PURPOSE_STORE_BOT
        else ""
    )
    return {
        "text": compose(
            manager,
            _capacity_prompt(limit),
            _("Уменьшать ёмкость ниже текущей занятости нельзя."),
            _details(proxy),
        ),
        "use_global_capacity": use_global,
    }


async def _use_edit_global_capacity(
    callback: CallbackQuery, widget: Button, manager: DialogManager
) -> None:
    edit = manager.dialog_data.get("edit", {})
    if (
        manager.current_context().state != ProxiesSG.edit_capacity
        or edit.get("purpose") != PROXY_PURPOSE_STORE_BOT
    ):
        return
    try:
        await (await _service(manager)).require_manage(actor_id(manager))
        await _current(manager)  # re-check read access and existence; purpose may differ
        value = await _global_capacity(manager)
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    await _apply_edit(manager, max_bindings=value)


async def _save_edit_capacity(
    message: Message, widget: ManagedTextInput[int], manager: DialogManager, value: int
) -> None:
    await _apply_edit(manager, max_bindings=value)


def _type_picker() -> Column:
    return Column(
        Select(
            Format("{item[1]}"),
            id="pp",
            item_id_getter=lambda item: item[0],
            items="purposes",
            on_click=_pick_purpose,
        )
    )


def proxies_dialog() -> Dialog:
    return Dialog(
        Window(
            Format("{text}"),
            _type_picker(),
            Cancel(Format("{back}")),
            state=ProxiesSG.types,
            getter=_types_view,
            parse_mode=ParseMode.HTML,
        ),
        Window(
            Format("{text}"),
            PagerScrollingGroup(
                Column(
                    Select(
                        Format("{item[1]}"),
                        id="px",
                        item_id_getter=lambda item: item[0],
                        items="items",
                        on_click=_choose,
                    )
                ),
                id="pool",
                height=6,
                hide_on_single_page=True,
            ),
            _type_picker(),
            Button(Format("{add}"), id="add", on_click=_add, when="can_add"),
            nav_menu_row(SwitchTo(Format("{back}"), id="types", state=ProxiesSG.types)),
            # Old pool messages still send __cancel__; when only hides the button.
            Cancel(Format("{back}"), when=lambda *_: False),
            state=ProxiesSG.list,
            getter=_list,
            parse_mode=ParseMode.HTML,
        ),
        Window(
            Format("{text}"),
            Column(
                Select(
                    Format("{item[1]}"),
                    id="pa",
                    item_id_getter=lambda item: item[0],
                    items="actions",
                    on_click=_arm,
                )
            ),
            SwitchTo(Format("{edit}"), id="edit", state=ProxiesSG.edit_purpose),
            nav_menu_row(Button(Format("{back}"), id="list", on_click=_back_from_card)),
            state=ProxiesSG.card,
            getter=_card,
            parse_mode=ParseMode.HTML,
        ),
        Window(
            Format("{text}"),
            _type_picker(),
            nav_menu_row(SwitchTo(Format("{back}"), id="list", state=ProxiesSG.types)),
            state=ProxiesSG.add_purpose,
            getter=_types_view,
            parse_mode=ParseMode.HTML,
        ),
        Window(
            Format("{text}"),
            TextInput(
                "label",
                type_factory=_label,
                on_success=_save_label,
                on_error=_bad_label,
                filter=_CanEnterLabel(),
            ),
            wizard_nav_row(
                wizard_back_button(list_handler(ProxiesSG.list, _cleanup_create), id="list"),
                list_state=ProxiesSG.list,
                cleanup=_cleanup_create,
                show_list=False,
            ),
            # Accept Back from old add_label messages without rendering a second button.
            SwitchTo(
                Format("{back}"), id="purpose_back", state=ProxiesSG.list, when=lambda *_: False
            ),
            state=ProxiesSG.add_label,
            getter=_prompt,
        ),
        Window(
            Format("{text}"),
            TextInput(
                "cap",
                type_factory=_capacity,
                on_success=_save_capacity,
                on_error=_bad_capacity,
                filter=_CanEnterLabel(),
            ),
            Button(
                Format("{use_global_capacity}"),
                id="use_cap",
                on_click=_use_global_capacity,
                when="use_global_capacity",
            ),
            wizard_nav_row(
                wizard_back(ProxiesSG.add_label, id="label_back"),
                list_state=ProxiesSG.list,
                cleanup=_cleanup_create,
            ),
            state=ProxiesSG.add_capacity,
            getter=_prompt,
        ),
        Window(
            Format("{text}"),
            MessageInput(_receive_url),
            wizard_nav_row(
                wizard_back_button(_back_from_url, id="url_back"),
                list_state=ProxiesSG.list,
                cleanup=_cleanup_create,
            ),
            state=ProxiesSG.add_url,
            getter=_prompt,
        ),
        Window(
            Format("{text}"),
            Column(
                Select(
                    Format("{item[1]}"),
                    id="ep",
                    item_id_getter=lambda item: item[0],
                    items="purposes",
                    on_click=_edit_purpose,
                )
            ),
            nav_menu_row(SwitchTo(Format("{back}"), id="card", state=ProxiesSG.card)),
            state=ProxiesSG.edit_purpose,
            getter=_edit_purpose_view,
            parse_mode=ParseMode.HTML,
        ),
        Window(
            Format("{text}"),
            TextInput(
                "editcap",
                type_factory=_capacity,
                on_success=_save_edit_capacity,
                on_error=_bad_capacity,
                filter=_CanEnterLabel(),
            ),
            Button(
                Format("{use_global_capacity}"),
                id="use_edit_cap",
                on_click=_use_edit_global_capacity,
                when="use_global_capacity",
            ),
            nav_menu_row(SwitchTo(Format("{back}"), id="card", state=ProxiesSG.card)),
            state=ProxiesSG.edit_capacity,
            getter=_edit_capacity_view,
            parse_mode=ParseMode.HTML,
        ),
        Window(
            Format("{text}"),
            Select(
                Format("{item[1]}"),
                id="pc",
                item_id_getter=lambda item: item[0],
                items="confirmation",
                on_click=_apply,
            ),
            nav_menu_row(SwitchTo(Format("{no}"), id="card", state=ProxiesSG.card)),
            state=ProxiesSG.confirm,
            getter=_confirmation,
            parse_mode=ParseMode.HTML,
        ),
        getter=_labels,
    )
