"""Client timezone profile: presets, effective fallback, anti-forged (task 12a)."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, EditMessageText
from aiogram.types import (
    CallbackQuery,
    Chat,
    InaccessibleMessage,
    InlineKeyboardMarkup,
    Message,
    Update,
)

from app.core.i18n import DEFAULT_LOCALE, build_i18n
from app.modules.storefront.presentation.tg_client import router as client_router
from app.modules.storefront.presentation.tg_client.middlewares import (
    ClientClickLogMiddleware,
    ClientI18nMiddleware,
    ClientMaintenanceMiddleware,
    LanguageContext,
)
from app.modules.storefront.presentation.tg_client.router import build_client_router
from app.shared_kernel.timezones import TIMEZONE_PRESETS

from .test_client_bot import (
    BOT_ID,
    CONTEXT,
    GREETING,
    GROUP,
    PRIVATE,
    TELEGRAM_BOT_ID,
    TENANT_ID,
    USER,
    WELCOME,
    _Activity,
    _Gate,
)

pytestmark = pytest.mark.req("R-II.17")


def _callback(data: str, chat: Chat = PRIVATE) -> Update:
    message = Message(message_id=1, date=datetime.now(UTC), chat=chat, text="screen")
    callback = CallbackQuery(
        id="cb1", from_user=USER, chat_instance="ci", data=data, message=message
    )
    return Update(update_id=1, callback_query=callback)


class _ProfileSession:
    """Dispatches the profile reads by the selected column names."""

    def __init__(
        self, customer: tuple[str | None, str | None] | None, tenant_tz: str | None
    ) -> None:
        self._customer = customer
        self._tenant_tz = tenant_tz

    async def execute(self, stmt: Any) -> Any:
        names = [column["name"] for column in stmt.column_descriptions]
        if names == ["timezone", "language_code"]:
            return SimpleNamespace(one_or_none=lambda: self._customer)
        if names == ["timezone"]:
            return SimpleNamespace(scalar_one_or_none=lambda: self._tenant_tz)
        if names == ["language_code"]:
            stored = self._customer[1] if self._customer is not None else None
            return SimpleNamespace(scalar_one_or_none=lambda: stored)
        if names == ["currency"]:  # task-08: the profile balance line
            return SimpleNamespace(scalar_one_or_none=lambda: "RUB")
        if names == ["amount"]:
            return SimpleNamespace(scalar_one_or_none=lambda: Decimal("0.00"))
        raise AssertionError(f"unexpected select: {names}")


class _Factory:
    """Both ``factory()`` (read-only) and ``factory.begin()`` yield the same fake."""

    def __init__(self, session: Any) -> None:
        self._session = session

    @asynccontextmanager
    async def _open(self) -> Any:
        yield self._session

    def __call__(self) -> Any:
        return self._open()

    def begin(self) -> Any:
        return self._open()


def _fake_repo(
    monkeypatch: pytest.MonkeyPatch, customer: tuple[str | None, str | None] | None
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []
    stored: dict[str, Any] = {"timezone": customer[0] if customer is not None else None}
    language: dict[str, Any] = {"code": customer[1] if customer is not None else None}
    live = {code for code, _name in CONTEXT.choices}

    class _FakeRepo:
        def __init__(self, session: Any) -> None:
            pass

        async def set_timezone(self, tenant_id: UUID, telegram_user_id: int, timezone: str) -> Any:
            calls.append(
                {"tenant_id": tenant_id, "telegram_user_id": telegram_user_id, "timezone": timezone}
            )
            if customer is None:
                return None
            stored["timezone"] = timezone  # the fake persists, not echoes the argument
            return SimpleNamespace(timezone=stored["timezone"], language_code=language["code"])

        async def set_language(
            self, tenant_id: UUID, telegram_user_id: int, language_code: str
        ) -> Any:
            calls.append(
                {
                    "tenant_id": tenant_id,
                    "telegram_user_id": telegram_user_id,
                    "language_code": language_code,
                }
            )
            if customer is None:
                return None
            code = language_code.strip().lower()
            # Mirrors CustomerRepository.set_language: a dead code keeps the stored value.
            if code in live:
                language["code"] = code
            return SimpleNamespace(timezone=stored["timezone"], language_code=language["code"])

    monkeypatch.setattr(client_router, "CustomerRepository", _FakeRepo)
    monkeypatch.setattr(client_router, "load_language_context", AsyncMock(return_value=CONTEXT))
    return calls


def _dispatcher(
    activity: _Activity,
    customer: tuple[str | None, str | None] | None,
    *,
    tenant_tz: str | None = "Europe/Berlin",
    default_timezone: str = "UTC",
) -> Dispatcher:
    dispatcher = Dispatcher(disable_fsm=True)
    i18n = build_i18n()
    loader = AsyncMock(return_value=(DEFAULT_LOCALE, CONTEXT))
    dispatcher.update.outer_middleware(ClientI18nMiddleware(i18n, loader))
    dispatcher.update.outer_middleware(ClientClickLogMiddleware(activity))
    dispatcher.update.outer_middleware(ClientMaintenanceMiddleware(_Gate(False)))
    factory = cast(Any, _Factory(_ProfileSession(customer, tenant_tz)))
    dispatcher.include_router(build_client_router(factory, i18n, default_timezone=default_timezone))
    return dispatcher


async def _feed(dispatcher: Dispatcher, bot: Any, update: Update) -> None:
    await dispatcher.feed_update(
        bot, update, bot_id=BOT_ID, telegram_bot_id=TELEGRAM_BOT_ID, tenant_id=TENANT_ID
    )


def _sent(bot: Any) -> list[Any]:
    return [call.args[0] for call in bot.await_args_list if call.args]


def _edits(bot: Any) -> list[EditMessageText]:
    return [m for m in _sent(bot) if isinstance(m, EditMessageText)]


async def test_profile_shows_customer_timezone_and_language(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, ("Europe/Moscow", "lv"))
    activity = _Activity()
    mock = AsyncMock()
    await _feed(
        _dispatcher(activity, ("Europe/Moscow", "lv")), cast(Bot, mock), _callback("profile:open")
    )
    assert calls == []  # opening the profile never writes
    edits = _edits(mock)
    assert len(edits) == 1
    text = edits[0].text or ""
    assert "Часовой пояс: Europe/Moscow" in text
    assert "Язык: Latviešu" in text
    assert "Выберите часовой пояс" not in text  # round 4: the profile itself has no prompt
    markup = edits[0].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "sf:topup",
        "profile:lang",
        "profile:tz",
        "profile:back",
    ]
    assert activity.events[0].callback_data == "profile:open"


async def test_profile_falls_back_to_tenant_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_repo(monkeypatch, (None, None))
    mock = AsyncMock()
    await _feed(_dispatcher(_Activity(), (None, None)), cast(Bot, mock), _callback("profile:open"))
    assert "Часовой пояс: Europe/Berlin" in (_edits(mock)[0].text or "")


async def test_profile_default_branch_uses_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_repo(monkeypatch, None)  # no customer row at all
    mock = AsyncMock()
    dispatcher = _dispatcher(_Activity(), None, tenant_tz=None, default_timezone="Asia/Dubai")
    await _feed(dispatcher, cast(Bot, mock), _callback("profile:open"))
    assert "Часовой пояс: Asia/Dubai" in (_edits(mock)[0].text or "")


async def test_preset_choice_is_saved_with_tenant_scope_and_rerendered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, (None, "ru"))
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity, (None, "ru")), cast(Bot, mock), _callback("tz:Europe/Moscow"))
    assert calls == [
        {"tenant_id": TENANT_ID, "telegram_user_id": USER.id, "timezone": "Europe/Moscow"}
    ]
    answers = [m for m in _sent(mock) if isinstance(m, AnswerCallbackQuery)]
    assert answers and answers[0].text == "Часовой пояс: Europe/Moscow"
    assert "Часовой пояс: Europe/Moscow" in (_edits(mock)[0].text or "")
    markup = _edits(mock)[0].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "sf:topup",
        "profile:lang",
        "profile:tz",
        "profile:back",
    ]  # round 4: saving a zone returns to the two-button profile


async def test_preset_choice_without_customer_row_is_neutral(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No row -> nothing stored: the greeting instead of a false confirmation (fix-wave)."""
    calls = _fake_repo(monkeypatch, None)
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity, None), cast(Bot, mock), _callback("tz:UTC"))
    assert calls[0]["timezone"] == "UTC"
    answers = [m for m in _sent(mock) if isinstance(m, AnswerCallbackQuery)]
    assert answers and answers[0].text == GREETING  # no misleading "saved" toast
    edits = _edits(mock)
    assert edits and edits[0].text == GREETING
    markup = edits[0].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert markup.inline_keyboard[-1][0].callback_data == "profile:open"


@pytest.mark.parametrize("zone", ["Europe/Atlantis", "Not/AZone", "", "UTC;DROP"])
async def test_forged_zone_is_never_stored(monkeypatch: pytest.MonkeyPatch, zone: str) -> None:
    calls = _fake_repo(monkeypatch, (None, None))
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity, (None, None)), cast(Bot, mock), _callback(f"tz:{zone}"))
    assert calls == [] and mock.await_args_list == []
    assert activity.events[0].action_type == "callback"  # click-log still records it


async def test_unknown_callback_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_repo(monkeypatch, (None, None))
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity, (None, None)), cast(Bot, mock), _callback("unknown:1"))
    assert calls == [] and mock.await_args_list == []
    assert activity.events[0].callback_data == "unknown:1"


@pytest.mark.parametrize(
    "data",
    ["profile:open", "profile:tz", "tz:UTC", "profile:back", "profile:lang", "profile:lang:lv"],
)
async def test_profile_handlers_are_private_only(
    monkeypatch: pytest.MonkeyPatch, data: str
) -> None:
    calls = _fake_repo(monkeypatch, (None, None))
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity, (None, None)), cast(Bot, mock), _callback(data, chat=GROUP))
    assert calls == [] and mock.await_args_list == []
    assert activity.events  # logged, but no answer into the group


async def test_repeated_preset_click_not_modified_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, ("Europe/Moscow", "ru"))
    mock = AsyncMock()

    def effect(method: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(method, EditMessageText):
            raise TelegramBadRequest(method, "Bad Request: message is not modified")

    mock.side_effect = effect
    await _feed(
        _dispatcher(_Activity(), ("Europe/Moscow", "ru")),
        cast(Bot, mock),
        _callback("tz:Europe/Moscow"),
    )
    assert calls[0]["timezone"] == "Europe/Moscow"


async def test_back_returns_the_greeting(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_repo(monkeypatch, (None, "lv"))
    mock = AsyncMock()
    await _feed(_dispatcher(_Activity(), (None, "lv")), cast(Bot, mock), _callback("profile:back"))
    assert calls == []
    edits = _edits(mock)
    # Round 3: a stored language hides the list; the greeting keeps Catalog + Profile.
    assert edits and edits[0].text == WELCOME
    markup = edits[0].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "sf:open",
        "profile:open",
    ]


@pytest.mark.parametrize(
    "data",
    ["profile:open", "profile:tz", "tz:UTC", "profile:back", "profile:lang", "profile:lang:lv"],
)
async def test_profile_callback_without_message_is_ignored(
    monkeypatch: pytest.MonkeyPatch, data: str
) -> None:
    calls = _fake_repo(monkeypatch, (None, None))
    activity = _Activity()
    mock = AsyncMock()
    callback = CallbackQuery(id="cb2", from_user=USER, chat_instance="ci", data=data)
    update = Update(update_id=7, callback_query=callback)
    await _feed(_dispatcher(activity, (None, None)), cast(Bot, mock), update)
    assert calls == [] and mock.await_args_list == []
    assert activity.events[0].action_type == "callback"


@pytest.mark.parametrize(
    "data",
    ["profile:open", "profile:tz", "tz:UTC", "profile:back", "profile:lang", "profile:lang:lv"],
)
async def test_profile_callback_inaccessible_message_answers_without_edit(
    monkeypatch: pytest.MonkeyPatch, data: str
) -> None:
    calls = _fake_repo(monkeypatch, (None, None))
    activity = _Activity()
    mock = AsyncMock()
    callback = CallbackQuery(
        id="cb3",
        from_user=USER,
        chat_instance="ci",
        data=data,
        message=InaccessibleMessage(chat=PRIVATE, message_id=1),
    )
    update = Update(update_id=8, callback_query=callback)
    await _feed(_dispatcher(activity, (None, None)), cast(Bot, mock), update)
    sent = _sent(mock)
    assert any(isinstance(m, AnswerCallbackQuery) for m in sent)
    assert not any(isinstance(m, EditMessageText) for m in sent)
    if data == "tz:UTC":
        assert calls[0]["timezone"] == "UTC"
    elif data == "profile:lang:lv":
        assert calls[0]["language_code"] == "lv"
    else:
        assert calls == []


async def test_profile_language_list_offers_only_active_languages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, (None, "ru"))
    mock = AsyncMock()
    await _feed(_dispatcher(_Activity(), (None, "ru")), cast(Bot, mock), _callback("profile:lang"))
    assert calls == []  # opening the list never writes
    edits = _edits(mock)
    assert edits and "Выберите язык" in (edits[0].text or "")
    markup = edits[0].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "profile:lang:lv",
        "profile:lang:ru",
        "profile:open",
    ]


async def test_profile_language_choice_saves_and_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, ("Europe/Moscow", "ru"))
    mock = AsyncMock()
    await _feed(
        _dispatcher(_Activity(), ("Europe/Moscow", "ru")),
        cast(Bot, mock),
        _callback("profile:lang:lv"),
    )
    assert calls == [{"tenant_id": TENANT_ID, "telegram_user_id": USER.id, "language_code": "lv"}]
    answers = [m for m in _sent(mock) if isinstance(m, AnswerCallbackQuery)]
    assert answers and answers[0].text == "Язык сохранён."
    edit = _edits(mock)[0]
    assert "Язык: Latviešu" in (edit.text or "")
    assert "Выберите часовой пояс" not in (edit.text or "")  # round 4: back on the profile
    markup = edit.reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "sf:topup",
        "profile:lang",
        "profile:tz",
        "profile:back",
    ]


async def test_profile_dead_language_is_not_saved(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _fake_repo(monkeypatch, (None, "ru"))
    mock = AsyncMock()
    await _feed(
        _dispatcher(_Activity(), (None, "ru")), cast(Bot, mock), _callback("profile:lang:de")
    )
    assert calls[0]["language_code"] == "de"
    answers = [m for m in _sent(mock) if isinstance(m, AnswerCallbackQuery)]
    assert answers and answers[0].text == "Язык не найден или отключён."
    assert "Язык: Русский" in (_edits(mock)[0].text or "")


async def test_profile_timezone_screen_shows_presets_with_back_to_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 4: «Часовой пояс» opens the presets; «Назад» returns to the profile."""
    calls = _fake_repo(monkeypatch, ("Europe/Moscow", "ru"))
    mock = AsyncMock()
    await _feed(
        _dispatcher(_Activity(), ("Europe/Moscow", "ru")), cast(Bot, mock), _callback("profile:tz")
    )
    assert calls == []  # opening the tz screen never writes
    edits = _edits(mock)
    assert edits and "Выберите часовой пояс" in (edits[0].text or "")
    markup = edits[0].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        *(f"tz:{zone}" for zone in TIMEZONE_PRESETS),
        "profile:open",
    ]


async def test_profile_language_without_customer_row_is_neutral(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, None)
    mock = AsyncMock()
    await _feed(_dispatcher(_Activity(), None), cast(Bot, mock), _callback("profile:lang:lv"))
    assert calls[0]["language_code"] == "lv"
    answers = [m for m in _sent(mock) if isinstance(m, AnswerCallbackQuery)]
    assert answers and answers[0].text == GREETING  # no misleading "saved" toast
    edits = _edits(mock)
    assert edits and edits[0].text == GREETING


async def test_repeated_profile_language_click_not_modified_is_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _fake_repo(monkeypatch, (None, "lv"))
    mock = AsyncMock()

    def effect(method: Any, *args: Any, **kwargs: Any) -> None:
        if isinstance(method, EditMessageText):
            raise TelegramBadRequest(method, "Bad Request: message is not modified")

    mock.side_effect = effect
    await _feed(
        _dispatcher(_Activity(), (None, "lv")), cast(Bot, mock), _callback("profile:lang:lv")
    )
    assert calls[0]["language_code"] == "lv"


@pytest.mark.parametrize("data", ["profile:lang:", "profile:lang:   "])
async def test_forged_empty_profile_language_is_never_stored(
    monkeypatch: pytest.MonkeyPatch, data: str
) -> None:
    calls = _fake_repo(monkeypatch, (None, "ru"))
    activity = _Activity()
    mock = AsyncMock()
    await _feed(_dispatcher(activity, (None, "ru")), cast(Bot, mock), _callback(data))
    assert calls == [] and mock.await_args_list == []
    assert activity.events[0].action_type == "callback"  # click-log still records it


async def test_profile_deactivated_stored_language_is_not_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code == stored one but deactivated: no false toast, profile shows the real language."""
    narrow = LanguageContext(choices=(("ru", "Русский"),), tenant_default=None, global_default="ru")
    monkeypatch.setattr("tests.unit.test_client_profile.CONTEXT", narrow)
    calls = _fake_repo(monkeypatch, (None, "lv"))
    mock = AsyncMock()
    await _feed(
        _dispatcher(_Activity(), (None, "lv")), cast(Bot, mock), _callback("profile:lang:lv")
    )
    assert calls[0]["language_code"] == "lv"
    answers = [m for m in _sent(mock) if isinstance(m, AnswerCallbackQuery)]
    assert answers and answers[0].text == "Язык не найден или отключён."
    assert "Язык: Русский" in (_edits(mock)[0].text or "")


async def test_language_list_back_renders_the_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wave D: «Назад» из списка языков рендерит профиль (две кнопки, без промптов)."""
    _fake_repo(monkeypatch, (None, "ru"))
    mock = AsyncMock()
    dispatcher = _dispatcher(_Activity(), (None, "ru"))
    await _feed(dispatcher, cast(Bot, mock), _callback("profile:lang"))
    markup = _edits(mock)[-1].reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert markup.inline_keyboard[-1][0].callback_data == "profile:open"
    await _feed(dispatcher, cast(Bot, mock), _callback("profile:open"))
    edit = _edits(mock)[-1]
    assert "Выберите язык" not in (edit.text or "")
    assert "Выберите часовой пояс" not in (edit.text or "")
    markup = edit.reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [row[0].callback_data for row in markup.inline_keyboard] == [
        "sf:topup",
        "profile:lang",
        "profile:tz",
        "profile:back",
    ]


async def test_profile_offers_topup_button_under_balance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F18: «Пополнить баланс» is the first profile row, right under the balance line."""
    _fake_repo(monkeypatch, (None, "ru"))
    mock = AsyncMock()
    activity = _Activity()
    dispatcher = _dispatcher(activity, (None, "ru"))
    await _feed(dispatcher, cast(Bot, mock), _callback("profile:open"))
    edit = _edits(mock)[-1]
    assert "0.00" in (edit.text or "")  # the balance line stays above the buttons
    markup = edit.reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    topup = markup.inline_keyboard[0][0]
    assert topup.text == "Пополнить баланс"
    assert topup.callback_data == "sf:topup"
    # F18 click-log: the press is recorded with the button text, like the other profile rows.
    click = Update(
        update_id=2,
        callback_query=CallbackQuery(
            id="cb2",
            from_user=USER,
            chat_instance="ci",
            data="sf:topup",
            message=Message(
                message_id=1,
                date=datetime.now(UTC),
                chat=PRIVATE,
                text="profile",
                reply_markup=markup,
            ),
        ),
    )
    await _feed(dispatcher, cast(Bot, mock), click)
    assert activity.events[-1].button == "Пополнить баланс"
    assert activity.events[-1].callback_data == "sf:topup"
