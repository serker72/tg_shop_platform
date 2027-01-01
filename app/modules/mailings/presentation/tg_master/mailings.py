"""Tenant-scoped mailing constructor, preview, launch, history and reports (task 13b).

Preview is a separate message sent as the shop bot would deliver it (link buttons are
URLs, stub types carry a compact ``preview_btn:{type}:{target}`` callback answered with
``show_alert=True``). The action window under it is rendered with
``ShowMode.DELETE_AND_SEND``; the preview ``message_id`` lives in ``dialog_data`` and is
deleted on exit / launch / editing (also on dialog close). Every getter/handler checks
``mailings.manage`` and the tenant scope on the server through the service.
"""

from __future__ import annotations

import re
import time
from collections import OrderedDict
from html import escape
from typing import Any, Final, cast
from uuid import UUID, uuid4

import structlog
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ContentType,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram_dialog import Dialog, DialogManager, Window
from aiogram_dialog.api.entities import ShowMode
from aiogram_dialog.widgets.input import MessageInput, TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, ListGroup, Row, SwitchTo
from aiogram_dialog.widgets.text import Format, Multi
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.i18n import gettext as _
from app.modules.iam.presentation.tg_master.common import load_tenant
from app.modules.mailings.models import (
    BUTTON_TYPE_LINK,
    MAILING_STATUS_COMPLETED,
    MAILING_STATUS_DRAFT,
    MAILING_STATUS_FAILED,
    MAILING_STATUS_QUEUED,
    MAILING_STATUS_RUNNING,
)
from app.modules.mailings.presentation.tg_master.states import MailingButtonsSG, MailingsSG
from app.modules.mailings.service import (
    MEDIA_MAX_BYTES,
    PHOTO_MAX_BYTES,
    MailingService,
    dropped_button_count,
    resolve_catalog_button_name,
)
from app.shared_kernel.domain.exceptions import DomainError, EntityNotFoundError, StorageError
from app.shared_kernel.domain.storage import StorageService
from app.shared_kernel.presentation.pager import pager_row, pager_state
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    answer_alert,
    compose,
    compose_heading,
    notice_and_alert,
    resolve,
    set_notice,
)
from app.shared_kernel.presentation.tg_master.shop_heading import make_shop_heading_getter
from app.shared_kernel.presentation.tg_master.wizard_nav import (
    bot_of,
    confirm_row,
    nav_menu_row,
    nav_wizard_texts,
    register_reset_cleanup,
    wizard_back_button,
    wizard_nav_row,
)

PAGE_SIZE = 8
_LIST_MODE_KEY: Final = "list_mode"
_CREATE_FROM_KEY: Final = "create_from"
_DRAFT_STATUSES: Final = (MAILING_STATUS_DRAFT,)
_HISTORY_STATUSES: Final = (
    MAILING_STATUS_QUEUED,
    MAILING_STATUS_RUNNING,
    MAILING_STATUS_COMPLETED,
    MAILING_STATUS_FAILED,
)


def _list_statuses(manager: DialogManager) -> tuple[str, ...] | None:
    mode = manager.dialog_data.get(_LIST_MODE_KEY)
    if mode in {"templates", "send_template"}:
        return _DRAFT_STATUSES
    if mode == "history":
        return _HISTORY_STATUSES
    return None


def _list_heading(manager: DialogManager) -> str:
    mode = manager.dialog_data.get(_LIST_MODE_KEY)
    if mode == "send_template":
        return _("Выберите шаблон")
    if mode == "templates":
        return _("Шаблоны рассылок")
    if mode == "history":
        return _("История рассылок")
    return _("Рассылки")


async def _fetch_list_page(
    service: MailingService,
    actor: int,
    tenant_id: UUID,
    *,
    limit: int,
    offset: int,
    statuses: tuple[str, ...] | None,
) -> tuple[list[Any], int]:
    if statuses is None:
        return await service.list_mailings(actor, tenant_id, limit=limit, offset=offset)
    return await service.list_mailings(
        actor, tenant_id, limit=limit, offset=offset, statuses=statuses
    )


async def menu_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    can_mutate = False
    can_open = False
    try:
        service = await _service(dialog_manager)
        await service.list_mailings(
            actor_id(dialog_manager), _tenant(dialog_manager), limit=1, offset=0
        )
        can_mutate = True
        can_open = True
        text = compose_heading(dialog_manager, _("Рассылки"))
    except DomainError as error:
        text = escape(compose(dialog_manager, _error(error)))
    return {
        **nav_wizard_texts(),
        "text": text,
        "can_mutate": can_mutate,
        "can_open": can_open,
        "btn_buttons": _("🔘 Кнопки"),
        "btn_templates": _("📄 Шаблоны"),
        "btn_history": _("📜 История"),
        "btn_send": _("📤 Отправить"),
        "back_root": _("⬅️ Назад"),
    }


async def send_menu_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    return {
        **nav_wizard_texts(),
        "text": compose_heading(dialog_manager, _("Отправить рассылку")),
        "btn_from_template": _("📄 Из шаблона"),
        "btn_new_text": _("✏️ Новый текст"),
        "back": _("⬅️ Назад"),
    }


async def open_buttons(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    try:
        tenant_id = _tenant(manager)
    except DomainError as error:
        await answer_alert(manager, _error(error))
        return
    await manager.start(MailingButtonsSG.list, data={START_DATA_TENANT_KEY: str(tenant_id)})


def _open_list_mode(mode: str) -> Any:
    async def handler(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
        manager.dialog_data[_LIST_MODE_KEY] = mode
        manager.dialog_data["page"] = 0
        await manager.switch_to(MailingsSG.list)

    return handler


async def open_send_menu(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await manager.switch_to(MailingsSG.send_menu)


async def enter_create_from_send_menu(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    await _enter_create(manager, origin="send_menu")


async def list_back(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    target = (
        MailingsSG.send_menu
        if manager.dialog_data.get(_LIST_MODE_KEY) == "send_template"
        else MailingsSG.menu
    )
    await manager.switch_to(target)


#: start_data key carrying the shop tenant id into the mailing dialogs (W5-fix A3:
#: single source for both readers here/buttons.py and the integration harness).
START_DATA_TENANT_KEY: Final = "tenant_id"
#: Round 5 (review): cap the shown current text so the prompt (+notice) stays ≤4096 chars.
TEXT_PREVIEW_LIMIT = 3500
#: R5-a: Bot API getFile limit is 20 MB; pre-check before download (service keeps 50 MB).
UI_MEDIA_MAX_BYTES = 20 * 1024 * 1024
STATUS_ICONS = {"DRAFT": "📝", "QUEUED": "🕓", "RUNNING": "🚀", "COMPLETED": "✅", "FAILED": "🔴"}
#: Draft media bytes of the current process (Master Bot is one process); the token lives
#: in dialog_data, the bytes never enter Redis FSM. LRU-capped, popped on save/close (F7).
_MEDIA_CACHE: OrderedDict[str, tuple[str, str, bytes, float]] = OrderedDict()
_MEDIA_CACHE_CAP = 64
#: F7: drop abandoned draft media after this many seconds (worst-case memory bound).
_MEDIA_CACHE_TTL = 3600.0
_log = structlog.get_logger(__name__)
#: Per-chat preview message ids OUTSIDE dialog_data: /start (RESET_STACK) skips on_close,
#: so the menu reset hook deletes them by chat id (popped on delete/reset; idempotent).
_PREVIEW_IDS: dict[int, list[int]] = {}
_PREVIEW_IDS_CAP = 64


def _track_preview(chat_id: int, message_id: int) -> None:
    """Register a preview id; FIFO-cap ids per chat (20, userbot pattern) and the number
    of chats (pattern of _MEDIA_CACHE)."""
    ids = _PREVIEW_IDS.setdefault(chat_id, [])
    ids.append(message_id)
    del ids[:-20]
    while len(_PREVIEW_IDS) > _PREVIEW_IDS_CAP:
        _PREVIEW_IDS.pop(next(iter(_PREVIEW_IDS)))


def _untrack_preview(chat_id: int, message_id: int) -> None:
    ids = _PREVIEW_IDS.get(chat_id)
    if not ids:
        return
    if message_id in ids:
        ids.remove(message_id)
    if not ids:
        _PREVIEW_IDS.pop(chat_id, None)


def _media_cache_get(token: str | None) -> tuple[str, str, bytes, float] | None:
    if not token:
        return None
    entry = _MEDIA_CACHE.get(token)
    if entry is None:
        return None
    if entry[3] <= time.monotonic():
        _MEDIA_CACHE.pop(token, None)
        return None
    return entry


def _media_cache_put(token: str, media_type: str, filename: str, data: bytes) -> None:
    now = time.monotonic()
    for stale in [k for k, v in _MEDIA_CACHE.items() if v[3] <= now]:
        _MEDIA_CACHE.pop(stale, None)
    _MEDIA_CACHE[token] = (media_type, filename, data, now + _MEDIA_CACHE_TTL)
    _MEDIA_CACHE.move_to_end(token)
    while len(_MEDIA_CACHE) > _MEDIA_CACHE_CAP:
        _MEDIA_CACHE.popitem(last=False)


def _uuid(value: object) -> UUID:
    try:
        return UUID(str(value))
    except ValueError:
        raise EntityNotFoundError("Not found", code="mailing_not_found") from None


def _tenant(manager: DialogManager) -> UUID:
    data = manager.start_data
    return _uuid(data.get(START_DATA_TENANT_KEY) if isinstance(data, dict) else None)


async def _service(manager: DialogManager) -> MailingService:
    if await load_tenant(manager, _tenant(manager)) is None:
        raise EntityNotFoundError("Tenant not found", code="tenant_not_found")
    return await resolve(manager, MailingService)


def _error(error: DomainError) -> str:
    return {
        "mailing_not_found": _("Рассылка не найдена."),
        "mailing_not_draft": _("Рассылка уже запущена, редактирование недоступно."),
        "bot_not_found": _("Бот не найден."),
        "mailing_button_not_found": _("Кнопка не найдена."),
        "invalid_mailing_text": _("Текст рассылки пуст."),
        "invalid_media": _("Нужно фото, видео, GIF или файл."),
        "media_lost": _("Медиа потеряно, загрузите снова."),
        "invalid_media_type": _("Неизвестный тип медиа."),
        "invalid_button_target": _("Кнопка ведёт на несуществующий объект каталога."),
        "invalid_button_url": _("URL кнопки недействителен — замените URL кнопки."),
        "invalid_button_label": _("Название кнопки пустое или слишком длинное."),
        "invalid_button_type": _("Неизвестный тип кнопки."),
        "media_too_large": _("Файл слишком большой (фото до 10 МБ, остальное до 50 МБ)."),
        "tenant_not_found": _("Магазин не найден."),
        "tenant_inactive": _("Магазин доступен только для просмотра."),
        "transactional_outbox_required": _("Очередь недоступна, попробуйте позже."),
        "permission_denied": _("Нет доступа."),
    }.get(error.code if error.code is not None else "", _("Операция недоступна."))


def _bot(manager: DialogManager) -> Any:
    """Bot across harnesses (real manager: ``middleware_data["bot"]``) - see :func:`bot_of`."""
    return bot_of(manager)


def _chat_id(manager: DialogManager) -> int:
    return int(manager.middleware_data["event_chat"].id)


async def _delete_preview(manager: DialogManager) -> None:
    message_id = manager.dialog_data.get("preview_message_id")
    if message_id is None:
        return
    bot = _bot(manager)
    if bot is None:
        _log.warning("mailing_preview_delete_skipped_no_bot", message_id=message_id)
        return  # no pop: the id stays in dialog_data + the registry for the next cleanup
    chat_id = _chat_id(manager)  # before the pop: a missing event_chat must not lose the id
    manager.dialog_data.pop("preview_message_id", None)
    try:
        await bot.delete_message(chat_id, message_id)
    except TelegramAPIError:
        _log.warning("mailing_preview_delete_failed", message_id=message_id)
        return  # keep the id in the registry: the /start reset hook retries it
    _untrack_preview(chat_id, message_id)


def _drop_media(manager: DialogManager) -> None:
    token = manager.dialog_data.pop("media_token", None)
    if token is not None:
        _MEDIA_CACHE.pop(token, None)


async def _cleanup_wizard(manager: DialogManager) -> None:
    """«В список»/«В меню»/first-step «Назад»: drop the draft and the preview. The saved
    DRAFT mailing stays in the database (visible in the list - intentional)."""
    await _delete_preview(manager)
    _drop_media(manager)
    for key in (
        "draft_text",
        "bot_id",
        "button_ids",
        "draft_mailing_id",
        "edit_mailing",
        "media_hygiene",
        _CREATE_FROM_KEY,
    ):
        manager.dialog_data.pop(key, None)


async def cleanup_chat_previews(manager: DialogManager) -> None:
    """/start reset hook: delete this chat's previews regardless of dialog_data.

    F3: a PERMANENT BadRequest (the preview was already deleted by hand / expired:
    «message to delete not found» / «message can't be deleted») drops the id — no eternal
    retry. Transient failures (RetryAfter, network, other BadRequest) keep the id for the
    next /start. aiogram gives no symbolic codes in str(): description matching only.
    """
    chat_id = _chat_id(manager)
    bot = _bot(manager)
    if bot is None:
        _log.warning("mailing_preview_cleanup_skipped_no_bot", chat_id=chat_id)
        return  # the registry keeps the ids: the next /start retries
    remaining: list[int] = []
    for message_id in _PREVIEW_IDS.get(chat_id, []):
        try:
            await bot.delete_message(chat_id, message_id)
        except TelegramBadRequest as error:
            if re.search(
                r"message to delete not found|message can't be deleted",
                str(error),
                re.IGNORECASE,
            ):
                _log.debug("mailing_preview_already_gone", message_id=message_id)
                continue
            _log.warning("mailing_preview_delete_failed", message_id=message_id)
            remaining.append(message_id)
        except TelegramAPIError:
            _log.warning("mailing_preview_delete_failed", message_id=message_id)
            remaining.append(message_id)
    if remaining:
        _PREVIEW_IDS[chat_id] = remaining[-20:]
    else:
        _PREVIEW_IDS.pop(chat_id, None)


register_reset_cleanup(cleanup_chat_previews)


# --- history and report ------------------------------------------------------------------


async def list_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    page = max(0, int(manager.dialog_data.get("page", 0)))
    statuses = _list_statuses(manager)
    try:
        service = await _service(manager)
        items, total = await _fetch_list_page(
            service,
            actor_id(manager),
            _tenant(manager),
            limit=PAGE_SIZE,
            offset=page * PAGE_SIZE,
            statuses=statuses,
        )
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        if page > pages - 1:
            # Concurrent deletes / forged «pages»: clamp BEFORE presenting and re-fetch
            # the real last page, so the window is never an empty «N/N» offset slice.
            page = pages - 1
            items, total = await _fetch_list_page(
                service,
                actor_id(manager),
                _tenant(manager),
                limit=PAGE_SIZE,
                offset=page * PAGE_SIZE,
                statuses=statuses,
            )
            pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
            page = min(page, pages - 1)
    except DomainError as error:
        manager.dialog_data["page"] = 0
        return {
            "text": escape(compose(manager, _error(error))),
            "items": [],
            "can_mutate": False,
            "can_add": False,
            **pager_state(0, 0),
        }
    manager.dialog_data["page"] = page
    manager.dialog_data["pages"] = pages
    mode = manager.dialog_data.get(_LIST_MODE_KEY)
    return {
        "text": compose_heading(
            manager, _list_heading(manager), *(() if items else (_("Рассылок пока нет."),))
        ),
        "items": [
            (
                m.id.hex,
                f"{STATUS_ICONS.get(m.status, '•')} {m.created_at:%d.%m %H:%M} · "
                f"{m.sent_count}/{m.total_recipients}",
            )
            for m in items
        ],
        "can_mutate": True,
        "can_add": mode not in {"history", "send_template"},
        **pager_state(page + 1, pages),
    }


def _change_page(step: int) -> Any:
    async def handler(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
        manager.dialog_data["page"] = max(0, int(manager.dialog_data.get("page", 0)) + step)

    return handler


async def _first_page(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    manager.dialog_data["page"] = 0


async def _last_page(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    # A forged/stale «pages» value is clamped by list_getter on the next render.
    manager.dialog_data["page"] = max(0, int(manager.dialog_data.get("pages", 1)) - 1)


async def choose_mailing(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    try:
        service = await _service(manager)
        mailing = await service.get_mailing(
            actor_id(manager), _uuid(getattr(manager, "item_id", None))
        )
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data["mailing_id"] = mailing.id.hex
    await manager.switch_to(MailingsSG.report)


async def report_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        mailing = await service.get_mailing(
            actor_id(manager), _uuid(manager.dialog_data.get("mailing_id"))
        )
    except DomainError as error:
        return {
            "text": escape(compose(manager, _error(error))),
            "can_launch": False,
            "can_delete": False,
            "can_edit": False,
        }
    # F19 R28: launch-time tombstones (deleted templates) + a live re-validation of the
    # delivered catalog buttons (the same scoped check as at delivery time).
    dropped = dropped_button_count(mailing.buttons_snapshot)
    invalid = (
        await service.count_invalid_buttons(mailing)
        if mailing.status != MAILING_STATUS_DRAFT
        else 0
    )
    return {
        "text": compose_heading(
            manager,
            _("Рассылка {icon} {status}").format(
                icon=STATUS_ICONS.get(mailing.status, "•"), status=mailing.status
            ),
            _("Получателей: {n}").format(n=mailing.total_recipients),
            _("Отправлено: {n}").format(n=mailing.sent_count),
            _("Заблокировано: {n}").format(n=mailing.blocked_count),
            _("Ошибок: {n}").format(n=mailing.failed_count),
            *(
                (_("Пропущено удалённых кнопок: {count}.").format(count=dropped),)
                if dropped
                else ()
            ),
            *(
                (_("Пропущено невалидных кнопок: {count}.").format(count=invalid),)
                if invalid
                else ()
            ),
        ),
        "can_launch": mailing.status == MAILING_STATUS_DRAFT,
        "can_delete": mailing.status == MAILING_STATUS_DRAFT,
        "can_edit": mailing.status == MAILING_STATUS_DRAFT,
    }


async def launch_saved(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    try:
        service = await _service(manager)
        mailing = await service.launch(
            actor_id(manager), _uuid(manager.dialog_data.get("mailing_id"))
        )
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data.pop(_CREATE_FROM_KEY, None)
    manager.dialog_data[_LIST_MODE_KEY] = "history"
    manager.dialog_data["page"] = 0
    await notice_and_alert(manager, _queued_notice(mailing.status), alert=False)
    await manager.switch_to(MailingsSG.list)


async def delete_mailing_request(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    """Server-side DRAFT re-check before the confirmation (``when`` is render-only)."""
    try:
        service = await _service(manager)
        mailing = await service.get_mailing(
            actor_id(manager), _uuid(manager.dialog_data.get("mailing_id"))
        )
        if mailing.status != MAILING_STATUS_DRAFT:
            raise DomainError("Mailing is not a draft", code="mailing_not_draft")
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    await manager.switch_to(MailingsSG.confirm_delete)


async def delete_mailing_confirmed(
    callback: CallbackQuery, button: Button, manager: DialogManager
) -> None:
    try:
        service = await _service(manager)
        await service.delete_mailing(
            actor_id(manager), _uuid(manager.dialog_data.get("mailing_id"))
        )
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data.pop("mailing_id", None)
    # The deleted draft may have been the only item of the last page: start over.
    manager.dialog_data["page"] = 0
    await notice_and_alert(manager, _("Рассылка удалена."), alert=False)
    await manager.switch_to(MailingsSG.list)


def _queued_notice(status: str) -> str:
    return (
        _("Рассылка поставлена в очередь.")
        if status == MAILING_STATUS_QUEUED
        else _("Рассылка уже была запущена.")
    )


# --- creation ------------------------------------------------------------------------------


async def _enter_create(manager: DialogManager, *, origin: str | None = None) -> None:
    for key in (
        "draft_text",
        "bot_id",
        "button_ids",
        "draft_mailing_id",
        "edit_mailing",
        "media_hygiene",
        _CREATE_FROM_KEY,
    ):
        manager.dialog_data.pop(key, None)
    if origin is not None:
        manager.dialog_data[_CREATE_FROM_KEY] = origin
    _drop_media(manager)
    await manager.switch_to(MailingsSG.create_text)


async def enter_create(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await _enter_create(manager)


async def create_back(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Stepwise back of the constructor: media -> text, buttons -> media, bot -> buttons.

    Only leaving the first step (create_text) cancels an edit and clears the markers;
    intermediate steps keep the draft (edit mode uses the same chain).
    """
    prev = {
        MailingsSG.create_media: MailingsSG.create_text,
        MailingsSG.create_buttons: MailingsSG.create_media,
        MailingsSG.create_bot: MailingsSG.create_buttons,
    }.get(manager.current_context().state)
    if prev is None:  # create_text: first step «Назад» = caller screen + draft cleanup
        origin = manager.dialog_data.pop(_CREATE_FROM_KEY, None)
        await _cleanup_wizard(manager)
        await manager.switch_to(MailingsSG.send_menu if origin == "send_menu" else MailingsSG.list)
        return
    await manager.switch_to(prev)


async def text_received(message: Message, widget: Any, manager: DialogManager, value: str) -> None:
    # Round 5: an empty input in edit never wipes the current mailing text.
    if value.strip() or not manager.dialog_data.get("edit_mailing"):
        manager.dialog_data["draft_text"] = value
    await manager.switch_to(MailingsSG.create_media)


async def keep_text(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Round 5: skip the text step in edit; the marker guards forged callbacks."""
    if not manager.dialog_data.get("edit_mailing"):
        await callback.answer()
        return
    await manager.switch_to(MailingsSG.create_media)


class MediaNotAccepted(ValueError):
    """A refused media of a mailing draft (Error-fix of the F6 wave): ``reason`` for the log -
    ``unsupported_kind`` / ``too_large_for_bot_api`` / ``telegram_unavailable`` / ``too_large`` -
    and ``text`` - the localized text shown to the user (a fixed text of
    :func:`_download_media`, never a raw error description)."""

    def __init__(self, reason: str, text: str) -> None:
        super().__init__(text)
        self.reason = reason
        self.text = text


async def _download_media(message: Message) -> tuple[str, str, bytes]:
    if message.photo:
        file_id, media_type, filename = message.photo[-1].file_id, "photo", "photo.jpg"
        file_size = message.photo[-1].file_size
    elif message.video:
        file_id, media_type = message.video.file_id, "video"
        filename = message.video.file_name or "video.mp4"
        file_size = message.video.file_size
    elif message.animation:
        file_id, media_type = message.animation.file_id, "animation"
        filename = message.animation.file_name or "animation.mp4"
        file_size = message.animation.file_size
    elif message.document:
        file_id, media_type = message.document.file_id, "document"
        filename = message.document.file_name or "file"
        file_size = message.document.file_size
    else:
        raise MediaNotAccepted("unsupported_kind", _("Нужно фото, видео, GIF или файл."))
    if file_size and file_size > UI_MEDIA_MAX_BYTES:
        raise MediaNotAccepted(
            "too_large_for_bot_api", _("Файл больше 20 МБ — Bot API не отдаст его. Уменьшите файл.")
        )
    bot = message.bot
    if bot is None:
        raise MediaNotAccepted(
            "telegram_unavailable", _("Telegram недоступен. Попробуйте ещё раз.")
        )
    file = await bot.get_file(file_id)
    if not file.file_path:
        raise MediaNotAccepted(
            "telegram_unavailable", _("Telegram недоступен. Попробуйте ещё раз.")
        )
    stream = await bot.download_file(file.file_path)
    if stream is None:
        raise MediaNotAccepted(
            "telegram_unavailable", _("Telegram недоступен. Попробуйте ещё раз.")
        )
    data = bytes(stream.read())
    limit = PHOTO_MAX_BYTES if media_type == "photo" else MEDIA_MAX_BYTES
    if len(data) > limit:
        raise MediaNotAccepted(
            "too_large", _("Файл слишком большой (фото до 10 МБ, остальное до 50 МБ).")
        )
    return media_type, filename, data


async def media_received(message: Message, widget: MessageInput, manager: DialogManager) -> None:
    try:
        await message.delete()
    except TelegramAPIError as error:
        _log.warning(
            "mailing_media_message_delete_failed",
            step="receive",
            error_type=type(error).__name__,
            detail=str(error),
            actor=actor_id(manager),
            tenant_id=str(_tenant(manager)),
            draft_mailing_id=manager.dialog_data.get("draft_mailing_id"),
        )
        await notice_and_alert(manager, _("Не удалось удалить сообщение. Повторите ввод."))
        return
    try:
        media_type, filename, data = await _download_media(message)
    except MediaNotAccepted as error:  # the reason goes to the log, its fixed text - to the user
        _log.info(
            "mailing_media_rejected",
            reason=error.reason,
            actor=actor_id(manager),
            tenant_id=str(_tenant(manager)),
            draft_mailing_id=manager.dialog_data.get("draft_mailing_id"),
        )
        await notice_and_alert(manager, error.text)
        return
    except ValueError:  # any other refusal of the helper: a fixed text, no error details
        _log.info(
            "mailing_media_rejected",
            reason="unknown_value_error",
            actor=actor_id(manager),
            tenant_id=str(_tenant(manager)),
            draft_mailing_id=manager.dialog_data.get("draft_mailing_id"),
        )
        await notice_and_alert(manager, _("Медиа не принято: фото, видео, GIF или файл до 20 МБ."))
        return
    except TelegramAPIError as error:
        _log.warning(
            "mailing_media_download_failed",
            error_type=type(error).__name__,
            detail=str(error),
            actor=actor_id(manager),
            tenant_id=str(_tenant(manager)),
            draft_mailing_id=manager.dialog_data.get("draft_mailing_id"),
        )
        await notice_and_alert(manager, _("Telegram недоступен. Попробуйте ещё раз."))
        return
    _drop_media(manager)
    token = uuid4().hex
    _media_cache_put(token, media_type, filename, data)
    manager.dialog_data["media_token"] = token
    # Round 6: album items / quick consecutive sends may be delivered after this switch;
    # the buttons step deletes them until the user interacts with it or leaves it.
    manager.dialog_data["media_hygiene"] = True
    await manager.switch_to(MailingsSG.create_buttons)


async def media_hygiene(message: Message, widget: MessageInput, manager: DialogManager) -> None:
    """Round 6: delete media sent while the media step was open but delivered after it
    closed (album items, quick consecutive sends). Best effort, never changes the draft;
    once the user interacts with the buttons step or leaves it, later media is untouched.
    """
    if not manager.dialog_data.get("media_hygiene"):
        return
    try:
        await message.delete()
    except TelegramAPIError as error:
        _log.warning(
            "mailing_media_message_delete_failed",
            step="hygiene",
            error_type=type(error).__name__,
            detail=str(error),
            actor=actor_id(manager),
            tenant_id=str(_tenant(manager)),
            draft_mailing_id=manager.dialog_data.get("draft_mailing_id"),
        )


async def skip_media(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    _drop_media(manager)
    await manager.switch_to(MailingsSG.create_buttons)


async def keep_media(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Round 4: keep the seeded/uploaded media while editing other parts of the draft."""
    await manager.switch_to(MailingsSG.create_buttons)


async def buttons_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        templates = await service.list_buttons(actor_id(manager), _tenant(manager))
    except DomainError as error:
        return {"text": escape(compose(manager, _error(error))), "items": [], "can_next": False}
    selected = set(manager.dialog_data.get("button_ids", []))
    return {
        "text": escape(compose(manager, _("Выберите кнопки рассылки:"))),
        "items": [
            (
                b.id.hex,
                ("✅ " if b.id.hex in selected else "") + f"{b.label} · {b.button_type}",
            )
            for b in templates
        ],
        "can_next": True,
    }


async def toggle_button(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    manager.dialog_data.pop("media_hygiene", None)
    item_id = str(getattr(manager, "item_id", ""))
    selected = list(manager.dialog_data.get("button_ids", []))
    if item_id in selected:
        selected.remove(item_id)
    else:
        selected.append(item_id)
    manager.dialog_data["button_ids"] = selected


async def buttons_next(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    manager.dialog_data.pop("media_hygiene", None)
    await manager.switch_to(MailingsSG.create_bot)


async def bot_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        bots = await service.list_bots(actor_id(manager), _tenant(manager))
    except DomainError as error:
        return {"text": escape(compose(manager, _error(error))), "items": [], "is_edit": False}
    selected = str(manager.dialog_data.get("bot_id", ""))
    return {
        "text": escape(compose(manager, _("Выберите бота-отправителя:"))),
        "items": [
            (
                b.id.hex,
                # Round 5 (approved): mark the seeded current sender in edit.
                ("✅ " if b.id.hex == selected else "")
                + (
                    " ".join(filter(None, (b.name, f"@{b.username}" if b.username else None)))
                    or str(b.telegram_bot_id)
                ),
            )
            for b in bots
        ],
        "is_edit": bool(manager.dialog_data.get("edit_mailing")),
    }


async def _save_draft(manager: DialogManager) -> Any:
    service = await _service(manager)
    token = manager.dialog_data.get("media_token")
    media = _media_cache_get(token)
    if token and media is None:
        raise DomainError("Media lost", code="media_lost")
    kwargs: dict[str, Any] = {
        "text": str(manager.dialog_data.get("draft_text", "")),
        "bot_id": _uuid(manager.dialog_data.get("bot_id")),
        "button_ids": [_uuid(x) for x in manager.dialog_data.get("button_ids", [])],
        "media_type": media[0] if media else "text",
        "media": media[2] if media else None,
        "media_filename": media[1] if media else None,
    }
    draft_id = manager.dialog_data.get("draft_mailing_id")
    if draft_id:
        mailing = await service.update_draft(actor_id(manager), _uuid(draft_id), **kwargs)
    else:
        mailing = await service.create_mailing(actor_id(manager), _tenant(manager), **kwargs)
        manager.dialog_data["draft_mailing_id"] = mailing.id.hex
    _drop_media(manager)  # F7: pop after save; the preview reads bytes from storage
    return mailing


async def _finish_draft(callback: CallbackQuery, manager: DialogManager) -> None:
    try:
        await _save_draft(manager)
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data.pop("edit_mailing", None)
    await _delete_preview(manager)
    await manager.switch_to(MailingsSG.preview, show_mode=ShowMode.DELETE_AND_SEND)


async def choose_bot(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
    manager.dialog_data["bot_id"] = str(getattr(manager, "item_id", ""))
    await _finish_draft(callback, manager)


async def keep_bot(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Round 5 (approved): keep the seeded sender in edit; the marker guards forgeries."""
    if not manager.dialog_data.get("edit_mailing"):
        await callback.answer()
        return
    await _finish_draft(callback, manager)


def _preview_keyboard(snapshot: list[dict[str, Any]]) -> InlineKeyboardMarkup | None:
    rows = []
    for entry in snapshot:
        if entry.get("button_type") == BUTTON_TYPE_LINK:
            rows.append([InlineKeyboardButton(text=entry["label"], url=entry["target_value"])])
            continue
        prefix = f"preview_btn:{entry['button_type']}:"
        budget = 64 - len(prefix.encode())
        target = entry["target_value"].encode()[:budget].decode(errors="ignore")
        rows.append([InlineKeyboardButton(text=entry["label"], callback_data=prefix + target)])
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


async def preview_catalog_button(callback: CallbackQuery, dialog_manager: DialogManager) -> None:
    """task-10 p.3: catalog preview buttons resolve the live target name (tenant-scoped).

    Registered for ``preview_btn:category|subcategory|product:``; the alert shows
    «Кнопка ведёт в <название>» (shop default language). ``contest`` keeps the stub.
    """
    rest = (callback.data or "").removeprefix("preview_btn:")
    button_type, _sep, target = rest.partition(":")
    try:
        tenant_id = _tenant(dialog_manager)
    except EntityNotFoundError:
        await callback.answer(_("Магазин не найден."), show_alert=True)
        return
    session = await resolve(dialog_manager, AsyncSession)
    name = await resolve_catalog_button_name(session, tenant_id, button_type, target)
    if name is None:
        await callback.answer(_("Кнопка недоступна."), show_alert=True)
        return
    await callback.answer(_("Кнопка ведёт в {name}").format(name=name[:150]), show_alert=True)


async def _preview_media(manager: DialogManager, mailing: Any) -> bytes | None:
    token = manager.dialog_data.get("media_token")
    media = _media_cache_get(token)
    if media is not None:
        return media[2]
    if mailing.media_ref:
        storage = await resolve(manager, cast(Any, StorageService))
        data: bytes = await storage.get(mailing.media_ref)
        return data
    return None


async def _send_preview(manager: DialogManager, mailing: Any) -> int | None:
    bot, chat_id = _bot(manager), _chat_id(manager)
    keyboard = _preview_keyboard(mailing.buttons_snapshot)
    try:
        if mailing.media_type == "text":
            sent = await bot.send_message(chat_id, mailing.text, reply_markup=keyboard)
        else:
            data = await _preview_media(manager, mailing)
            filename = (mailing.media_ref or "file").rsplit("/", 1)[-1]
            sent = await getattr(bot, f"send_{mailing.media_type}")(
                chat_id,
                BufferedInputFile(data or b"", filename=filename),
                caption=mailing.text,
                reply_markup=keyboard,
            )
    except TelegramAPIError as error:
        _log.warning(
            "mailing_preview_send_failed",
            mailing_id=str(mailing.id),
            error_type=type(error).__name__,
            detail=str(error),
        )
        # Round 5: aiogram never emits the BUTTON_URL_INVALID token; match the real
        # description ("... button URL 'https://...' is invalid: Wrong HTTP URL").
        if isinstance(error, TelegramBadRequest) and re.search(
            r"button URL\b.*\bis invalid", str(error), re.IGNORECASE
        ):
            set_notice(manager, _("URL кнопки недействителен — замените URL кнопки."))
        else:
            set_notice(manager, _("Telegram недоступен. Попробуйте ещё раз."))
        return None
    except StorageError as error:  # F5: MinIO unavailable must not crash the preview getter
        _log.warning(
            "mailing_preview_storage_failed",
            mailing_id=str(mailing.id),
            error_type=type(error).__name__,
            detail=str(error),
        )
        set_notice(manager, _("Хранилище недоступно. Повторите предпросмотр."))
        return None
    return int(sent.message_id)


async def preview_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    manager = dialog_manager
    try:
        service = await _service(manager)
        mailing = await service.get_mailing(
            actor_id(manager), _uuid(manager.dialog_data.get("draft_mailing_id"))
        )
    except DomainError as error:
        return {
            "text": escape(compose(manager, _error(error))),
            "can_launch": False,
            "can_edit": False,
            "can_retry": True,
        }
    can_edit = mailing.status == MAILING_STATUS_DRAFT
    if not manager.dialog_data.get("preview_message_id"):
        message_id = await _send_preview(manager, mailing)
        if message_id is None:
            return {
                "text": escape(
                    compose(manager, _("Не удалось отправить предпросмотр. Повторите."))
                ),
                "can_launch": False,
                "can_edit": can_edit,
                "can_retry": True,
            }
        manager.dialog_data["preview_message_id"] = message_id
        _track_preview(_chat_id(manager), message_id)
    return {
        "text": escape(compose(manager, _("Предпросмотр отправлен выше. Запустить рассылку?"))),
        "can_launch": True,
        "can_edit": can_edit,
        "can_retry": False,
    }


async def retry_preview(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """F6: explicit way out of a failed preview (no dead end)."""
    await _delete_preview(manager)
    await manager.switch_to(MailingsSG.preview)


async def launch_draft(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    try:
        service = await _service(manager)
        draft_id = _uuid(manager.dialog_data.get("draft_mailing_id"))
        await _delete_preview(manager)
        mailing = await service.launch(actor_id(manager), draft_id)
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data.pop("draft_mailing_id", None)
    manager.dialog_data.pop("edit_mailing", None)
    manager.dialog_data.pop(_CREATE_FROM_KEY, None)
    manager.dialog_data[_LIST_MODE_KEY] = "history"
    manager.dialog_data["page"] = 0
    _drop_media(manager)
    await notice_and_alert(manager, _queued_notice(mailing.status), alert=False)
    await manager.switch_to(MailingsSG.list)


async def _seed_media(manager: DialogManager, mailing: Any) -> None:
    """Wave D (B3): cache the stored draft media so editing text keeps ``media_ref``."""
    if not mailing.media_ref:
        return
    storage = await resolve(manager, cast(Any, StorageService))
    data = await storage.get(mailing.media_ref)
    token = uuid4().hex
    filename = (mailing.media_ref or "file").rsplit("/", 1)[-1]
    _media_cache_put(token, mailing.media_type, filename, data)
    manager.dialog_data["media_token"] = token


async def edit_draft(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """«Редактировать» из preview: медиа сохранённого драфта сидируется из хранилища (B3)."""
    draft_id = manager.dialog_data.get("draft_mailing_id")
    if draft_id and not manager.dialog_data.get("media_token"):
        try:
            service = await _service(manager)
            mailing = await service.get_mailing(actor_id(manager), _uuid(draft_id))
            await _seed_media(manager, mailing)
        except StorageError as error:  # StorageError subclasses DomainError: keep it first
            _log.warning(
                "mailing_edit_media_load_failed",
                mailing_id=draft_id,
                error_type=type(error).__name__,
                detail=str(error),
            )
            await notice_and_alert(manager, _("Хранилище недоступно. Повторите редактирование."))
            return
        except DomainError as error:
            await callback.answer(_error(error), show_alert=True)
            return
    if draft_id:
        manager.dialog_data["edit_mailing"] = True
    await _delete_preview(manager)
    await manager.switch_to(MailingsSG.create_text)


async def edit_saved(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """«Редактировать» из карточки DRAFT (окно report): сидируем черновик из рассылки.

    Медиа скачивается из хранилища в кэш черновика: ``_save_draft`` перезапишет тот же
    ключ (детерминированный ``mailings/{tenant}/{id}/{filename}``), поэтому редактирование
    текста не теряет медиа; «Без медиа» по-прежнему явно очищает его.
    """
    _drop_media(manager)
    try:
        service = await _service(manager)
        mailing = await service.get_mailing(
            actor_id(manager), _uuid(manager.dialog_data.get("mailing_id"))
        )
        if mailing.status != MAILING_STATUS_DRAFT:
            raise DomainError("Mailing is not a draft", code="mailing_not_draft")
        await _seed_media(manager, mailing)
    except StorageError as error:  # wave D (A1): StorageError subclasses DomainError
        _log.warning(
            "mailing_edit_media_load_failed",
            mailing_id=manager.dialog_data.get("mailing_id"),
            error_type=type(error).__name__,
            detail=str(error),
        )
        await notice_and_alert(manager, _("Хранилище недоступно. Повторите редактирование."))
        return
    except DomainError as error:
        await callback.answer(_error(error), show_alert=True)
        return
    manager.dialog_data["draft_mailing_id"] = mailing.id.hex
    manager.dialog_data["draft_text"] = mailing.text
    manager.dialog_data["bot_id"] = mailing.bot_id.hex
    manager.dialog_data["button_ids"] = [
        _uuid(entry["id"]).hex for entry in mailing.buttons_snapshot if entry.get("id")
    ]
    manager.dialog_data["edit_mailing"] = True
    manager.dialog_data.pop(_CREATE_FROM_KEY, None)
    await manager.switch_to(MailingsSG.create_text)


async def exit_preview(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    """Back to the sender step (the only preview entrance is _finish_draft from
    create_bot). Restore the draft like edit_draft: re-seed the media from storage and
    the edit marker, so a repeated forward pass keeps the media and the keep buttons.
    switch_to does not call on_close - the preview message is deleted explicitly."""
    await _delete_preview(manager)
    draft_id = manager.dialog_data.get("draft_mailing_id")
    if draft_id:
        try:
            service = await _service(manager)
            mailing = await service.get_mailing(actor_id(manager), _uuid(draft_id))
            await _seed_media(manager, mailing)
        except StorageError as error:  # StorageError subclasses DomainError: keep it first
            _log.warning(
                "mailing_exit_preview_media_load_failed",
                mailing_id=draft_id,
                error_type=type(error).__name__,
                detail=str(error),
            )
            await notice_and_alert(manager, _("Хранилище недоступно. Повторите редактирование."))
            return
        except DomainError as error:
            await callback.answer(_error(error), show_alert=True)
            return
        manager.dialog_data["edit_mailing"] = True
    await manager.switch_to(MailingsSG.create_bot)


async def _on_close(_result: Any, manager: DialogManager) -> None:
    await _delete_preview(manager)
    _drop_media(manager)


async def prompt_getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, Any]:
    data = dialog_manager.dialog_data
    edit = bool(data.get("edit_mailing"))
    prompt = _("Отправьте текст рассылки:")
    if edit:
        # Round 5: show the current text (plain window); long drafts are truncated so the
        # whole prompt (with a notice) stays under the 4096-char Telegram limit.
        text = str(data.get("draft_text", ""))
        shown = escape(text[:TEXT_PREVIEW_LIMIT])
        if len(text) > TEXT_PREVIEW_LIMIT:
            shown += _("… (показаны первые {n} символов)").format(n=TEXT_PREVIEW_LIMIT)
        prompt = (
            _("Текущий текст:")
            + "\n"
            + shown
            + "\n\n"
            + _("Отправьте новый текст или нажмите «Оставить текущее»:")
        )
    return {
        "notice": escape(compose(dialog_manager, "")),
        "has_media": bool(data.get("media_token")),
        "is_edit": edit,
        "prompt": prompt,
    }


async def labels(**_kwargs: Any) -> dict[str, str]:
    return {
        **nav_wizard_texts(),
        "add": _("➕ Новая рассылка"),
        "back": _("⬅️ Назад"),
        "back_root": _("⬅️ Назад"),
        "media_prompt": _("Отправьте фото/видео/GIF/файл или нажмите «Без медиа»."),
        "skip_media": _("⏭ Без медиа"),
        "keep_media": _("↩️ Оставить медиа"),
        "keep": _("↩️ Оставить"),
        "keep_bot": _("↩️ Оставить бота"),
        "next": _("➡️ Далее"),
        "launch": _("🚀 Запустить"),
        "edit": _("✏️ Редактировать"),
        "retry": _("🔄 Ещё раз"),
        "delete": _("🗑 Удалить"),
        "yes": _("✅ Да, удалить"),
        "delete_prompt": _("Удалить рассылку?"),
    }


_shop_heading_getter = make_shop_heading_getter(
    lambda manager: (
        manager.start_data.get(START_DATA_TENANT_KEY)
        if isinstance(manager.start_data, dict)
        else None
    )
)


def mailings_dialog() -> Dialog:
    back = Format("{back}")
    return Dialog(
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Row(
                Button(
                    Format("{btn_buttons}"),
                    id="ml_m_buttons",
                    on_click=open_buttons,
                    when="can_open",
                ),
                Button(
                    Format("{btn_templates}"),
                    id="ml_m_templates",
                    on_click=_open_list_mode("templates"),
                    when="can_open",
                ),
            ),
            Row(
                Button(
                    Format("{btn_history}"),
                    id="ml_m_history",
                    on_click=_open_list_mode("history"),
                    when="can_open",
                ),
                Button(
                    Format("{btn_send}"),
                    id="ml_m_send",
                    on_click=open_send_menu,
                    when="can_mutate",
                ),
            ),
            nav_menu_row(Cancel(Format("{back_root}"))),
            state=MailingsSG.menu,
            parse_mode=ParseMode.HTML,
            getter=[menu_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Row(
                Button(
                    Format("{btn_from_template}"),
                    id="ml_s_tpl",
                    on_click=_open_list_mode("send_template"),
                ),
                Button(
                    Format("{btn_new_text}"),
                    id="ml_s_new",
                    on_click=enter_create_from_send_menu,
                ),
            ),
            nav_menu_row(SwitchTo(back, id="ml_s_back", state=MailingsSG.menu)),
            state=MailingsSG.send_menu,
            parse_mode=ParseMode.HTML,
            getter=[send_menu_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            ListGroup(
                Button(Format("{item[1]}"), id="ml", on_click=choose_mailing),
                id="pg",
                items="items",
                item_id_getter=lambda x: x[0],
                page_size=0,
            ),
            pager_row(
                on_first=_first_page,
                on_prev=_change_page(-1),
                on_next=_change_page(1),
                on_last=_last_page,
            ),
            Button(Format("{add}"), id="add", on_click=enter_create, when="can_add"),
            nav_menu_row(Button(Format("{back_root}"), id="ml_list_back", on_click=list_back)),
            state=MailingsSG.list,
            parse_mode=ParseMode.HTML,
            getter=[list_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Row(
                Button(
                    Format("{launch}"), id="ml_launch", on_click=launch_saved, when="can_launch"
                ),
                Button(Format("{edit}"), id="ml_edit", on_click=edit_saved, when="can_edit"),
                Button(
                    Format("{delete}"),
                    id="ml_delete",
                    on_click=delete_mailing_request,
                    when="can_delete",
                ),
            ),
            nav_menu_row(SwitchTo(back, id="back", state=MailingsSG.list)),
            state=MailingsSG.report,
            parse_mode=ParseMode.HTML,
            getter=[report_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{notice}{prompt}"), sep=""),
            TextInput(id="ml_text", on_success=text_received),
            Button(Format("{keep}"), id="ml_keep_text", on_click=keep_text, when="is_edit"),
            wizard_nav_row(
                wizard_back_button(create_back, id="back"),
                list_state=MailingsSG.list,
                cleanup=_cleanup_wizard,
                show_list=False,
            ),
            state=MailingsSG.create_text,
            parse_mode=ParseMode.HTML,
            getter=[prompt_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{notice}{media_prompt}"), sep=""),
            MessageInput(
                media_received,
                content_types=[
                    ContentType.PHOTO,
                    ContentType.VIDEO,
                    ContentType.ANIMATION,
                    ContentType.DOCUMENT,
                ],
            ),
            Button(
                Format("{keep_media}"), id="ml_keep_media", on_click=keep_media, when="has_media"
            ),
            Button(Format("{skip_media}"), id="ml_skip", on_click=skip_media),
            wizard_nav_row(
                wizard_back_button(create_back, id="back"),
                list_state=MailingsSG.list,
                cleanup=_cleanup_wizard,
            ),
            state=MailingsSG.create_media,
            parse_mode=ParseMode.HTML,
            getter=[prompt_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            ListGroup(
                Button(Format("{item[1]}"), id="ml_btn", on_click=toggle_button),
                id="ml_btns",
                items="items",
                item_id_getter=lambda x: x[0],
                page_size=0,
            ),
            MessageInput(
                media_hygiene,
                content_types=[
                    ContentType.PHOTO,
                    ContentType.VIDEO,
                    ContentType.ANIMATION,
                    ContentType.DOCUMENT,
                ],
            ),
            Button(Format("{next}"), id="ml_next", on_click=buttons_next, when="can_next"),
            wizard_nav_row(
                wizard_back_button(create_back, id="back"),
                list_state=MailingsSG.list,
                cleanup=_cleanup_wizard,
            ),
            state=MailingsSG.create_buttons,
            parse_mode=ParseMode.HTML,
            getter=[buttons_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            ListGroup(
                Button(Format("{item[1]}"), id="ml_bot", on_click=choose_bot),
                id="ml_bots",
                items="items",
                item_id_getter=lambda x: x[0],
                page_size=0,
            ),
            Button(Format("{keep_bot}"), id="ml_keep_bot", on_click=keep_bot, when="is_edit"),
            wizard_nav_row(
                wizard_back_button(create_back, id="back"),
                list_state=MailingsSG.list,
                cleanup=_cleanup_wizard,
            ),
            state=MailingsSG.create_bot,
            parse_mode=ParseMode.HTML,
            getter=[bot_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{text}"), sep=""),
            Row(
                Button(Format("{launch}"), id="ml_go", on_click=launch_draft, when="can_launch"),
                Button(Format("{edit}"), id="ml_edit", on_click=edit_draft, when="can_edit"),
            ),
            Button(Format("{retry}"), id="ml_retry", on_click=retry_preview, when="can_retry"),
            wizard_nav_row(
                wizard_back_button(exit_preview, id="ml_exit"),
                list_state=MailingsSG.list,
                cleanup=_cleanup_wizard,
            ),
            state=MailingsSG.preview,
            parse_mode=ParseMode.HTML,
            getter=[preview_getter, _shop_heading_getter],
        ),
        Window(
            Multi(Format("{shop_heading}"), Format("{notice}{delete_prompt}"), sep=""),
            confirm_row(
                Button(Format("{yes}"), id="ml_del_yes", on_click=delete_mailing_confirmed),
                MailingsSG.report,
                "ml_del_no",
            ),
            state=MailingsSG.confirm_delete,
            parse_mode=ParseMode.HTML,
            getter=[prompt_getter, _shop_heading_getter],
        ),
        getter=labels,
        on_close=_on_close,
    )
