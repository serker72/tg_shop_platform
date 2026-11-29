"""Client bot stub router: ``/start`` greeting and language choice (task 12, R-II.10).

Private chats only (user decision, review A1): other chats are ignored without an answer
and without an upsert; the click-log middleware still records the update. Handlers upsert
the customer through ``CustomerRepository.upsert`` (own short write session); reads reuse
the ``LanguageContext`` of the i18n middleware (``data["client_language_context"]``) and
fall back to their own read. ``bot_id``/``tenant_id`` are ``feed_update`` kwargs.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import UUID

import structlog
from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import CommandStart
from aiogram.types import CallbackQuery, Chat, InlineKeyboardMarkup, Message
from aiogram.utils.i18n import I18n
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.i18n import gettext as _
from app.modules.bot_manager.models import Customer
from app.modules.bot_manager.repository import CustomerRepository
from app.modules.iam.models import Language, TenantSettings
from app.modules.storefront.presentation.tg_client.keyboards import (
    LANG_CALLBACK_PREFIX,
    language_keyboard,
)
from app.modules.storefront.presentation.tg_client.middlewares import (
    LanguageContext,
    LocaleLoader,
)

__all__ = ["LanguageContext", "build_client_router", "load_language_context", "locale_loader"]

_log = structlog.get_logger(__name__)

SessionFactory = async_sessionmaker[AsyncSession]


async def load_language_context(session: AsyncSession, tenant_id: UUID) -> LanguageContext:
    """Live languages (``is_active AND NOT is_deleted``) and the tenant/global defaults."""
    rows = (
        await session.execute(
            select(Language.code, Language.name, Language.is_default)
            .where(Language.is_active.is_(True), Language.is_deleted.is_(False))
            .order_by(Language.code)
        )
    ).all()
    tenant_default = (
        await session.execute(
            select(TenantSettings.default_language_code).where(
                TenantSettings.tenant_id == tenant_id
            )
        )
    ).scalar_one_or_none()
    return LanguageContext(
        choices=tuple((code, name) for code, name, _is_default in rows),
        tenant_default=tenant_default,
        global_default=next((code for code, _name, is_default in rows if is_default), None),
    )


def locale_loader(session_factory: SessionFactory) -> LocaleLoader:
    """Locale of an update: stored customer language, else the Telegram ``language_code``.

    Read-only: a plain session without a write transaction (``begin()``).
    """

    async def load(
        telegram_user_id: int, tenant_id: UUID, user_code: str | None
    ) -> tuple[str, LanguageContext]:
        async with session_factory() as session:
            stored = (
                await session.execute(
                    select(Customer.language_code).where(
                        Customer.tenant_id == tenant_id,
                        Customer.telegram_user_id == telegram_user_id,
                    )
                )
            ).scalar_one_or_none()
            context = await load_language_context(session, tenant_id)
        return context.resolve(stored or user_code), context

    return load


def _greeting() -> str:
    return _("Добро пожаловать! Выберите язык:")


@contextmanager
def _locale_ctx(i18n: I18n | None, locale: str) -> Iterator[None]:
    if i18n is None:
        yield
    else:
        with i18n.context(), i18n.use_locale(locale):
            yield


async def _answer(callback: CallbackQuery, text: str) -> None:
    """Best effort: «query is too old», a blocked bot etc. never break the update."""
    try:
        await callback.answer(text)
    except TelegramAPIError as error:
        _log.warning("client_bot_callback_answer_failed", error=type(error).__name__)


async def _edit_greeting(message: Message, text: str, markup: InlineKeyboardMarkup) -> None:
    """Repeated language click: Telegram rejects an identical edit - not an error (B1)."""
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error):
            raise


def build_client_router(session_factory: SessionFactory, i18n: I18n | None) -> Router:
    """``/start`` + language-choice callbacks; texts through gettext on the resolved locale."""
    router = Router(name="tg_client")

    async def start(
        message: Message,
        bot_id: UUID,
        tenant_id: UUID,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        user = message.from_user
        if user is None or message.chat.type != "private":
            return
        context = client_language_context
        async with session_factory.begin() as session:
            # An explicit language choice is never overwritten by the Telegram code
            # (user decision, review cycle 2): the code is stored only for new customers.
            stored = (
                await session.execute(
                    select(Customer.language_code).where(
                        Customer.tenant_id == tenant_id,
                        Customer.telegram_user_id == user.id,
                    )
                )
            ).scalar_one_or_none()
            customer = await CustomerRepository(session).upsert(
                tenant_id,
                user.id,
                user.username,
                None if stored else user.language_code,
                first_bot_id=bot_id,
            )
            if context is None:
                context = await load_language_context(session, tenant_id)
        locale = context.resolve(customer.language_code or user.language_code)
        with _locale_ctx(i18n, locale):
            await message.answer(_greeting(), reply_markup=language_keyboard(context.choices))

    async def choose_language(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        if event_chat is None or event_chat.type != "private":
            return
        code = (callback.data or "").removeprefix(LANG_CALLBACK_PREFIX).strip().lower()
        user = callback.from_user
        context = client_language_context
        async with session_factory.begin() as session:
            customer = await CustomerRepository(session).upsert(
                tenant_id, user.id, user.username, code, first_bot_id=bot_id
            )
            if context is None:
                context = await load_language_context(session, tenant_id)
        locale = context.resolve(customer.language_code or code)
        # A dead/unknown code keeps the stored language (upsert coalesce): never claim
        # success then - show the greeting on the actually resolved language (A3).
        saved = customer.language_code == code
        with _locale_ctx(i18n, locale):
            await _answer(callback, _("Язык сохранён.") if saved else _greeting())
            if isinstance(callback.message, Message):
                await _edit_greeting(
                    callback.message, _greeting(), language_keyboard(context.choices)
                )

    router.message.register(start, CommandStart())
    router.callback_query.register(choose_language, F.data.startswith(LANG_CALLBACK_PREFIX))
    return router
