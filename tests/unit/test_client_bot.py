"""Client bot stub: middlewares and router through a real Dispatcher (task 12)."""

from __future__ import annotations

import inspect
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.storage.base import DefaultKeyBuilder
from aiogram.fsm.storage.redis import RedisStorage
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    InaccessibleMessage,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from aiogram.utils.i18n import I18n
from redis.asyncio import Redis

from app.core.i18n import DEFAULT_LOCALE, build_i18n
from app.entrypoints.bot_worker import app as worker_app
from app.entrypoints.bot_worker.app import build_dispatcher
from app.modules.logging.events import ActivityEvent
from app.modules.storefront.presentation.tg_client import router as client_router
from app.modules.storefront.presentation.tg_client.catalog import build_catalog_router
from app.modules.storefront.presentation.tg_client.keyboards import (
    greeting_keyboard,
    welcome_keyboard,
)
from app.modules.storefront.presentation.tg_client.middlewares import (
    LANGUAGE_CONTEXT_KEY,
    LOCALE_KEY,
    MAINTENANCE_BLOCKED_KEY,
    TEXT_MARKER,
    ClientClickLogMiddleware,
    ClientI18nMiddleware,
    ClientMaintenanceMiddleware,
    LanguageContext,
)
from app.modules.storefront.presentation.tg_client.router import build_client_router

pytestmark = pytest.mark.req("R-II.10")

USER = User(id=421, is_bot=False, first_name="c", username="buyer", language_code="en")
PRIVATE = Chat(id=USER.id, type="private")
GROUP = Chat(id=-100500, type="supergroup")
BOT_TOKEN = "123456789:AAH-secretTokenValue_abcdefghijklmnop"  # noqa: S105 - synthetic
TENANT_ID = uuid4()
BOT_ID = uuid4()
TELEGRAM_BOT_ID = 777000
GREETING = "Добро пожаловать! Выберите язык:"
WELCOME = "Добро пожаловать!"
SAVED = "Язык сохранён."
STUB = "Идут технические работы. Попробуйте позже."
CONTEXT = LanguageContext(
    choices=(("lv", "Latviešu"), ("ru", "Русский")), tenant_default=None, global_default="ru"
)


def _message_update(text: str = "/start", chat: Chat = PRIVATE) -> Update:
    message = Message(message_id=1, date=datetime.now(UTC), chat=chat, from_user=USER, text=text)
    return Update(update_id=1, message=message)


def _callback_update(data: str = "lang:lv") -> Update:
    message = Message(message_id=1, date=datetime.now(UTC), chat=PRIVATE, text=GREETING)
    callback = CallbackQuery(
        id="cb1", from_user=USER, chat_instance="ci", data=data, message=message
    )
    return Update(update_id=2, callback_query=callback)


def _data(**extra: Any) -> dict[str, Any]:
    return {
        "event_from_user": USER,
        "event_chat": PRIVATE,
        "tenant_id": TENANT_ID,
        "telegram_bot_id": TELEGRAM_BOT_ID,
        **extra,
    }


class _Handler:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __call__(self, event: Any, data: dict[str, Any]) -> str:
        self.calls.append(data)
        return "handled"


class _Gate:
    def __init__(self, on: bool) -> None:
        self.on = on

    async def is_on(self) -> bool:
        return self.on


class _Activity:
    def __init__(self) -> None:
        self.events: list[ActivityEvent] = []

    def log(self, event: ActivityEvent) -> None:
        self.events.append(event)


# --- i18n middleware -------------------------------------------------------------------


async def test_i18n_sets_resolved_locale_and_context_per_update() -> None:
    i18n = build_i18n()
    assert i18n is not None
    loader = AsyncMock(return_value=("lv", CONTEXT))
    seen: list[str] = []

    async def handler(event: Any, data: dict[str, Any]) -> str:
        current = I18n.get_current()
        assert current is not None
        seen.append(current.current_locale)
        return "handled"

    data = _data()
    assert await ClientI18nMiddleware(i18n, loader)(handler, _message_update(), data) == "handled"
    loader.assert_awaited_once_with(USER.id, TENANT_ID, USER.language_code)
    assert data[LOCALE_KEY] == "lv"
    assert data[LANGUAGE_CONTEXT_KEY] is CONTEXT
    assert seen == ["lv"]


async def test_i18n_loader_failure_falls_back_to_default_locale() -> None:
    i18n = build_i18n()
    loader = AsyncMock(side_effect=RuntimeError("db down"))
    handler = _Handler()
    data = _data()
    assert await ClientI18nMiddleware(i18n, loader)(handler, _message_update(), data) == "handled"
    assert data[LOCALE_KEY] == DEFAULT_LOCALE
    assert LANGUAGE_CONTEXT_KEY not in data
    assert len(handler.calls) == 1


async def test_i18n_passes_through_without_user() -> None:
    loader = AsyncMock()
    handler = _Handler()
    middleware = ClientI18nMiddleware(build_i18n(), loader)
    assert await middleware(handler, Update(update_id=3), {}) == "handled"
    loader.assert_not_awaited()


async def test_i18n_passes_through_without_tenant_id() -> None:
    loader = AsyncMock()
    handler = _Handler()
    data = _data()
    del data["tenant_id"]
    middleware = ClientI18nMiddleware(build_i18n(), loader)
    assert await middleware(handler, _message_update(), data) == "handled"
    loader.assert_not_awaited()


async def test_i18n_passes_through_non_private_chat() -> None:
    loader = AsyncMock()
    handler = _Handler()
    middleware = ClientI18nMiddleware(build_i18n(), loader)
    data = _data(event_chat=GROUP)
    assert await middleware(handler, _message_update(chat=GROUP), data) == "handled"
    loader.assert_not_awaited()


# --- maintenance middleware ------------------------------------------------------------


@pytest.mark.req("S-II.4")
async def test_maintenance_stub_for_every_customer() -> None:
    handler, bot = _Handler(), AsyncMock()
    data = _data(bot=bot)
    assert await ClientMaintenanceMiddleware(_Gate(True))(handler, _message_update(), data) is None
    assert handler.calls == [] and data[MAINTENANCE_BLOCKED_KEY] is True
    bot.send_message.assert_awaited_once_with(USER.id, STUB)


@pytest.mark.req("S-II.4")
async def test_maintenance_stub_for_callback() -> None:
    bot = AsyncMock()
    handler = _Handler()
    data = _data(bot=bot)
    await ClientMaintenanceMiddleware(_Gate(True))(handler, _callback_update(), data)
    assert handler.calls == []
    bot.answer_callback_query.assert_awaited_once()
    assert bot.answer_callback_query.await_args.kwargs["text"] == STUB


@pytest.mark.req("S-II.4")
async def test_maintenance_in_group_blocks_without_stub() -> None:
    handler, bot = _Handler(), AsyncMock()
    data = _data(bot=bot, event_chat=GROUP)
    update = _message_update(chat=GROUP)
    assert await ClientMaintenanceMiddleware(_Gate(True))(handler, update, data) is None
    assert handler.calls == [] and data[MAINTENANCE_BLOCKED_KEY] is True
    assert bot.mock_calls == []  # no group spam


@pytest.mark.req("S-II.4")
async def test_maintenance_off_passes_through() -> None:
    handler = _Handler()
    middleware = ClientMaintenanceMiddleware(_Gate(False))
    assert await middleware(handler, _message_update(), _data()) == "handled"


# --- click-log middleware --------------------------------------------------------------


async def test_click_log_uses_shop_bot_telegram_id_and_tenant() -> None:
    activity = _Activity()
    middleware = ClientClickLogMiddleware(activity)
    await middleware(_Handler(), _callback_update("lang:lv"), _data())
    await middleware(_Handler(), _message_update("/start deep_link"), _data())
    first, second = activity.events
    assert first.telegram_bot_id == second.telegram_bot_id == TELEGRAM_BOT_ID
    assert first.tenant_id == second.tenant_id == TENANT_ID
    assert first.telegram_user_id == USER.id
    assert (first.action_type, first.callback_data, first.source, first.user_type) == (
        "callback",
        "lang:lv",
        "client_bot",
        "customer",
    )
    assert (second.action_type, second.button, second.username) == ("command", "/start", "buyer")
    assert first.result is None


async def test_click_log_command_with_bot_mention() -> None:
    activity = _Activity()
    middleware = ClientClickLogMiddleware(activity)
    await middleware(_Handler(), _message_update("/start@MyShopBot payload"), _data())
    event = activity.events[0]
    assert (event.action_type, event.button) == ("command", "/start")


async def test_click_log_whitespace_only_text_never_raises() -> None:
    """Whitespace-only text splits into [] - describe_update must not index it (B2)."""
    activity = _Activity()
    middleware = ClientClickLogMiddleware(activity)
    await middleware(_Handler(), _message_update(" \t\u00a0"), _data())
    event = activity.events[0]
    assert (event.action_type, event.button) == ("message", TEXT_MARKER)


async def test_click_log_never_stores_free_text_or_token() -> None:
    activity = _Activity()
    middleware = ClientClickLogMiddleware(activity)
    await middleware(_Handler(), _message_update(f"мой токен {BOT_TOKEN}"), _data())
    await middleware(_Handler(), _message_update(BOT_TOKEN), _data())
    for event in activity.events:
        assert event.action_type == "message" and event.button == TEXT_MARKER
        assert BOT_TOKEN not in repr(event) and "secretToken" not in repr(event)


async def test_click_log_marks_maintenance_blocked_update() -> None:
    activity, bot = _Activity(), AsyncMock()
    maintenance = ClientMaintenanceMiddleware(_Gate(True))
    inner = _Handler()

    async def chain(event: Any, data: dict[str, Any]) -> Any:
        return await maintenance(inner, event, data)

    click = ClientClickLogMiddleware(activity)
    await click(chain, _message_update(), _data(bot=bot))
    assert activity.events[0].result == "maintenance"
    assert inner.calls == []


async def test_click_log_failure_does_not_break_update() -> None:
    class _Broken:
        def log(self, event: ActivityEvent) -> None:
            raise RuntimeError("boom")

    handler = _Handler()
    assert await ClientClickLogMiddleware(_Broken())(handler, _message_update(), _data()) == (
        "handled"
    )


async def test_click_log_skips_update_without_bot_context() -> None:
    activity = _Activity()
    handler = _Handler()
    middleware = ClientClickLogMiddleware(activity)
    data = {"event_from_user": USER}
    assert await middleware(handler, _message_update(), data) == "handled"
    assert activity.events == []


# --- router through a real Dispatcher --------------------------------------------------


@asynccontextmanager
async def _session_begin() -> Any:
    yield None


class _FakeSession:
    """Read side of the start handler: the stored customer language."""

    def __init__(self, stored: dict[str, Any]) -> None:
        self._stored = stored

    async def execute(self, stmt: Any) -> Any:
        return SimpleNamespace(scalar_one_or_none=lambda: self._stored.get("language_code"))


def _fake_repo(monkeypatch: pytest.MonkeyPatch, stored: dict[str, Any]) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    live = {code for code, _name in CONTEXT.choices}

    class _FakeRepo:
        def __init__(self, session: Any) -> None:
            pass

        async def upsert(
            self,
            tenant_id: UUID,
            telegram_user_id: int,
            username: str | None,
            language_code: str | None = None,
            *,
            first_bot_id: UUID | None = None,
        ) -> Any:
            calls.append(
                {
                    "tenant_id": tenant_id,
                    "telegram_user_id": telegram_user_id,
                    "username": username,
                    "language_code": language_code,
                    "first_bot_id": first_bot_id,
                }
            )
            code = language_code.strip().lower() if language_code else None
            # Mirrors CustomerRepository.upsert: dead code -> NULL keeps the stored value.
            lang = code if code in live else stored.get("language_code")
            return SimpleNamespace(language_code=lang)

    monkeypatch.setattr(client_router, "CustomerRepository", _FakeRepo)
    monkeypatch.setattr(client_router, "load_language_context", AsyncMock(return_value=CONTEXT))
    return calls


def _dispatcher(
    activity: _Activity,
    *,
    gate_on: bool = False,
    with_i18n: bool = True,
    stored: dict[str, Any] | None = None,
) -> Dispatcher:
    dispatcher = Dispatcher(disable_fsm=True)
    i18n = build_i18n() if with_i18n else None
    if with_i18n:
        loader = AsyncMock(return_value=(DEFAULT_LOCALE, CONTEXT))
        dispatcher.update.outer_middleware(ClientI18nMiddleware(i18n, loader))
    dispatcher.update.outer_middleware(ClientClickLogMiddleware(activity))
    dispatcher.update.outer_middleware(ClientMaintenanceMiddleware(_Gate(gate_on)))
    session = _FakeSession(stored if stored is not None else {})

    @asynccontextmanager
    async def _begin() -> Any:
        yield session

    factory = cast(Any, SimpleNamespace(begin=_begin))
    dispatcher.include_router(build_client_router(factory, i18n, default_timezone="UTC"))
    return dispatcher


def _sent(bot: Any) -> list[Any]:
    return [call.args[0] for call in bot.await_args_list if call.args]


def _recording_bot(locales: list[str | None]) -> tuple[Bot, AsyncMock]:
    """Bot double that records the I18n locale active at each Telegram call."""
    mock = AsyncMock()

    def effect(method: Any, *args: Any, **kwargs: Any) -> None:
        current = I18n.get_current()
        locales.append(current.current_locale if current is not None else None)

    mock.side_effect = effect
    return cast(Bot, mock), mock


async def _feed(dispatcher: Dispatcher, bot: Any, update: Update) -> None:
    await dispatcher.feed_update(
        bot, update, bot_id=BOT_ID, telegram_bot_id=TELEGRAM_BOT_ID, tenant_id=TENANT_ID
    )


async def test_start_upserts_customer_answers_and_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    locales: list[str | None] = []
    bot, mock = _recording_bot(locales)
    await _feed(_dispatcher(activity), bot, _message_update("/start"))
    assert calls == [
        {
            "tenant_id": TENANT_ID,
            "telegram_user_id": USER.id,
            "username": "buyer",
            "language_code": "en",
            "first_bot_id": BOT_ID,
        }
    ]
    # The LanguageContext of the i18n middleware is reused: no second read (A4).
    cast(AsyncMock, client_router.load_language_context).assert_not_awaited()
    sent = _sent(mock)
    assert len(sent) == 1 and isinstance(sent[0], SendMessage)
    assert sent[0].text == GREETING and sent[0].chat_id == USER.id
    markup = sent[0].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    buttons = markup.inline_keyboard
    assert [row[0].callback_data for row in buttons] == [
        "lang:lv",
        "lang:ru",
        "sf:open",
        "profile:open",
    ]
    assert [row[0].text for row in buttons] == ["Latviešu", "Русский", "Каталог", "Профиль"]
    assert locales == ["ru"]  # unknown "en" -> global default, asserted via I18n context
    event = activity.events[0]
    assert event.telegram_bot_id == TELEGRAM_BOT_ID and event.tenant_id == TENANT_ID
    assert (event.action_type, event.button, event.user_type, event.source) == (
        "command",
        "/start",
        "customer",
        "client_bot",
    )


async def test_start_without_i18n_falls_back_to_own_context_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity, with_i18n=False), cast(Bot, mock), _message_update())
    assert calls
    cast(AsyncMock, client_router.load_language_context).assert_awaited_once()
    sent = _sent(mock)
    assert len(sent) == 1 and isinstance(sent[0], SendMessage)
    assert sent[0].text == GREETING


async def test_language_choice_is_saved_and_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    locales: list[str | None] = []
    bot, mock = _recording_bot(locales)
    await _feed(_dispatcher(activity), bot, _callback_update("lang:lv"))
    assert calls[0]["language_code"] == "lv"
    assert calls[0]["first_bot_id"] == BOT_ID
    sent = _sent(mock)
    answers = [m for m in sent if isinstance(m, AnswerCallbackQuery)]
    edits = [m for m in sent if isinstance(m, EditMessageText)]
    assert answers and answers[0].text == SAVED
    assert edits and edits[0].text == WELCOME  # round 3: the language list is gone
    markup = edits[0].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [row[0].callback_data for row in markup.inline_keyboard] == ["sf:open", "profile:open"]
    assert locales == ["lv", "lv"]  # the answer really runs on the new locale
    assert activity.events[0].callback_data == "lang:lv"
    assert activity.events[0].result is None


async def test_dead_language_choice_does_not_claim_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, {"language_code": "ru"})
    activity = _Activity()
    locales: list[str | None] = []
    bot, mock = _recording_bot(locales)
    await _feed(_dispatcher(activity), bot, _callback_update("lang:de"))
    assert calls[0]["language_code"] == "de"
    sent = _sent(mock)
    answers = [m for m in sent if isinstance(m, AnswerCallbackQuery)]
    edits = [m for m in sent if isinstance(m, EditMessageText)]
    # No false "saved": the greeting on the actually resolved language instead (A3).
    assert answers and answers[0].text == GREETING
    assert edits and edits[0].text == GREETING
    assert locales == ["ru", "ru"]


async def test_repeated_language_click_not_modified_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, {"language_code": "lv"})
    activity = _Activity()
    mock = AsyncMock()

    def effect(method: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(method, EditMessageText):
            raise TelegramBadRequest(method, "Bad Request: message is not modified")

    mock.side_effect = effect
    await _feed(_dispatcher(activity), cast(Bot, mock), _callback_update("lang:lv"))
    assert calls[0]["language_code"] == "lv"
    answers = [m for m in _sent(mock) if isinstance(m, AnswerCallbackQuery)]
    assert answers and answers[0].text == SAVED
    assert activity.events[0].result is None


async def test_language_click_stale_callback_answer_is_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()

    def effect(method: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(method, AnswerCallbackQuery):
            raise TelegramBadRequest(method, "Bad Request: query is too old")

    mock.side_effect = effect
    await _feed(_dispatcher(activity), cast(Bot, mock), _callback_update("lang:lv"))
    assert calls  # the upsert happened despite the stale callback answer
    edits = [m for m in _sent(mock) if isinstance(m, EditMessageText)]
    assert edits  # the handler continued to the edit


async def test_maintenance_blocks_start_handler_and_logs_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity, gate_on=True), cast(Bot, mock), _message_update("/start"))
    assert calls == []  # the handler (and the upsert) never ran
    mock.send_message.assert_awaited_once_with(USER.id, STUB)
    assert activity.events[0].result == "maintenance"
    assert BOT_TOKEN not in repr(activity.events[0])


async def test_maintenance_stub_forbidden_is_best_effort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()
    mock.send_message.side_effect = TelegramForbiddenError(
        SendMessage(chat_id=USER.id, text=STUB), "Forbidden: bot was blocked by the user"
    )
    await _feed(_dispatcher(activity, gate_on=True), cast(Bot, mock), _message_update())
    assert calls == []
    assert activity.events[0].result == "maintenance"


async def test_start_in_group_is_ignored_but_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity), cast(Bot, mock), _message_update("/start", chat=GROUP))
    assert calls == []  # no upsert
    assert mock.await_args_list == []  # no answer into the group
    assert activity.events[0].action_type == "command"


async def test_maintenance_in_group_sends_no_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity, gate_on=True), cast(Bot, mock), _message_update(chat=GROUP))
    assert calls == []
    assert mock.await_args_list == []
    assert activity.events[0].result == "maintenance"


async def test_callback_without_message_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()
    callback = CallbackQuery(id="cb2", from_user=USER, chat_instance="ci", data="lang:lv")
    update = Update(update_id=3, callback_query=callback)
    await _feed(_dispatcher(activity), cast(Bot, mock), update)
    assert calls == [] and mock.await_args_list == []
    assert activity.events[0].action_type == "callback"


async def test_callback_inaccessible_message_answers_without_edit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()
    callback = CallbackQuery(
        id="cb3",
        from_user=USER,
        chat_instance="ci",
        data="lang:lv",
        message=InaccessibleMessage(chat=PRIVATE, message_id=1),
    )
    await _feed(
        _dispatcher(activity), cast(Bot, mock), Update(update_id=4, callback_query=callback)
    )
    assert calls[0]["language_code"] == "lv"
    sent = _sent(mock)
    assert any(isinstance(m, AnswerCallbackQuery) for m in sent)
    assert not any(isinstance(m, EditMessageText) for m in sent)


async def test_unknown_callback_data_is_ignored_but_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity), cast(Bot, mock), _callback_update("shops:1"))
    assert calls == [] and mock.await_args_list == []
    assert activity.events[0].callback_data == "shops:1"


async def test_start_keeps_previously_chosen_language(monkeypatch: pytest.MonkeyPatch) -> None:
    stored = {"language_code": "lv"}
    calls = _fake_repo(monkeypatch, stored)
    activity = _Activity()
    locales: list[str | None] = []
    bot, mock = _recording_bot(locales)
    await _feed(_dispatcher(activity, stored=stored), bot, _message_update("/start"))
    assert calls[0]["language_code"] is None  # the Telegram code never overwrites a choice
    sent = _sent(mock)
    assert len(sent) == 1 and isinstance(sent[0], SendMessage)
    assert sent[0].text == WELCOME  # round 3: a repeated /start has no language list
    markup = sent[0].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [row[0].callback_data for row in markup.inline_keyboard] == ["sf:open", "profile:open"]
    assert locales == ["lv"]  # greeting on the stored language


async def test_deactivated_stored_language_click_is_not_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code == stored one but deactivated: coalesce keeps the old value without a write,
    the live-list check must not claim success (fix-wave B)."""
    narrow = LanguageContext(choices=(("ru", "Русский"),), tenant_default=None, global_default="ru")
    monkeypatch.setattr("tests.unit.test_client_bot.CONTEXT", narrow)
    stored = {"language_code": "lv"}
    calls = _fake_repo(monkeypatch, stored)
    mock = AsyncMock()
    await _feed(
        _dispatcher(_Activity(), stored=stored), cast(Bot, mock), _callback_update("lang:lv")
    )
    assert calls[0]["language_code"] == "lv"
    answers = [m for m in _sent(mock) if isinstance(m, AnswerCallbackQuery)]
    edits = [m for m in _sent(mock) if isinstance(m, EditMessageText)]
    assert answers and answers[0].text == GREETING  # no false "saved"
    assert edits and edits[0].text == GREETING
    markup = edits[0].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "lang:ru",
        "sf:open",
        "profile:open",
    ]


async def test_edit_greeting_other_bad_request_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()

    def effect(method: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(method, EditMessageText):
            raise TelegramBadRequest(method, "Bad Request: message to edit not found")

    mock.side_effect = effect
    with pytest.raises(TelegramBadRequest):
        await _feed(_dispatcher(activity), cast(Bot, mock), _callback_update("lang:lv"))
    assert calls
    assert activity.events  # click-log recorded the update despite the failure


async def test_maintenance_edited_message_and_channel_post_send_no_stub(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, {})
    activity = _Activity()
    mock = AsyncMock()
    dispatcher = _dispatcher(activity, gate_on=True)
    edited = Update(
        update_id=5,
        edited_message=Message(
            message_id=1, date=datetime.now(UTC), chat=PRIVATE, from_user=USER, text="hi"
        ),
    )
    await _feed(dispatcher, cast(Bot, mock), edited)
    channel = Update(
        update_id=6,
        channel_post=Message(
            message_id=1, date=datetime.now(UTC), chat=Chat(id=-100900, type="channel"), text="p"
        ),
    )
    await _feed(dispatcher, cast(Bot, mock), channel)
    assert calls == [] and mock.await_args_list == []
    assert len(activity.events) == 1  # channel_post has no user -> not logged
    assert activity.events[0].action_type == "edited_message"
    assert activity.events[0].result == "maintenance"


# --- production wiring -----------------------------------------------------------------


def test_build_dispatcher_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Production order tracing -> i18n -> click-log -> maintenance -> captcha + FSM builder."""
    seen: dict[str, Any] = {}
    real_builder = client_router.build_client_router

    def spy(session_factory: Any, i18n: Any, *, default_timezone: str) -> Any:
        seen["default_timezone"] = default_timezone
        return real_builder(session_factory, i18n, default_timezone=default_timezone)

    monkeypatch.setattr(worker_app, "build_client_router", spy)
    redis = cast(Redis, AsyncMock())
    factory = cast(Any, SimpleNamespace(begin=_session_begin))
    dispatcher = build_dispatcher(
        redis=redis, session_factory=factory, activity=_Activity(), default_timezone="Asia/Dubai"
    )
    # Settings.default_timezone is passed through; a regression to a hardcoded default fails.
    assert seen["default_timezone"] == "Asia/Dubai"
    param = inspect.signature(client_router.build_client_router).parameters["default_timezone"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty
    names = [type(middleware).__name__ for middleware in dispatcher.update.outer_middleware]
    expected = [
        "AiogramTracingMiddleware",
        "ClientI18nMiddleware",
        "ClientClickLogMiddleware",
        "ClientMaintenanceMiddleware",
        "ClientCaptchaMiddleware",
    ]
    # aiogram adds its own internal update middlewares; check the order of ours.
    assert [name for name in names if name in expected] == expected
    storage = dispatcher.storage
    assert isinstance(storage, RedisStorage)
    builder = storage.key_builder
    assert isinstance(builder, DefaultKeyBuilder)
    assert builder.prefix == "fsm" and builder.with_bot_id is True
    assert any(router.name == "tg_client" for router in dispatcher.sub_routers)


def test_menu_keyboards_offer_the_catalog_entry() -> None:
    """Task-07 follow-up: «Каталог» in the greeting/welcome leads to sf:open (sections)."""
    for markup in (greeting_keyboard(CONTEXT.choices), welcome_keyboard()):
        data = [b.callback_data for row in markup.inline_keyboard for b in row]
        assert "sf:open" in data
        assert all(b.text for row in markup.inline_keyboard for b in row)


def test_build_dispatcher_wires_catalog_router_with_card_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix-wave F10: build_dispatcher includes tg_client_catalog and passes card_storage;
    task-08: the click-log activity sink is wired into the purchase flow as well."""
    seen: dict[str, Any] = {}
    real_builder = build_catalog_router

    def spy(
        session_factory: Any,
        i18n: Any,
        *,
        storage: Any = None,
        activity: Any = None,
        redis: Any = None,
    ) -> Any:
        seen["storage"] = storage
        seen["activity"] = activity
        seen["redis"] = redis
        return real_builder(session_factory, i18n, storage=storage, activity=activity, redis=redis)

    monkeypatch.setattr(worker_app, "build_catalog_router", spy)
    sentinel = object()
    activity = _Activity()
    dispatcher = build_dispatcher(
        redis=cast(Redis, AsyncMock()),
        session_factory=cast(Any, SimpleNamespace(begin=_session_begin)),
        activity=activity,
        default_timezone="UTC",
        card_storage=cast(Any, sentinel),
    )
    assert seen["storage"] is sentinel
    assert seen["activity"] is activity
    assert any(router.name == "tg_client_catalog" for router in dispatcher.sub_routers)
