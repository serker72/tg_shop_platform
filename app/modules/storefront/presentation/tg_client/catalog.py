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

Mailing entries (task-10, F19 R29) use their own ``sf:mc:``/``sf:ms:``/``sf:mp:``
callbacks: the storefront screen is sent as a NEW message with «Назад» = ``sf:mb``
(the screen is removed, the untouched mailing stays); ``sf:c:``/``sf:sub:`` keep
editing the clicked message in place (older delivered mailings).
"""

from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import structlog
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.i18n import I18n
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.i18n import DEFAULT_LOCALE
from app.core.i18n import gettext as _
from app.modules.billing.models import Balance
from app.modules.bot_manager.models import Customer
from app.modules.bot_manager.repository import CustomerRepository
from app.modules.catalog.service_storefront import (
    CatalogPage,
    ProductCard,
    StorefrontService,
)
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.ports import ActivityLogger
from app.modules.orders.models import Order
from app.modules.orders.service import PURCHASE_MAX_QUANTITY, PurchaseResult, PurchaseService
from app.modules.storefront.presentation.tg_client.keyboards import (
    PROFILE_BACK_CALLBACK,
    SEARCH_QUERY_KEY,
    SF_BUY_OK_PREFIX,
    SF_BUY_PREFIX,
    SF_BUY_QTY_PREFIX,
    SF_CATEGORY_PREFIX,
    SF_MAILING_BACK_CALLBACK,
    SF_MAILING_CATEGORY_PREFIX,
    SF_MAILING_PRODUCT_PREFIX,
    SF_MAILING_SUBCATEGORY_PREFIX,
    SF_PRODUCT_PREFIX,
    SF_SEARCH_CALLBACK,
    SF_SEARCH_CLEAR_CALLBACK,
    SF_SECTION_PREFIX,
    SF_SECTIONS_CALLBACK,
    SF_SECTIONS_PAGE_PREFIX,
    SF_SUBCATEGORY_PREFIX,
    SF_TOPUP_CALLBACK,
    SF_TOPUP_FROM_PRODUCT_PREFIX,
    search_clear_keyboard,
)
from app.modules.storefront.presentation.tg_client.middlewares import LanguageContext
from app.modules.storefront.presentation.tg_client.router import (
    SessionFactory,
    _answer,
    _edit_screen,
    _locale_ctx,
)
from app.modules.storefront.presentation.tg_client.search import (
    MAX_SEARCH_QUERY_LEN,
    CatalogQuery,
    parse_catalog_query,
)
from app.shared_kernel.domain.exceptions import DomainError, EntityNotFoundError
from app.shared_kernel.domain.storage import StorageError, StorageService
from app.shared_kernel.infrastructure.redis_scripts import compare_and_delete
from app.shared_kernel.presentation.pager import pager_state
from app.shared_kernel.presentation.telegram_text import (
    CAPTION_MAX_CHARS as CAPTION_MAX_CHARS,
)
from app.shared_kernel.presentation.telegram_text import (
    TEXT_MAX_CHARS as TEXT_MAX_CHARS,
)
from app.shared_kernel.presentation.telegram_text import truncate_caption, utf16_len

__all__ = ["build_catalog_router"]

_log = structlog.get_logger(__name__)

#: Per-bot Telegram file_id cache of card photos: ``(bot_id, storage_key) -> file_id``.
_FILE_IDS: dict[tuple[UUID, str], str] = {}
_FILE_IDS_MAX = 1000

#: In-flight purchase dedup keys ``(bot_id, telegram_user_id)`` (in-process fast path).
# Purchase/top-up double-press guards: 2-tuples (bot, user) for purchases,
# 3-tuples (bot, user, "topup") for top-ups. Top-ups additionally take the
# cross-worker Redis guard ``topup:inflight:<bot>:<customer>`` (task-01a).
_IN_FLIGHT: set[tuple[Any, ...]] = set()

#: TTL of the one-shot Redis confirmation token (review A1/B1, decision 1A).
_CONFIRM_TTL_SECONDS = 60

#: TTL of the F7 navigation hash ``sf:nav:<bot_id>:<customer_id>`` (task-10 §6).
_NAV_TTL_SECONDS = 3600

#: TTL of the cross-worker top-up in-flight guard (task-01a, Redis SETNX).
_TOPUP_INFLIGHT_TTL_SECONDS = 120
#: F14: how long a consumed manual-amount marker keeps answering with a hint.
_TOPUP_INPUT_USED_TTL_SECONDS = 60

#: Top-up gateways offered to the customer (task-01a/b).
_TOPUP_PROVIDERS = ("btcpay", "cryptobot", "binance")
_TOPUP_GATEWAY_LABELS = {"btcpay": "BTCPay", "cryptobot": "CryptoBot", "binance": "Binance"}
#: Display names of the deposit networks offered per coin (task-01b).
_BINANCE_NETWORK_LABELS = {
    "BTC": "BTC",
    "ETH": "ERC20",
    "TRX": "TRC20",
    "USDT": "TRC20",
    "ZEC": "ZEC",
    "XLM": "Stellar",
    "ADA": "Cardano",
}


def _binance_requisites_text(payment: Any) -> str:
    """Requisites screen (task-01b): exact amount + sender-fee WARNING + memo."""
    from app.modules.billing.topup import BINANCE_QUOTE_TTL_MINUTES

    raw = payment.raw_payload or {}
    memo = str(raw.get("memo") or "")
    memo_line = _("Memo (обязательно): {memo}\n").format(memo=memo) if memo else ""
    usdt_line = (
        _("≈ {usdt} USDT\n").format(usdt=raw.get("usdt_amount")) if raw.get("usdt_amount") else ""
    )
    return _(
        "Переведите РОВНО {amount} {coin} (сеть {network}) на адрес:\n{address}\n{memo_line}"
        "{usdt_line}"
        "⚠️ Учитывайте комиссию на стороне отправителя: зачисление только при ТОЧНОМ "
        "совпадении суммы. Срок действия котировки — {minutes} мин."
    ).format(
        amount=payment.crypto_amount,
        coin=payment.coin,
        network=_BINANCE_NETWORK_LABELS.get(str(raw.get("network")), raw.get("network")),
        address=raw.get("address"),
        memo_line=memo_line,
        usdt_line=usdt_line,
        minutes=BINANCE_QUOTE_TTL_MINUTES,
    )


def _confirm_key(bot_id: UUID, customer_id: UUID, placement_id: UUID, quantity: int) -> str:
    """One-shot purchase token key: (bot, customer, placement, quantity)."""
    return f"purchase:confirm:{bot_id}:{customer_id}:{placement_id.hex}:{quantity}"


class _NoopActivity:
    """Fallback click-log sink when the dispatcher wiring passes none."""

    def log(self, event: Any) -> None:
        """Drop the event (the click-log is best effort by contract)."""


def _parse_uuid(raw: str) -> UUID | None:
    try:
        return UUID(raw)
    except ValueError:
        return None


def _parse_id_qty(data: str, prefix: str) -> tuple[UUID, int] | None:
    """Parse ``<prefix><placement_hex>:<qty>``; forged values are rejected."""
    parts = data.removeprefix(prefix).split(":")
    if len(parts) != 2:
        return None
    placement_id = _parse_uuid(parts[0])
    try:
        quantity = int(parts[1])
    except ValueError:
        return None
    if placement_id is None or quantity < 1 or quantity > PURCHASE_MAX_QUANTITY:
        return None
    return placement_id, quantity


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
    extra_rows: list[list[InlineKeyboardButton]] | None = None,
) -> InlineKeyboardMarkup:
    """task-01h: ``extra_rows`` appends rows below the pager (search button, filter reset)."""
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
    elif item_prefix == SF_SECTION_PREFIX:
        # F12: the catalog root has no parent screen - «В меню» leads to the main
        # menu (the existing ``profile:back`` screen); the click-log middleware
        # records the press like any other callback.
        rows.append([InlineKeyboardButton(text=_("В меню"), callback_data=PROFILE_BACK_CALLBACK)])
    if extra_rows:
        rows.extend(extra_rows)
    return InlineKeyboardMarkup(inline_keyboard=rows)


# W5 п.14: CAPTION_MAX_CHARS / TEXT_MAX_CHARS re-exported from shared_kernel
# (UTF-16 code units, not Python characters).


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
        # W5 п.14: the budget is counted in UTF-16 code units (emoji cost 2).
        budget = limit - utf16_len(head) - utf16_len(tail) - 2  # two "\n" separators
        if utf16_len(description) > budget:
            description = truncate_caption(description, budget) if budget >= 2 else ""
        if description:
            return f"{head}\n{description}\n{tail}"
    return f"{head}\n{tail}"


def _card_markup(card: ProductCard, back_data: str | None = None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if card.available > 0:
        rows.append(
            [
                InlineKeyboardButton(
                    text=_("Купить"), callback_data=f"{SF_BUY_PREFIX}{card.placement_id.hex}"
                )
            ]
        )
    # B2: the card passes its placement so «Назад» of the top-up window returns here.
    rows.append(
        [
            InlineKeyboardButton(
                text=_("Пополнить баланс"),
                callback_data=f"{SF_TOPUP_FROM_PRODUCT_PREFIX}{card.placement_id.hex}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=_("Назад"),
                callback_data=back_data or f"{SF_SUBCATEGORY_PREFIX}{card.subcategory_id.hex}:1",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _is_hex32(value: str) -> bool:
    return len(value) == 32 and all(ch in "0123456789abcdef" for ch in value)


def _topup_source_hex(raw: str) -> str | None:
    """B2: the card origin carried by ``sf:topup…:p:<placement_hex>`` (≤64 bytes)."""
    if ":p:" not in raw:
        return None
    tail = raw.rsplit(":p:", 1)[1]
    return tail if _is_hex32(tail) else None


def _rejection_attrs(exc: BaseException) -> tuple[Any, Any]:
    """``status_code``/``code`` of a provider refusal (task-06 contract); follows a
    ``raise ... from`` wrapper so the attributes survive the service layer."""
    for candidate in (exc, exc.__cause__):
        if (
            getattr(candidate, "status_code", None) is not None
            or getattr(candidate, "code", None) is not None
        ):
            return (
                getattr(candidate, "status_code", None),
                getattr(candidate, "code", None),
            )
    return getattr(exc, "status_code", None), getattr(exc, "code", None)


def _is_dust_rejection(code: Any) -> bool:
    """F17: task-06 contract - ``code == "dust_threshold"``; the normalized-stem match
    stays as a reserve for older refusal messages."""
    if code == "dust_threshold":
        return True
    return "belowthedustthreshold" in re.sub(r"[\s_-]+", "", str(code or "")).lower()


def _topup_underpaid(invoice: Any) -> bool:
    """F23: the provider reports PaidPartial or paid less than the invoice amount.

    ``paid_amount == 0`` is not an underpayment: an invoice nobody paid is a plain
    expiry, whatever the provider puts into the amount fields (must-fix)."""
    if invoice is None:
        return False
    if getattr(invoice, "additional_status", None) == "PaidPartial":
        return True
    paid, due = getattr(invoice, "paid_amount", None), getattr(invoice, "amount", None)
    return paid is not None and due is not None and 0 < paid < due


async def _render(callback: CallbackQuery, text: str, markup: InlineKeyboardMarkup) -> None:
    """Edit the screen in place; a media message (card photo) is replaced instead."""
    message = callback.message
    if not isinstance(message, Message):
        return
    if _has_media(message):
        with suppress(TelegramAPIError):
            await message.delete()
        await message.answer(text, reply_markup=markup)
        return
    await _edit_screen(message, text, markup)


def _has_media(message: Message) -> bool:
    """A media message (card photo etc.) has no text to edit - it is replaced instead."""
    return bool(message.photo or message.video or message.document or message.animation)


def _is_mailing_entry_screen(message: Message) -> bool:
    """F19 (R29): a storefront screen opened from a mailing carries its own «Назад» row.

    A mailing button is generated with the page marker ``:0`` (``sf:mc:<hex>:0`` /
    ``sf:ms:<hex>:0``), while every screen rendered by the client bot carries pages >= 1
    (server-clamped) or the constant ``sf:mb`` - so the mailing message itself is NEVER
    recognised as an entry screen, whatever the button texts are (no text check). The
    check needs no server state and tells the mailing button press (-> NEW message) from
    pagination / F7 re-entry on the entry screen (-> edit in place).
    """
    markup = message.reply_markup
    if not isinstance(markup, InlineKeyboardMarkup) or not markup.inline_keyboard:
        return False
    last_row = markup.inline_keyboard[-1]
    if len(last_row) != 1:
        return False
    data = last_row[0].callback_data or ""
    if data == SF_MAILING_BACK_CALLBACK:
        return True
    for prefix in (SF_MAILING_CATEGORY_PREFIX, SF_MAILING_SUBCATEGORY_PREFIX):
        if data.startswith(prefix):
            parsed = _parse_id_page(data, prefix)
            return parsed is not None and parsed[1] >= 1
    return False


class StorefrontSearchSG(StatesGroup):
    """task-01h: the client types the search query as a plain message."""

    input = State()


async def _active_query(state: FSMContext | None) -> CatalogQuery | None:
    if state is None:
        return None
    data = await state.get_data()
    raw = data.get(SEARCH_QUERY_KEY)
    return parse_catalog_query(str(raw)) if raw else None


async def _query_text(state: FSMContext | None) -> str | None:
    """The active search text for the list header (``None`` without a filter)."""
    if state is None:
        return None
    raw = (await state.get_data()).get(SEARCH_QUERY_KEY)
    return str(raw) if raw else None


SEARCH_SLOT_TTL_SECONDS = 2


async def _take_search_slot(redis: Redis | None, bot_id: UUID, telegram_user_id: int) -> bool:
    """task-01h (review B6): 1 search per 2 s per client - SET NX EX like the captcha
    regenerate slot; without Redis (tests / no infra) the limit is skipped."""
    if redis is None:
        return True
    try:
        return bool(
            await redis.set(
                f"sf:search:slot:{bot_id}:{telegram_user_id}",
                "1",
                nx=True,
                ex=SEARCH_SLOT_TTL_SECONDS,
            )
        )
    except RedisError as error:
        _log.warning("client_bot_search_slot_failed", error=type(error).__name__)
        return True


async def _clear_query(state: FSMContext | None) -> None:
    if state is None:
        return
    await state.update_data({SEARCH_QUERY_KEY: None})


def build_catalog_router(
    session_factory: SessionFactory,
    i18n: I18n | None,
    *,
    storage: StorageService | None = None,
    activity: ActivityLogger | None = None,
    redis: Redis | None = None,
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
        query_text: str | None = None,
        extra_rows: list[list[InlineKeyboardButton]] | None = None,
    ) -> None:
        with _locale_ctx(i18n, locale):
            if result is None:
                await _answer(callback, _("Недоступно."))
                return
            await _answer(callback)
            # task-01h: an active filter is shown in the header and can be reset in place
            if query_text:
                title = f"{title}\n🔎 {query_text}"
                extra_rows = [
                    *(extra_rows or []),
                    [
                        InlineKeyboardButton(
                            text=_("Очистить поиск"), callback_data=SF_SEARCH_CLEAR_CALLBACK
                        )
                    ],
                ]
            await _render(
                callback,
                _list_text(title, result),
                _list_markup(
                    result,
                    item_prefix=item_prefix,
                    pager_prefix=pager_prefix,
                    back_data=back_data,
                    item_suffix=item_suffix,
                    extra_rows=extra_rows,
                ),
            )

    async def _show_mailing_list(
        callback: CallbackQuery,
        locale: str,
        result: CatalogPage | None,
        *,
        title: str,
        item_prefix: str,
        pager_prefix: str,
        item_suffix: str = ":1",
    ) -> None:
        """F19 (R29): a list opened from a mailing button - the mailing is never edited.

        The first entry is sent as a NEW message with «Назад» = ``sf:mb``. Pagination
        and F7 re-entry happen on that very screen (it carries the ``sf:mb`` row) and
        edit it in place, so no duplicate screens pile up. A photo card (media) met on
        that path is replaced with a new message instead - a media message has no text
        to edit.
        """
        message = callback.message
        with _locale_ctx(i18n, locale):
            if result is None or not isinstance(message, Message):
                await _answer(callback, _("Недоступно."))
                return
            await _answer(callback)
            markup = _list_markup(
                result,
                item_prefix=item_prefix,
                pager_prefix=pager_prefix,
                back_data=SF_MAILING_BACK_CALLBACK,
                item_suffix=item_suffix,
            )
            if _is_mailing_entry_screen(message):
                if not _has_media(message):
                    await _edit_screen(message, _list_text(title, result), markup)
                    return
                # F7 «Назад» from a photo card (the ``_render`` pattern): replace the
                # media screen with a new message; it carries ``sf:mb`` again.
                with suppress(TelegramAPIError):
                    await message.delete()
            await message.answer(_list_text(title, result), reply_markup=markup)

    async def _sections(
        tenant_id: UUID, locale: str, page: int, query: CatalogQuery | None = None
    ) -> CatalogPage | None:
        async with session_factory() as session:
            return await StorefrontService(session).list_sections(
                tenant_id, locale, page=page, query=query
            )

    async def _nav_update(
        bot_id: UUID,
        tenant_id: UUID,
        telegram_user_id: int,
        *,
        level: str,
        current: str | None,
        parent: str | None = None,
        fallback: str | None = None,
    ) -> str | None:
        """F7 (task-10 §6): Redis back-pointers carrying the parent's current page.

        Every screen stores its FULL callback with the server-clamped page in
        ``cur:<level>`` of the hash ``sf:nav:<bot_id>:<customer_id>`` (TTL 3600 s,
        refreshed on each render/pagination). Entering a child reads the parent's
        ``cur:`` entry as the back target - last-path-wins for the M2M level.
        Redis down / expired key / unknown customer -> the legacy fallback
        (root / page 1); navigation never breaks. Cross-worker: Redis only.
        """
        if redis is None:
            return fallback
        try:
            customer_id = await _customer_id_of(tenant_id, telegram_user_id)
            if customer_id is None:
                return fallback
            key = f"sf:nav:{bot_id}:{customer_id}"
            back: str | None = None
            if parent is not None:
                raw = await redis.hget(key, f"cur:{parent}")
                back = raw.decode() if isinstance(raw, bytes) else raw
            if current is not None:
                # fix-1: hset+expire atomically (no key without TTL on a crash).
                async with redis.pipeline(transaction=True) as pipe:
                    pipe.hset(key, f"cur:{level}", current)
                    pipe.expire(key, _NAV_TTL_SECONDS)
                    await pipe.execute()
            return back or fallback
        except RedisError as error:
            _log.warning("storefront_nav_redis_failed", error_type=type(error).__name__)
            return fallback

    async def catalog_command(
        message: Message,
        bot_id: UUID,
        tenant_id: UUID,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
        state: FSMContext | None = None,
    ) -> None:
        if message.chat.type != "private":
            return
        user = message.from_user
        locale = _resolve_locale(
            client_locale, client_language_context, user.language_code if user else None
        )
        # review A5: /catalog drops the input state but KEEPS the active filter (the
        # client may return to the filtered tree from the profile); the filter is
        # dropped by /start and by «Очистить поиск»
        if state is not None:
            await state.set_state(None)
        result = await _sections(tenant_id, locale, 1, await _active_query(state))
        if result is not None and user is not None:
            await _nav_update(
                bot_id,
                tenant_id,
                user.id,
                level="sections",
                current=f"{SF_SECTIONS_PAGE_PREFIX}{result.page}",
            )
        with _locale_ctx(i18n, locale):
            if result is None:
                await message.answer(_("Магазин закрыт."))
                return
            query_text = await _query_text(state)
            title = _("Каталог") if not query_text else f"{_('Каталог')}\n🔎 {query_text}"
            extra = [[InlineKeyboardButton(text=_("🔎 Поиск"), callback_data=SF_SEARCH_CALLBACK)]]
            if query_text:
                extra.append(
                    [
                        InlineKeyboardButton(
                            text=_("Очистить поиск"), callback_data=SF_SEARCH_CLEAR_CALLBACK
                        )
                    ]
                )
            await message.answer(
                _list_text(title, result),
                reply_markup=_list_markup(
                    result,
                    item_prefix=SF_SECTION_PREFIX,
                    pager_prefix=SF_SECTIONS_PAGE_PREFIX,
                    extra_rows=extra,
                ),
            )

    async def open_sections(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        state: FSMContext | None = None,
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
        query = await _active_query(state)
        result = await _sections(tenant_id, locale, page, query)
        if result is not None:
            await _nav_update(
                bot_id,
                tenant_id,
                callback.from_user.id,
                level="sections",
                current=f"{SF_SECTIONS_PAGE_PREFIX}{result.page}",
            )
        query_text = (await state.get_data()).get(SEARCH_QUERY_KEY) if state is not None else None
        await _show_list(
            callback,
            locale,
            result,
            title=_("Каталог"),
            item_prefix=SF_SECTION_PREFIX,
            pager_prefix=SF_SECTIONS_PAGE_PREFIX,
            query_text=str(query_text) if query_text else None,
            extra_rows=[
                [InlineKeyboardButton(text=_("🔎 Поиск"), callback_data=SF_SEARCH_CALLBACK)]
            ],
        )

    async def open_categories(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        state: FSMContext | None = None,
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
                    tenant_id, section_id, locale, page=page, query=await _active_query(state)
                )
        back = SF_SECTIONS_CALLBACK
        if result is not None and parsed is not None:
            back = (
                await _nav_update(
                    bot_id,
                    tenant_id,
                    callback.from_user.id,
                    level="categories",
                    current=f"{SF_SECTION_PREFIX}{parsed[0].hex}:{result.page}",
                    parent="sections",
                    fallback=SF_SECTIONS_CALLBACK,
                )
                or SF_SECTIONS_CALLBACK
            )
        await _show_list(
            callback,
            locale,
            result,
            title=_("Категории"),
            item_prefix=SF_CATEGORY_PREFIX,
            query_text=await _query_text(state),
            pager_prefix=f"{SF_SECTION_PREFIX}{parsed[0].hex}:" if parsed else SF_SECTION_PREFIX,
            back_data=back,
        )

    async def open_subcategories(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        state: FSMContext | None = None,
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
                    tenant_id, category_id, locale, page=page, query=await _active_query(state)
                )
        back = SF_SECTIONS_CALLBACK
        if result is not None and parsed is not None:
            back = (
                await _nav_update(
                    bot_id,
                    tenant_id,
                    callback.from_user.id,
                    level="subcategories",
                    current=f"{SF_CATEGORY_PREFIX}{parsed[0].hex}:{result.page}",
                    parent="categories",
                    fallback=SF_SECTIONS_CALLBACK,
                )
                or SF_SECTIONS_CALLBACK
            )
        await _show_list(
            callback,
            locale,
            result,
            title=_("Подкатегории"),
            item_prefix=SF_SUBCATEGORY_PREFIX,
            query_text=await _query_text(state),
            pager_prefix=f"{SF_CATEGORY_PREFIX}{parsed[0].hex}:" if parsed else SF_CATEGORY_PREFIX,
            back_data=back,
        )

    async def _send_subcategory_photo(
        callback: CallbackQuery, tenant_id: UUID, result: CatalogPage | None
    ) -> None:
        """task-01g (review B1): the card photo of the subcategory precedes its product list;
        no photo -> the plain list as before. The bytes come from the storage (file_id cached)."""
        key = getattr(result, "media_key", None) if result is not None else None
        if not key or storage is None:
            return
        message = callback.message
        if not isinstance(message, Message):
            return
        file_id = _FILE_IDS.get((tenant_id, key))
        try:
            payload: Any = (
                file_id
                if file_id is not None
                else BufferedInputFile(await storage.get(key), filename=key.rsplit("/", 1)[-1])
            )
            bot = callback.bot
            if bot is None:
                return
            sent = await bot.send_photo(message.chat.id, payload)
            if sent.photo:
                _FILE_IDS[(tenant_id, key)] = sent.photo[-1].file_id
        except TelegramAPIError:
            with suppress(Exception):
                _FILE_IDS.pop((tenant_id, key), None)

    async def open_products(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        state: FSMContext | None = None,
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
                    tenant_id, subcategory_id, locale, page=page, query=await _active_query(state)
                )
        back = SF_SECTIONS_CALLBACK
        if result is not None and parsed is not None:
            back = (
                await _nav_update(
                    bot_id,
                    tenant_id,
                    callback.from_user.id,
                    level="products",
                    current=f"{SF_SUBCATEGORY_PREFIX}{parsed[0].hex}:{result.page}",
                    parent="subcategories",
                    fallback=SF_SECTIONS_CALLBACK,
                )
                or SF_SECTIONS_CALLBACK
            )
        await _send_subcategory_photo(callback, tenant_id, result)
        await _show_list(
            callback,
            locale,
            result,
            title=_("Позиции"),
            item_prefix=SF_PRODUCT_PREFIX,
            query_text=await _query_text(state),
            pager_prefix=(
                f"{SF_SUBCATEGORY_PREFIX}{parsed[0].hex}:" if parsed else SF_SUBCATEGORY_PREFIX
            ),
            back_data=back,
            item_suffix="",
        )

    async def _send_card(
        callback: CallbackQuery,
        bot: Bot,
        bot_id: UUID,
        card: ProductCard,
        text: str,
        markup: InlineKeyboardMarkup,
        *,
        delete_source: bool = True,
    ) -> None:
        """Photo card (or text fallback); ``delete_source=False`` keeps the clicked message
        (F19 R29: a mailing entry card is a NEW message, the mailing is never deleted)."""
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
                    if delete_source:
                        with suppress(TelegramAPIError):
                            await message.delete()
                    return
        if delete_source:
            await _render(callback, text, markup)
        else:
            await message.answer(text, reply_markup=markup)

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
            back = await _nav_update(
                bot_id,
                tenant_id,
                callback.from_user.id,
                level="card",
                current=None,
                parent="products",
                fallback=f"{SF_SUBCATEGORY_PREFIX}{card.subcategory_id.hex}:1",
            )
            await _send_card(
                callback, bot, bot_id, card, _card_text(card), _card_markup(card, back_data=back)
            )

    async def open_mailing_product(
        callback: CallbackQuery,
        bot: Bot,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        """task-10 p.2: ``sf:mp:<product_hex>`` mailing entry - first live placement wins.

        F19 R29: the card is a NEW message; «Назад» = ``sf:mb`` goes back to the mailing
        (a mailing entry has no browsing parent, never a stale ``cur:products``).
        """
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        product_id = _parse_uuid((callback.data or "").removeprefix(SF_MAILING_PRODUCT_PREFIX))
        card: ProductCard | None = None
        if product_id is not None:
            async with session_factory() as session:
                card = await StorefrontService(session).get_card_by_product(
                    tenant_id, product_id, locale
                )
        with _locale_ctx(i18n, locale):
            if card is None:
                await _answer(callback, _("Недоступно."))
                return
            await _answer(callback)
            await _send_card(
                callback,
                bot,
                bot_id,
                card,
                _card_text(card),
                _card_markup(card, back_data=SF_MAILING_BACK_CALLBACK),
                delete_source=False,
            )

    async def open_mailing_categories(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        """F19 (R29): ``sf:mc:<category_hex>:<page>`` - subcategories of a mailing category.

        Mailing buttons carry the ``:0`` marker (first page, server-clamped to 1); pages
        >= 1 come from the pager / F7 re-entry on the entry screen.
        """
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        parsed = _parse_id_page(callback.data or "", SF_MAILING_CATEGORY_PREFIX)
        result = None
        if parsed is not None:
            category_id, page = parsed
            async with session_factory() as session:
                result = await StorefrontService(session).list_subcategories(
                    tenant_id, category_id, locale, page=page
                )
        if result is not None and parsed is not None:
            # F7: the mailing entry is the root of its own path - the «Назад» of the
            # products level opened from this list re-enters through sf:mc (last-path-wins).
            await _nav_update(
                bot_id,
                tenant_id,
                callback.from_user.id,
                level="subcategories",
                current=f"{SF_MAILING_CATEGORY_PREFIX}{parsed[0].hex}:{result.page}",
            )
        await _show_mailing_list(
            callback,
            locale,
            result,
            title=_("Подкатегории"),
            item_prefix=SF_SUBCATEGORY_PREFIX,
            pager_prefix=(
                f"{SF_MAILING_CATEGORY_PREFIX}{parsed[0].hex}:"
                if parsed
                else SF_MAILING_CATEGORY_PREFIX
            ),
        )

    async def open_mailing_subcategories(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        """F19 (R29): ``sf:ms:<subcategory_hex>:<page>`` - products of a mailing subcategory.

        Mailing buttons carry the ``:0`` marker (first page, server-clamped to 1); pages
        >= 1 come from the pager / F7 re-entry on the entry screen.
        """
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        parsed = _parse_id_page(callback.data or "", SF_MAILING_SUBCATEGORY_PREFIX)
        result = None
        if parsed is not None:
            subcategory_id, page = parsed
            async with session_factory() as session:
                result = await StorefrontService(session).list_products(
                    tenant_id, subcategory_id, locale, page=page
                )
        if result is not None and parsed is not None:
            # F7: the entry is the root of its own path (a product card opened from this
            # list keeps its own subcategory page as the back target).
            await _nav_update(
                bot_id,
                tenant_id,
                callback.from_user.id,
                level="products",
                current=f"{SF_MAILING_SUBCATEGORY_PREFIX}{parsed[0].hex}:{result.page}",
            )
        await _show_mailing_list(
            callback,
            locale,
            result,
            title=_("Позиции"),
            item_prefix=SF_PRODUCT_PREFIX,
            pager_prefix=(
                f"{SF_MAILING_SUBCATEGORY_PREFIX}{parsed[0].hex}:"
                if parsed
                else SF_MAILING_SUBCATEGORY_PREFIX
            ),
            item_suffix="",
        )

    async def mailing_back(callback: CallbackQuery, event_chat: Chat | None = None) -> None:
        """F19 (R29): ``sf:mb`` - «Назад» of a mailing-entry screen.

        Telegram cannot scroll to an arbitrary message: the entry screen is removed so
        the untouched mailing message is the last one in the chat again.
        """
        message = callback.message
        await _answer(callback)
        if event_chat is None or event_chat.type != "private" or not isinstance(message, Message):
            return
        with suppress(TelegramAPIError):
            await message.delete()

    async def buy_start(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        """task-08: quantity choice (finite) or straight confirmation (unlimited)."""
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        placement_id = _parse_uuid((callback.data or "").removeprefix(SF_BUY_PREFIX))
        card: ProductCard | None = None
        balance = Decimal("0.00")
        if placement_id is not None:
            async with session_factory() as session:
                card = await StorefrontService(session).get_card(tenant_id, placement_id, locale)
                balance = await _balance_of(session, tenant_id, callback.from_user.id)
        with _locale_ctx(i18n, locale):
            if card is None or card.available == 0:
                await _answer(callback, _("Недоступно."))
                return
            if card.is_unlimited:
                if not await _issue_token(callback, bot_id, tenant_id, card, 1):
                    await _answer(callback, _("Покупка не удалась, попробуйте позже."))
                    return
                await _answer(callback)
                await _render(callback, _confirm_text(card, 1, balance), _confirm_markup(card, 1))
            else:
                await _answer(callback)
                text = "\n".join(
                    [
                        _("Выберите количество"),
                        card.name or "—",
                        _("Цена: {price} {currency}").format(
                            price=card.price, currency=card.currency
                        ),
                        _("Доступно: {count}").format(count=card.available),
                    ]
                )
                await _render(callback, text, _quantity_markup(card))

    async def _balance_of(session: AsyncSession, tenant_id: UUID, telegram_user_id: int) -> Decimal:
        amount = await session.scalar(
            select(Balance.amount)
            .join(Customer, Customer.id == Balance.customer_id)
            .where(
                Balance.tenant_id == tenant_id,
                Customer.tenant_id == tenant_id,
                Customer.telegram_user_id == telegram_user_id,
            )
        )
        return amount if amount is not None else Decimal("0.00")

    async def _issue_token(
        callback: CallbackQuery, bot_id: UUID, tenant_id: UUID, card: ProductCard, quantity: int
    ) -> bool:
        """One-shot confirmation token (Redis SETNX + TTL, cross-worker dedup).

        SETNX never overwrites a live slot: a second confirm screen keeps the
        existing token, so a stale sf:buyok cannot consume a newer total. The
        price_changed path runs AFTER GETDEL (slot empty) and re-issues freely.
        W5 п.15в: a busy slot with the SAME total gets its TTL refreshed (expire
        only, value untouched); a foreign total is never extended or overwritten.
        """
        if redis is None:
            return False
        user = callback.from_user
        async with session_factory.begin() as session:
            # first_bot_id stays untouched: attribution belongs to the /start upsert
            # (the bot_id kwarg here may be a synthetic id in tests, FK to bots).
            customer = await CustomerRepository(session).upsert(
                tenant_id, user.id, user.username, None
            )
        total = (card.price * quantity).quantize(Decimal("0.01"))
        key = _confirm_key(bot_id, customer.id, card.placement_id, quantity)
        try:
            created = await redis.set(key, str(total), nx=True, ex=_CONFIRM_TTL_SECONDS)
            if created:
                return True
            # Slot busy: keep the existing token; a stale total is resolved by the
            # price_changed re-confirmation (GETDEL empties the slot first).
            raw = await redis.get(key)
            if raw is None:
                return False  # the slot expired between SETNX and GET
            stored = raw.decode() if isinstance(raw, bytes) else str(raw)
            if stored == str(total):
                # Same total: refresh the TTL so the token does not expire while
                # the user is looking at the re-rendered confirm screen.
                await redis.expire(key, _CONFIRM_TTL_SECONDS)
            return True
        except RedisError as error:
            _log.error("purchase_token_redis_failed", error_type=type(error).__name__)
            return False

    def _quantity_markup(card: ProductCard) -> InlineKeyboardMarkup:
        rows: list[list[InlineKeyboardButton]] = [
            [
                InlineKeyboardButton(
                    text=str(quantity),
                    callback_data=f"{SF_BUY_QTY_PREFIX}{card.placement_id.hex}:{quantity}",
                )
                for quantity in range(1, min(card.available, 5) + 1)
            ]
        ]
        rows.append(
            [
                InlineKeyboardButton(
                    text=_("Назад"),
                    callback_data=f"{SF_PRODUCT_PREFIX}{card.placement_id.hex}",
                )
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _confirm_text(card: ProductCard, quantity: int, balance: Decimal) -> str:
        total = (card.price * quantity).quantize(Decimal("0.01"))
        return "\n".join(
            [
                _("Подтвердите покупку"),
                card.name or "—",
                _("Количество: {count}").format(count=quantity),
                _("Итого: {total} {currency}").format(total=total, currency=card.currency),
                _("Баланс: {balance} {currency}").format(balance=balance, currency=card.currency),
            ]
        )

    def _confirm_markup(card: ProductCard, quantity: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=_("Подтвердить"),
                        callback_data=(f"{SF_BUY_OK_PREFIX}{card.placement_id.hex}:{quantity}"),
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=_("Назад"),
                        callback_data=f"{SF_PRODUCT_PREFIX}{card.placement_id.hex}",
                    )
                ],
            ]
        )

    async def buy_quantity(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        """Quantity chosen: show the confirmation with the total price and balance."""
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        parsed = _parse_id_qty(callback.data or "", SF_BUY_QTY_PREFIX)
        card: ProductCard | None = None
        balance = Decimal("0.00")
        quantity = parsed[1] if parsed is not None else 1
        if parsed is not None:
            async with session_factory() as session:
                card = await StorefrontService(session).get_card(tenant_id, parsed[0], locale)
                balance = await _balance_of(session, tenant_id, callback.from_user.id)
            if card is not None and (
                quantity > card.available or (card.is_unlimited and quantity != 1)
            ):
                card = None
        with _locale_ctx(i18n, locale):
            if card is None:
                await _answer(callback, _("Недоступно."))
                return
            if not await _issue_token(callback, bot_id, tenant_id, card, quantity):
                await _answer(callback, _("Покупка не удалась, попробуйте позже."))
                return
            await _answer(callback)
            await _render(
                callback,
                _confirm_text(card, quantity, balance),
                _confirm_markup(card, quantity),
            )

    def _success_text(result: PurchaseResult) -> str:
        order = result.order
        return "\n".join(
            [
                _("Покупка выполнена!"),
                f"{result.product_name} × {order.quantity}",
                _("Итого: {total} {currency}").format(
                    total=order.total_amount, currency=order.currency
                ),
                _("Остаток: {balance} {currency}").format(
                    balance=result.balance_after, currency=order.currency
                ),
            ]
        )

    async def _purchase_failure(callback: CallbackQuery, code: str, placement_id: UUID) -> None:
        if code == "insufficient_funds":
            await _answer(callback)
            await _render(
                callback,
                _("Недостаточно средств. Пополните баланс."),
                InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=_("Пополнить баланс"), callback_data=SF_TOPUP_CALLBACK
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=_("Назад"),
                                callback_data=f"{SF_PRODUCT_PREFIX}{placement_id.hex}",
                            )
                        ],
                    ]
                ),
            )
        elif code == "not_enough_items":
            await _answer(callback, _("Товар закончился."))
        elif code == "buy_disabled":
            await _answer(callback, _("Покупки в магазине отключены."))
        elif code == "invalid_price":
            await _answer(callback, _("Цена позиции некорректна. Обратитесь к администратору."))
        elif code in ("store_closed", "product_not_found", "invalid_quantity"):
            await _answer(callback, _("Недоступно."))
        else:
            await _answer(callback, _("Покупка не удалась, попробуйте позже."))

    async def _deliver_items(
        callback: CallbackQuery, bot: Bot, bot_id: UUID, result: PurchaseResult
    ) -> bool:
        """Send the media of the purchased units; ``False`` means a final failure.

        The purchase is already committed: a delivery failure never rolls money
        back (review A3/B3). TelegramRetryAfter is slept out (max 2 retries); a
        stale cached file_id is retried once with fresh bytes.
        """
        message = callback.message
        if not isinstance(message, Message) or storage is None:
            return True
        all_ok = True
        for item in result.items:
            media = item.media if isinstance(item.media, dict) else {}
            files = media.get("files", [])
            if not isinstance(files, list):
                continue
            for ref in files:
                if not isinstance(ref, dict):
                    continue
                key = ref.get("key")
                if not isinstance(key, str) or not key:
                    continue
                kind = ref.get("kind", "photo")
                caption = truncate_caption(item.description) if item.description else None
                delivered = False
                tried_fresh = False
                error_type: str | None = None
                for attempt in range(3):
                    file_id = _FILE_IDS.get((bot_id, key))
                    try:
                        payload: Any = (
                            file_id
                            if file_id is not None
                            else BufferedInputFile(
                                await storage.get(key), filename=key.rsplit("/", 1)[-1]
                            )
                        )
                        if kind == "video":
                            sent = await bot.send_video(message.chat.id, payload, caption=caption)
                        else:
                            sent = await bot.send_photo(message.chat.id, payload, caption=caption)
                    except TelegramRetryAfter as error:
                        error_type = type(error).__name__
                        if attempt < 2:
                            await asyncio.sleep(error.retry_after)
                            continue
                        break
                    except StorageError as error:
                        error_type = type(error).__name__
                        break
                    except TelegramAPIError as error:
                        error_type = type(error).__name__
                        if file_id is not None and not tried_fresh:
                            _FILE_IDS.pop((bot_id, key), None)
                            tried_fresh = True
                            continue
                        break
                    else:
                        new_id = None
                        if sent.photo:
                            new_id = sent.photo[-1].file_id
                        elif sent.video:
                            new_id = sent.video.file_id
                        if file_id is None and new_id:
                            while len(_FILE_IDS) >= _FILE_IDS_MAX:
                                _FILE_IDS.pop(next(iter(_FILE_IDS)))
                            _FILE_IDS[(bot_id, key)] = new_id
                        delivered = True
                        break
                if not delivered:
                    # W5-fix B3: one post-loop warning covers EVERY failure exit,
                    # including the loop exhausting right after a stale-file_id pop
                    # (same event name/fields as the former inline logs).
                    _log.warning("purchase_delivery_failed", key=key, error_type=error_type)
                    all_ok = False
        return all_ok

    async def _reconfirm_price(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        placement_id: UUID,
        quantity: int,
        locale: str,
    ) -> None:
        """Price changed between screens (review B6): fresh confirm + new token."""
        async with session_factory() as session:
            card = await StorefrontService(session).get_card(tenant_id, placement_id, locale)
            balance = await _balance_of(session, tenant_id, callback.from_user.id)
        if (
            card is None
            or card.available == 0
            or quantity > card.available
            or (card.is_unlimited and quantity != 1)
        ):
            await _answer(callback, _("Цена изменилась. Товар больше недоступен."))
            return
        if not await _issue_token(callback, bot_id, tenant_id, card, quantity):
            await _answer(callback, _("Покупка не удалась, попробуйте позже."))
            return
        await _answer(callback, _("Цена изменилась, подтвердите заново."))
        await _render(
            callback, _confirm_text(card, quantity, balance), _confirm_markup(card, quantity)
        )

    async def buy_confirm(
        callback: CallbackQuery,
        bot: Bot,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
        telegram_bot_id: int = 0,
    ) -> None:
        """Atomic purchase; one-shot Redis token + in-flight fast path (fix-wave A1)."""
        if event_chat is None or event_chat.type != "private":
            return
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        parsed = _parse_id_qty(callback.data or "", SF_BUY_OK_PREFIX)
        if parsed is None:
            with _locale_ctx(i18n, locale):
                await _answer(callback, _("Недоступно."))
            return
        placement_id, quantity = parsed
        key = (bot_id, callback.from_user.id)
        if key in _IN_FLIGHT:
            with _locale_ctx(i18n, locale):
                await _answer(callback, _("Покупка уже обрабатывается…"))
            return
        _IN_FLIGHT.add(key)
        try:
            # One-shot token: GETDEL is atomic across workers (review A1/B1).
            expected_total: Decimal | None = None
            if redis is not None:
                async with session_factory() as session:
                    customer_id = await session.scalar(
                        select(Customer.id).where(
                            Customer.tenant_id == tenant_id,
                            Customer.telegram_user_id == callback.from_user.id,
                        )
                    )
                if customer_id is not None:
                    try:
                        raw = await redis.getdel(
                            _confirm_key(bot_id, customer_id, placement_id, quantity)
                        )
                    except RedisError as error:
                        _log.error("purchase_token_redis_failed", error_type=type(error).__name__)
                        with _locale_ctx(i18n, locale):
                            await _answer(callback, _("Покупка не удалась, попробуйте позже."))
                        return
                    if raw is not None:
                        expected_total = Decimal(
                            raw.decode() if isinstance(raw, bytes) else str(raw)
                        )
            if expected_total is None:
                with _locale_ctx(i18n, locale):
                    await _answer(
                        callback,
                        _("Подтверждение устарело или уже использовано. Откройте позицию заново."),
                    )
                return
            result: PurchaseResult | None = None
            failure = ""
            try:
                async with session_factory() as session:
                    service = PurchaseService(
                        session,
                        audit=SqlAuditLogger(),
                        activity=activity if activity is not None else _NoopActivity(),
                        tenant_log=_tenant_log_for(session),
                    )
                    result = await service.purchase(
                        tenant_id,
                        callback.from_user.id,
                        placement_id,
                        quantity,
                        telegram_bot_id=telegram_bot_id,
                        lang=locale,
                        expected_total=expected_total,
                    )
            except (DomainError, EntityNotFoundError) as error:
                failure = str(getattr(error, "code", "") or "")
            with _locale_ctx(i18n, locale):
                if result is None:
                    if failure == "price_changed":
                        await _reconfirm_price(
                            callback, bot_id, tenant_id, placement_id, quantity, locale
                        )
                    else:
                        await _purchase_failure(callback, failure, placement_id)
                    return
                # F13: acknowledge the press BEFORE the media delivery - MinIO + send_photo
                # take 1.4-2.6 s and the button must not spin all that time.
                await _answer(callback)
                # Delivery first: the success screen only after the goods are sent.
                delivered = await _deliver_items(callback, bot, bot_id, result)
                if delivered:
                    # task-10 §7: mark the order delivered (short tx after the purchase commit).
                    try:
                        async with session_factory.begin() as mark_session:
                            await mark_session.execute(
                                update(Order)
                                .where(Order.id == result.order.id)
                                .values(delivered_at=datetime.now(UTC))
                            )
                    except SQLAlchemyError as error:
                        _log.warning(
                            "purchase_delivered_mark_failed",
                            order_id=str(result.order.id),
                            error_type=type(error).__name__,
                        )
                markup = InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=_("Каталог"), callback_data=SF_SECTIONS_CALLBACK
                            )
                        ]
                    ]
                )
                if delivered:
                    await _render(callback, _success_text(result), markup)
                else:
                    _log.error(
                        "purchase_delivery_failed_final",
                        order_id=str(result.order.id),
                        tenant_id=str(tenant_id),
                    )
                    await _render(
                        callback,
                        _("Оплата прошла, но товар не доставлен. Обратитесь к администратору."),
                        markup,
                    )
        finally:
            _IN_FLIGHT.discard(key)

    async def search_open(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
        state: FSMContext | None = None,
    ) -> None:
        """«🔎 Поиск»: ask for the query and remember the input state. A pending manual
        top-up amount wait (``sf:topup:txid``) is not interrupted (review B13)."""
        locale = _resolve_locale(
            client_locale, client_language_context, callback.from_user.language_code
        )
        if state is not None:
            current = await state.get_state()
            if current is not None and str(getattr(current, "state", current)).startswith("Topup"):
                await _answer(callback, _("Сначала завершите пополнение или отмените его."))
                return
            await state.set_state(None)
            await state.update_data({SEARCH_QUERY_KEY: None})
            await state.set_state(StorefrontSearchSG.input)
        with _locale_ctx(i18n, locale):
            await _answer(callback)
            if callback.message is not None:
                await callback.message.answer(_("Введите название или цену (например, 100-500):"))

    async def search_input(
        message: Message,
        bot_id: UUID,
        tenant_id: UUID,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
        state: FSMContext | None = None,
    ) -> None:
        """The typed query: rate-limited, length-checked, parsed, stored as the filter
        and applied to the whole catalog tree (the filtered root is shown)."""
        if state is None or await state.get_state() != StorefrontSearchSG.input:
            return
        if not await _take_search_slot(
            redis, bot_id, message.from_user.id if message.from_user else 0
        ):
            with _locale_ctx(i18n, _resolve_locale(client_locale, client_language_context, None)):
                await message.answer(_("Слишком много запросов, подождите пару секунд."))
            return
        raw = (message.text or "").strip()
        if len(raw) > MAX_SEARCH_QUERY_LEN:
            with _locale_ctx(i18n, _resolve_locale(client_locale, client_language_context, None)):
                await message.answer(_("Слишком длинный запрос."))
            return
        locale = _resolve_locale(
            client_locale,
            client_language_context,
            message.from_user.language_code if message.from_user else None,
        )
        query = parse_catalog_query(raw)
        if not query.text and not query.has_price:
            with _locale_ctx(i18n, locale):
                await message.answer(_("Введите название или цену (например, 100-500):"))
            return
        # review B8: leave the input state BEFORE writing the filter (no race with a
        # concurrent update that could still see the input state)
        await state.set_state(None)
        await state.update_data({SEARCH_QUERY_KEY: raw})
        _log.info(
            "client_bot_catalog_search",
            text_len=len(query.text),
            has_price=query.has_price,
        )
        async with session_factory() as session:
            result = await StorefrontService(session).list_sections(
                tenant_id, locale, page=1, query=query
            )
        with _locale_ctx(i18n, locale):
            if result is None:
                await message.answer(_("Недоступно."))
                return
            if not result.entries:
                await message.answer(_("Ничего не найдено."), reply_markup=search_clear_keyboard())
                return
            header = (
                raw if len(raw) <= MAX_SEARCH_QUERY_LEN else raw[: MAX_SEARCH_QUERY_LEN - 1] + "…"
            )
            await message.answer(
                _list_text(f"{_('Каталог')}\n🔎 {header}", result),
                reply_markup=_list_markup(
                    result,
                    item_prefix=SF_SECTION_PREFIX,
                    pager_prefix=SF_SECTIONS_PAGE_PREFIX,
                    extra_rows=[
                        [
                            InlineKeyboardButton(
                                text=_("🔎 Поиск"), callback_data=SF_SEARCH_CALLBACK
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                text=_("Очистить поиск"), callback_data=SF_SEARCH_CLEAR_CALLBACK
                            )
                        ],
                    ],
                ),
            )
        await _nav_update(
            bot_id,
            tenant_id,
            message.from_user.id if message.from_user else 0,
            level="sections",
            current=f"{SF_SECTIONS_PAGE_PREFIX}1",
        )

    async def search_clear(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        client_locale: str | None = None,
        client_language_context: LanguageContext | None = None,
        state: FSMContext | None = None,
    ) -> None:
        """``sf:search:clear``: drop the filter and show the plain catalog; a forged clear
        without a filter is a no-op (the service is not called)."""
        query = await _active_query(state)
        if query is None:
            await _answer(callback)
            return
        if state is not None:
            await state.set_state(None)
        await _clear_query(state)
        await open_sections(
            callback,
            bot_id,
            tenant_id,
            state,
            callback.message.chat if callback.message else None,
            client_locale,
            client_language_context,
        )

    router.callback_query.register(search_open, F.data == SF_SEARCH_CALLBACK)
    router.callback_query.register(search_clear, F.data == SF_SEARCH_CLEAR_CALLBACK)
    # review A5: only plain text (never a command) reaches the search input state
    router.message.register(
        search_input,
        StorefrontSearchSG.input,
        F.text & ~F.text.startswith("/"),
    )
    router.message.register(catalog_command, Command("catalog"))
    router.callback_query.register(open_sections, F.data == SF_SECTIONS_CALLBACK)

    def _outbox_for(current: Any) -> Any:
        """Outbox broker for the session's engine (sessions may be bound to a
        Connection in tests - ``get_bind()`` always yields the sync Engine)."""
        from sqlalchemy.ext.asyncio import AsyncEngine

        from app.shared_kernel.infrastructure.outbox import build_outbox_broker

        bind = current.get_bind()
        if isinstance(bind, AsyncEngine):
            return build_outbox_broker(bind)
        # sync Engine (has .url) or Connection (fall back to its .engine)
        sync_engine = bind if hasattr(bind, "url") else bind.engine
        return build_outbox_broker(AsyncEngine(sync_engine))

    def _tenant_log_for(current: Any) -> Any:
        """Tenant log publisher on the session's outbox (milestone III, ``tenant.logs``)."""
        from app.shared_kernel.infrastructure.tenant_log_events import TenantLogPublisher

        return TenantLogPublisher(_outbox_for(current))

    async def topup_menu(callback: CallbackQuery, **data: Any) -> None:
        from app.modules.storefront.presentation.tg_client.keyboards import (
            PROFILE_CALLBACK as _PROFILE,
        )

        tenant_id = data.get("tenant_id")
        if tenant_id is None or callback.message is None:
            await callback.answer()
            return
        from app.modules.catalog.service_storefront import StorefrontService

        # B2: contextual «Назад» - the card passes its placement (sf:topup:p:<hex>),
        # everything else (Profile, insufficient-funds screen) falls back to the Profile.
        source_hex = _topup_source_hex(callback.data or "")
        back_data = f"{SF_PRODUCT_PREFIX}{source_hex}" if source_hex else _PROFILE
        source_suffix = f":p:{source_hex}" if source_hex else ""

        async with session_factory() as gate_session:
            gate_ctx = await StorefrontService(gate_session).context(tenant_id)
        if gate_ctx is None:
            await callback.answer(_("Недоступно."))
            return
        # Opening the menu cancels a pending manual-amount wait (Redis marker).
        if redis is not None:
            customer_id = await _customer_id_of(tenant_id, callback.from_user.id)
            if customer_id is not None:
                try:
                    await redis.delete(_input_key(data.get("bot_id"), customer_id))
                except RedisError as error:
                    _log.error("topup_input_redis_failed", error_type=type(error).__name__)
        from app.modules.billing.topup import (
            BinancePlatformService,
            PaymentSettingsService,
            binance_fiat_rate,
        )
        from app.modules.iam.models import TenantSettings

        async with session_factory() as settings_session:
            gateways = await PaymentSettingsService(settings_session).list_enabled(tenant_id)
            platform = await BinancePlatformService(settings_session).get()
            currency = await settings_session.scalar(
                select(TenantSettings.currency).where(TenantSettings.tenant_id == tenant_id)
            )
            # task-01d: quick top-up presets of the shop (default [50, 100, 200]).
            presets = await settings_session.scalar(
                select(TenantSettings.quick_topup_amounts).where(
                    TenantSettings.tenant_id == tenant_id
                )
            )
        # fix-1 TP7: only supported providers get a button; list_enabled
        # semantics stay unchanged. task-01b fix-1 (variant A): binance is
        # hidden when the platform fiat rate for the shop currency is unset.
        supported = [
            row
            for row in gateways
            if row.provider in _TOPUP_PROVIDERS
            and (
                row.provider != "binance"
                or (
                    platform is not None
                    and platform.is_enabled
                    and binance_fiat_rate(platform, currency or "") is not None
                )
            )
        ]
        await callback.answer(_("Пополнение баланса"))
        if len(supported) > 1:
            # task-01a: gateway choice step before the amount (one gateway skips it).
            rows = [
                [
                    InlineKeyboardButton(
                        text=_TOPUP_GATEWAY_LABELS.get(row.provider, row.provider),
                        callback_data=f"sf:topupgw:{row.provider}{source_suffix}",
                    )
                ]
                for row in supported
            ]
            rows.append([InlineKeyboardButton(text=_("Назад"), callback_data=back_data)])
            # F24: a media card cannot be edit_text'ed - _render replaces it.
            await _render(
                callback,
                _("Выберите способ пополнения:"),
                InlineKeyboardMarkup(inline_keyboard=rows),
            )
            return
        # No enabled gateway: keep the legacy amount screen; create_topup
        # rejects server-side (topup_disabled) - hiding alone is never trusted.
        provider = supported[0].provider if supported else "btcpay"
        await _render(
            callback,
            _("Выберите сумму пополнения:"),
            _topup_amount_markup(provider, multi=False, back_data=back_data, amounts=presets),
        )

    def _topup_amount_markup(
        provider: str,
        *,
        multi: bool,
        back_data: str | None = None,
        amounts: Any = None,
    ) -> InlineKeyboardMarkup:
        """Amount presets + manual input; callbacks carry the chosen provider."""
        from app.modules.iam.models import DEFAULT_QUICK_TOPUP_AMOUNTS
        from app.modules.storefront.presentation.tg_client.keyboards import (
            PROFILE_CALLBACK as _PROFILE,
        )

        presets = list(amounts) if amounts else list(DEFAULT_QUICK_TOPUP_AMOUNTS)
        rows = [
            [
                InlineKeyboardButton(
                    text=str(amount), callback_data=f"sf:topupamt:{provider}:{amount}"
                )
                for amount in presets
            ],
            [
                InlineKeyboardButton(
                    text=_("Ввести сумму"), callback_data=f"sf:topupinput:{provider}"
                )
            ],
            [
                InlineKeyboardButton(
                    text=_("Назад"),
                    callback_data=back_data or (SF_TOPUP_CALLBACK if multi else _PROFILE),
                )
            ],
        ]
        return InlineKeyboardMarkup(inline_keyboard=rows)

    async def topup_gateway(callback: CallbackQuery, **data: Any) -> None:
        from app.modules.billing.topup import (
            BinancePlatformService,
            PaymentSettingsService,
            binance_fiat_rate,
        )
        from app.modules.iam.models import TenantSettings

        tenant_id = data.get("tenant_id")
        source_hex = _topup_source_hex(callback.data or "")
        provider = (callback.data or "").removeprefix("sf:topupgw:").rsplit(":p:", 1)[0]
        if tenant_id is None or callback.message is None or provider not in _TOPUP_PROVIDERS:
            await callback.answer()
            return
        async with session_factory() as gate_session:
            gate_ctx = await StorefrontService(gate_session).context(tenant_id)
            settings = await PaymentSettingsService(gate_session).get(tenant_id, provider)
            platform = (
                await BinancePlatformService(gate_session).get() if provider == "binance" else None
            )
            currency = (
                await gate_session.scalar(
                    select(TenantSettings.currency).where(TenantSettings.tenant_id == tenant_id)
                )
                if provider == "binance"
                else None
            )
            # task-01d: quick top-up presets of the shop (default [50, 100, 200]).
            presets = await gate_session.scalar(
                select(TenantSettings.quick_topup_amounts).where(
                    TenantSettings.tenant_id == tenant_id
                )
            )
        if gate_ctx is None or settings is None or not settings.is_enabled:
            await callback.answer(_("Недоступно."))
            return
        if provider == "binance" and (
            platform is None
            or not platform.is_enabled
            or binance_fiat_rate(platform, currency or "") is None
        ):
            await callback.answer(_("Недоступно."))
            return
        await callback.answer()
        back_data = f"{SF_TOPUP_FROM_PRODUCT_PREFIX}{source_hex}" if source_hex else None
        await _render(
            callback,
            _("Выберите сумму пополнения:"),
            _topup_amount_markup(provider, multi=True, back_data=back_data, amounts=presets),
        )

    async def _topup_customer(session: Any, tenant_id: Any, telegram_user_id: int) -> Any:
        from uuid import uuid4 as _uuid4

        from sqlalchemy import select as _select
        from sqlalchemy.dialects.postgresql import insert as _insert

        from app.modules.bot_manager.models import Customer as _Customer

        await session.scalar(
            _insert(_Customer)
            .values(id=_uuid4(), tenant_id=tenant_id, telegram_user_id=telegram_user_id)
            .on_conflict_do_nothing(constraint="uq_customers_tenant_id_telegram_user_id")
            .returning(_Customer.id)
        )
        return await session.scalar(
            _select(_Customer).where(
                _Customer.tenant_id == tenant_id,
                _Customer.telegram_user_id == telegram_user_id,
            )
        )

    # Wave 3: the waiting-for-amount marker lives in Redis (cross-worker,
    # one-shot GETDEL, TTL expiry) - pattern of purchase:confirm tokens.
    def _input_key(bot_id: Any, customer_id: Any) -> str:
        return f"topup:input:{bot_id}:{customer_id}"

    def _used_key(bot_id: Any, customer_id: Any) -> str:
        """F14: the «marker just consumed» flag (short TTL) behind the input hint."""
        return f"topup:input:used:{bot_id}:{customer_id}"

    async def _mark_input_used(bot_id: Any, customer_id: Any) -> None:
        if redis is None:
            return
        try:
            await redis.set(_used_key(bot_id, customer_id), "1", ex=_TOPUP_INPUT_USED_TTL_SECONDS)
        except RedisError as error:
            _log.warning("topup_input_used_redis_failed", error_type=type(error).__name__)

    async def _clear_input_used(bot_id: Any, customer_id: Any) -> None:
        """F14: a valid amount ends the hint window (no hint after a created invoice)."""
        if redis is None:
            return
        try:
            await redis.delete(_used_key(bot_id, customer_id))
        except RedisError as error:
            _log.warning("topup_input_used_redis_failed", error_type=type(error).__name__)

    async def _mark_used(customer: Any, bot_id: Any) -> None:
        """Review S1: keep the F14 hint window open after a failed invoice attempt."""
        if customer is not None:
            await _mark_input_used(bot_id, customer.id)

    async def _hint_if_input_used(message: Message, bot_id: Any, customer_id: Any) -> None:
        """F14: a text right after a consumed marker gets a hint instead of silence."""
        if redis is None:
            return
        try:
            used = await redis.exists(_used_key(bot_id, customer_id))
        except RedisError as error:
            _log.warning("topup_input_used_redis_failed", error_type=type(error).__name__)
            return
        if used:
            await message.answer(_("Нажмите «Ввести сумму» ещё раз"))

    async def _customer_id_of(tenant_id: Any, telegram_user_id: int) -> Any:
        from sqlalchemy import select as _select

        from app.modules.bot_manager.models import Customer as _Customer

        async with session_factory() as session:
            return await session.scalar(
                _select(_Customer.id).where(
                    _Customer.tenant_id == tenant_id,
                    _Customer.telegram_user_id == telegram_user_id,
                )
            )

    async def _do_topup(
        tenant_id: Any,
        user_id: int,
        amount: Decimal,
        reply: Any,
        *,
        bot_id: Any = None,
        provider: str = "btcpay",
    ) -> None:
        from app.modules.billing.providers.base import ProviderError
        from app.modules.billing.topup import TopupService
        from app.modules.logging.audit import SqlAuditLogger

        key = (bot_id, user_id, "topup")
        if key in _IN_FLIGHT:
            _log.warning(
                "topup_inflight_busy",
                provider=provider,
                bot_id=str(bot_id),
                customer_id=None,
                user_id=user_id,
            )
            await reply.answer(_("Пополнение уже обрабатывается…"))
            return
        _IN_FLIGHT.add(key)
        redis_key: str | None = None
        redis_token: str | None = None
        progress: Any = None
        customer: Any = None
        try:
            try:
                async with session_factory.begin() as session:
                    customer = await _topup_customer(session, tenant_id, user_id)
                # task-01a: cross-worker in-flight guard (bot_worker scale=2):
                # Redis SETNX + TTL, fail-closed on RedisError (purchase pattern).
                # redis=None happens only in unit contexts; the production
                # bot_worker wiring always passes redis (cross-worker guard).
                if redis is not None:
                    candidate = f"topup:inflight:{bot_id}:{customer.id}"
                    redis_token = uuid4().hex
                    try:
                        acquired = await redis.set(
                            candidate, redis_token, nx=True, ex=_TOPUP_INFLIGHT_TTL_SECONDS
                        )
                    except RedisError as error:
                        _log.error("topup_inflight_redis_failed", error_type=type(error).__name__)
                        await reply.answer(_("Попробуйте позже."))
                        return
                    if not acquired:
                        _log.warning(
                            "topup_inflight_busy",
                            provider=provider,
                            bot_id=str(bot_id),
                            customer_id=str(customer.id),
                            user_id=user_id,
                        )
                        await reply.answer(_("Пополнение уже обрабатывается…"))
                        return
                    redis_key = candidate
                # F15: plain session - the service owns its short transactions and commits
                # itself (a begin() wrapper breaks on the second commit).
                async with session_factory() as session:
                    service = TopupService(
                        session,
                        outbox=_outbox_for(session),
                        audit=SqlAuditLogger(),
                        tenant_log=_tenant_log_for(session),
                    )
                    # F17 (minimal): the provider HTTP call takes seconds - say so;
                    # the message is removed in ``finally`` (no «Обрабатываю…» screen).
                    progress = await reply.answer(_("Создаю инвойс…"))
                    payment = await service.create_topup(
                        tenant_id, customer.id, amount, provider=provider
                    )
            except DomainError:
                # Must-fix: the one-shot input marker is consumed here as well - keep
                # the F14 hint window open (the same as for a provider refusal).
                await _mark_used(customer, bot_id)
                await reply.answer(_("Пополнение сейчас недоступно."))
                return
            except ProviderError as exc:
                # F21: the refusal is observable - provider/status_code/code only,
                # never the body (it may echo request data and secrets).
                status_code, code = _rejection_attrs(exc)
                _log.warning(
                    "topup_provider_rejected",
                    provider=provider,
                    payment_id=None,
                    status_code=status_code,
                    code=code,
                )
                # Review S1: the one-shot input marker is already consumed - keep the
                # hint window open so the next amount text is not swallowed in silence.
                await _mark_used(customer, bot_id)
                if _is_dust_rejection(code):
                    # F17: the provider code names the dust threshold (task-06 contract).
                    hint = _(
                        "Сумма ниже минимальной для этого способа оплаты. Укажите сумму больше или выберите другой способ пополнения."  # noqa: E501 - one literal, the extractor must see the whole msgid
                    )
                    await reply.answer(hint)
                    return
                await reply.answer(_("Не удалось создать инвойс, попробуйте позже."))
                return
            except Exception:
                # F15: an unexpected failure must not stay silent (the user waits for a link).
                _log.exception("topup_create_failed")
                await _mark_used(customer, bot_id)
                await reply.answer(_("Не удалось создать инвойс, попробуйте позже."))
                return
            await reply.answer(
                _("Инвойс создан. Оплатите по ссылке:\n{url}").format(url=payment.checkout_url),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=_("Проверить оплату"),
                                callback_data=(f"sf:topupchk:{payment.provider}:{payment.id.hex}"),
                            )
                        ]
                    ]
                ),
            )
        finally:
            try:
                if redis is not None and redis_key is not None and redis_token is not None:
                    try:
                        # fix-1 TP1: ownership-checked release - a lock re-taken by
                        # another worker after TTL expiry is never deleted.
                        await compare_and_delete(redis, redis_key, redis_token)
                    except RedisError as error:
                        _log.error("topup_inflight_redis_failed", error_type=type(error).__name__)
            finally:
                _IN_FLIGHT.discard(key)
            if progress is not None:
                # F17: the intermediate «Создаю инвойс…» goes away with the real answer.
                # Last on purpose: a cancellation here can no longer pin the lock.
                with suppress(TelegramAPIError):
                    await progress.delete()

    async def topup_amount(callback: CallbackQuery, **data: Any) -> None:
        from decimal import InvalidOperation

        from app.modules.billing.topup import TOPUP_MAX_AMOUNT, TOPUP_MIN_AMOUNT

        tenant_id = data.get("tenant_id")
        bot_id = data.get("bot_id")
        raw = (callback.data or "").removeprefix("sf:topupamt:")
        # task-01a contract: sf:topupamt:<provider>:<amount>; legacy
        # sf:topupamt:<amount> (old messages) keeps meaning btcpay.
        provider, _sep, amount_raw = raw.rpartition(":")
        if not provider:
            provider, amount_raw = "btcpay", raw
        try:
            amount = Decimal(amount_raw)
        except InvalidOperation:
            await callback.answer()
            return
        if (
            tenant_id is None
            or callback.message is None
            or provider not in _TOPUP_PROVIDERS
            or not amount.is_finite()
            or not TOPUP_MIN_AMOUNT <= amount <= TOPUP_MAX_AMOUNT
        ):
            await callback.answer()
            return
        await callback.answer()
        if provider == "binance":
            await _binance_coin_screen(callback.message, amount_raw)
            return
        await _do_topup(
            tenant_id,
            callback.from_user.id,
            amount,
            callback.message,
            bot_id=bot_id,
            provider=provider,
        )

    async def _binance_coin_screen(message: Any, amount_raw: str) -> None:
        from app.modules.billing.providers.binance import SUPPORTED_COINS

        rows = [
            [
                InlineKeyboardButton(
                    text=f"{coin} ({_BINANCE_NETWORK_LABELS[coin]})",
                    callback_data=f"sf:topupcoin:{coin}:{amount_raw}",
                )
            ]
            for coin in SUPPORTED_COINS
        ]
        rows.append([InlineKeyboardButton(text=_("Назад"), callback_data=SF_TOPUP_CALLBACK)])
        await message.answer(
            _("Выберите монету пополнения:"),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
        )

    async def topup_coin(callback: CallbackQuery, **data: Any) -> None:
        from decimal import InvalidOperation

        from app.modules.billing.providers.base import ProviderError
        from app.modules.billing.providers.binance import SUPPORTED_COINS
        from app.modules.billing.topup import (
            TOPUP_MAX_AMOUNT,
            TOPUP_MIN_AMOUNT,
            BinancePlatformService,
            BinanceTopupService,
            PaymentSettingsService,
            build_provider,
        )
        from app.modules.logging.audit import SqlAuditLogger

        tenant_id = data.get("tenant_id")
        bot_id = data.get("bot_id")
        raw = (callback.data or "").removeprefix("sf:topupcoin:")
        coin, _sep, amount_raw = raw.partition(":")
        try:
            amount = Decimal(amount_raw)
        except InvalidOperation:
            await callback.answer()
            return
        if (
            tenant_id is None
            or callback.message is None
            or coin not in SUPPORTED_COINS
            or not amount.is_finite()
            or not TOPUP_MIN_AMOUNT <= amount <= TOPUP_MAX_AMOUNT
        ):
            await callback.answer()
            return
        await callback.answer()
        key = (bot_id, callback.from_user.id, "topup")
        if key in _IN_FLIGHT:
            await callback.message.answer(_("Пополнение уже обрабатывается…"))
            return
        _IN_FLIGHT.add(key)
        redis_key: str | None = None
        redis_token: str | None = None
        try:
            try:
                # fix-1 TP1: plain session (no begin wrapper) - the service
                # manages its own short transactions and tail-collision retries.
                async with session_factory() as session:
                    customer = await _topup_customer(session, tenant_id, callback.from_user.id)
                    await session.commit()
                if redis is not None:
                    candidate = f"topup:inflight:{bot_id}:{customer.id}"
                    redis_token = uuid4().hex
                    try:
                        acquired = await redis.set(
                            candidate, redis_token, nx=True, ex=_TOPUP_INFLIGHT_TTL_SECONDS
                        )
                    except RedisError as error:
                        _log.error("topup_inflight_redis_failed", error_type=type(error).__name__)
                        await callback.message.answer(_("Попробуйте позже."))
                        return
                    if not acquired:
                        await callback.message.answer(_("Пополнение уже обрабатывается…"))
                        return
                    redis_key = candidate
                async with session_factory() as session:
                    platform = await BinancePlatformService(session).get()
                    settings = await PaymentSettingsService(session).get(tenant_id, "binance")
                    if settings is None:
                        await callback.message.answer(_("Пополнение сейчас недоступно."))
                        return
                    provider = build_provider(settings, platform=platform)
                    service = BinanceTopupService(
                        session,
                        outbox=_outbox_for(session),
                        audit=SqlAuditLogger(),
                        tenant_log=_tenant_log_for(session),
                    )
                    payment = await service.create_deposit(
                        tenant_id, customer.id, amount, coin, provider=provider
                    )
            except DomainError:
                await callback.message.answer(_("Пополнение сейчас недоступно."))
                return
            except ProviderError:
                await callback.message.answer(_("Не удалось создать инвойс, попробуйте позже."))
                return
            await callback.message.answer(
                _binance_requisites_text(payment),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text=_("Ввести txid"),
                                callback_data=f"sf:topuptxid:{payment.id.hex}",
                            )
                        ]
                    ]
                ),
            )
        finally:
            if redis is not None and redis_key is not None and redis_token is not None:
                try:
                    await compare_and_delete(redis, redis_key, redis_token)
                except RedisError as error:
                    _log.error("topup_inflight_redis_failed", error_type=type(error).__name__)
            _IN_FLIGHT.discard(key)

    async def topup_txid_prompt(callback: CallbackQuery, **data: Any) -> None:
        from sqlalchemy import select as _select

        from app.modules.billing.models import Payment as _Payment
        from app.modules.billing.topup import BINANCE_TXID_INPUT_TTL_SECONDS

        tenant_id = data.get("tenant_id")
        bot_id = data.get("bot_id")
        raw = (callback.data or "").removeprefix("sf:topuptxid:")
        if tenant_id is None or bot_id is None or callback.message is None or redis is None:
            await callback.answer()
            return
        try:
            payment_id = UUID(hex=raw)
        except ValueError:
            await callback.answer(_("Недоступно."))
            return
        async with session_factory.begin() as session:
            customer = await _topup_customer(session, tenant_id, callback.from_user.id)
            # read-only block: a plain SELECT, no service construction inside begin() (F15 guard)
            payment = await session.scalar(
                _select(_Payment).where(
                    _Payment.tenant_id == tenant_id,
                    _Payment.id == payment_id,
                    _Payment.customer_id == customer.id,
                )
            )
        if payment is None or payment.provider != "binance" or payment.status != "PENDING":
            await callback.answer(_("Недоступно."))
            return
        try:
            await redis.set(
                f"topup:txid:{bot_id}:{customer.id}",
                payment.id.hex,
                ex=BINANCE_TXID_INPUT_TTL_SECONDS,
            )
        except RedisError as error:
            _log.error("topup_txid_redis_failed", error_type=type(error).__name__)
            await callback.answer(_("Попробуйте позже."))
            return
        await callback.answer()
        await callback.message.answer(_("Введите txid (хеш транзакции) сообщением:"))

    async def _awaiting_txid(message: Message, **data: Any) -> bool:
        bot_id = data.get("bot_id")
        tenant_id = data.get("tenant_id")
        user = message.from_user
        if bot_id is None or tenant_id is None or user is None or redis is None:
            return False
        customer_id = await _customer_id_of(tenant_id, user.id)
        if customer_id is None:
            return False
        try:
            return bool(await redis.exists(f"topup:txid:{bot_id}:{customer_id}"))
        except RedisError as error:
            # W5 п.15б (approved): fail OPEN filter - stay silent on unrelated
            # texts during a Redis outage instead of spamming «Попробуйте позже.»
            # on every message. The money paths stay fail-closed: the prompt
            # buttons and the input handler itself answer with a clear message.
            _log.warning("topup_txid_filter_redis_failed", error_type=type(error).__name__)
            return False

    async def topup_txid_input(message: Message, **data: Any) -> None:
        from app.modules.billing.providers.base import ProviderError
        from app.modules.billing.topup import (
            BinancePlatformService,
            BinanceTopupService,
            PaymentSettingsService,
            build_provider,
        )
        from app.modules.logging.audit import SqlAuditLogger

        tenant_id = data.get("tenant_id")
        bot_id = data.get("bot_id")
        if tenant_id is None or message.from_user is None or redis is None:
            return
        customer_id = await _customer_id_of(tenant_id, message.from_user.id)
        if customer_id is None:
            return
        try:
            marker = await redis.getdel(f"topup:txid:{bot_id}:{customer_id}")
        except RedisError as error:
            _log.error("topup_txid_redis_failed", error_type=type(error).__name__)
            await message.answer(_("Попробуйте позже."))
            return
        if marker is None:
            return
        raw = marker.decode() if isinstance(marker, bytes) else str(marker)
        try:
            payment_id = UUID(hex=raw)
        except ValueError:
            return
        try:
            # fix-1 TP1: plain session - submit_txid runs HTTP outside a tx and
            # commits the claim itself (a begin() wrapper breaks its rollback).
            async with session_factory() as session:
                platform = await BinancePlatformService(session).get()
                settings = await PaymentSettingsService(session).get(tenant_id, "binance")
                if settings is None:
                    # fix-2: the consumed GETDEL marker must survive EVERY
                    # unsuccessful outcome (same class as TP10 not_found_tx).
                    await _restore_txid_marker(bot_id, customer_id, raw)
                    await message.answer(_("Пополнение сейчас недоступно."))
                    return
                provider = build_provider(settings, platform=platform)
                service = BinanceTopupService(
                    session,
                    outbox=_outbox_for(session),
                    audit=SqlAuditLogger(),
                    tenant_log=_tenant_log_for(session),
                )
                result = await service.submit_txid(
                    tenant_id, customer_id, payment_id, (message.text or ""), provider=provider
                )
        except ProviderError:
            # fix-1 TP10: the GETDEL marker was consumed - restore it so the
            # customer can retry without pressing "Ввести txid" again.
            await _restore_txid_marker(bot_id, customer_id, raw)
            await message.answer(_("Попробуйте позже."))
            return
        except Exception:
            # fix-2: ANY unexpected (non-ProviderError) failure also restores
            # the marker; the error itself propagates to the aiogram pipeline.
            await _restore_txid_marker(bot_id, customer_id, raw)
            raise
        if result == "not_found_tx":
            await _restore_txid_marker(bot_id, customer_id, raw)
        texts = {
            "paid": _("Баланс пополнен!"),
            "already_credited": _("Пополнение уже зачислено."),
            "pending": _("Транзакция найдена, ожидает подтверждений…"),
            "already_used": _("Этот txid уже использован."),
            "mismatch": _("Сумма, монета или адрес не совпадают с платежом."),
            "not_found_tx": _("Транзакция пока не найдена, попробуйте позже."),
            "failed": _("Депозит отклонён Binance."),
            "expired": _("Инвойс истёк. Создайте новый."),
            "not_found": _("Платёж не найден."),
            "invalid": _("Некорректный txid."),
        }
        await message.answer(texts.get(result, _("Попробуйте позже.")))

    async def _restore_txid_marker(bot_id: Any, customer_id: Any, payment_hex: str) -> None:
        from app.modules.billing.topup import BINANCE_TXID_INPUT_TTL_SECONDS

        if redis is None:
            return
        try:
            await redis.set(
                f"topup:txid:{bot_id}:{customer_id}",
                payment_hex,
                ex=BINANCE_TXID_INPUT_TTL_SECONDS,
            )
        except RedisError as error:
            _log.error("topup_txid_redis_failed", error_type=type(error).__name__)

    async def topup_input_prompt(callback: CallbackQuery, **data: Any) -> None:
        from app.modules.billing.topup import TOPUP_INPUT_TTL_SECONDS

        bot_id = data.get("bot_id")
        tenant_id = data.get("tenant_id")
        # task-01a contract: sf:topupinput:<provider>; legacy bare sf:topupinput
        # keeps meaning btcpay. The marker VALUE stores the chosen provider.
        provider = (callback.data or "").removeprefix("sf:topupinput").removeprefix(":")
        provider = provider or "btcpay"
        if (
            bot_id is None
            or tenant_id is None
            or callback.message is None
            or provider not in _TOPUP_PROVIDERS
        ):
            await callback.answer()
            return
        if redis is None:
            await callback.answer(_("Попробуйте позже."))
            return
        async with session_factory.begin() as session:
            customer = await _topup_customer(session, tenant_id, callback.from_user.id)
        try:
            # fix-1 TP2: plain SET - the last explicit provider choice wins
            # and the TTL is refreshed even while a marker is alive.
            await redis.set(_input_key(bot_id, customer.id), provider, ex=TOPUP_INPUT_TTL_SECONDS)
            # Review TP-7b: a fresh marker ends any hint window left by an earlier refusal.
            await redis.delete(_used_key(bot_id, customer.id))
        except RedisError as error:
            _log.error("topup_input_redis_failed", error_type=type(error).__name__)
            await callback.answer(_("Попробуйте позже."))
            return
        await callback.answer()
        await callback.message.answer(_("Введите сумму пополнения сообщением (от 1 до 100000):"))

    async def _awaiting_topup(message: Message, **data: Any) -> bool:
        bot_id = data.get("bot_id")
        tenant_id = data.get("tenant_id")
        user = message.from_user
        if bot_id is None or tenant_id is None or user is None or redis is None:
            return False
        customer_id = await _customer_id_of(tenant_id, user.id)
        if customer_id is None:
            return False
        try:
            if await redis.exists(_input_key(bot_id, customer_id)):
                return True
            # F14: a just-consumed marker keeps the window open for the hint.
            return bool(await redis.exists(_used_key(bot_id, customer_id)))
        except RedisError as error:
            # W5 п.15б (approved): fail OPEN filter - stay silent on unrelated
            # texts during a Redis outage; the prompt buttons and the handler
            # itself remain fail-closed with a clear message.
            _log.warning("topup_input_filter_redis_failed", error_type=type(error).__name__)
            return False

    async def topup_custom_amount(message: Message, **data: Any) -> None:
        from decimal import InvalidOperation

        from app.modules.billing.topup import TOPUP_MAX_AMOUNT, TOPUP_MIN_AMOUNT

        tenant_id = data.get("tenant_id")
        bot_id = data.get("bot_id")
        if tenant_id is None or message.from_user is None or redis is None:
            return
        customer_id = await _customer_id_of(tenant_id, message.from_user.id)
        if customer_id is None:
            return
        try:
            marker = await redis.getdel(_input_key(bot_id, customer_id))
        except RedisError as error:
            _log.error("topup_input_redis_failed", error_type=type(error).__name__)
            await message.answer(_("Попробуйте позже."))
            return
        if marker is None:
            await _hint_if_input_used(message, bot_id, customer_id)
            return  # one-shot: another message already consumed the marker
        raw_provider = marker.decode() if isinstance(marker, bytes) else str(marker)
        provider = raw_provider if raw_provider in _TOPUP_PROVIDERS else "btcpay"
        try:
            amount = Decimal((message.text or "").strip().replace(",", "."))
        except InvalidOperation:
            await _mark_input_used(bot_id, customer_id)
            await message.answer(_("Некорректная сумма."))
            return
        # W2: NaN/Infinity pass Decimal() but must never reach the comparisons.
        if not amount.is_finite() or not TOPUP_MIN_AMOUNT <= amount <= TOPUP_MAX_AMOUNT:
            await _mark_input_used(bot_id, customer_id)
            await message.answer(_("Сумма должна быть от 1 до 100000."))
            return
        await _clear_input_used(bot_id, customer_id)
        if provider == "binance":
            await _binance_coin_screen(message, format(amount, "f"))
            return
        await _do_topup(
            tenant_id, message.from_user.id, amount, message, bot_id=bot_id, provider=provider
        )

    async def topup_check(callback: CallbackQuery, **data: Any) -> None:
        from app.modules.billing.providers.base import ProviderError
        from app.modules.billing.topup import BinanceTopupService, TopupService, build_provider
        from app.modules.logging.audit import SqlAuditLogger

        tenant_id = data.get("tenant_id")
        raw = (callback.data or "").removeprefix("sf:topupchk:")
        # task-01a contract: sf:topupchk:<provider>:<payment_hex> (54 bytes);
        # legacy sf:topupchk:<payment_hex> keeps working for old messages.
        provider_hint, _sep, payment_hex = raw.rpartition(":")
        if not provider_hint:
            provider_hint, payment_hex = "", raw
        if (
            tenant_id is None
            or callback.message is None
            or (provider_hint and provider_hint not in _TOPUP_PROVIDERS)
        ):
            await callback.answer()
            return
        try:
            payment_id = UUID(hex=payment_hex)
        except ValueError:
            await callback.answer(_("Недоступно."))
            return
        await callback.answer()
        from sqlalchemy import select as _select

        from app.modules.billing.models import (
            Payment as _Payment,
        )
        from app.modules.billing.models import (
            PlatformPaymentSettings as _PlatformSettings,
        )
        from app.modules.billing.models import (
            TenantPaymentSettings as _TenantSettings,
        )
        from app.modules.bot_manager.models import Customer as _Customer

        # F15 (TP-1), stage 1: a short read-only transaction (SELECT only; the exit commits
        # it). Only scalars and fully loaded settings rows cross into the next stages.
        status: str | None
        settings: Any = None
        platform: Any = None
        async with session_factory.begin() as session:
            customer = await session.scalar(
                _select(_Customer).where(
                    _Customer.tenant_id == tenant_id,
                    _Customer.telegram_user_id == callback.from_user.id,
                )
            )
            payment = (
                await session.scalar(
                    _select(_Payment).where(
                        _Payment.tenant_id == tenant_id,
                        _Payment.id == payment_id,
                        _Payment.customer_id == customer.id,
                    )
                )
                if customer is not None
                else None
            )
            found = payment is not None
            provider = payment.provider if payment is not None else ""
            status = payment.status if payment is not None else None
            external_id = payment.external_id if payment is not None else None
            invoice_ready = bool(
                found
                and status == "PENDING"
                and external_id is not None
                and not external_id.startswith("pending:")
            )
            if invoice_ready:
                settings = await session.scalar(
                    _select(_TenantSettings).where(
                        _TenantSettings.tenant_id == tenant_id,
                        _TenantSettings.provider == provider,
                    )
                )
                if settings is not None and provider == "binance":
                    platform = await session.scalar(
                        _select(_PlatformSettings).where(_PlatformSettings.provider == "binance")
                    )
        if not found or (provider_hint and provider != provider_hint):
            await callback.message.answer(_("Платёж не найден."))
            return
        try:
            invoice: Any = None
            if invoice_ready and settings is not None and external_id is not None:
                # stage 2: the provider HTTP call runs outside any open transaction.
                try:
                    invoice = await build_provider(settings, platform=platform).get_invoice(
                        external_id
                    )
                except ProviderError as exc:
                    # F21: the refusal is observable - status_code/code, never the body.
                    status_code, code = _rejection_attrs(exc)
                    _log.warning(
                        "topup_provider_rejected",
                        provider=provider,
                        payment_id=str(payment_id),
                        status_code=status_code,
                        code=code,
                    )
                    invoice = None
            if invoice is not None and invoice.status in ("PAID", "EXPIRED", "FAILED"):
                # stage 3: plain session - the service owns its short transactions
                # (a begin() wrapper breaks on its second commit, F15).
                async with session_factory() as session:
                    service = TopupService(
                        session,
                        outbox=_outbox_for(session),
                        audit=SqlAuditLogger(),
                        tenant_log=_tenant_log_for(session),
                    )
                    if invoice.status != "PAID":
                        await service.mark_final(payment_id, invoice.status, raw=invoice.raw)
                    elif provider == "binance":
                        binance = BinanceTopupService(
                            session,
                            outbox=_outbox_for(session),
                            audit=SqlAuditLogger(),
                            tenant_log=_tenant_log_for(session),
                        )
                        await binance.confirm_deposit(payment_id, record=invoice.raw)
                    else:
                        await service.confirm_paid(payment_id, invoice=invoice)
                    status = await session.scalar(
                        _select(_Payment.status).where(_Payment.id == payment_id)
                    )
        except Exception:
            # F15: never silent; the poller stays the source of truth.
            _log.exception("topup_confirm_failed")
            await callback.message.answer(_("Попробуйте позже."))
            return
        if status == "PAID":
            await callback.message.answer(_("Баланс пополнен!"))
        elif _topup_underpaid(invoice):
            # F23: a partial payment never completes on its own - say so, also when the
            # invoice has already expired (BTCPay: Expired + PaidPartial); a PaidLate or
            # a plain expiry (paid_amount >= amount) keeps the former texts below.
            _log.info(
                "topup_underpaid_check",
                provider=provider,
                payment_id=str(payment_id),
                paid_amount=str(getattr(invoice, "paid_amount", None)),
                amount=str(getattr(invoice, "amount", None)),
            )
            await callback.message.answer(_("Оплата неполная — обратитесь в поддержку."))
        elif status in ("EXPIRED", "FAILED"):
            await callback.message.answer(_("Инвойс истёк. Создайте новый."))
        else:
            await callback.message.answer(_("Ожидает оплаты…"))

    router.callback_query.register(topup_menu, F.data == SF_TOPUP_CALLBACK)
    router.callback_query.register(topup_menu, F.data.startswith(SF_TOPUP_FROM_PRODUCT_PREFIX))
    router.callback_query.register(topup_gateway, F.data.startswith("sf:topupgw:"))
    router.callback_query.register(topup_amount, F.data.startswith("sf:topupamt:"))
    router.callback_query.register(topup_coin, F.data.startswith("sf:topupcoin:"))
    router.callback_query.register(topup_txid_prompt, F.data.startswith("sf:topuptxid:"))
    router.callback_query.register(topup_check, F.data.startswith("sf:topupchk:"))
    router.callback_query.register(topup_input_prompt, F.data.startswith("sf:topupinput"))
    router.message.register(topup_txid_input, F.chat.type == "private", _awaiting_txid)
    router.message.register(topup_custom_amount, F.chat.type == "private", _awaiting_topup)
    router.callback_query.register(open_sections, F.data.startswith(SF_SECTIONS_PAGE_PREFIX))
    router.callback_query.register(buy_start, F.data.startswith(SF_BUY_PREFIX))
    router.callback_query.register(buy_quantity, F.data.startswith(SF_BUY_QTY_PREFIX))
    router.callback_query.register(buy_confirm, F.data.startswith(SF_BUY_OK_PREFIX))
    router.callback_query.register(open_card, F.data.startswith(SF_PRODUCT_PREFIX))
    router.callback_query.register(
        open_mailing_product, F.data.startswith(SF_MAILING_PRODUCT_PREFIX)
    )
    # F19 R29: mailing-only entries -> NEW message; «Назад» -> sf:mb (back to the mailing).
    router.callback_query.register(mailing_back, F.data == SF_MAILING_BACK_CALLBACK)
    router.callback_query.register(
        open_mailing_categories, F.data.startswith(SF_MAILING_CATEGORY_PREFIX)
    )
    router.callback_query.register(
        open_mailing_subcategories, F.data.startswith(SF_MAILING_SUBCATEGORY_PREFIX)
    )
    router.callback_query.register(open_products, F.data.startswith(SF_SUBCATEGORY_PREFIX))
    router.callback_query.register(open_categories, F.data.startswith(SF_SECTION_PREFIX))
    router.callback_query.register(open_subcategories, F.data.startswith(SF_CATEGORY_PREFIX))
    return router
