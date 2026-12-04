"""Client-bot catalog storefront router (task-07, R-III.1/R-III.4).

Pure aiogram Router (no aiogram-dialog in the client dispatcher): sections ->
categories -> subcategories -> products -> product card; entry is ``/catalog``.
``bot_id``/``tenant_id`` come from ``feed_update`` kwargs; private chats only.
Every read goes through ``StorefrontService`` (tenant scope + live-only + store
gate); texts are localized on the service side via ``get_localized``. Pagination
reuses the shared pager (``pager_state``); forged pages/ids are validated and
clamped server-side - ``when``-style hiding alone is never trusted. The card photo
is fetched from StorageService once and then sent by the per-bot cached file_id
(the mailings pattern). ``sf:buy:``/``sf:topup`` are stub extension points for
task-08 (purchase) / task-09 (balance top-up): no money moves here.
"""

from __future__ import annotations

from contextlib import suppress
from typing import Any
from uuid import UUID

import structlog
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.i18n import I18n

from app.core.i18n import DEFAULT_LOCALE
from app.core.i18n import gettext as _
from app.modules.catalog.service_storefront import (
    CatalogPage,
    ProductCard,
    StorefrontService,
)
from app.modules.storefront.presentation.tg_client.keyboards import (
    SF_BUY_PREFIX,
    SF_CATEGORY_PREFIX,
    SF_PRODUCT_PREFIX,
    SF_SECTION_PREFIX,
    SF_SECTIONS_CALLBACK,
    SF_SECTIONS_PAGE_PREFIX,
    SF_SUBCATEGORY_PREFIX,
    SF_TOPUP_CALLBACK,
)
from app.modules.storefront.presentation.tg_client.middlewares import LanguageContext
from app.modules.storefront.presentation.tg_client.router import (
    SessionFactory,
    _answer,
    _edit_screen,
    _locale_ctx,
)
from app.shared_kernel.domain.storage import StorageError, StorageService
from app.shared_kernel.presentation.pager import pager_state

__all__ = ["build_catalog_router"]

_log = structlog.get_logger(__name__)

#: Per-bot Telegram file_id cache of card photos: ``(bot_id, storage_key) -> file_id``.
_FILE_IDS: dict[tuple[UUID, str], str] = {}
_FILE_IDS_MAX = 1000


def _resolve_locale(
    client_locale: str | None, context: LanguageContext | None, user_code: str | None
) -> str:
    """Middleware locale first; else the LanguageContext chain; else the default."""
    if client_locale:
        return client_locale
    if context is not None:
        return context.resolve(user_code)
    return DEFAULT_LOCALE


def _parse_page(raw: str) -> int:
    """Forged/non-numeric page falls back to 1; boundaries are clamped by the service."""
    try:
        return int(raw)
    except ValueError:
        return 1


def _parse_id_page(data: str, prefix: str) -> tuple[UUID, int] | None:
    rest = data.removeprefix(prefix)
    parts = rest.split(":")
    if len(parts) != 2:
        return None
    try:
        return UUID(parts[0]), int(parts[1])
    except ValueError:
        return None


def _pager_buttons(prefix: str, page: int, pages: int) -> list[InlineKeyboardButton]:
    """The unified pager row as plain inline buttons (``pager_state`` contract).

    Buttons are hidden by construction (Telegram rejects an empty button text);
    the ``N/M`` caption re-requests the same page - a no-op edit.
    """
    state = pager_state(page, pages)
    if not state["pager_visible"]:
        return []
    buttons: list[InlineKeyboardButton] = []
    if state["has_first"]:
        buttons.append(InlineKeyboardButton(text=state["pager_first"], callback_data=f"{prefix}1"))
    if state["has_prev"]:
        buttons.append(
            InlineKeyboardButton(text=state["pager_prev"], callback_data=f"{prefix}{page - 1}")
        )
    buttons.append(InlineKeyboardButton(text=state["pager_page"], callback_data=f"{prefix}{page}"))
    if state["has_next"]:
        buttons.append(
            InlineKeyboardButton(text=state["pager_next"], callback_data=f"{prefix}{page + 1}")
        )
    if state["has_last"]:
        buttons.append(
            InlineKeyboardButton(text=state["pager_total"], callback_data=f"{prefix}{pages}")
        )
    return buttons


def _list_text(title: str, page: CatalogPage) -> str:
    return title if page.total else f"{title}\n{_('Пусто.')}"


def _list_markup(
    page: CatalogPage,
    *,
    item_prefix: str,
    pager_prefix: str,
    back_data: str | None = None,
    item_suffix: str = ":1",
) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=entry.name or "—",
                callback_data=f"{item_prefix}{entry.id.hex}{item_suffix}",
            )
        ]
        for entry in page.entries
    ]
    pager = _pager_buttons(pager_prefix, page.page, page.pages)
    if pager:
        rows.append(pager)
    if back_data:
        rows.append([InlineKeyboardButton(text=_("Назад"), callback_data=back_data)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


#: Telegram hard limits: photo caption 1024 chars, text message 4096 chars.
CAPTION_MAX_CHARS = 1024
TEXT_MAX_CHARS = 4096


def _card_text(card: ProductCard, *, limit: int = TEXT_MAX_CHARS) -> str:
    """Card text guaranteed to fit ``limit``: only the description is truncated.

    Name/price/availability are never cut (review F1/F2): the description gets the
    budget left after the fixed lines and is ellipsized when it does not fit.
    """
    head = card.name or "—"
    price = _("Цена: {price} {currency}").format(price=card.price, currency=card.currency)
    if card.is_unlimited:
        stock = _("В наличии") if card.available > 0 else _("Нет в наличии")
    else:
        stock = _("Доступно: {count}").format(count=card.available)
    tail = f"{price}\n{stock}"
    description = card.description
    if description:
        budget = limit - len(head) - len(tail) - 2  # two "\n" separators
        if len(description) > budget:
            description = description[: budget - 1] + "…" if budget >= 2 else ""
        if description:
            return f"{head}\n{description}\n{tail}"
    return f"{head}\n{tail}"


def _card_markup(card: ProductCard) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if card.available > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=_("Купить"), callback_data=f"{SF_BUY_PREFIX}{card.placement_id.hex}"
                )
            ]
        )
    rows.append([InlineKeyboardButton(text=_("Пополнить баланс"), callback_data=SF_TOPUP_CALLBACK)])
    rows.append(
        [
            InlineKeyboardButton(
                text=_("Назад"),
                callback_data=f"{SF_SUBCATEGORY_PREFIX}{card.subcategory_id.hex}:1",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _render(callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    """Edit the screen in place; a media message (card photo) is replaced instead."""
    message = callback.message
    if not isinstance(message, Message):
        return
    if message.photo or message.video or message.document or message.animation:
        with suppress(TelegramAPIError):
            await message.delete()
        await message.answer(text, reply_markup=markup)
        return
    await _edit_screen(message, text, markup)


def build_catalog_router(
    session_factory: SessionFactory,
    i18n: I18n | None,
    *,
    storage: StorageService | None = None,
) -> Router:
    """Catalog screens of the client bot; gettext runs on the resolved client locale."""
    router = Router(name="tg_client_catalog")

    async def _show_list(
        callback: CallbackQuery,
        locale: str,
        result: CatalogPage | None,
        *,
        title: str,
        item_prefix: str,
        pager_prefix: str,
        back_data: str | None = None,
        item_suffix: str = ":1",
    ) -> None:
        with _locale_ctx(i18n, locale):
            if result is None:
                await _answer(callback, _("Недоступно."))
                return
            await _answer(callback)
            await _render(
                callback,
                _list_text(title, result),
                _list_markup(
                    result,
                    item_prefix=item_prefix,
                    pager_prefix=pager_prefix,
                    back_data=back_data,
                    item_suffix=item_suffix,
                ),
            )

    async def _sections(tenant_id: UUID, locale: str, page: int) -> CatalogPage | None:
        async with session_factory() as session:
            return await StorefrontService(session).list_sections(tenant_id, locale, page=page)

    async def catalog_command(
        message: Message,
        bot_id: UUID,
        tenant_id: UUID,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        if message.chat.type != "private":
            return
        user = message.from_user
        locale = _resolve_locale(
            client_locale, client_language_context, user.language_code if user else None
        )
        result = await _sections(tenant_id, locale, 1)
        with _locale_ctx(i18n, locale):
            if result is None:
                await message.answer(_("Магазин закрыт."))
                return
            await message.answer(
                _list_text(_("Каталог"), result),
                reply_markup=_list_markup(
                    result, item_prefix=SF_SECTION_PREFIX, pager_prefix=SF_SECTIONS_PAGE_PREFIX
                ),
            )

    async def open_sections(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        page = _parse_page((callback.data or "").removeprefix(SF_SECTIONS_PAGE_PREFIX))
        result = await _sections(tenant_id, locale, page)
        await _show_list(
            callback,
            locale,
            result,
            title=_("Каталог"),
            item_prefix=SF_SECTION_PREFIX,
            pager_prefix=SF_SECTIONS_PAGE_PREFIX,
        )

    async def open_categories(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        parsed = _parse_id_page(callback.data or "", SF_SECTION_PREFIX)
        result = None
        if parsed is not None:
            section_id, page = parsed
            async with session_factory() as session:
                result = await StorefrontService(session).list_categories(
                    tenant_id, section_id, locale, page=page
                )
        await _show_list(
            callback,
            locale,
            result,
            title=_("Категории"),
            item_prefix=SF_CATEGORY_PREFIX,
            pager_prefix=f"{SF_SECTION_PREFIX}{parsed[0].hex}:" if parsed else SF_SECTION_PREFIX,
            back_data=SF_SECTIONS_CALLBACK,
        )

    async def open_subcategories(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        parsed = _parse_id_page(callback.data or "", SF_CATEGORY_PREFIX)
        result = None
        if parsed is not None:
            category_id, page = parsed
            async with session_factory() as session:
                result = await StorefrontService(session).list_subcategories(
                    tenant_id, category_id, locale, page=page
                )
        await _show_list(
            callback,
            locale,
            result,
            title=_("Подкатегории"),
            item_prefix=SF_SUBCATEGORY_PREFIX,
            pager_prefix=f"{SF_CATEGORY_PREFIX}{parsed[0].hex}:" if parsed else SF_CATEGORY_PREFIX,
            back_data=SF_SECTIONS_CALLBACK,
        )

    async def open_products(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        parsed = _parse_id_page(callback.data or "", SF_SUBCATEGORY_PREFIX)
        result = None
        if parsed is not None:
            subcategory_id, page = parsed
            async with session_factory() as session:
                result = await StorefrontService(session).list_products(
                    tenant_id, subcategory_id, locale, page=page
                )
        await _show_list(
            callback,
            locale,
            result,
            title=_("Товары"),
            item_prefix=SF_PRODUCT_PREFIX,
            pager_prefix=(
                f"{SF_SUBCATEGORY_PREFIX}{parsed[0].hex}:" if parsed else SF_SUBCATEGORY_PREFIX
            ),
            back_data=SF_SECTIONS_CALLBACK,
            item_suffix="",
        )

    async def _send_card(
        callback: CallbackQuery,
        bot: Bot,
        bot_id: UUID,
        card: ProductCard,
        text: str,
        markup: InlineKeyboardMarkup,
    ) -> None:
        message = callback.message
        if not isinstance(message, Message):
            return
        if storage is not None and card.media_key:
            key = card.media_key
            caption = _card_text(card, limit=CAPTION_MAX_CHARS)
            # A stale cached file_id is dropped and retried once with fresh bytes (F3).
            for attempt in range(2):
                file_id = _FILE_IDS.get((bot_id, key))
                try:
                    payload: Any = (
                        file_id
                        if file_id is not None
                        else BufferedInputFile(
                            await storage.get(key), filename=key.rsplit("/", 1)[-1]
                        )
                    )
                    sent = await bot.send_photo(
                        message.chat.id, payload, caption=caption, reply_markup=markup
                    )
                except StorageError as error:
                    _log.warning(
                        "storefront_card_media_failed",
                        bot_id=str(bot_id),
                        placement_id=str(card.placement_id),
                        key=key,
                        error_type=type(error).__name__,
                    )
                    break
                except TelegramAPIError as error:
                    if file_id is not None and attempt == 0:
                        _FILE_IDS.pop((bot_id, key), None)
                        continue
                    _log.warning(
                        "storefront_card_media_failed",
                        bot_id=str(bot_id),
                        placement_id=str(card.placement_id),
                        key=key,
                        error_type=type(error).__name__,
                    )
                    break
                else:
                    if file_id is None and sent.photo:
                        while len(_FILE_IDS) >= _FILE_IDS_MAX:
                            _FILE_IDS.pop(next(iter(_FILE_IDS)))
                        _FILE_IDS[(bot_id, key)] = sent.photo[-1].file_id
                    with suppress(TelegramAPIError):
                        await message.delete()
                    return
        await _render(callback, text, markup)

    async def open_card(
        callback: CallbackQuery,
        bot: Bot,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        card: ProductCard | None = None
        placement_id: UUID | None
        try:
            placement_id = UUID((callback.data or "").removeprefix(SF_PRODUCT_PREFIX))
        except ValueError:
            placement_id = None
        if placement_id is not None:
            async with session_factory() as session:
                card = await StorefrontService(session).get_card(tenant_id, placement_id, locale)
        with _locale_ctx(i18n, locale):
            if card is None:
                await _answer(callback, _("Недоступно."))
                return
            await _answer(callback)
            await _send_card(callback, bot, bot_id, card, _card_text(card), _card_markup(card))

    async def buy_stub(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        """Task-08 extension point: the purchase flow replaces this stub."""
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        async with session_factory() as session:
            store_open = await StorefrontService(session).context(tenant_id) is not None
        with _locale_ctx(i18n, locale):
            if not store_open:
                await _answer(callback, _("Недоступно."))
                return
            await _answer(callback, _("Покупка будет доступна в следующей версии."))

    async def topup_stub(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        """Task-09 extension point: the balance top-up flow replaces this stub."""
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        async with session_factory() as session:
            store_open = await StorefrontService(session).context(tenant_id) is not None
        with _locale_ctx(i18n, locale):
            if not store_open:
                await _answer(callback, _("Недоступно."))
                return
            await _answer(callback, _("Пополнение баланса будет доступно в следующей версии."))

    router.message.register(catalog_command, Command("catalog"))
    router.callback_query.register(open_sections, F.data == SF_SECTIONS_CALLBACK)
    router.callback_query.register(topup_stub, F.data == SF_TOPUP_CALLBACK)
    router.callback_query.register(open_sections, F.data.startswith(SF_SECTIONS_PAGE_PREFIX))
    router.callback_query.register(buy_stub, F.data.startswith(SF_BUY_PREFIX))
    router.callback_query.register(open_card, F.data.startswith(SF_PRODUCT_PREFIX))
    router.callback_query.register(open_products, F.data.startswith(SF_SUBCATEGORY_PREFIX))
    router.callback_query.register(open_categories, F.data.startswith(SF_SECTION_PREFIX))
    router.callback_query.register(open_subcategories, F.data.startswith(SF_CATEGORY_PREFIX))
    return router
