"""First-/start captcha (milestone III, ``.tasks/captcha-first-start``).

Generation (random position of the answer, no attempt offsets; glyph row never clipped),
the Redis helpers on an in-memory double, the DB gate with its 60 s toggle cache and the
middleware through a real Dispatcher: a newcomer gets the picture and may only answer it;
a correct token runs the regular ``/start`` flow with the payload.
"""

from __future__ import annotations

import asyncio
import io
import random
import re
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from aiogram import Bot, Dispatcher
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, SendMessage, SendPhoto
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InaccessibleMessage,
    InlineKeyboardMarkup,
    Message,
    Update,
)
from PIL import Image, ImageFont
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from app.core.i18n import DEFAULT_LOCALE, build_i18n
from app.modules.logging.events import ActivityEvent
from app.modules.storefront.presentation.tg_client import captcha, middlewares
from app.modules.storefront.presentation.tg_client import router as client_router
from app.modules.storefront.presentation.tg_client.captcha import (
    CAPTCHA_CALLBACK_PREFIX,
    ERRORS_LIMIT,
    TokenCheck,
    build_challenge,
    build_options,
    captcha_keyboard,
    challenge_key,
    cooldown_key,
    draw_challenge,
    enabled_key,
    errors_key,
    layout_glyphs,
    payload_key,
    rate_limit_key,
    regenerate_slot_key,
    render_png,
)
from app.modules.storefront.presentation.tg_client.middlewares import (
    CaptchaState,
    ClientCaptchaMiddleware,
    ClientClickLogMiddleware,
    ClientI18nMiddleware,
    ClientMaintenanceMiddleware,
    CustomerCaptchaGate,
    parse_start,
)
from app.modules.storefront.presentation.tg_client.router import build_client_router
from tests.unit import test_client_bot as base

pytestmark = pytest.mark.req("R-III.6")

PROMPT = "Проверка: решите пример на картинке."
REMINDER = "Сначала пройдите проверку."
WRONG = "Неверно. Решите новый пример."
EXPIRED = "Задание устарело. Решите новый пример."
RATE_LIMITED = "Проверка уже отправлена. Решите пример на картинке."
UNAVAILABLE = "Проверка временно недоступна. Нажмите /start, чтобы получить новое задание."
SLOT_REFUSED = "Задание устарело. Нажмите /start, чтобы получить новое задание."
WRONG_SAME = "Неверно. Решите пример на картинке."  # review W1: the picture stays
COOLDOWN_PREFIX = "Слишком много неверных ответов. Попробуйте снова через "
KEY = challenge_key(base.BOT_ID, base.USER.id)
ERRORS = errors_key(base.BOT_ID, base.USER.id)
COOLDOWN = cooldown_key(base.BOT_ID, base.USER.id)
RATE = rate_limit_key(base.BOT_ID, base.USER.id)
SLOT = regenerate_slot_key(base.BOT_ID, base.USER.id)
PAYLOAD = payload_key(base.BOT_ID, base.USER.id)
ENABLED = enabled_key(base.TENANT_ID)


# --- generation -------------------------------------------------------------------------


def test_bundled_font_and_png_shape() -> None:
    assert captcha._FONT.is_file() and captcha._FONT.name == "DejaVuSans-Bold.ttf"
    png = render_png("47 + 8", random.Random(1))
    assert png[:4] == b"\x89PNG"
    with Image.open(io.BytesIO(png)) as image:
        assert image.size == (480, 120)


def test_glyph_row_is_centred_and_never_clipped() -> None:
    """Review E1: for >= 500 seeds every glyph lies inside the canvas, the row is centred."""
    width, height = captcha._IMAGE_SIZE
    assert (width, height) == (480, 120)
    font = ImageFont.truetype(str(captcha._FONT), captcha._FONT_SIZE)
    for seed in range(500):
        rng = random.Random(seed)
        text = f"{rng.randint(10, 89)} {rng.choice('+-')} {rng.randint(1, 9)}"
        tiles, xs, ys = layout_glyphs(text, font, rng)
        assert len(tiles) == len(text) == len(xs) == len(ys)
        assert xs[0] >= 0 and xs[-1] + tiles[-1].width + 8 <= width, (seed, xs)
        assert all(y >= 0 and y + tile.height <= height for y, tile in zip(ys, tiles, strict=True))
        right = xs[-1] + tiles[-1].width
        assert abs(xs[0] - (width - right)) <= 1, seed  # centred


def test_glyph_row_fits_even_a_tiny_canvas() -> None:
    """E1 fallback: gaps are dropped and the row scaled down - still nothing clipped."""
    font = ImageFont.truetype(str(captcha._FONT), captcha._FONT_SIZE)
    for seed in range(50):
        tiles, xs, ys = layout_glyphs("88 - 8", font, random.Random(seed), size=(160, 60))
        assert xs[0] >= 0 and xs[-1] + tiles[-1].width <= 160, seed
        assert all(y >= 0 and y + tile.height <= 60 for y, tile in zip(ys, tiles, strict=True))


def test_build_challenge_example_matches_the_answer() -> None:
    for _ in range(50):
        challenge = build_challenge()
        assert re.fullmatch(r"[1-8][0-9] [+-] [1-9]", challenge.text)
        left, operator, right = challenge.text.split(" ")
        expected = int(left) + int(right) if operator == "+" else int(left) - int(right)
        assert challenge.answer == expected > 0
        assert len(set(challenge.options)) == 6 and challenge.answer in challenge.options
        assert min(challenge.options) > 0
        assert len(set(challenge.tokens)) == 6
        assert all(re.fullmatch(r"[0-9a-f]{16}", token) for token in challenge.tokens)


def test_correct_answer_position_is_random() -> None:
    """User clarification 2026-12-28: every one of the 6 positions, no fixed slot."""
    positions: Counter[int] = Counter()
    for _ in range(300):
        challenge = build_challenge()
        positions[challenge.options.index(challenge.answer)] += 1
    assert set(positions) == set(range(6))
    assert all(15 <= count <= 100 for count in positions.values()), positions


def test_regeneration_changes_example_and_layout() -> None:
    challenges = [build_challenge() for _ in range(120)]
    pairs = list(zip(challenges, challenges[1:], strict=False))
    same = sum(1 for first, second in pairs if first.text == second.text)
    assert same <= 2, same  # 1/1440 examples collide by chance; a fixed example never would
    assert len({challenge.text for challenge in challenges}) >= 60
    assert all(first.options != second.options for first, second in pairs[:40])


def test_build_options_seeded_is_reproducible_without_attempt_offsets() -> None:
    assert build_options(47, random.Random(11)) == build_options(47, random.Random(11))
    for answer in (11, 50, 98):
        positions = set()
        for seed in range(60):
            options = build_options(answer, random.Random(seed))
            assert len(set(options)) == 6 and answer in options and min(options) > 0
            assert all(abs(option - answer) <= 12 for option in options)  # plausible decoys
            positions.add(options.index(answer))
        assert len(positions) >= 5, positions  # fixed seeds: deterministic, not flaky


def test_captcha_keyboard_is_two_rows_of_three_with_one_shot_tokens() -> None:
    challenge = build_challenge(rng=random.Random(3))
    markup = captcha_keyboard(challenge)
    assert isinstance(markup, InlineKeyboardMarkup)
    assert [len(row) for row in markup.inline_keyboard] == [3, 3]
    buttons = [button for row in markup.inline_keyboard for button in row]
    assert [button.callback_data for button in buttons] == [
        f"{CAPTCHA_CALLBACK_PREFIX}{token}" for token in challenge.tokens
    ]
    assert [button.text for button in buttons] == [str(option) for option in challenge.options]
    assert challenge.answer in challenge.options


async def test_draw_challenge_renders_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = asyncio.to_thread

    async def spy(func: Callable[[], object], /, *args: Any, **kwargs: Any) -> object:
        calls.append(getattr(func, "__name__", "?"))
        return await real(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", spy)
    challenge = await draw_challenge()
    assert calls == ["build_challenge"]
    assert challenge.png[:4] == b"\x89PNG"


def test_parse_start_follows_command_start_shapes() -> None:
    """Review WW8: /start, /start@Bot, argument after any whitespace, payload <= 64 chars."""

    def message(text: str) -> Message:
        return Message(
            message_id=1, date=datetime.now(UTC), chat=base.PRIVATE, from_user=base.USER, text=text
        )

    def payload_of(text: str) -> str | None:
        command = parse_start(message(text))
        assert command is not None
        return command.payload

    assert payload_of("/start ref_42") == "ref_42"
    assert payload_of("/start") is None
    assert payload_of("/start@MyShopBot payload") == "payload"
    assert payload_of("/start\nref_9") == "ref_9"  # newline after the command
    assert payload_of("/start@OtherBot") is None  # the mention form is recognised
    assert payload_of("/start " + "x" * 100) == "x" * 64  # Telegram deep-link limit
    assert parse_start(message("/startx")) is None
    assert parse_start(message("/startx ref")) is None
    assert parse_start(message("привет")) is None


# --- in-memory Redis double ---------------------------------------------------------------


class _Pipe:
    def __init__(self, redis: _FakeRedis) -> None:
        self._redis = redis
        self._queue: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def __getattr__(self, name: str) -> Callable[..., _Pipe]:
        def enqueue(*args: Any, **kwargs: Any) -> _Pipe:
            self._queue.append((name, args, kwargs))
            return self

        return enqueue

    async def execute(self) -> list[Any]:
        return [
            await getattr(self._redis, name)(*args, **kwargs) for name, args, kwargs in self._queue
        ]


class _FakeRedis:
    """Minimal ``redis.asyncio.Redis`` double: strings/hashes, TTL by key presence."""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.ttls: dict[str, int | None] = {}
        self.broken = False

    def _check(self) -> None:
        if self.broken:
            raise RedisError("down")

    @asynccontextmanager
    async def pipeline(self, transaction: bool = True) -> AsyncIterator[_Pipe]:
        self._check()
        yield _Pipe(self)

    async def set(self, key: str, value: Any, nx: bool = False, ex: int | None = None) -> bool:
        self._check()
        if nx and key in self.strings:
            return False
        self.strings[key] = str(value)
        self.ttls[key] = ex
        return True

    async def get(self, key: str) -> str | None:
        self._check()
        return self.strings.get(key)

    async def delete(self, *keys: str) -> int:
        self._check()
        removed = 0
        for key in keys:
            removed += int(key in self.strings) + int(key in self.hashes)
            self.strings.pop(key, None)
            self.hashes.pop(key, None)
        return removed

    async def ttl(self, key: str) -> int:
        self._check()
        return 120 if key in self.strings else -2

    async def expire(self, key: str, seconds: int) -> bool:
        return key in self.strings or key in self.hashes

    async def incr(self, key: str) -> int:
        value = int(self.strings.get(key, "0")) + 1
        self.strings[key] = str(value)
        return value

    async def hset(
        self,
        key: str,
        field: str | None = None,
        value: Any = None,
        mapping: dict[str, Any] | None = None,
    ) -> int:
        self._check()
        hash_ = self.hashes.setdefault(key, {})
        if mapping is not None:
            hash_.update({name: str(item) for name, item in mapping.items()})
            return len(mapping)
        if field is not None:
            hash_[field] = str(value)
            return 1
        return 0

    async def hget(self, key: str, field: str) -> str | None:
        self._check()
        return self.hashes.get(key, {}).get(field)

    async def hdel(self, key: str, *fields: str) -> int:
        hash_ = self.hashes.get(key, {})
        return sum(1 for field in fields if hash_.pop(field, None) is not None)


class _GateFactory:
    """``async_sessionmaker`` double: counts openings, serves queued toggle/exists results."""

    def __init__(
        self, toggles: list[bool | None] | None = None, exists: list[bool] | None = None
    ) -> None:
        self.toggles = list(toggles or [])
        self.exists = list(exists or [])
        self.calls = 0

    def __call__(self) -> Any:
        self.calls += 1
        result = SimpleNamespace(
            scalar_one_or_none=lambda: self.toggles.pop(0) if self.toggles else None,
            one=lambda: (self.exists.pop(0) if self.exists else False,),
        )
        session = SimpleNamespace(execute=AsyncMock(return_value=result))

        @asynccontextmanager
        async def _cm() -> AsyncIterator[Any]:
            yield session

        return _cm()


class _Gate:
    def __init__(self, *, enabled: bool = True, exists: bool = False) -> None:
        self.state = AsyncMock(return_value=CaptchaState(enabled=enabled, exists=exists))


# --- the DB gate with the 60 s toggle cache (review W3) --------------------------------------


def _db_gate(factory: _GateFactory, redis: Any = None) -> CustomerCaptchaGate:
    return CustomerCaptchaGate(
        cast(async_sessionmaker[AsyncSession], factory),
        cast(Redis, redis) if redis is not None else None,
    )


async def test_gate_disabled_flag_from_cache_never_opens_a_session() -> None:
    redis = _FakeRedis()
    redis.strings[ENABLED] = "0"
    factory = _GateFactory(toggles=[True], exists=[True])
    state = await _db_gate(factory, redis).state(base.TENANT_ID, base.USER.id)
    assert state == CaptchaState(enabled=False, exists=False)
    assert factory.calls == 0  # no SELECT, no EXISTS, no session at all


async def test_gate_enabled_flag_from_cache_runs_only_the_exists_select() -> None:
    redis = _FakeRedis()
    redis.strings[ENABLED] = "1"
    factory = _GateFactory(toggles=[False], exists=[True])
    state = await _db_gate(factory, redis).state(base.TENANT_ID, base.USER.id)
    assert state == CaptchaState(enabled=True, exists=True)
    assert factory.calls == 1 and factory.exists == []  # only the EXISTS reached the DB
    assert factory.toggles == [False]  # the toggle column was not read


async def test_gate_cache_miss_reads_the_flag_caches_it_for_60s_then_exists() -> None:
    redis = _FakeRedis()
    factory = _GateFactory(toggles=[True], exists=[False])
    gate = _db_gate(factory, redis)
    assert await gate.state(base.TENANT_ID, base.USER.id) == CaptchaState(True, False)
    assert redis.strings[ENABLED] == "1" and redis.ttls[ENABLED] == 60
    assert factory.calls == 2  # toggle SELECT + EXISTS SELECT
    factory.exists = [True]
    assert await gate.state(base.TENANT_ID, base.USER.id) == CaptchaState(True, True)
    assert factory.calls == 3  # the flag came from the cache


async def test_gate_cache_miss_disabled_flag_is_cached_without_exists() -> None:
    redis = _FakeRedis()
    factory = _GateFactory(toggles=[False], exists=[True])
    state = await _db_gate(factory, redis).state(base.TENANT_ID, base.USER.id)
    assert state == CaptchaState(enabled=False, exists=False)
    assert redis.strings[ENABLED] == "0" and redis.ttls[ENABLED] == 60
    assert factory.calls == 1 and factory.exists == [True]  # EXISTS never ran


async def test_gate_cache_failure_falls_back_to_the_select() -> None:
    redis = _FakeRedis()
    redis.broken = True  # the cache is down: availability fail-open, the gate still reads
    factory = _GateFactory(toggles=[True], exists=[True])
    state = await _db_gate(factory, redis).state(base.TENANT_ID, base.USER.id)
    assert state == CaptchaState(enabled=True, exists=True) and factory.calls == 2


async def test_gate_without_redis_reads_the_database_every_time() -> None:
    factory = _GateFactory(toggles=[None])  # no settings row: the toggle cannot be on
    assert await _db_gate(factory).state(base.TENANT_ID, base.USER.id) == CaptchaState(
        enabled=False, exists=False
    )
    assert factory.calls == 1


# --- dispatcher harness --------------------------------------------------------------------


def _recording_start_flow(seen: list[str | None]) -> Callable[..., Any]:
    """``client_router.start_flow`` double: the real flow + the payloads it received."""
    real = client_router.start_flow

    def factory(session_factory: Any, i18n: Any) -> Callable[..., Any]:
        flow = real(session_factory, i18n)

        async def recording(**kwargs: Any) -> None:
            seen.append(kwargs["payload"])
            await flow(**kwargs)

        return recording

    return factory


def _captcha_dispatcher(
    monkeypatch: pytest.MonkeyPatch,
    redis: Any,
    gate: _Gate | None = None,
    *,
    stored: dict[str, Any] | None = None,
    seen: list[str | None] | None = None,
) -> tuple[Dispatcher, list[ActivityEvent], list[dict[str, Any]], Any]:
    """Real Dispatcher: i18n -> click-log -> maintenance(off) -> captcha -> tg_client router."""
    calls = base._fake_repo(monkeypatch, stored or {})
    activity = base._Activity()
    dispatcher = Dispatcher(disable_fsm=True)
    i18n = build_i18n()
    dispatcher.update.outer_middleware(
        ClientI18nMiddleware(i18n, AsyncMock(return_value=(DEFAULT_LOCALE, base.CONTEXT)))
    )
    dispatcher.update.outer_middleware(ClientClickLogMiddleware(activity))
    dispatcher.update.outer_middleware(ClientMaintenanceMiddleware(base._Gate(False)))
    session = base._FakeSession(stored or {})

    @asynccontextmanager
    async def _begin() -> Any:
        yield session

    factory = cast(Any, SimpleNamespace(begin=_begin))
    monkeypatch.setattr(
        client_router, "start_flow", _recording_start_flow(seen if seen is not None else [])
    )
    flow = client_router.start_flow(factory, i18n)
    dispatcher.update.outer_middleware(
        ClientCaptchaMiddleware(gate or _Gate(), cast(Redis, redis), flow)
    )
    dispatcher.include_router(build_client_router(factory, i18n, default_timezone="UTC"))
    return dispatcher, activity.events, calls, flow


def _photos(mock: AsyncMock) -> list[SendPhoto]:
    return [method for method in base._sent(mock) if isinstance(method, SendPhoto)]


def _texts(mock: AsyncMock) -> list[str]:
    return [method.text for method in base._sent(mock) if isinstance(method, SendMessage)]


def _alerts(mock: AsyncMock) -> list[str | None]:
    return [m.text for m in base._sent(mock) if isinstance(m, AnswerCallbackQuery)]


def _deletes(mock: AsyncMock) -> list[int]:
    return [m.message_id for m in base._sent(mock) if isinstance(m, DeleteMessage)]


def _buttons(photo: SendPhoto) -> list[str]:
    markup = photo.reply_markup
    assert isinstance(markup, InlineKeyboardMarkup)
    return [button.callback_data or "" for row in markup.inline_keyboard for button in row]


def _tokens(redis: _FakeRedis) -> tuple[str, str]:
    """``(correct, wrong)`` tokens of the stored challenge."""
    hash_ = redis.hashes[KEY]
    tokens = {t.removeprefix("t:"): v for t, v in hash_.items() if t.startswith("t:")}
    return next(t for t, v in tokens.items() if v == "1"), next(
        t for t, v in tokens.items() if v == "0"
    )


def _bot() -> tuple[Bot, AsyncMock]:
    mock = AsyncMock()
    return cast(Bot, mock), mock


def _numbered_bot(*message_ids: int) -> tuple[Bot, AsyncMock]:
    """Bot double whose SendPhoto answers carry the given message ids (review WW10)."""
    mock = AsyncMock()
    ids = list(message_ids)

    def effect(method: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(method, SendPhoto):
            return Message(
                message_id=ids.pop(0) if ids else 1, date=datetime.now(UTC), chat=base.PRIVATE
            )
        return None

    mock.side_effect = effect
    return cast(Bot, mock), mock


async def _feed(dispatcher: Dispatcher, bot: Bot, update: Any) -> None:
    await base._feed(dispatcher, bot, update)


async def _click(dispatcher: Dispatcher, bot: Bot, token: str) -> None:
    await _feed(dispatcher, bot, base._callback_update(f"{CAPTCHA_CALLBACK_PREFIX}{token}"))


# --- the gate through a real Dispatcher ----------------------------------------------------


async def test_newcomer_start_draws_captcha_and_keeps_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis, seen = _FakeRedis(), cast(list[str | None], [])
    dispatcher, events, calls, _flow = _captcha_dispatcher(monkeypatch, redis, seen=seen)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start ref_42"))
    assert calls == []  # upsert only after the answer
    photos = _photos(mock)
    assert len(photos) == 1 and photos[0].caption == PROMPT and photos[0].chat_id == base.USER.id
    assert isinstance(photos[0].photo, BufferedInputFile)
    assert len(_buttons(photos[0])) == 6
    assert all(token.startswith(CAPTCHA_CALLBACK_PREFIX) for token in _buttons(photos[0]))
    stored = redis.hashes[KEY]
    assert stored["payload"] == "ref_42"
    assert redis.strings[PAYLOAD] == "ref_42" and redis.ttls[PAYLOAD] == 1800  # WW7
    assert sum(value == "1" for key, value in stored.items() if key.startswith("t:")) == 1
    assert RATE in redis.strings  # regeneration slot taken
    assert (events[0].result, events[0].action_type) == (None, "command")
    assert seen == []


async def test_newcomer_text_is_blocked_with_reminder_and_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()
    dispatcher, events, calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    await _feed(dispatcher, bot, base._message_update("привет"))
    mock.send_message.assert_awaited_once_with(base.USER.id, REMINDER)  # send_stub, as maintenance
    assert len(_photos(mock)) == 1
    assert calls == []
    assert events[-1].result == "captcha" and events[-1].action_type == "message"


async def test_newcomer_foreign_callback_is_blocked_with_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()
    dispatcher, events, calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    await _feed(dispatcher, bot, base._callback_update("lang:lv"))
    mock.answer_callback_query.assert_awaited_once()  # alert, as the maintenance stub
    assert mock.answer_callback_query.await_args.kwargs["text"] == REMINDER and calls == []
    assert events[-1].result == "captcha" and events[-1].callback_data == "lang:lv"


async def test_correct_token_runs_regular_start_with_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis, seen = _FakeRedis(), cast(list[str | None], [])
    dispatcher, events, calls, _flow = _captcha_dispatcher(monkeypatch, redis, seen=seen)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start ref_42"))
    correct, _wrong = _tokens(redis)
    await _click(dispatcher, bot, correct)
    assert calls == [
        {
            "tenant_id": base.TENANT_ID,
            "telegram_user_id": base.USER.id,
            "username": "buyer",
            "language_code": "en",
            "first_bot_id": base.BOT_ID,
        }
    ]
    assert seen == ["ref_42"]  # the raw payload reached the regular flow (referral hook)
    assert _texts(mock)[-1] == base.GREETING
    assert _deletes(mock) == [1]  # buttons removed
    assert KEY not in redis.hashes and PAYLOAD not in redis.strings  # consumed
    assert events[-1].result is None


async def test_wrong_token_regenerates_and_old_tokens_die(monkeypatch: pytest.MonkeyPatch) -> None:
    redis, seen = _FakeRedis(), cast(list[str | None], [])
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis, seen=seen)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    correct, wrong = _tokens(redis)
    await _click(dispatcher, bot, wrong)
    photos = _photos(mock)
    assert len(photos) == 2 and photos[1].caption == WRONG
    assert calls == [] and redis.strings[ERRORS] == "1"
    new_correct, _new_wrong = _tokens(redis)
    assert {correct, wrong}.isdisjoint(_buttons(photos[1]))  # previous tokens are gone
    redis.strings.pop(SLOT)  # the 3 s regeneration slot expired
    await _click(dispatcher, bot, correct)
    photos = _photos(mock)
    assert len(photos) == 3 and photos[2].caption == EXPIRED  # stale token -> new task
    new_correct, _new_wrong = _tokens(redis)  # the regenerated task
    await _click(dispatcher, bot, new_correct)
    assert calls and seen == [None]  # no payload was sent with this /start
    assert ERRORS not in redis.strings  # reset on success
    assert _texts(mock)[-1] == base.GREETING


async def test_expired_hash_gets_a_new_challenge(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    correct, _wrong = _tokens(redis)
    del redis.hashes[KEY]  # TTL 240 s passed
    await _click(dispatcher, bot, correct)
    photos = _photos(mock)
    assert len(photos) == 2 and photos[1].caption == EXPIRED and calls == []
    assert redis.hashes[KEY]["payload"] == ""  # no payload was sent with this /start


async def test_payload_survives_the_task_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review WW7: the raw payload lives in ``sf:captcha:pl:*`` (TTL 1800) beyond the task."""
    redis, seen = _FakeRedis(), cast(list[str | None], [])
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis, seen=seen)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start ref_42"))
    correct, _wrong = _tokens(redis)
    del redis.hashes[KEY]  # the task expired, the payload key did not
    await _click(dispatcher, bot, correct)
    assert _photos(mock)[-1].caption == EXPIRED
    assert redis.hashes[KEY]["payload"] == "ref_42"  # restored from the payload key
    new_correct, _wrong = _tokens(redis)
    await _click(dispatcher, bot, new_correct)
    assert seen == ["ref_42"] and calls
    assert PAYLOAD not in redis.strings  # consumed with the success


async def test_three_wrong_answers_start_cooldown(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    wrong = ""
    for _ in range(ERRORS_LIMIT):
        _correct, wrong = _tokens(redis)
        await _click(dispatcher, bot, wrong)
        redis.strings.pop(SLOT, None)  # the clicks are >= 3 s apart in real life
    assert COOLDOWN in redis.strings and ERRORS not in redis.strings
    assert len(_photos(mock)) == ERRORS_LIMIT  # the third error draws nothing
    assert _texts(mock)[-1] == f"{COOLDOWN_PREFIX}120 сек."
    await _feed(dispatcher, bot, base._message_update("/start"))
    assert _texts(mock)[-1] == f"{COOLDOWN_PREFIX}120 сек."  # remaining time, no picture
    assert len(_photos(mock)) == ERRORS_LIMIT and calls == []
    await _click(dispatcher, bot, wrong)
    assert _alerts(mock)[-1] == f"{COOLDOWN_PREFIX}120 сек."  # stale button during cooldown
    assert KEY not in redis.hashes


async def test_repeated_start_is_rate_limited_without_regeneration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = _FakeRedis()
    dispatcher, _events, _calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    await _feed(dispatcher, bot, base._message_update("/start"))
    assert _texts(mock) == [RATE_LIMITED] and len(_photos(mock)) == 1


async def test_repeat_start_deletes_stale_picture_and_remembers_the_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review WW10: get_message_id -> DeleteMessage(stale) + new SendPhoto -> remember_message."""
    redis = _FakeRedis()
    dispatcher, _events, _calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _numbered_bot(77, 78)
    await _feed(dispatcher, bot, base._message_update("/start"))
    assert redis.hashes[KEY]["msg"] == "77"
    redis.strings.pop(RATE)  # the /start rate-limit slot expired
    await _feed(dispatcher, bot, base._message_update("/start"))
    assert _deletes(mock) == [77]  # the stale picture is gone
    assert len(_photos(mock)) == 2
    assert redis.hashes[KEY]["msg"] == "78"  # the new picture is remembered


async def test_rapid_stale_callbacks_regenerate_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review W2: an unknown/stale token is not a free PNG generator (SETNX EX 3)."""
    redis = _FakeRedis()
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    correct, _wrong = _tokens(redis)
    del redis.hashes[KEY]
    await _click(dispatcher, bot, correct)
    assert len(_photos(mock)) == 2 and SLOT in redis.strings and redis.ttls[SLOT] == 3
    await _click(dispatcher, bot, correct)  # double tap within 3 s
    assert len(_photos(mock)) == 2  # no second rendering
    assert _alerts(mock)[-1] == SLOT_REFUSED and calls == []
    redis.strings.pop(SLOT)
    await _click(dispatcher, bot, correct)
    assert len(_photos(mock)) == 3  # after the slot expired - a new task again


async def test_wrong_answer_regeneration_is_slotted_too(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    dispatcher, _events, _calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    _correct, wrong = _tokens(redis)
    await _click(dispatcher, bot, wrong)
    assert len(_photos(mock)) == 2
    deletes = len(_deletes(mock))  # review W1: the refusal must not delete the picture
    _correct, wrong = _tokens(redis)
    await _click(dispatcher, bot, wrong)  # a flood of wrong clicks within 3 s
    assert len(_photos(mock)) == 2 and _alerts(mock)[-1] == WRONG_SAME  # review W1
    assert len(_deletes(mock)) == deletes  # the picture stays: 5 buttons are still valid
    assert redis.strings[ERRORS] == "2"  # the errors are still counted


async def test_redis_down_gate_is_fail_open(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    redis.broken = True
    seen: list[str | None] = []
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis, seen=seen)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start ref_42"))
    assert calls and seen == ["ref_42"]  # the regular flow, no picture
    assert _photos(mock) == [] and _texts(mock) == [base.GREETING]


async def test_redis_down_token_is_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    correct, _wrong = _tokens(redis)
    redis.broken = True
    await _click(dispatcher, bot, correct)
    assert calls == []  # never accepted on a storage failure
    assert _texts(mock) == [UNAVAILABLE] and len(_photos(mock)) == 1


async def test_render_failure_is_answered_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review W4: a font/Pillow failure never breaks /start - the customer is told to retry."""
    monkeypatch.setattr(middlewares, "draw_challenge", AsyncMock(side_effect=OSError("font")))
    redis = _FakeRedis()
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    assert _texts(mock) == [UNAVAILABLE] and _photos(mock) == [] and calls == []
    assert KEY not in redis.hashes
    assert RATE not in redis.strings  # review WW2: a retry is not "already sent" for 10 s


async def test_partial_cooldown_failure_is_a_plain_wrong_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review WW9: the error counter reached the limit but the cooldown did not start."""
    monkeypatch.setattr(middlewares, "start_cooldown", AsyncMock(side_effect=RedisError("down")))
    redis = _FakeRedis()
    dispatcher, _events, _calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    for _ in range(ERRORS_LIMIT):
        _correct, wrong = _tokens(redis)
        await _click(dispatcher, bot, wrong)
        redis.strings.pop(SLOT, None)
    assert COOLDOWN not in redis.strings
    assert len(_photos(mock)) == ERRORS_LIMIT + 1  # the third click regenerated as a plain WRONG
    assert not any("0 сек" in text for text in _texts(mock))


async def test_consumed_token_after_success_draws_nothing_for_registered_customer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review W6: double tap / cross-worker - the EXPIRED branch re-reads the gate."""
    gate = _Gate()
    gate.state = AsyncMock(
        side_effect=[CaptchaState(enabled=True, exists=False)] * 3
        + [CaptchaState(enabled=True, exists=True)]
    )
    redis = _FakeRedis()
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis, gate)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    correct, _wrong = _tokens(redis)
    await _click(dispatcher, bot, correct)  # registered now
    await _click(dispatcher, bot, correct)  # the gate read of this update is still stale
    assert len(_photos(mock)) == 1 and len(calls) == 1
    assert _texts(mock) == [base.GREETING]  # no "expired", no new picture
    assert _alerts(mock)[-1] is None  # quiet spinner clear only


async def test_callback_is_answered_exactly_once_in_every_branch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review W5: CORRECT / WRONG / EXPIRED / COOLDOWN / REDIS_ERROR / SLOT_REFUSED."""
    redis = _FakeRedis()
    dispatcher, _events, _calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))

    async def once(token: str) -> None:
        before = len(_alerts(mock))
        await _click(dispatcher, bot, token)
        assert len(_alerts(mock)) == before + 1

    _correct, wrong = _tokens(redis)
    await once(wrong)  # WRONG -> regeneration (the 3 s slot is taken)
    _correct, wrong = _tokens(redis)
    deletes = len(_deletes(mock))
    await once(wrong)  # WRONG + busy slot: the picture stays (review W1)
    assert _alerts(mock)[-1] == WRONG_SAME and len(_photos(mock)) == 2
    assert len(_deletes(mock)) == deletes
    redis.strings.pop(SLOT)
    del redis.hashes[KEY]
    await once("deadbeef" * 2)  # EXPIRED -> new task (the slot is taken again)
    deletes = len(_deletes(mock))
    await once("deadbeef" * 2)  # EXPIRED + busy slot (SLOT_REFUSED), no delete either
    assert _alerts(mock)[-1] == SLOT_REFUSED and len(_deletes(mock)) == deletes
    assert len(_photos(mock)) == 3
    redis.strings[COOLDOWN] = "1"
    await once("deadbeef" * 2)  # COOLDOWN
    cooldown_alert = _alerts(mock)[-1]
    assert cooldown_alert is not None and cooldown_alert.startswith(COOLDOWN_PREFIX)
    del redis.strings[COOLDOWN]
    redis.broken = True
    await once("deadbeef" * 2)  # REDIS_ERROR
    redis.broken = False
    correct, _wrong = _tokens(redis)
    await once(correct)  # CORRECT


async def test_gate_read_failure_never_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    gate = _Gate()
    gate.state = AsyncMock(side_effect=RuntimeError("db down"))
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, _FakeRedis(), gate)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    assert calls and _texts(mock) == [base.GREETING] and _photos(mock) == []


async def test_existing_customer_without_language_skips_captcha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[str | None] = []
    dispatcher, _events, calls, _flow = _captcha_dispatcher(
        monkeypatch, _FakeRedis(), _Gate(exists=True), stored={}, seen=seen
    )
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start ref_42"))
    assert calls and seen == ["ref_42"]
    assert _texts(mock) == [base.GREETING] and _photos(mock) == []


async def test_disabled_toggle_skips_captcha(monkeypatch: pytest.MonkeyPatch) -> None:
    redis = _FakeRedis()
    dispatcher, _events, calls, _flow = _captcha_dispatcher(
        monkeypatch, redis, _Gate(enabled=False)
    )
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    await _feed(dispatcher, bot, base._message_update("привет"))
    assert calls and redis.hashes == {} and redis.strings == {}
    assert not any(text == REMINDER for text in _texts(mock))


async def test_captcha_ignores_group_and_edited_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = _Gate()
    dispatcher, _events, _calls, _flow = _captcha_dispatcher(monkeypatch, _FakeRedis(), gate)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start", chat=base.GROUP))
    edited = Update(
        update_id=9,
        edited_message=Message(
            message_id=1, date=datetime.now(UTC), chat=base.PRIVATE, from_user=base.USER, text="hi"
        ),
    )
    await _feed(dispatcher, bot, edited)
    assert mock.await_args_list == []  # nothing is drawn or answered outside a private chat
    gate.state.assert_not_awaited()


async def test_middleware_direct_passes_without_bot_context() -> None:
    middleware = ClientCaptchaMiddleware(_Gate(), cast(Redis, _FakeRedis()), AsyncMock())
    handler = base._Handler()
    assert await middleware(handler, base._message_update(), {}) == "handled"
    assert len(handler.calls) == 1  # nothing to gate without a user/chat/tenant
    cast(AsyncMock, middleware._gate.state).assert_not_awaited()


# --- review cycle 2: W1 / WW3 / WW4 / WW5 / I12 ------------------------------------------


async def test_wrong_answer_with_busy_slot_keeps_the_picture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review W1: WRONG + busy rg slot - no delete, no render, the same task continues."""
    redis = _FakeRedis()
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    _correct, wrong = _tokens(redis)
    await _click(dispatcher, bot, wrong)  # takes the slot, regenerates
    correct, wrong = _tokens(redis)  # the regenerated task
    deletes, photos = len(_deletes(mock)), len(_photos(mock))
    await _click(dispatcher, bot, wrong)  # the pressed token is consumed, the slot is busy
    assert len(_deletes(mock)) == deletes and len(_photos(mock)) == photos
    assert _alerts(mock)[-1] == WRONG_SAME and redis.strings[ERRORS] == "2"
    assert redis.hashes[KEY][f"t:{correct}"] == "1"  # the same picture keeps its valid token
    await _click(dispatcher, bot, correct)  # the other 5 buttons of the same picture work
    assert calls and _texts(mock)[-1] == base.GREETING


async def test_registered_means_toggle_off_or_customer_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review WW3: the toggle went off between the two reads -> no picture for a newcomer."""
    gate = _Gate()
    gate.state = AsyncMock(
        side_effect=[
            CaptchaState(enabled=True, exists=False),
            CaptchaState(enabled=True, exists=False),
            CaptchaState(enabled=False, exists=False),
        ]
    )
    redis = _FakeRedis()
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis, gate)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    del redis.hashes[KEY]
    await _click(dispatcher, bot, "deadbeef" * 2)  # EXPIRED -> gate re-read: toggle off
    assert len(_photos(mock)) == 1 and _alerts(mock)[-1] is None and calls == []


async def test_gate_cache_failure_logs_one_warning_per_update() -> None:
    """Review WW4: Redis down costs one warning per update; the write failure is debug."""
    redis = _FakeRedis()
    redis.broken = True
    factory = _GateFactory(toggles=[True], exists=[True])
    with capture_logs() as logs:
        await _db_gate(factory, redis).state(base.TENANT_ID, base.USER.id)
    warnings = [entry for entry in logs if entry["log_level"] == "warning"]
    assert [entry["event"] for entry in warnings] == ["client_bot_captcha_flag_cache_failed"]
    assert any(entry["log_level"] == "debug" for entry in logs)


async def test_registered_customer_dead_captcha_button_only_clears_spinner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review WW5: the gate lets a dead captcha button through - the router clears the spinner."""
    dispatcher, _events, calls, _flow = _captcha_dispatcher(
        monkeypatch, _FakeRedis(), _Gate(exists=True)
    )
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._callback_update(f"{CAPTCHA_CALLBACK_PREFIX}deadbeef01"))
    sent = base._sent(mock)
    assert len(sent) == 1 and isinstance(sent[0], AnswerCallbackQuery)
    assert sent[0].text is None and calls == []


async def test_inaccessible_callback_message_falls_back_to_user_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Review I12: the picture is already gone (InaccessibleMessage) - chat fallback to the
    user id, no delete, the regular flow still runs."""
    redis = _FakeRedis()
    dispatcher, _events, calls, _flow = _captcha_dispatcher(monkeypatch, redis)
    bot, mock = _bot()
    await _feed(dispatcher, bot, base._message_update("/start"))
    correct, _wrong = _tokens(redis)
    callback = CallbackQuery(
        id="cb9",
        from_user=base.USER,
        chat_instance="ci",
        data=f"{CAPTCHA_CALLBACK_PREFIX}{correct}",
        message=InaccessibleMessage(chat=base.PRIVATE, message_id=1),
    )
    await _feed(dispatcher, bot, Update(update_id=9, callback_query=callback))
    assert calls and _texts(mock)[-1] == base.GREETING
    assert any(isinstance(m, SendMessage) and m.chat_id == base.USER.id for m in base._sent(mock))
    assert not any(isinstance(m, DeleteMessage) for m in base._sent(mock))
    assert _alerts(mock)[-1] is None


# --- sanity: the uuid keys of the module ---------------------------------------------------


def test_keys_are_scoped_per_bot_and_user() -> None:
    assert KEY == f"sf:captcha:{base.BOT_ID}:{base.USER.id}"
    assert COOLDOWN.startswith("sf:captcha:cd:") and RATE.startswith("sf:captcha:rl:")
    assert SLOT.startswith("sf:captcha:rg:") and PAYLOAD.startswith("sf:captcha:pl:")
    assert ENABLED == f"sf:captcha:en:{base.TENANT_ID}"
    assert challenge_key(UUID(int=1), 5) != challenge_key(UUID(int=2), 5)
    assert isinstance(TokenCheck.CORRECT, TokenCheck)
    assert build_challenge().correct_token  # the property resolves on a shuffled layout
