"""Product-items dialogs of the Master Bot (task-06, R-III.1).

Opened from the catalog product card (``Единицы``) and the catalog main menu
(``Очередь одобрения``). Every getter/handler re-checks access on the server through
``load_tenant`` + :class:`CatalogItemsService`; ``when`` is cosmetics only. Item ids are
short UUID hexes (callback_data <= 64 bytes). Media bytes are uploaded immediately on
capture (never stored in FSM); an album is buffered process-locally for a short window
and uploaded as ONE unit (``media_group``/``mixed``); late album parts are dropped
(media hygiene, precedent 11490ae). The card shows a media preview fetched from
StorageService (mailings preview pattern); the preview message id lives in dialog_data.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress
from io import BytesIO
from operator import itemgetter
from typing import Any, cast
from uuid import UUID

import structlog
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ContentType,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.api.exceptions import UnknownIntent
from aiogram_dialog.widgets.input import MessageInput, TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Column, Row, Select, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _
from app.modules.catalog.presentation.tg_master.states import ItemsSG
from app.modules.catalog.service_items import MEDIA_MAX_BYTES, CatalogItemsService
from app.modules.iam.presentation.tg_master.common import load_tenant, parse_uuid, snapshot_of
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.domain.storage import StorageError, StorageService
from app.shared_kernel.presentation.pager import PagerScrollingGroup
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    compose,
    compose_heading,
    error_text,
    mutate,
    nav_texts,
    notice_and_alert,
    resolve,
    set_notice,
    short,
)
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    bot_of,
    list_handler,
    nav_menu_row,
    nav_texts_getter,
    nav_wizard_texts,
    register_reset_cleanup,
    wizard_back_button,
    wizard_nav_row,
)

_log = structlog.get_logger(__name__)

PAGE_HEIGHT = 8
ALBUM_DELAY_SECONDS = 1.0
#: Process-local album buffers: (chat_id, media_group_id) -> parts + upload context.
_ALBUMS: dict[tuple[int, str], dict[str, Any]] = {}
#: Groups already flushed: late parts are dropped (hygiene), not uploaded as new units.
#: FIFO-bounded (oldest evicted first) so a very late part of an evicted group could start
#: a new unit - accepted trade-off, documented; a full clear() would reopen ALL groups.
_ALBUM_CLOSED: dict[tuple[int, str], None] = {}
_ALBUM_TTL_SECONDS = 60.0
#: Per-chat preview registry: survives a RESET_STACK (/start) which wipes dialog_data
#: without calling Dialog.on_close. The CommandStart handler calls cleanup_chat_previews.
_PREVIEWS: dict[int, list[int]] = {}


def _tenant(manager: DialogManager) -> UUID:
    data = manager.start_data
    parsed = parse_uuid(data.get("tenant_id") if isinstance(data, dict) else None)
    if parsed is None:
        raise DomainError("Tenant not found", code="tenant_not_found")
    return parsed


def _product_id(manager: DialogManager) -> UUID:
    data = manager.start_data
    parsed = parse_uuid(data.get("product_id") if isinstance(data, dict) else None)
    if parsed is None:
        raise DomainError("Product not found", code="product_not_found")
    return parsed


async def _service(manager: DialogManager) -> CatalogItemsService:
    if await load_tenant(manager, _tenant(manager)) is None:
        raise DomainError("Tenant not found", code="tenant_not_found")
    return await resolve(manager, CatalogItemsService)


def _need_id(manager: DialogManager, key: str) -> UUID:
    parsed = parse_uuid(manager.dialog_data.get(key))
    if parsed is None:
        raise DomainError("Entity not found", code="entity_not_found")
    return parsed


def _item_uuid(item: str | None, callback: CallbackQuery) -> UUID:
    raw = item or (callback.data or "").rsplit(":", 1)[-1]
    parsed = parse_uuid(raw)
    if parsed is None:
        raise DomainError("Entity not found", code="entity_not_found")
    return parsed


def _denied(manager: DialogManager, **extra: Any) -> dict[str, Any]:
    return {
        "text": compose(manager, _("Нет доступа.")),
        "items": [],
        "can_edit": False,
        "can_add": False,
        "btn_add": _("➕ Загрузить"),
        "btn_approve": _("Одобрить"),
        "btn_reject": _("Отклонить"),
        "btn_fixed": _("📌 Закрепить: вкл/выкл"),
        "btn_archive": _("В архив"),
        "btn_description": _("Описание"),
        **nav_texts(),
        **extra,
    }


def _list_widget(widget_id: str, on_click: Any) -> PagerScrollingGroup:
    return PagerScrollingGroup(
        Select(
            Format("{item[1]}"),
            id=widget_id,
            item_id_getter=itemgetter(0),
            items="items",
            on_click=on_click,
        ),
        id=f"{widget_id}_pg",
        width=1,
        height=PAGE_HEIGHT,
        hide_on_single_page=True,
    )


def _label(item: Any) -> str:
    flags = f"{'📌' if item.is_fixed else ''}{'✅' if item.is_published else '🕓'}"
    desc = short(item.description or "", 30)
    return f"{flags} [{item.media_type}/{item.status}] {desc}".strip()


# --- items list ----------------------------------------------------------------------------


async def list_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        page = await service.list_items(actor_id(manager), _tenant(manager), _product_id(manager))
    except DomainError:
        return _denied(manager, can_add=False)
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    return {
        "text": compose_heading(
            manager, _("Единицы товара"), *extra, *(() if page.rows else (_("Единиц пока нет."),))
        ),
        "items": [(i.id.hex, _label(i)) for i in page.rows],
        "can_add": True,
        "btn_add": _("➕ Загрузить"),
        **nav_texts(),
    }


async def on_item_click(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        service = await _service(manager)
        found = await service.get_item(
            actor_id(manager), _tenant(manager), _item_uuid(item, callback)
        )
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    manager.dialog_data["item_id"] = found.id.hex
    manager.dialog_data.pop("from_pending", None)
    await _send_preview(manager, found)
    await manager.switch_to(ItemsSG.card)


# --- upload --------------------------------------------------------------------------------


async def upload_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    return {
        "text": compose(
            dialog_manager, _("Отправьте фото или видео единицы (альбом — одной группой)")
        ),
        **nav_texts(),
        **nav_wizard_texts(),
    }


def _album_append(key: tuple[int, str], part: tuple[bytes, str]) -> dict[str, Any] | None:
    """Buffer one album part; ``None`` when the group was already flushed (hygiene).

    Stale buffers (older than the TTL) are evicted with their timers. Parts arriving
    more than ``ALBUM_DELAY_SECONDS`` apart are flushed as separate units by design
    (Telegram albums arrive within ~1s); the flush logs the part count.
    """
    now = time.monotonic()
    for stale_key in [k for k, e in _ALBUMS.items() if now - e.get("ts", now) > _ALBUM_TTL_SECONDS]:
        stale = _ALBUMS.pop(stale_key)
        if stale.get("task") is not None:
            stale["task"].cancel()
    if key in _ALBUM_CLOSED:
        return None
    entry = _ALBUMS.setdefault(key, {"files": [], "task": None, "ts": now})
    entry["ts"] = now
    entry["files"].append(part)
    return entry


async def _flush_album(key: tuple[int, str]) -> None:
    await asyncio.sleep(ALBUM_DELAY_SECONDS)
    entry = _ALBUMS.pop(key, None)
    while len(_ALBUM_CLOSED) > 1000:
        _ALBUM_CLOSED.pop(next(iter(_ALBUM_CLOSED)))
    _ALBUM_CLOSED[key] = None
    if entry is None:
        return
    manager = entry["manager"]
    actor, tenant_id, product_id = entry["ctx"]
    _log.info("catalog_album_flush", parts=len(entry["files"]))
    try:
        outcome = await mutate(
            manager,
            CatalogItemsService,
            lambda s: s.upload_item(actor, tenant_id, product_id, files=entry["files"]),
        )
        if outcome.ok:
            await manager.switch_to(ItemsSG.list)
    except UnknownIntent:
        # The dialog was closed/reset while the album was buffering: the upload may
        # have committed, but there is no window to switch - do not crash the task.
        _log.warning("catalog_album_flush_stale_context")


async def on_media(message: Message, widget: Any, manager: DialogManager) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        product_id = _product_id(manager)
        await _service(manager)
    except DomainError as error:
        set_notice(manager, error_text(error.code))
        return
    if message.photo:
        kind, file_id, size = "photo", message.photo[-1].file_id, message.photo[-1].file_size
    elif message.video:
        kind, file_id, size = "video", message.video.file_id, message.video.file_size
    else:
        set_notice(manager, _("Нужно фото или видео."))
        return
    if size is not None and size > MEDIA_MAX_BYTES:
        set_notice(manager, _("Файл слишком большой (до 10 МБ)."))
        return
    bot = manager.middleware_data["bot"]
    buffer = BytesIO()
    try:
        await bot.download(file_id, destination=buffer)
    except TelegramAPIError as error:
        _log.warning(
            "catalog_item_download_failed",
            error_type=type(error).__name__,
            actor=actor,
            tenant_id=str(tenant_id),
        )
        set_notice(manager, _("Не удалось скачать файл из Telegram. Повторите ввод."))
        return
    data = buffer.getvalue()
    if len(data) > MEDIA_MAX_BYTES:
        set_notice(manager, _("Файл слишком большой (до 10 МБ)."))
        return
    with suppress(TelegramAPIError):
        await message.delete()
    if message.media_group_id:
        chat_id = int(manager.middleware_data["event_chat"].id)
        key = (chat_id, message.media_group_id)
        entry = _album_append(key, (data, kind))
        if entry is None:  # late album part after the flush: drop it (hygiene)
            return
        entry["ctx"] = (actor, tenant_id, product_id)
        entry["manager"] = manager
        if entry["task"] is not None:
            entry["task"].cancel()
        entry["task"] = asyncio.create_task(_flush_album(key))
        return
    outcome = await mutate(
        manager,
        CatalogItemsService,
        lambda s: s.upload_item(actor, tenant_id, product_id, files=[(data, kind)]),
    )
    if outcome.ok:
        await manager.switch_to(ItemsSG.list)


# --- media preview (mailings pattern: storage.get -> BufferedInputFile) --------------------


async def _delete_preview(manager: DialogManager) -> None:
    ids = manager.dialog_data.get("preview_ids") or []
    if not ids:
        return
    bot = bot_of(manager)
    if bot is None:
        _log.warning("catalog_preview_delete_skipped_no_bot", preview_ids=list(ids))
        return  # no pop: the ids stay in dialog_data, the next cleanup retries
    chat = manager.middleware_data.get("event_chat")
    if chat is None:
        _log.warning("catalog_preview_delete_skipped_no_chat", preview_ids=list(ids))
        return  # no pop: the ids stay in dialog_data, the next cleanup retries
    chat_id = int(chat.id)
    manager.dialog_data.pop("preview_ids", None)
    _PREVIEWS.pop(chat_id, None)
    for message_id in ids:
        with suppress(TelegramAPIError):
            await bot.delete_message(chat_id, message_id)


async def cleanup_chat_previews(bot: Any, chat_id: int) -> None:
    """Delete the chat's item-preview messages (called on /start before RESET_STACK).

    Independent of dialog_data: an external stack reset does not run Dialog.on_close.
    """
    ids = _PREVIEWS.pop(chat_id, [])
    for message_id in ids:
        try:
            await bot.delete_message(chat_id, message_id)
        except Exception as error:  # noqa: BLE001 - best-effort, must not break /start
            _log.warning(
                "catalog_preview_cleanup_failed",
                chat_id=chat_id,
                error_type=type(error).__name__,
            )


async def _reset_item_previews(manager: DialogManager) -> None:
    """Registry adapter: drop the chat's item previews and cancel its album buffers
    on /start (single reset hook; RESET_STACK skips Dialog.on_close)."""
    bot = bot_of(manager)
    chat = manager.middleware_data.get("event_chat")
    if bot is None or chat is None:
        _log.warning(
            "catalog_preview_cleanup_skipped_no_bot"
            if bot is None
            else "catalog_preview_cleanup_skipped_no_chat",
            chat_id=getattr(chat, "id", None),
            reason="no_bot" if bot is None else "no_chat",
        )
        return  # the registry keeps the ids: the next /start retries
    chat_id = int(chat.id)
    await cleanup_chat_previews(bot, chat_id)
    for key in [k for k in _ALBUMS if k[0] == chat_id]:
        entry = _ALBUMS.pop(key)
        if entry.get("task") is not None:
            entry["task"].cancel()


register_reset_cleanup(_reset_item_previews)


async def _send_preview(manager: DialogManager, item: Any) -> None:
    await _delete_preview(manager)
    refs = item.media.get("files", []) if isinstance(item.media, dict) else []
    if not refs:
        return
    bot = manager.middleware_data["bot"]
    chat_id = int(manager.middleware_data["event_chat"].id)
    storage = await resolve(manager, cast(Any, StorageService))
    if storage is None:
        return
    try:
        sent_ids: list[int] = []
        if len(refs) > 1:
            media: list[Any] = []
            for ref in refs[:10]:
                data = await storage.get(ref["key"])
                filename = ref["key"].rsplit("/", 1)[-1]
                buffered = BufferedInputFile(data, filename=filename)
                cls = InputMediaPhoto if ref["kind"] == "photo" else InputMediaVideo
                media.append(cls(media=buffered))
            sent = await bot.send_media_group(chat_id, media)
            sent_ids = [m.message_id for m in sent]
        else:
            ref = refs[0]
            data = await storage.get(ref["key"])
            filename = ref["key"].rsplit("/", 1)[-1]
            method = "send_photo" if ref["kind"] == "photo" else "send_video"
            sent_one = await getattr(bot, method)(
                chat_id, BufferedInputFile(data, filename=filename)
            )
            sent_ids = [sent_one.message_id]
        manager.dialog_data["preview_ids"] = sent_ids
        while len(_PREVIEWS) > 1000:
            _PREVIEWS.pop(next(iter(_PREVIEWS)))
        _PREVIEWS[chat_id] = sent_ids
    except StorageError as error:
        _log.warning("catalog_item_preview_storage_failed", error_type=type(error).__name__)
        set_notice(manager, _("Превью недоступно."))
    except TelegramAPIError as error:
        _log.warning("catalog_item_preview_failed", error_type=type(error).__name__)


# --- approval queue ------------------------------------------------------------------------


async def pending_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        page = await service.list_pending(actor_id(manager), _tenant(manager))
    except DomainError:
        return _denied(manager)
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    return {
        "text": compose_heading(
            manager,
            _("Очередь одобрения"),
            *extra,
            *(() if page.rows else (_("Очередь пуста."),)),
        ),
        "items": [(i.id.hex, _label(i)) for i in page.rows],
        **nav_texts(),
    }


async def on_pending_click(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    try:
        service = await _service(manager)
        found = await service.get_item(
            actor_id(manager), _tenant(manager), _item_uuid(item, callback)
        )
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    manager.dialog_data["item_id"] = found.id.hex
    manager.dialog_data["from_pending"] = True
    await _send_preview(manager, found)
    await manager.switch_to(ItemsSG.card)


# --- item card -----------------------------------------------------------------------------


async def card_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        tenant_id = _tenant(manager)
        item = await service.get_item(actor_id(manager), tenant_id, _need_id(manager, "item_id"))
    except DomainError:
        return _denied(manager, can_edit=False)
    lines = [
        _("Тип: {t} / статус: {s}").format(t=item.media_type, s=item.status),
        _("Опубликована: {f}").format(f=_("да") if item.is_published else _("нет")),
        _("Закреплена: {f}").format(f=_("да") if item.is_fixed else _("нет")),
    ]
    if item.description:
        lines.append(_("Описание: {d}").format(d=short(item.description, 200)))
    may_edit = snapshot_of(manager).decide("stock.manage", tenant_id).allowed
    return {
        "text": compose_heading(manager, _("Единица товара"), *lines),
        "can_edit": item.status != "SOLD" and may_edit,
        "btn_approve": _("Одобрить"),
        "btn_reject": _("Отклонить"),
        "btn_fixed": _("📌 Закрепить: вкл/выкл"),
        "btn_archive": _("В архив"),
        "btn_description": _("Описание"),
        **nav_texts(),
    }


def _card_action(method: str, **kw: Any) -> Any:
    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        try:
            actor = actor_id(manager)
            tenant_id = _tenant(manager)
            item_id = _need_id(manager, "item_id")
        except DomainError as error:
            await notice_and_alert(manager, error_text(error.code))
            return
        await mutate(
            manager,
            CatalogItemsService,
            lambda s: getattr(s, method)(actor, tenant_id, item_id, **kw),
        )

    return handler


async def on_approve(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        item_id = _need_id(manager, "item_id")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    outcome = await mutate(
        manager, CatalogItemsService, lambda s: s.approve_item(actor, tenant_id, item_id)
    )
    if outcome.ok and manager.dialog_data.pop("from_pending", False):
        await _delete_preview(manager)
        await manager.switch_to(ItemsSG.pending)


async def on_reject(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        item_id = _need_id(manager, "item_id")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    outcome = await mutate(
        manager, CatalogItemsService, lambda s: s.reject_item(actor, tenant_id, item_id)
    )
    if outcome.ok:
        back = ItemsSG.pending if manager.dialog_data.pop("from_pending", False) else ItemsSG.list
        await _delete_preview(manager)
        await manager.switch_to(back)


async def on_fixed(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        item_id = _need_id(manager, "item_id")
        service = await _service(manager)
        item = await service.get_item(actor, tenant_id, item_id)
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    await mutate(
        manager,
        CatalogItemsService,
        lambda s: s.set_item_fixed(actor, tenant_id, item_id, flag=not item.is_fixed),
    )


async def on_archive(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await _card_action("archive_item")(callback, button, manager)


async def on_card_back(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await _delete_preview(manager)
    back = ItemsSG.pending if manager.dialog_data.pop("from_pending", False) else ItemsSG.list
    await manager.switch_to(back)


async def description_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    return {"text": compose(dialog_manager, _("Введите описание («-» — очистить)")), **nav_texts()}


async def on_description(message: Message, widget: Any, manager: DialogManager, data: str) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        item_id = _need_id(manager, "item_id")
    except DomainError as error:
        set_notice(manager, error_text(error.code))
        return
    text = None if data.strip() == "-" else data
    outcome = await mutate(
        manager,
        CatalogItemsService,
        lambda s: s.update_item_description(actor, tenant_id, item_id, description=text),
    )
    if outcome.ok:
        await manager.switch_to(ItemsSG.card)


async def _name_error(message: Message, widget: Any, manager: DialogManager, error: Any) -> None:
    set_notice(manager, _("Некорректное значение, попробуйте ещё раз."))


async def _drop_preview_and_timers(manager: DialogManager) -> None:
    """Single cleanup effect (W5 п.13а): drop the preview message and cancel album
    timers bound to this manager so no background switch hits a closed context.
    Shared by TWO paths (back/cancel, upload-nav); the reset path is a separate
    chat-scoped variant (RESET_STACK: the manager is already new)."""
    with suppress(TelegramAPIError):
        await _delete_preview(manager)
    for key in [k for k, e in _ALBUMS.items() if e.get("manager") is manager]:
        entry = _ALBUMS.pop(key)
        if entry.get("task") is not None:
            entry["task"].cancel()


async def _on_close(event: Any, manager: DialogManager) -> None:
    """Dialog end (back/cancel): thin wrapper over :func:`_drop_preview_and_timers`.
    A /start RESET_STACK skips this hook — the reset registry handles that case."""
    await _drop_preview_and_timers(manager)


async def _cleanup_upload(manager: DialogManager) -> None:
    """«Назад»/«В меню» of the upload window: thin wrapper over
    :func:`_drop_preview_and_timers` (media is uploaded immediately, so there is
    no name draft to clear)."""
    await _drop_preview_and_timers(manager)


def items_dialog() -> Dialog:
    return Dialog(
        Window(
            Format("{text}"),
            _list_widget("it_item", on_item_click),
            Row(
                SwitchTo(Format("{btn_add}"), id="it_add", state=ItemsSG.upload, when="can_add"),
            ),
            nav_menu_row(Cancel(Format("{btn_back}"), id="it_back")),
            state=ItemsSG.list,
            parse_mode=ParseMode.HTML,
            getter=list_getter,
        ),
        Window(
            Format("{text}"),
            # BF1: any content type, so text/stickers/documents get the "Нужно фото или
            # видео." notice instead of being ignored by the window (the album buffer is
            # untouched: ``on_media`` returns before ``_album_append``).
            MessageInput(on_media, content_types=[ContentType.ANY]),
            wizard_nav_row(
                wizard_back_button(list_handler(ItemsSG.list, _cleanup_upload)),
                list_state=ItemsSG.list,
                cleanup=_cleanup_upload,
                show_list=False,
            ),
            state=ItemsSG.upload,
            getter=upload_getter,
        ),
        Window(
            Format("{text}"),
            _list_widget("pend_item", on_pending_click),
            nav_menu_row(Cancel(Format("{btn_back}"), id="pend_back")),
            state=ItemsSG.pending,
            parse_mode=ParseMode.HTML,
            getter=pending_getter,
        ),
        Window(
            Format("{text}"),
            Column(
                Button(
                    Format("{btn_approve}"), id="it_approve", on_click=on_approve, when="can_edit"
                ),
                Button(Format("{btn_reject}"), id="it_reject", on_click=on_reject, when="can_edit"),
                Button(Format("{btn_fixed}"), id="it_fixed", on_click=on_fixed, when="can_edit"),
                Button(
                    Format("{btn_archive}"), id="it_archive", on_click=on_archive, when="can_edit"
                ),
                SwitchTo(
                    Format("{btn_description}"),
                    id="it_desc",
                    state=ItemsSG.description,
                    when="can_edit",
                ),
            ),
            nav_menu_row(Button(Format("{btn_back}"), id="card_back", on_click=on_card_back)),
            state=ItemsSG.card,
            parse_mode=ParseMode.HTML,
            getter=card_getter,
        ),
        Window(
            Format("{text}"),
            TextInput(
                id="it_desc_input",
                type_factory=str,
                on_success=on_description,
                on_error=_name_error,
            ),
            nav_menu_row(SwitchTo(Format("{btn_back}"), id="desc_back", state=ItemsSG.card)),
            state=ItemsSG.description,
            getter=description_getter,
        ),
        getter=nav_texts_getter,
        on_close=_on_close,
    )
