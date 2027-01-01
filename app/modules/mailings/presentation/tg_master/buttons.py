"""Tenant-scoped mailing button templates (task 13b).

Every getter/handler re-checks ``mailings.manage`` and the tenant scope on the server
(the service does it); ``when`` is render-only. ``link`` buttons open a URL; the catalog
types (``category``/``subcategory``/``product``) are delivered as storefront entry buttons
(task-10) and are revalidated against live catalog entities at creation and delivery;
``contest`` stays a milestone IV stub.
"""

from __future__ import annotations

from html import escape
from typing import Any
from uuid import UUID

from aiogram.enums import ParseMode
from aiogram.types import CallbackQuery, Message
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.widgets.input import TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, ListGroup, SwitchTo
from aiogram_dialog.widgets.text import Format, Multi

from app.core.i18n import gettext as _
from app.modules.iam.presentation.tg_master.common import load_tenant
from app.modules.mailings.models import BUTTON_TYPE_LINK, MAILING_BUTTON_TYPES
from app.modules.mailings.presentation.tg_master.mailings import START_DATA_TENANT_KEY
from app.modules.mailings.presentation.tg_master.states import MailingButtonsSG
from app.modules.mailings.service import MailingService
from app.shared_kernel.domain.exceptions import DomainError, EntityNotFoundError
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    compose,
    compose_heading,
    notice_and_alert,
    resolve,
)
from app.shared_kernel.presentation.tg_master.shop_heading import make_shop_heading_getter
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    confirm_row,
    nav_menu_row,
    nav_wizard_texts,
    wizard_back_button,
    wizard_nav_row,
)


def _uuid(value: object) -> UUID:
    try:
        return UUID(str(value))
    except ValueError:
        raise EntityNotFoundError("Not found", code="mailing_button_not_found") from None


def _tenant(manager: DialogManager) -> UUID:
    data = manager.start_data
    return _uuid(data.get(START_DATA_TENANT_KEY) if isinstance(data, dict) else None)


async def _service(manager: DialogManager) -> MailingService:
    if await load_tenant(manager, _tenant(manager)) is None:
        raise EntityNotFoundError("Tenant not found", code="tenant_not_found")
    return await resolve(manager, MailingService)


def _error(error: DomainError) -> str:
    return {
        "invalid_button_url": _("Нужна ссылка http(s), например https://example.com."),
        "invalid_button_target": _("Укажите цель кнопки."),
        "invalid_button_label": _("Укажите название кнопки."),
        "invalid_button_type": _("Неизвестный тип кнопки."),
        "mailing_button_not_found": _("Кнопка не найдена."),
        "tenant_not_found": _("Магазин не найден."),
        "tenant_inactive": _("Магазин доступен только для просмотра."),
        "permission_denied": _("Нет доступа."),
    }.get(error.code if error.code is not None else "", _("Операция недоступна."))


def _type_label(button_type: str) -> str:
    return {
        "category": _("🏷 Категория"),
        "subcategory": _("📁 Подкатегория"),
        "product": _("📦 Позиция"),
        "link": _("🔗 Ссылка"),
        "contest": _("🎁 Розыгрыш"),
    }.get(button_type, button_type)


def _row_label(label: str, button_type: str) -> str:
    return f"{label} · {_type_label(button_type)}"


async def list_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        buttons = await service.list_buttons(actor_id(manager), _tenant(manager))
    except DomainError as error:
        return {"text": escape(compose(manager, _error(error))), "items": [], "can_mutate": False}
    return {
        "text": compose_heading(manager, _("Кнопки рассылок")),
        "items": [(b.id.hex, _row_label(b.label, b.button_type)) for b in buttons],
        "can_mutate": True,
    }


async def choose_button(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    try:
        service = await _service(manager)
        button_id = _uuid(getattr(manager, "item_id", None))
        buttons = await service.list_buttons(actor_id(manager), _tenant(manager))
        if not any(b.id == button_id for b in buttons):
            raise EntityNotFoundError("Not found", code="mailing_button_not_found")
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data["pending_button"] = button_id.hex
    await manager.switch_to(MailingButtonsSG.card)


async def label_received(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    text = value.strip()
    # Edit: an empty input never wipes the prefilled current label (round 4).
    if text or not manager.dialog_data.get("edit_button"):
        manager.dialog_data["draft_label"] = text
    await manager.switch_to(MailingButtonsSG.create_type)


async def keep_label(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    if not manager.dialog_data.get("edit_button"):
        await callback.answer()  # wave D (B4): never leave the client spinner hanging
        return
    await manager.switch_to(MailingButtonsSG.create_type)


async def type_chosen(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    button_type = str(getattr(manager, "item_id", ""))
    if button_type not in MAILING_BUTTON_TYPES:
        await callback.answer(_error(DomainError(code="invalid_button_type")), show_alert=True)
        return
    manager.dialog_data["draft_type"] = button_type
    await manager.switch_to(MailingButtonsSG.create_target)


async def keep_type(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    if not manager.dialog_data.get("edit_button"):
        await callback.answer()
        return
    await manager.switch_to(MailingButtonsSG.create_target)


def _clear_edit_draft(manager: DialogManager) -> None:
    for key in ("edit_button", "draft_label", "draft_type", "draft_target"):
        manager.dialog_data.pop(key, None)


async def _cleanup_wizard(manager: DialogManager) -> None:
    _clear_edit_draft(manager)


async def _apply_target(manager: DialogManager, value: str) -> None:
    """Final step of create/edit; the service re-validates everything server-side."""
    edit_id = manager.dialog_data.get("edit_button")
    try:
        service = await _service(manager)
        label = str(manager.dialog_data.get("draft_label", ""))
        button_type = str(manager.dialog_data.get("draft_type", ""))
        if edit_id:
            await service.update_button(
                actor_id(manager),
                _tenant(manager),
                _uuid(edit_id),
                label=label,
                button_type=button_type,
                target_value=value,
            )
        else:
            await service.create_button(
                actor_id(manager),
                _tenant(manager),
                label=label,
                button_type=button_type,
                target_value=value,
            )
    except DomainError as error:
        await notice_and_alert(manager, _error(error))
        return
    if edit_id:
        # Round 4: after a successful edit return to the button card, not the list.
        _clear_edit_draft(manager)
        await notice_and_alert(manager, _("Кнопка обновлена."), alert=False)
        await manager.switch_to(MailingButtonsSG.card)
    else:
        await notice_and_alert(manager, _("Кнопка создана."), alert=False)
        await manager.switch_to(MailingButtonsSG.list)


async def target_received(
    message: Message, widget: Any, manager: DialogManager, value: str
) -> None:
    text = value.strip()
    if not text and manager.dialog_data.get("edit_button"):
        # Edit: an empty input keeps the current target (round 4).
        text = str(manager.dialog_data.get("draft_target", ""))
    await _apply_target(manager, text)


async def keep_target(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    if not manager.dialog_data.get("edit_button"):
        await callback.answer()
        return
    await _apply_target(manager, str(manager.dialog_data.get("draft_target", "")))


async def enter_create(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    _clear_edit_draft(manager)
    await manager.switch_to(MailingButtonsSG.create_label)


async def create_back(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Back of the label/type/target steps: edit -> card (cancel, intentional);
    create - stepwise: target -> type -> label -> list."""
    if manager.dialog_data.get("edit_button"):
        _clear_edit_draft(manager)
        await manager.switch_to(MailingButtonsSG.card)
        return
    state = manager.current_context().state
    prev = {
        MailingButtonsSG.create_type: MailingButtonsSG.create_label,
        MailingButtonsSG.create_target: MailingButtonsSG.create_type,
    }.get(state, MailingButtonsSG.list)
    if prev is MailingButtonsSG.list:  # first step «Назад»: clean the create draft
        _clear_edit_draft(manager)
    await manager.switch_to(prev)


async def enter_edit(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Edit with a prefill from the card; every step can be skipped (round 4).

    The prefill is a snapshot taken at enter_edit time; a concurrent edit of the same
    template is last-writer-wins (accepted, wave D A6) - the service re-validates on save.
    """
    pending = manager.dialog_data.get("pending_button")
    if not pending:
        await callback.answer(_error(DomainError(code="mailing_button_not_found")), show_alert=True)
        return
    try:
        service = await _service(manager)
        buttons = await service.list_buttons(actor_id(manager), _tenant(manager))
        row = next((b for b in buttons if b.id == _uuid(pending)), None)
        if row is None:
            raise EntityNotFoundError("Not found", code="mailing_button_not_found")
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data["edit_button"] = pending
    manager.dialog_data["draft_label"] = row.label
    manager.dialog_data["draft_type"] = row.button_type
    manager.dialog_data["draft_target"] = row.target_value
    await manager.switch_to(MailingButtonsSG.create_label)


async def delete_confirmed(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    try:
        service = await _service(manager)
        pending = manager.dialog_data.get("pending_button")
        await service.delete_button(actor_id(manager), _tenant(manager), _uuid(pending))
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data.pop("pending_button", None)
    await notice_and_alert(manager, _("Кнопка удалена."), alert=False)
    await manager.switch_to(MailingButtonsSG.list)


async def type_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    data = dialog_manager.dialog_data
    edit = bool(data.get("edit_button"))
    prompt = _("Выберите тип кнопки:")
    if edit:
        prompt = (
            _("Текущий тип: {type}").format(
                type=escape(_type_label(str(data.get("draft_type", ""))))
            )
            + "\n"
            + _("Выберите новый тип или нажмите «Оставить текущее»:")
        )
    return {
        "notice": escape(compose(dialog_manager, "")),
        "types": [(t, _type_label(t)) for t in MAILING_BUTTON_TYPES],
        "prompt": prompt,
        "is_edit": edit,
    }


async def target_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    data = dialog_manager.dialog_data
    edit = bool(data.get("edit_button"))
    link = data.get("draft_type") == BUTTON_TYPE_LINK
    prompt = _("Отправьте ссылку (http/https):")
    if not link:
        prompt = _("Отправьте ID цели:")
    if edit:
        prompt = (
            _("Текущая цель: {target}").format(target=escape(str(data.get("draft_target", ""))))
            + "\n"
            + (
                _("Отправьте новую ссылку (http/https) или нажмите «Оставить текущее»:")
                if link
                else _("Отправьте новый ID цели или нажмите «Оставить текущее»:")
            )
        )
    return {"notice": escape(compose(dialog_manager, "")), "prompt": prompt, "is_edit": edit}


async def prompt_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    data = dialog_manager.dialog_data
    edit = bool(data.get("edit_button"))
    prompt = _("Отправьте название кнопки:")
    if edit:
        prompt = (
            _("Текущее название: {label}").format(label=escape(str(data.get("draft_label", ""))))
            + "\n"
            + _("Отправьте новое название или нажмите «Оставить текущее»:")
        )
    return {"notice": escape(compose(dialog_manager, "")), "prompt": prompt, "is_edit": edit}


async def confirm_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    return {"notice": escape(compose(dialog_manager, "")), "prompt": _("Удалить кнопку?")}


async def card_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        button_id = _uuid(manager.dialog_data.get("pending_button"))
        buttons = await service.list_buttons(actor_id(manager), _tenant(manager))
        button = next((b for b in buttons if b.id == button_id), None)
        if button is None:
            raise EntityNotFoundError("Not found", code="mailing_button_not_found")
    except DomainError as error:
        return {"text": escape(compose(manager, _error(error))), "can_mutate": False}
    return {
        "text": compose_heading(
            manager,
            _("Кнопка рассылки"),
            _("Название: {label}").format(label=button.label),
            _("Тип: {type}").format(type=_type_label(button.button_type)),
            _("Цель: {target}").format(target=button.target_value),
        ),
        "can_mutate": True,
    }


async def labels(**_kwargs: Any) -> dict[str, str]:
    return {
        **nav_wizard_texts(),
        "add": _("➕ Добавить кнопку"),
        "back": _("⬅️ Назад"),
        "back_root": _("⬅️ Назад"),
        "yes": _("✅ Да, удалить"),
        "edit": _("✏️ Редактировать"),
        "delete": _("🗑 Удалить"),
        "keep": _("↩️ Оставить"),
    }


_shop_heading_getter = make_shop_heading_getter(
    lambda manager: (
        manager.start_data.get(START_DATA_TENANT_KEY)
        if isinstance(manager.start_data, dict)
        else None
    )
)


def buttons_dialog() -> Dialog:
    back = Format("{back}")
    return Dialog(
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            ListGroup(
                Button(Format("{item[1]}"), id="mb", on_click=choose_button),
                id="pg",
                items="items",
                item_id_getter=lambda x: x[0],
                page_size=0,
            ),
            Button(Format("{add}"), id="add", on_click=enter_create, when="can_mutate"),
            nav_menu_row(Cancel(Format("{back_root}"))),
            state=MailingButtonsSG.list,
            parse_mode=ParseMode.HTML,
            getter=[list_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{notice}{prompt}"), sep=""),
            TextInput(id="mb_label", on_success=label_received),
            Button(Format("{keep}"), id="mb_keep_label", on_click=keep_label, when="is_edit"),
            wizard_nav_row(
                wizard_back_button(create_back, id="back"),
                list_state=MailingButtonsSG.list,
                cleanup=_cleanup_wizard,
                show_list=False,
            ),
            state=MailingButtonsSG.create_label,
            parse_mode=ParseMode.HTML,
            getter=[prompt_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{notice}{prompt}"), sep=""),
            ListGroup(
                Button(Format("{item[1]}"), id="mb_type", on_click=type_chosen),
                id="types",
                items="types",
                item_id_getter=lambda x: x[0],
                page_size=0,
            ),
            Button(Format("{keep}"), id="mb_keep_type", on_click=keep_type, when="is_edit"),
            wizard_nav_row(
                wizard_back_button(create_back, id="back"),
                list_state=MailingButtonsSG.list,
                cleanup=_cleanup_wizard,
            ),
            state=MailingButtonsSG.create_type,
            parse_mode=ParseMode.HTML,
            getter=[type_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{notice}{prompt}"), sep=""),
            TextInput(id="mb_target", on_success=target_received),
            Button(Format("{keep}"), id="mb_keep_target", on_click=keep_target, when="is_edit"),
            wizard_nav_row(
                wizard_back_button(create_back, id="back"),
                list_state=MailingButtonsSG.list,
                cleanup=_cleanup_wizard,
            ),
            state=MailingButtonsSG.create_target,
            parse_mode=ParseMode.HTML,
            getter=[target_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Button(Format("{edit}"), id="mb_edit", on_click=enter_edit, when="can_mutate"),
            SwitchTo(
                Format("{delete}"),
                id="mb_delete",
                state=MailingButtonsSG.confirm_delete,
                when="can_mutate",
            ),
            nav_menu_row(SwitchTo(back, id="back", state=MailingButtonsSG.list)),
            state=MailingButtonsSG.card,
            parse_mode=ParseMode.HTML,
            getter=[card_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{notice}{prompt}"), sep=""),
            confirm_row(
                Button(Format("{yes}"), id="mb_yes", on_click=delete_confirmed),
                MailingButtonsSG.list,
                "mb_no",
            ),
            state=MailingButtonsSG.confirm_delete,
            parse_mode=ParseMode.HTML,
            getter=[confirm_getter, _shop_heading_getter],
        ),
        getter=labels,
    )
