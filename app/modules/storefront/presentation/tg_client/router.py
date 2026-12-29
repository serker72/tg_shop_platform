"""Client bot router: ``/start``, language choice and the timezone profile (tasks 12/12a).

Private chats only (user decision, review A1): other chats are ignored without an answer
and without an upsert; the click-log middleware still records the update. Handlers upsert
the customer through ``CustomerRepository.upsert`` (own short write session); reads reuse
the ``LanguageContext`` of the i18n middleware (``data["client_language_context"]``) and
fall back to their own read. The profile (task 12a) shows the effective timezone
(customer -> tenant -> ``DEFAULT_TIMEZONE``) and stores only whitelisted IANA presets.
``bot_id``/``tenant_id`` are ``feed_update`` kwargs.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from uuid import UUID

import structlog
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.methods import SendMessage
from aiogram.types import CallbackQuery, Chat, InlineKeyboardMarkup, Message, User
from aiogram.utils.i18n import I18n
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.i18n import gettext as _
from app.modules.billing.models import Balance
from app.modules.bot_manager.models import Customer
from app.modules.bot_manager.repository import CustomerRepository
from app.modules.iam.language_cache import (
    LANGUAGE_CONTEXT_GEN_KEY,
    LANGUAGE_CONTEXT_KEY_PREFIX,
    LANGUAGE_CONTEXT_TTL_SECONDS,
)
from app.modules.iam.models import Language, Tenant, TenantSettings
from app.modules.storefront.presentation.tg_client.captcha import CAPTCHA_CALLBACK_PREFIX
from app.modules.storefront.presentation.tg_client.keyboards import (
    LANG_CALLBACK_PREFIX,
    PROFILE_BACK_CALLBACK,
    PROFILE_CALLBACK,
    PROFILE_LANG_CALLBACK,
    PROFILE_LANG_SET_PREFIX,
    PROFILE_TZ_CALLBACK,
    SEARCH_QUERY_KEY,
    TZ_CALLBACK_PREFIX,
    greeting_keyboard,
    profile_keyboard,
    profile_language_keyboard,
    timezone_keyboard,
    welcome_keyboard,
)
from app.modules.storefront.presentation.tg_client.middlewares import (
    LanguageContext,
    LocaleLoader,
    StartFlow,
)
from app.shared_kernel.infrastructure.generational_cache import (
    GenerationalCache,
    RedisCircuitBreaker,
    as_int,
)
from app.shared_kernel.timezones import TIMEZONE_PRESETS, effective_customer_timezone

__all__ = [
    "LanguageContext",
    "LanguageContextCache",
    "build_client_router",
    "load_language_context",
    "locale_loader",
    "start_flow",
]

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


def _encode_context(context: LanguageContext, generation: int) -> bytes:
    return json.dumps(
        {
            "g": generation,
            "choices": context.choices,
            "td": context.tenant_default,
            "gd": context.global_default,
        },
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()


def _decode_context(raw: bytes, generation: int) -> LanguageContext | None:
    try:
        data = json.loads(raw)
        if data["g"] != generation:
            return None
        raw_choices = data["choices"]
        tenant_default, global_default = data["td"], data["gd"]
    except (ValueError, TypeError, KeyError, AttributeError):
        return None
    # choices must be a list/tuple of (code, name) pairs; a bare JSON string ("ab") or a
    # list of strings (["ab"]) must not be unpacked into pairs -> fall back to a DB load.
    if not isinstance(raw_choices, (list, tuple)):
        return None
    choices: list[tuple[str, str]] = []
    for item in raw_choices:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            return None
        code, name = item
        if not isinstance(code, str) or not isinstance(name, str):
            return None
        choices.append((code, name))
    if tenant_default is not None and not isinstance(tenant_default, str):
        return None
    if global_default is not None and not isinstance(global_default, str):
        return None
    return LanguageContext(
        choices=tuple(choices), tenant_default=tenant_default, global_default=global_default
    )


class LanguageContextCache:
    """Per-tenant Redis snapshot of the live languages + defaults (task 13).

    Generation-guarded (``client:langctx:gen``, the IAM/SystemSettings pattern): a
    committed ``default_language_code`` change bumps the generation
    (:func:`app.modules.iam.language_cache.invalidate_language_context`); ``Language``
    rows have no write service in milestone II, the TTL is the safety net for
    seed/migration changes. The per-user ``customers.language_code`` is NOT cached - it
    stays fresh for ``/start``. Any Redis failure falls back to a direct read-only DB
    load: the update never breaks.
    """

    def __init__(
        self,
        redis: Redis,
        session_factory: SessionFactory,
        *,
        ttl_seconds: int = LANGUAGE_CONTEXT_TTL_SECONDS,
    ) -> None:
        self._cache = GenerationalCache(redis, breaker=RedisCircuitBreaker("client_langctx"))
        self._sessions = session_factory
        self._ttl = ttl_seconds

    async def get(self, tenant_id: UUID) -> LanguageContext:
        key = f"{LANGUAGE_CONTEXT_KEY_PREFIX}{tenant_id}"
        values = await self._cache.mget(key, LANGUAGE_CONTEXT_GEN_KEY, event="get_failed")
        generation: int | None = None
        if values is not None:
            raw, raw_generation = values
            try:
                generation = as_int(raw_generation)
            except ValueError:
                generation = None  # corrupted generation: a miss without a write
            if raw is not None and generation is not None:
                cached = _decode_context(raw, generation)
                if cached is not None:
                    return cached
        async with self._sessions() as session:
            context = await load_language_context(session, tenant_id)
        if generation is not None:
            await self._cache.set_if_unchanged(
                key,
                _encode_context(context, generation),
                self._ttl,
                {LANGUAGE_CONTEXT_GEN_KEY: generation},
                event="set_failed",
            )
        return context


def locale_loader(
    session_factory: SessionFactory, cache: LanguageContextCache | None = None
) -> LocaleLoader:
    """Locale of an update: stored customer language, else the Telegram ``language_code``.

    Read-only: a plain session without a write transaction (``begin()``). The language
    list / defaults come from ``cache`` when given (task 13); the customer language is
    always read fresh.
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
            context = (
                await cache.get(tenant_id)
                if cache is not None
                else await load_language_context(session, tenant_id)
            )
        return context.resolve(stored or user_code), context

    return load


def _greeting() -> str:
    return _("Добро пожаловать! Выберите язык:")


def _welcome() -> str:
    """Greeting of a customer with a stored language: no language list (round 3)."""
    return _("Добро пожаловать!")


def _profile_text(
    effective: str, language_name: str, *, screen: str = "profile", balance: str | None = None
) -> str:
    """Round 4: the profile itself has no choice prompt; the tz/lang sub-screens do.
    Task-08: the profile also shows the balance in the shop currency."""
    lines = [
        _("Профиль"),
        _("Часовой пояс: {timezone}").format(timezone=effective),
        _("Язык: {language}").format(language=language_name),
    ]
    if balance is not None:
        lines.append(_("Баланс: {balance}").format(balance=balance))
    if screen == "tz":
        lines.append(_("Выберите часовой пояс"))
    elif screen == "lang":
        lines.append(_("Выберите язык"))
    return "\n".join(lines)


@contextmanager
def _locale_ctx(i18n: I18n | None, locale: str) -> Iterator[None]:
    if i18n is None:
        yield
    else:
        with i18n.context(), i18n.use_locale(locale):
            yield


async def _answer(callback: CallbackQuery, text: str | None = None) -> None:
    """Best effort: «query is too old», a blocked bot etc. never break the update."""
    try:
        await callback.answer(text)
    except TelegramAPIError as error:
        _log.warning("client_bot_callback_answer_failed", error=type(error).__name__)


async def _edit_screen(message: Message, text: str, markup: InlineKeyboardMarkup) -> None:
    """Repeated click: Telegram rejects an identical edit - not an error (B1)."""
    try:
        await message.edit_text(text, reply_markup=markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error):
            raise


def start_flow(session_factory: SessionFactory, i18n: I18n | None) -> StartFlow:
    """Regular ``/start`` flow: upsert -> greeting/language choice on the resolved locale.

    Shared by the ``/start`` handler and the captcha middleware (milestone III: a newcomer
    is registered only after a correct answer). ``payload`` is the raw deep-link argument
    of ``/start <payload>`` - kept for the future referral mechanics, not used yet.
    """

    async def flow(
        *,
        bot: Bot,
        user: User,
        chat_id: int,
        bot_id: UUID,
        tenant_id: UUID,
        client_language_context: LanguageContext | None,
        payload: str | None,
    ) -> None:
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
            if stored:
                # Round 3: a stored choice hides the language list; change it via Profile.
                await bot(
                    SendMessage(chat_id=chat_id, text=_welcome(), reply_markup=welcome_keyboard())
                )
            else:
                await bot(
                    SendMessage(
                        chat_id=chat_id,
                        text=_greeting(),
                        reply_markup=greeting_keyboard(context.choices),
                    )
                )

    return flow


async def clear_captcha_spinner(callback: CallbackQuery) -> None:
    """Dead captcha buttons of an already registered customer: just ``answer()`` (review W5)."""
    try:
        await callback.answer()
    except TelegramAPIError as error:  # stale query: best effort
        _log.debug("client_bot_captcha_callback_answer_failed", error=type(error).__name__)


def build_client_router(
    session_factory: SessionFactory, i18n: I18n | None, *, default_timezone: str
) -> Router:
    """``/start``, language choice and the timezone profile; gettext on the resolved locale."""
    router = Router(name="tg_client")
    flow = start_flow(session_factory, i18n)

    async def start(
        message: Message,
        command: CommandObject,
        bot: Bot,
        bot_id: UUID,
        tenant_id: UUID,
        client_language_context: LanguageContext | None = None,
        state: FSMContext | None = None,
    ) -> None:
        user = message.from_user
        if user is None or message.chat.type != "private":
            return
        # task-01h (review A5): /start drops the search input state and the active filter
        if state is not None:
            await state.set_state(None)
            await state.update_data({SEARCH_QUERY_KEY: None})
        await flow(
            bot=bot,
            user=user,
            chat_id=message.chat.id,
            bot_id=bot_id,
            tenant_id=tenant_id,
            client_language_context=client_language_context,
            payload=command.args or None,
        )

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
        # A deactivated code equal to the stored one also fails the live-list check:
        # coalesce returned the old value without a write - never claim success then.
        saved = customer.language_code == code and any(c == code for c, _n in context.choices)
        with _locale_ctx(i18n, locale):
            await _answer(callback, _("Язык сохранён.") if saved else _greeting())
            if isinstance(callback.message, Message):
                if saved:
                    # Round 3: the language list disappears after an explicit choice.
                    await _edit_screen(callback.message, _welcome(), welcome_keyboard())
                else:
                    await _edit_screen(
                        callback.message, _greeting(), greeting_keyboard(context.choices)
                    )

    async def _profile_view(
        session: AsyncSession,
        tenant_id: UUID,
        customer: tuple[str | None, str | None] | None,
        user_code: str | None,
        context: LanguageContext,
    ) -> tuple[str, str, str]:
        """``(locale, effective timezone, language name)`` of the profile screen."""
        tenant_timezone = (
            await session.execute(select(Tenant.timezone).where(Tenant.id == tenant_id))
        ).scalar_one_or_none()
        customer_tz, customer_lang = customer if customer is not None else (None, None)
        effective = effective_customer_timezone(customer_tz, tenant_timezone, default_timezone)
        locale = context.resolve(customer_lang or user_code)
        language_name = next((name for code, name in context.choices if code == locale), locale)
        return locale, effective, language_name

    async def _show_profile(
        callback: CallbackQuery,
        tenant_id: UUID,
        context: LanguageContext | None,
        *,
        screen: str,
    ) -> None:
        user = callback.from_user
        async with session_factory() as session:  # read-only profile screen
            row = (
                await session.execute(
                    select(Customer.timezone, Customer.language_code).where(
                        Customer.tenant_id == tenant_id,
                        Customer.telegram_user_id == user.id,
                    )
                )
            ).one_or_none()
            customer = (row[0], row[1]) if row is not None else None
            if context is None:
                context = await load_language_context(session, tenant_id)
            locale, effective, language_name = await _profile_view(
                session, tenant_id, customer, user.language_code, context
            )
            currency = (
                await session.execute(
                    select(TenantSettings.currency).where(TenantSettings.tenant_id == tenant_id)
                )
            ).scalar_one_or_none()
            amount = (
                await session.execute(
                    select(Balance.amount)
                    .join(Customer, Customer.id == Balance.customer_id)
                    .where(
                        Balance.tenant_id == tenant_id,
                        Customer.tenant_id == tenant_id,
                        Customer.telegram_user_id == user.id,
                    )
                )
            ).scalar_one_or_none()
            balance = f"{amount if amount is not None else Decimal('0.00'):.2f} {currency or 'RUB'}"
        with _locale_ctx(i18n, locale):
            await _answer(callback)
            if isinstance(callback.message, Message):
                markup = timezone_keyboard() if screen == "tz" else profile_keyboard()
                await _edit_screen(
                    callback.message,
                    _profile_text(effective, language_name, screen=screen, balance=balance),
                    markup,
                )

    async def open_profile(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        if event_chat is None or event_chat.type != "private":
            return
        await _show_profile(callback, tenant_id, client_language_context, screen="profile")

    async def open_profile_timezones(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        """Profile -> «Часовой пояс»: TZ presets, back returns to the profile (round 4)."""
        if event_chat is None or event_chat.type != "private":
            return
        await _show_profile(callback, tenant_id, client_language_context, screen="tz")

    async def choose_timezone(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        if event_chat is None or event_chat.type != "private":
            return
        zone = (callback.data or "").removeprefix(TZ_CALLBACK_PREFIX)
        if zone not in TIMEZONE_PRESETS:
            return  # anti-forged whitelist: an unknown zone is never stored
        user = callback.from_user
        async with session_factory.begin() as session:
            customer = await CustomerRepository(session).set_timezone(tenant_id, user.id, zone)
            context = client_language_context
            if context is None:
                context = await load_language_context(session, tenant_id)
            view = None
            if customer is not None:
                view = await _profile_view(
                    session,
                    tenant_id,
                    (customer.timezone, customer.language_code),
                    user.language_code,
                    context,
                )
        if view is None:
            # No customer row: nothing was stored - never claim success; show the greeting
            # (/start) instead (user decision, fix-wave 12a).
            _log.debug("client_bot_tz_save_skipped_no_customer_row", tenant_id=tenant_id)
            locale = context.resolve(user.language_code)
            with _locale_ctx(i18n, locale):
                await _answer(callback, _greeting())
                if isinstance(callback.message, Message):
                    await _edit_screen(
                        callback.message, _greeting(), greeting_keyboard(context.choices)
                    )
            return
        locale, effective, language_name = view
        with _locale_ctx(i18n, locale):
            await _answer(callback, _("Часовой пояс: {timezone}").format(timezone=effective))
            if isinstance(callback.message, Message):
                await _edit_screen(
                    callback.message, _profile_text(effective, language_name), profile_keyboard()
                )

    async def open_profile_languages(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        """Profile -> «Язык»: the active-language list (round 3), read-only."""
        if event_chat is None or event_chat.type != "private":
            return
        user = callback.from_user
        async with session_factory() as session:
            row = (
                await session.execute(
                    select(Customer.timezone, Customer.language_code).where(
                        Customer.tenant_id == tenant_id,
                        Customer.telegram_user_id == user.id,
                    )
                )
            ).one_or_none()
            customer = (row[0], row[1]) if row is not None else None
            context = client_language_context
            if context is None:
                context = await load_language_context(session, tenant_id)
            locale, effective, language_name = await _profile_view(
                session, tenant_id, customer, user.language_code, context
            )
        with _locale_ctx(i18n, locale):
            await _answer(callback)
            if isinstance(callback.message, Message):
                await _edit_screen(
                    callback.message,
                    _profile_text(effective, language_name, screen="lang"),
                    profile_language_keyboard(context.choices),
                )

    async def choose_profile_language(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        """Profile language choice: save (live codes only) and return to the profile."""
        if event_chat is None or event_chat.type != "private":
            return
        code = (callback.data or "").removeprefix(PROFILE_LANG_SET_PREFIX).strip().lower()
        if not code:
            return  # anti-forged: an empty code is never stored (whitelist pattern)
        user = callback.from_user
        context = client_language_context
        async with session_factory.begin() as session:
            customer = await CustomerRepository(session).set_language(tenant_id, user.id, code)
            if context is None:
                context = await load_language_context(session, tenant_id)
            view = None
            if customer is not None:
                view = await _profile_view(
                    session,
                    tenant_id,
                    (customer.timezone, customer.language_code),
                    user.language_code,
                    context,
                )
        if view is None:
            # No customer row: nothing stored - the greeting instead of a false "saved".
            _log.debug("client_bot_language_save_skipped_no_customer_row", tenant_id=tenant_id)
            locale = context.resolve(user.language_code)
            with _locale_ctx(i18n, locale):
                await _answer(callback, _greeting())
                if isinstance(callback.message, Message):
                    await _edit_screen(
                        callback.message, _greeting(), greeting_keyboard(context.choices)
                    )
            return
        saved = (
            customer is not None
            and customer.language_code == code
            and any(c == code for c, _n in context.choices)
        )
        locale, effective, language_name = view
        with _locale_ctx(i18n, locale):
            await _answer(
                callback, _("Язык сохранён.") if saved else _("Язык не найден или отключён.")
            )
            if isinstance(callback.message, Message):
                await _edit_screen(
                    callback.message, _profile_text(effective, language_name), profile_keyboard()
                )

    async def back_to_greeting(
        callback: CallbackQuery,
        bot_id: UUID,
        tenant_id: UUID,
        event_chat: Chat | None = None,
        client_language_context: LanguageContext | None = None,
    ) -> None:
        if event_chat is None or event_chat.type != "private":
            return
        user = callback.from_user
        async with session_factory() as session:
            stored = (
                await session.execute(
                    select(Customer.language_code).where(
                        Customer.tenant_id == tenant_id,
                        Customer.telegram_user_id == user.id,
                    )
                )
            ).scalar_one_or_none()
            context = client_language_context
            if context is None:
                context = await load_language_context(session, tenant_id)
        locale = context.resolve(stored or user.language_code)
        with _locale_ctx(i18n, locale):
            await _answer(callback)
            if isinstance(callback.message, Message):
                if stored:
                    await _edit_screen(callback.message, _welcome(), welcome_keyboard())
                else:
                    await _edit_screen(
                        callback.message, _greeting(), greeting_keyboard(context.choices)
                    )

    router.message.register(start, CommandStart())
    router.callback_query.register(choose_language, F.data.startswith(LANG_CALLBACK_PREFIX))
    router.callback_query.register(
        choose_profile_language, F.data.startswith(PROFILE_LANG_SET_PREFIX)
    )
    router.callback_query.register(open_profile_languages, F.data == PROFILE_LANG_CALLBACK)
    router.callback_query.register(open_profile, F.data == PROFILE_CALLBACK)
    router.callback_query.register(open_profile_timezones, F.data == PROFILE_TZ_CALLBACK)
    router.callback_query.register(choose_timezone, F.data.startswith(TZ_CALLBACK_PREFIX))
    router.callback_query.register(back_to_greeting, F.data == PROFILE_BACK_CALLBACK)
    # Milestone III (review W5): a registered customer still sees the captcha buttons he was
    # sent - the gate lets the press through, here it only clears the spinner (a live
    # challenge is handled by the middleware before the routers). ``F.message.chat``:
    # ``CallbackQuery`` has no ``chat`` attribute for ``F.chat`` in aiogram 3.
    router.callback_query.register(
        clear_captcha_spinner,
        F.data.startswith(CAPTCHA_CALLBACK_PREFIX),
        F.message.chat.type == "private",
    )
    return router
