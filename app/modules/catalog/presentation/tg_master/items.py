"""Product-items dialogs of the Master Bot (task-06, R-III.1).

Opened from the catalog product card (``Товары``) and the catalog main menu
(``Очередь одобрения``). Every getter/handler re-checks access on the server through
``load_tenant`` + :class:`CatalogItemsService`; ``when`` is cosmetics only. Item ids are
short UUID hexes (callback_data <= 64 bytes). Media bytes are uploaded immediately on
capture (never stored in FSM); an album is buffered process-locally by ``(file_id, kind)``
on arrival and uploaded as ONE unit (``media_group``/``mixed``): the handler of the FIRST
part owns the group - it waits for the rest inside its own update (its manager is alive),
downloads the files at the flush and switches to the list; no background task ever holds
a ``DialogManager`` (F7, variant A). aiogram-dialog's event isolation serializes the
updates of one chat behind the waiting owner, so NO later part can reach the window in
time: :class:`AlbumPartMiddleware` (an UPDATE-level outer middleware registered before
``setup_dialogs``) buffers EVERY part of an album sent to the upload window, deletes the
messages and lets only the owner (the part that created the buffer) into the dialog.
Late album parts are dropped (media hygiene, precedent 11490ae); a live owner is never
evicted (the cleanup hooks drop stale buffers only, and a new group sent while another
album of the chat is still live is left untouched). The buffers are
PROCESS-LOCAL: the Master Bot must run as a single process/replica. The card shows a
media preview fetched from
StorageService (mailings preview pattern); the preview message id lives in dialog_data.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from html import escape
from io import BytesIO
from operator import attrgetter, itemgetter
from typing import Any, Final, cast
from urllib.parse import urlsplit
from uuid import UUID

import structlog
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.storage.base import StorageKey
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    ContentType,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
    TelegramObject,
)
from aiogram_dialog import Dialog, DialogManager, ShowMode, Window
from aiogram_dialog.api.entities import DEFAULT_STACK_ID
from aiogram_dialog.api.exceptions import UnknownIntent
from aiogram_dialog.widgets.input import MessageInput, TextInput
from aiogram_dialog.widgets.kbd import Button, Cancel, Group, Row, Select, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _
from app.modules.catalog.presentation.tg_master.common import shop_nav_getter
from app.modules.catalog.presentation.tg_master.states import ItemsSG
from app.modules.catalog.service_items import MEDIA_MAX_BYTES, CatalogItemsService
from app.modules.iam.permissions import PRODUCTS_EDIT
from app.modules.iam.presentation.tg_master.common import load_tenant, parse_uuid, snapshot_of
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.domain.media_fetch import MediaError, MediaFetcher, validate_media_url
from app.shared_kernel.domain.storage import StorageError, StorageService
from app.shared_kernel.presentation.pager import PagerScrollingGroup
from app.shared_kernel.presentation.tg_master.common import (
    actor_id,
    compose,
    compose_heading,
    denied_text,
    error_text,
    media_error_text,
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
    nav_wizard_texts,
    register_reset_cleanup,
    wizard_back_button,
    wizard_nav_row,
)

_log = structlog.get_logger(__name__)

PAGE_HEIGHT = 8
ALBUM_DELAY_SECONDS = 1.0
#: Hard cap of the owner's wait from the FIRST part (update-queue hygiene): a group whose
#: parts keep trickling in is flushed with whatever has arrived by then (F7, variant A).
ALBUM_MAX_SECONDS = 5.0
#: Process-local album buffers: (chat_id, media_group_id) -> parts + upload context.
#: ``parts`` = ``[(file_id, kind)`` buffered on arrival (nothing is downloaded before the
#: flush), ``ts`` = arrival of the last part, ``first`` = arrival of the first one.
_ALBUMS: dict[tuple[int, str], dict[str, Any]] = {}
#: Groups already flushed: late parts are dropped (hygiene), not uploaded as new units.
#: FIFO-bounded (oldest evicted first) so a very late part of an evicted group could start
#: a new unit - accepted trade-off, documented; a full clear() would reopen ALL groups.
_ALBUM_CLOSED: dict[tuple[int, str], None] = {}
_ALBUM_TTL_SECONDS = 60.0
#: Chats whose album is being downloaded/uploaded right now (the flush): a new group sent
#: meanwhile is left untouched, see :class:`AlbumPartMiddleware`.
_ALBUM_FLUSHING: set[int] = set()
#: Verdicts of the parts with unsupported content (documents, audio, ...) of one media
#: group: ``(chat_id, media_group_id)`` -> a future resolved with ``True`` when the chat
#: sits in the upload window (the group is rejected: one notice, the rest are consumed) and
#: ``False`` in any other window (the parts pass through untouched, as before A2). The
#: claim is taken SYNCHRONOUSLY before the first ``await`` - all concurrent parts of the
#: group read the same verdict instead of racing to N notices. Pop policy: the claimant
#: pops its key in a ``finally`` right after ``set_result`` (every waiter already holds
#: the future object); the group is then guarded by ``_ALBUM_CLOSED`` alone, so a verdict
#: never outlives the update that produced it - no registry leak.
_ALBUM_UNSUPPORTED: dict[tuple[int, str], asyncio.Future[bool]] = {}
#: Time and sleep of the album wait. Private seams for the tests (a virtual clock makes the
#: timing tests deterministic under CPU load); production: the monotonic clock / asyncio.sleep.
_now = time.monotonic


async def _pause(seconds: float) -> None:
    await asyncio.sleep(seconds)


#: Per-chat preview registry: survives a RESET_STACK (/start) which wipes dialog_data
#: without calling Dialog.on_close. The CommandStart handler calls cleanup_chat_previews.
_PREVIEWS: dict[int, list[int]] = {}
#: ``middleware_data`` key: AlbumPartMiddleware hands the owner's album entry to the upload
#: window - the part that created the buffer is the ONLY one that enters the dialog.
ALBUM_ENTRY_KEY: Final = "catalog_album_entry"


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
        "text": escape(compose(manager, _("Нет доступа."))),
        "items": [],
        "can_edit": False,
        "can_add": False,
        "btn_add": _("➕ Загрузить"),
        "btn_approve": _("✅ Одобрить"),
        "btn_reject": _("❌ Отклонить"),
        "btn_fixed": _("📌 Закрепить"),
        "btn_archive": _("🗄 В архив"),
        "btn_description": _("📝 Описание"),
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


#: Status markers of the units list (fix-wave III, task 5); any other status -> "▫️".
_STATUS_MARKS: Final[dict[str, str]] = {"SOLD": "💸", "ARCHIVED": "🗄"}


def _status_mark(item: Any) -> str:
    """✅ only a published AVAILABLE unit, 🕓 an unpublished AVAILABLE one; every other
    status carries its own marker (SOLD 💸, ARCHIVED 🗄, fallback ▫️)."""
    if item.status == "AVAILABLE":
        return "✅" if item.is_published else "🕓"
    return _STATUS_MARKS.get(item.status, "▫️")


def _label(item: Any) -> str:
    """List label (task-01b п.3): status icon + upload date + short id + description."""
    flags = f"{'📌' if item.is_fixed else ''}{_status_mark(item)}"
    created = getattr(item, "created_at", None)
    date = created.strftime("%d.%m.%Y") if created is not None else "—"
    desc = short(item.description or "", 30)
    # The media type stays in the label (the unit card shows it too); only the
    # ``[type/status]`` bracket is replaced by the upload date and the short id.
    return f"{flags} {date} · {item.id.hex[:8]} · {item.media_type} {desc}".strip()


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
            manager, _("Товары позиции"), *extra, *(() if page.rows else (_("Товаров пока нет."),))
        ),
        "items": [(i.id.hex, _label(i)) for i in page.rows],
        "can_add": True,
        "btn_add": _("➕ Загрузить"),
        "btn_sold": _("💸 Проданные"),
        **nav_texts(),
    }


async def sold_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, Any]:
    """task-01b п.18: the sold units of the product - a read-only view (no delete/clear)."""
    manager = dialog_manager
    try:
        service = await _service(manager)
        page = await service.list_items(
            actor_id(manager), _tenant(manager), _product_id(manager), sold_only=True
        )
    except DomainError:
        return _denied(manager, can_add=False)
    extra = (_("Показаны первые 100 записей."),) if page.truncated else ()
    return {
        "text": compose_heading(
            manager, _("Проданные"), *extra, *(() if page.rows else (_("Проданных товаров нет."),))
        ),
        "items": [(i.id.hex, _label(i)) for i in page.rows],
        **nav_texts(),
    }


async def on_open_sold(callback: CallbackQuery, button: Button, manager: DialogManager) -> None:
    await manager.switch_to(ItemsSG.sold)


async def _noop_sold_click(
    callback: CallbackQuery, widget: Any, manager: DialogManager, item: str | None = None
) -> None:
    """A sold unit row is a visual anchor only (view-only window)."""
    await callback.answer()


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
        "text": escape(
            compose(dialog_manager, _("Отправьте фото или видео товара (альбом — одной группой)"))
        ),
        **nav_texts(),
        **nav_wizard_texts(),
    }


@dataclass(frozen=True, slots=True)
class _Part:
    """One buffered album part: where it came from and how to fetch it (no bytes yet)."""

    message_id: int
    file_id: str
    kind: str
    size: int | None  # Telegram's ``file_size``: the pre-download check of the whole album
    #: task-01b п.1: the caption of the part (saved as the unit description, first part wins).
    caption: str | None = None


def _album_append(
    key: tuple[int, str], part: _Part, *, reopen: bool = False
) -> tuple[dict[str, Any], bool] | None:
    """Buffer one album part by ``(message_id, file_id, kind)`` on arrival (R25: nothing is
    downloaded here, so the timer counts arrivals, not download time).

    Returns ``(entry, created)``; ``created`` marks the OWNER of the group (its update is
    the only one that continues into the upload window and later flushes). ``None`` when
    the group was already flushed (hygiene). Stale buffers (older than the TTL) are evicted.
    ``reopen``: the part has just passed the middleware's closed-check, so a closing that
    landed in the gap after it (a concurrent document's verdict) is undone when this part
    CREATES the buffer - a live owner re-opens its own group.
    """
    now = _now()
    for stale_key in [k for k, e in _ALBUMS.items() if now - e["ts"] > _ALBUM_TTL_SECONDS]:
        _ALBUMS.pop(stale_key)
    if key in _ALBUM_CLOSED and not reopen:
        return None
    entry = _ALBUMS.get(key)
    if entry is None:
        entry = {"parts": [], "ts": now, "first": now}
        _ALBUMS[key] = entry
        created = True
        _ALBUM_CLOSED.pop(key, None)  # a live owner re-opens its group
    else:
        created = False
    entry["ts"] = now
    entry["parts"].append(part)
    return entry, created


def _media_part(message: Message) -> _Part | None:
    """The photo/video part of a message, ``None`` for any other content."""
    if message.photo:
        last = message.photo[-1]
        return _Part(message.message_id, last.file_id, "photo", last.file_size, message.caption)
    if message.video:
        return _Part(
            message.message_id,
            message.video.file_id,
            "video",
            message.video.file_size,
            message.caption,
        )
    return None


async def _top_dialog_state(data: dict[str, Any], chat_id: int, user_id: int | None) -> str | None:
    """State of the chat's top dialog window (``"ItemsSG:upload"``, ...), read directly from
    the FSM storage the way aiogram-dialog's ``StorageProxy`` does but WITHOUT its isolation
    lock. ``None``: no open dialog or the read failed (the caller then leaves the update
    untouched). Nothing races here: the stack is stable until the album's owner acts.
    """
    try:
        base: dict[str, Any] = {
            "bot_id": data["bot"].id,
            "chat_id": chat_id,
            "user_id": chat_id,
            "thread_id": None,
            "business_connection_id": None,
        }
        storage = data["dispatcher"].storage
        stack_id = DEFAULT_STACK_ID if user_id in (None, chat_id) else f"<{user_id}>"
        stack = await storage.get_data(key=StorageKey(**base, destiny=f"aiogd:stack:{stack_id}"))
        intents = stack.get("intents") or []
        if not intents:
            return None
        context = await storage.get_data(
            key=StorageKey(**base, destiny=f"aiogd:context:{intents[-1]}")
        )
        state = context.get("state")
        return state if isinstance(state, str) else None
    except Exception:
        _log.warning("catalog_album_stack_read_failed", chat_id=chat_id)
        return None


class AlbumPartMiddleware(BaseMiddleware):
    """Buffers EVERY part of an album at the UPDATE level, before aiogram-dialog's event
    isolation locks the chat's updates behind the waiting owner handler (F7, variant A).

    A photo/video part with ``media_group_id`` is taken only while the chat sits in the unit
    upload window (:func:`_top_dialog_state`): in any other window an album is not an upload
    and must reach that window untouched. The part is deleted from the chat and buffered; the
    part that CREATES the buffer - the owner - is the only one that continues into the dialog
    (its entry travels in ``middleware_data`` under :data:`ALBUM_ENTRY_KEY`), the other parts
    are consumed here. A late part of an already flushed group is deleted and consumed as
    well (hygiene) - that check comes first and ignores the current window: a late part
    of a flushed group is never an input for any window. A new group sent while another
    album of the chat is still live (a waiting owner or a flush) is left untouched as well
    (``catalog_album_busy_skipped``). Anything else is untouched.
    """

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        message = getattr(event, "message", None)
        if isinstance(message, Message) and message.media_group_id:
            key = (message.chat.id, message.media_group_id)
            if key in _ALBUM_CLOSED:  # a late part of a flushed group: deleted, consumed
                with suppress(TelegramAPIError):
                    await message.delete()
                return None
            user_id = message.from_user.id if message.from_user else None
            part = _media_part(message)
            if part is None:
                # A2: an album of unsupported content (documents, audio, ...). The FIRST
                # part reaches the upload window for ONE rejection notice; the group is
                # closed right away, so the 2nd+ parts take the "late part" branch above
                # (deleted, consumed) - never N popups and N re-sent windows.
                # Mixed albums: sent SEQUENTIALLY, a doc-first album yields one rejection
                # and creates nothing (an incomplete unit is worse than a repeat) - intended;
                # a photo-first one keeps its live owner (the verdict below is False while
                # the owner's buffer exists). Sent CONCURRENTLY (photo + document), the
                # document may close the group before the owner appends - the owner re-opens
                # it in ``_album_append`` and its buffered photos still form the unit.
                claim = _ALBUM_UNSUPPORTED.get(key)
                if claim is not None:  # claimed by an earlier concurrent part
                    # shield: a cancelled waiter must not cancel the SHARED future - other
                    # waiters and the claimant would otherwise see CancelledError.
                    if await asyncio.shield(claim):
                        with suppress(TelegramAPIError):
                            await message.delete()
                        return None
                    return await handler(event, data)
                claim = asyncio.get_running_loop().create_future()
                _ALBUM_UNSUPPORTED[key] = claim
                verdict = False
                try:
                    state = await _top_dialog_state(data, message.chat.id, user_id)
                    verdict = state == ItemsSG.upload.state and key not in _ALBUMS
                    if verdict:
                        _close_album(key)
                finally:
                    # Every waiter already holds the future object: popping the key here
                    # cannot strand anyone, and the group is guarded by ``_ALBUM_CLOSED``.
                    # The done-check keeps the pop unconditional even if the future was
                    # cancelled from outside (defensive: no InvalidStateError, no leak).
                    if not claim.done():
                        claim.set_result(verdict)
                    _ALBUM_UNSUPPORTED.pop(key, None)
                return await handler(event, data)
            state = await _top_dialog_state(data, message.chat.id, user_id)
            if state != ItemsSG.upload.state:
                return await handler(event, data)
            if key not in _ALBUMS and _album_live_in_chat(message.chat.id):
                # Another album of this chat is still being collected or uploaded: a new
                # group would queue behind the owner on the isolation lock and land in the
                # list window (lost silently) - it stays in the chat for a later resend.
                _log.info("catalog_album_busy_skipped", chat_id=message.chat.id)
                return None
            # This part has just passed the closed-check; a document of the same group may
            # close the group in the gap before this append (both span storage awaits) -
            # ``reopen`` lets a live owner undo that closing (see ``_album_append``).
            buffered = _album_append(key, part, reopen=True)
            with suppress(TelegramAPIError):
                await message.delete()
            if buffered is None:
                return None
            entry, created = buffered
            if not created:
                return None  # consumed: never enters the dialog (no lock contention)
            data[ALBUM_ENTRY_KEY] = entry
            return await handler(event, data)
        return await handler(event, data)


def _close_album(key: tuple[int, str]) -> None:
    """Mark the group flushed: its late parts are dropped, never a new unit (hygiene)."""
    while len(_ALBUM_CLOSED) > 1000:
        _ALBUM_CLOSED.pop(next(iter(_ALBUM_CLOSED)))
    _ALBUM_CLOSED[key] = None


def _owner_alive(entry: dict[str, Any], now: float) -> bool:
    """The owner of ``entry`` may still be waiting for parts. Such a buffer is NEVER evicted:
    its parts are already deleted from the chat, an eviction would lose the album silently."""
    return now - float(entry.get("first", 0.0)) <= ALBUM_MAX_SECONDS


def _album_live_in_chat(chat_id: int) -> bool:
    """An album of the chat is still being collected by a live owner or uploaded."""
    now = _now()
    if chat_id in _ALBUM_FLUSHING:
        return True
    return any(k[0] == chat_id and _owner_alive(e, now) for k, e in _ALBUMS.items())


def _drop_stale_albums(chat_id: int) -> None:
    """Cleanup hooks (back/cancel, upload-nav, /start): drop the chat's album buffers WITHOUT
    a live owner. A waiting owner is left alone and finishes the upload itself - in
    production the hooks run after its flush anyway (the isolation lock)."""
    now = _now()
    for key in [k for k, e in _ALBUMS.items() if k[0] == chat_id and not _owner_alive(e, now)]:
        _ALBUMS.pop(key)


async def _wait_album_parts(key: tuple[int, str], entry: dict[str, Any]) -> bool:
    """The owner's wait (F7, variant A): until ``ALBUM_DELAY_SECONDS`` passes without a new
    part, at most ``ALBUM_MAX_SECONDS`` from the first one. ``False`` - the buffer was
    evicted (TTL): the flush is abandoned. The cleanup hooks never evict a live owner
    (:func:`_drop_stale_albums`), so this branch is defensive only.
    """
    deadline = entry["first"] + ALBUM_MAX_SECONDS
    while _ALBUMS.get(key) is entry:
        now = _now()
        quiet = ALBUM_DELAY_SECONDS - (now - entry["ts"])
        left = deadline - now
        if quiet <= 0 or left <= 0:
            return True
        await _pause(min(quiet, left))
    return False


async def _download_album(
    bot: Any, actor: int, tenant_id: UUID, parts: list[_Part]
) -> tuple[list[tuple[bytes, str]], str | None]:
    """Download all parts AT THE FLUSH (R25). ``(files, None)`` or ``([], problem)``: one
    failed / oversized part refuses the WHOLE album (a unit with an incomplete album is
    worse than a retry); the parts are already deleted from the chat, the user resends.
    Telegram's ``file_size`` of ANY part over the limit refuses before a byte is downloaded.
    """
    oversized = next((p for p in parts if p.size is not None and p.size > MEDIA_MAX_BYTES), None)
    if oversized is not None:
        _log.info(
            "catalog_album_refused",
            reason="media_too_large",
            actor=actor,
            tenant_id=str(tenant_id),
            message_id=oversized.message_id,
        )
        return [], _("Файл слишком большой (до 10 МБ).")
    files: list[tuple[bytes, str]] = []
    for part in parts:
        try:
            data = await _fetch_part_bytes(bot, part)
        except TelegramAPIError as error:
            _log.warning(
                "catalog_item_download_failed",
                error_type=type(error).__name__,
                actor=actor,
                tenant_id=str(tenant_id),
            )
            return [], _("Не удалось скачать альбом из Telegram. Отправьте его ещё раз.")
        if len(data) > MEDIA_MAX_BYTES:
            return [], _("Файл слишком большой (до 10 МБ).")
        files.append((data, part.kind))
    return files, None


async def _flush_album(
    manager: DialogManager, bot: Any, key: tuple[int, str], entry: dict[str, Any]
) -> None:
    """Upload the buffered album as ONE unit (see :func:`_flush_album_inner`) and mark the
    chat as flushing meanwhile: a new group sent during the upload is left untouched."""
    _ALBUM_FLUSHING.add(key[0])
    try:
        await _flush_album_inner(manager, bot, key, entry)
    finally:
        _ALBUM_FLUSHING.discard(key[0])


async def _flush_album_inner(
    manager: DialogManager, bot: Any, key: tuple[int, str], entry: dict[str, Any]
) -> None:
    """Upload the buffered album as ONE unit while ``manager`` is alive: the owner handler
    runs inside its own update, so the real ``mutate -> resolve`` sees the request container.
    The group is closed first (its late parts are dropped); the files keep the album's own
    order (``message_id`` - concurrent parts arrive in any order). Every failure is loud: a
    stale context is a warning, anything else is an error log + a notice (F7: never silent).
    """
    _ALBUMS.pop(key, None)
    _close_album(key)
    parts = sorted(entry["parts"], key=attrgetter("message_id"))
    actor, tenant_id, product_id = entry["ctx"]
    _log.info("catalog_album_flush", parts=len(parts))
    # task-01b п.1: the caption of the first part is the unit description (None without one).
    caption = next((p.caption for p in parts if p.caption), None)
    try:
        files, problem = await _download_album(bot, actor, tenant_id, parts)
        if problem is not None:
            await notice_and_alert(manager, problem)
            manager.show_mode = ShowMode.DELETE_AND_SEND
            return
        outcome = await mutate(
            manager,
            CatalogItemsService,
            lambda s: s.upload_item(actor, tenant_id, product_id, files=files, description=caption),
        )
        if outcome.ok:
            await manager.switch_to(ItemsSG.list, show_mode=ShowMode.DELETE_AND_SEND)
        else:
            manager.show_mode = ShowMode.DELETE_AND_SEND
    except UnknownIntent:
        # The dialog was closed/reset while the album was buffering: the upload may
        # have committed, but there is no window to switch - do not crash the handler.
        _log.warning("catalog_album_flush_stale_context", actor=actor, tenant_id=str(tenant_id))
    except Exception:
        _log.exception(
            "catalog_album_flush_failed", actor=actor, tenant_id=str(tenant_id), parts=len(parts)
        )
        with suppress(Exception):
            await notice_and_alert(manager, _("Не удалось загрузить альбом. Повторите ещё раз."))
            manager.show_mode = ShowMode.DELETE_AND_SEND


def _file_size(message: Message) -> int | None:
    """``file_size`` announced by Telegram for the uploaded media (``None`` - not announced)."""
    if message.photo:
        return message.photo[-1].file_size
    for kind in ("video", "document", "animation", "audio", "voice"):
        size = getattr(getattr(message, kind, None), "file_size", None)
        if size is not None:
            return size  # type: ignore[no-any-return]
    return None


def _reject_log(actor: int, tenant_id: UUID, reason: str, message: Message, **extra: Any) -> None:
    """F9: every refused upload of the item window is one info event with its reason (content
    type, announced ``file_size``, the size after the download)."""
    _log.info(
        "catalog_item_upload_rejected",
        reason=reason,
        content_type=message.content_type,
        file_size=_file_size(message),
        actor=actor,
        tenant_id=str(tenant_id),
        **extra,
    )


async def on_media_url(message: Message, widget: Any, manager: DialogManager) -> None:
    """Direct URL -> ``MediaFetcher`` (SSRF/scheme/redirects/size/type/magic) -> the single-file
    upload branch with the bytes already fetched (review A3: no global buffer)."""
    try:
        tenant_id = _tenant(manager)
        if not snapshot_of(manager).decide(PRODUCTS_EDIT, tenant_id).allowed:
            raise DomainError("products.edit required", code="permission_denied")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
        return
    fetcher = await resolve(manager, MediaFetcher)
    try:
        validate_media_url(message.text or "")
        # a unit file obeys the unit limit (10 MiB) - refused BEFORE buffering (review A3/B7)
        media = await fetcher.fetch(message.text or "", max_bytes=MEDIA_MAX_BYTES)
    except MediaError as error:
        _log.warning(
            "media fetch refused", code=error.code, host=urlsplit(message.text or "").hostname
        )
        await notice_and_alert(manager, media_error_text(error.code))
        return
    kind = "video" if media.content_type == "video/mp4" else "photo"
    await _on_single_media(
        message,
        manager,
        kind,
        file_id=f"url:{message.message_id}",
        size=len(media.data),
        data=media.data,
        delete_source=False,
    )


_URL_LIKE = re.compile(r"^https?://", re.IGNORECASE)


def _looks_like_url(text: str) -> bool:
    """A leading ``http://``/``https://`` marks a media URL (task-01g); anything else is text."""
    return bool(_URL_LIKE.match(text.strip()))


async def _fetch_part_bytes(bot: Any, part: _Part) -> bytes:
    """Bytes of a Telegram part (downloaded now)."""
    buffer = BytesIO()
    await bot.download(part.file_id, destination=buffer)
    return buffer.getvalue()


async def on_media(message: Message, widget: Any, manager: DialogManager) -> None:
    """A media part OR a direct URL (task-01g п.3.1): the URL is downloaded once here and
    becomes a regular album part (photo/video by the validated content type)."""
    if message.text and not (message.photo or message.video):
        # task-01g: a direct URL is accepted; any other text keeps the former refusal
        if _looks_like_url(message.text):
            await on_media_url(message, widget, manager)
            return
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        product_id = _product_id(manager)
        await _service(manager)
    except DomainError as error:
        if message.media_group_id and manager.middleware_data.get(ALBUM_ENTRY_KEY) is not None:
            # The owner bails out before the flush (no access / stale context): close its
            # group so the parts still coming are consumed, not swallowed by a dead buffer.
            key = (message.chat.id, message.media_group_id)
            _ALBUMS.pop(key, None)
            _close_album(key)
        await notice_and_alert(manager, error_text(error.code))
        manager.show_mode = ShowMode.DELETE_AND_SEND
        return
    if message.photo:
        kind, file_id, size = "photo", message.photo[-1].file_id, message.photo[-1].file_size
    elif message.video:
        kind, file_id, size = "video", message.video.file_id, message.video.file_size
    else:
        await notice_and_alert(manager, _("Нужно фото или видео."))
        _reject_log(actor, tenant_id, "unsupported_content_type", message)
        manager.show_mode = ShowMode.DELETE_AND_SEND
        return
    bot = manager.middleware_data["bot"]
    if message.media_group_id:
        # An album part (R25): AlbumPartMiddleware has buffered EVERY part of the group by
        # (message_id, file_id, kind) and deleted the messages; the part that created the
        # buffer - the OWNER - is the only one passed on to this window (middleware_data).
        # The owner validates the context, waits for the rest inside its own update (its
        # manager is alive - F7, variant A), downloads everything at the flush and uploads
        # ONE unit. No size pre-check here: an oversized part refuses the WHOLE album at the
        # flush. The in-dialog buffering below is only a fallback for a part the middleware
        # did not buffer (e.g. the stack read failed). No background task holds a manager.
        chat_id = int(manager.middleware_data["event_chat"].id)
        key = (chat_id, message.media_group_id)
        entry = manager.middleware_data.get(ALBUM_ENTRY_KEY)
        if entry is None:
            with suppress(TelegramAPIError):
                await message.delete()
            buffered = _album_append(
                key, _Part(message.message_id, file_id, kind, size, message.caption)
            )
            if buffered is None:  # late album part after the flush: drop it (hygiene)
                return
            entry = buffered[0]
        entry["ctx"] = (actor, tenant_id, product_id)
        if not await _wait_album_parts(key, entry):
            _log.info("catalog_album_abandoned", reason="window_left", parts=len(entry["parts"]))
            return
        await _flush_album(manager, bot, key, entry)
        return
    await _on_single_media(message, manager, kind, file_id, size)


async def _on_single_media(
    message: Message,
    manager: DialogManager,
    kind: str,
    file_id: str,
    size: int | None,
    *,
    data: bytes | None = None,
    delete_source: bool = True,
) -> None:
    """The single (non-album) upload branch: size check, bytes, ``upload_item``."""
    actor = actor_id(manager)
    tenant_id = _tenant(manager)
    bot = manager.middleware_data["bot"]
    if size is not None and size > MEDIA_MAX_BYTES:
        await notice_and_alert(manager, _("Файл слишком большой (до 10 МБ)."))
        _reject_log(actor, tenant_id, "file_size_over_limit", message, size=size)
        manager.show_mode = ShowMode.DELETE_AND_SEND
        return
    try:
        data = (
            data
            if data is not None
            else await _fetch_part_bytes(bot, _Part(message.message_id, file_id, "", None))
        )
    except TelegramAPIError as error:
        _log.warning(
            "catalog_item_download_failed",
            error_type=type(error).__name__,
            actor=actor,
            tenant_id=str(tenant_id),
        )
        await notice_and_alert(manager, _("Не удалось скачать файл из Telegram. Повторите ввод."))
        _reject_log(actor, tenant_id, "download_failed", message, size=size)
        manager.show_mode = ShowMode.DELETE_AND_SEND
        return
    data = data
    if len(data) > MEDIA_MAX_BYTES:
        await notice_and_alert(manager, _("Файл слишком большой (до 10 МБ)."))
        _reject_log(
            actor, tenant_id, "downloaded_size_over_limit", message, size=size, downloaded=len(data)
        )
        manager.show_mode = ShowMode.DELETE_AND_SEND
        return
    if delete_source:
        with suppress(TelegramAPIError):
            await message.delete()
    product_id = _product_id(manager)
    outcome = await mutate(
        manager,
        CatalogItemsService,
        lambda s: s.upload_item(
            actor, tenant_id, product_id, files=[(data, kind)], description=message.caption
        ),
    )
    if outcome.ok:
        await manager.switch_to(ItemsSG.list, show_mode=ShowMode.DELETE_AND_SEND)
    else:
        manager.show_mode = ShowMode.DELETE_AND_SEND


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
    _drop_stale_albums(chat_id)  # a live owner is never evicted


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
            _("✅ Одобрения"),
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
    # task-01b п.6: approve/reject live in the approvals queue only; the plain item card
    # opened from the unit list shows the status without them.
    from_pending = bool(manager.dialog_data.get("from_pending"))
    return {
        "text": compose_heading(manager, _("Товар позиции"), *lines),
        "can_edit": item.status != "SOLD" and may_edit,
        "can_approve": from_pending and item.status != "SOLD" and may_edit,
        "btn_approve": _("✅ Одобрить"),
        "btn_reject": _("❌ Отклонить"),
        "btn_fixed": _("📌 Закрепить"),
        "btn_archive": _("🗄 В архив"),
        "btn_description": _("📝 Описание"),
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
    # task-01b п.6 / review F3: the decision lives in the approvals queue only - a forged
    # ``it_approve`` outside the queue is refused before any service call.
    if not manager.dialog_data.get("from_pending"):
        await notice_and_alert(manager, denied_text())
        return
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
    # task-01b п.6 / review F3: the decision lives in the approvals queue only - a forged
    # ``it_reject`` outside the queue is refused before any service call.
    if not manager.dialog_data.get("from_pending"):
        await notice_and_alert(manager, denied_text())
        return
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
    return {
        "text": escape(compose(dialog_manager, _("Введите описание («-» — очистить)"))),
        **nav_texts(),
    }


async def on_description(message: Message, widget: Any, manager: DialogManager, data: str) -> None:
    try:
        actor = actor_id(manager)
        tenant_id = _tenant(manager)
        item_id = _need_id(manager, "item_id")
    except DomainError as error:
        await notice_and_alert(manager, error_text(error.code))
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
    await notice_and_alert(manager, _("Некорректное значение, попробуйте ещё раз."))


async def _drop_preview_and_timers(manager: DialogManager) -> None:
    """Single cleanup effect (W5 п.13а): drop the preview message and the chat's STALE album
    buffers - a live owner is never evicted (:func:`_drop_stale_albums`); in production
    these hooks queue behind the owner on the isolation lock anyway. Shared by TWO paths
    (back/cancel, upload-nav); the reset path is a separate chat-scoped variant
    (RESET_STACK: the manager is new)."""
    with suppress(TelegramAPIError):
        await _delete_preview(manager)
    chat = getattr(manager, "middleware_data", {}).get("event_chat")
    if chat is not None:
        _drop_stale_albums(int(chat.id))  # a live owner is never evicted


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
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("it_item", on_item_click),
            Row(
                SwitchTo(Format("{btn_add}"), id="it_add", state=ItemsSG.upload, when="can_add"),
                Button(Format("{btn_sold}"), id="it_sold", on_click=on_open_sold, when="can_add"),
            ),
            nav_menu_row(Cancel(Format("{btn_back}"), id="it_back")),
            state=ItemsSG.list,
            parse_mode=ParseMode.HTML,
            getter=list_getter,
        ),
        # task-01b п.18: «Проданные» is a view-only window - no delete, clear or archive here.
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("sold_item", _noop_sold_click),
            nav_menu_row(SwitchTo(Format("{btn_back}"), id="sold_back", state=ItemsSG.list)),
            state=ItemsSG.sold,
            parse_mode=ParseMode.HTML,
            getter=sold_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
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
            parse_mode=ParseMode.HTML,
            getter=upload_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            _list_widget("pend_item", on_pending_click),
            nav_menu_row(Cancel(Format("{btn_back}"), id="pend_back")),
            state=ItemsSG.pending,
            parse_mode=ParseMode.HTML,
            getter=pending_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            Group(
                Button(
                    Format("{btn_approve}"),
                    id="it_approve",
                    on_click=on_approve,
                    when="can_approve",
                ),
                Button(
                    Format("{btn_reject}"), id="it_reject", on_click=on_reject, when="can_approve"
                ),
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
                width=2,
            ),
            nav_menu_row(Button(Format("{btn_back}"), id="card_back", on_click=on_card_back)),
            state=ItemsSG.card,
            parse_mode=ParseMode.HTML,
            getter=card_getter,
        ),
        Window(
            Format("{shop_heading}{product_heading}{text}"),
            TextInput(
                id="it_desc_input",
                type_factory=str,
                on_success=on_description,
                on_error=_name_error,
            ),
            nav_menu_row(SwitchTo(Format("{btn_back}"), id="desc_back", state=ItemsSG.card)),
            state=ItemsSG.description,
            parse_mode=ParseMode.HTML,
            getter=description_getter,
        ),
        getter=shop_nav_getter,
        on_close=_on_close,
    )
