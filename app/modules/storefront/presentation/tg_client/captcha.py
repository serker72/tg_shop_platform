"""First-``/start`` captcha of the client bot (milestone III, ``.tasks/captcha-first-start``).

Generation + Redis state only; the update gate lives in
:class:`app.modules.storefront.presentation.tg_client.middlewares.ClientCaptchaMiddleware`
(order: tracing -> i18n -> click-log -> maintenance -> captcha). Approved decisions of the
task-spec, packages (а)-(д):

* picture: Pillow PNG 480x120 with ``a + b`` / ``a - b`` (``a`` in 10..89, ``b`` in 1..9,
  the result is always > 0), DejaVu Sans Bold bundled in ``app/resources/fonts`` (resolved
  from the ``app`` package, never from the cwd), per-glyph rotation, strike-through lines
  and noise dots; the glyph row is centred and guaranteed to fit the canvas (review E1,
  :func:`layout_glyphs`); rendered in ``asyncio.to_thread`` (``draw_challenge``);
* keyboard: 6 inline buttons 2x3 = the answer + 5 unique plausible decoys picked anew for
  every challenge; ``random.shuffle`` - the position of the answer is random on EVERY
  generation, no attempt-number offsets (user clarification 2026-12-28);
* ``callback_data`` = ``sf:captcha:<token>``, ``secrets.token_hex(8)`` per button; Redis hash
  ``sf:captcha:<bot_id>:<telegram_user_id>`` ``{t:<token>: 1|0, payload, created, msg}``
  TTL 240 s (DEL+HSET+EXPIRE pipeline: a regeneration invalidates the previous tokens); the
  raw ``/start`` payload also lives in ``sf:captcha:pl:*`` TTL 1800 s so it survives the task
  (review WW7); the sent picture id is remembered to delete it on a regeneration;
* cooldown ``sf:captcha:cd:*`` SETNX EX 300 (value = timestamp) after 3 wrong answers in a
  row (``sf:captcha:err:*`` INCR + EXPIRE 1800, DEL on success); anti CPU flood: a repeated
  ``/start`` ``sf:captcha:rl:*`` SETNX EX 10, a regeneration from a button press
  ``sf:captcha:rg:*`` SETNX EX 3 (review W2);
* tenant toggle cache ``sf:captcha:en:<tenant_id>`` TTL 60 s (review W3, no invalidation:
  a settings change applies within a minute);
* Redis failures: the storage functions raise ``RedisError`` - the gate decides
  (gate fail-open, token check fail-closed).
"""

from __future__ import annotations

import asyncio
import io
import random
import secrets
import time
from dataclasses import dataclass
from enum import Enum
from importlib.resources import files
from pathlib import Path
from typing import Final
from uuid import UUID

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from PIL import Image, ImageDraw, ImageFont
from redis.asyncio import Redis

__all__ = [
    "CAPTCHA_CALLBACK_PREFIX",
    "CHALLENGE_KEY_PREFIX",
    "CHALLENGE_TTL_SECONDS",
    "COOLDOWN_KEY_PREFIX",
    "COOLDOWN_TTL_SECONDS",
    "ENABLED_CACHE_TTL_SECONDS",
    "ENABLED_KEY_PREFIX",
    "ERRORS_KEY_PREFIX",
    "ERRORS_LIMIT",
    "ERRORS_TTL_SECONDS",
    "OPTION_COUNT",
    "PAYLOAD_KEY_PREFIX",
    "PAYLOAD_MAX_LENGTH",
    "PAYLOAD_TTL_SECONDS",
    "RATE_LIMIT_KEY_PREFIX",
    "RATE_LIMIT_TTL_SECONDS",
    "REGENERATE_SLOT_KEY_PREFIX",
    "REGENERATE_SLOT_TTL_SECONDS",
    "Challenge",
    "TokenCheck",
    "build_challenge",
    "build_options",
    "cache_enabled",
    "captcha_keyboard",
    "challenge_key",
    "check_token",
    "clear_errors",
    "cooldown_key",
    "cooldown_remaining",
    "delete_challenge",
    "delete_payload",
    "draw_challenge",
    "enabled_key",
    "errors_key",
    "get_cached_enabled",
    "get_message_id",
    "get_payload",
    "layout_glyphs",
    "payload_key",
    "rate_limit_key",
    "regenerate_slot_key",
    "register_error",
    "remember_message",
    "render_png",
    "save_challenge",
    "save_payload",
    "start_cooldown",
    "take_regeneration_slot",
    "take_regenerate_slot",
]

#: ``callback_data`` prefix of the answer buttons (``sf:captcha:<token>``).
CAPTCHA_CALLBACK_PREFIX: Final = "sf:captcha:"
CHALLENGE_KEY_PREFIX: Final = "sf:captcha:"
COOLDOWN_KEY_PREFIX: Final = "sf:captcha:cd:"
ERRORS_KEY_PREFIX: Final = "sf:captcha:err:"
RATE_LIMIT_KEY_PREFIX: Final = "sf:captcha:rl:"
REGENERATE_SLOT_KEY_PREFIX: Final = "sf:captcha:rg:"
PAYLOAD_KEY_PREFIX: Final = "sf:captcha:pl:"
ENABLED_KEY_PREFIX: Final = "sf:captcha:en:"
#: Task lifetime: 3-5 minutes (task-spec), the TTL of the challenge hash.
CHALLENGE_TTL_SECONDS: Final = 240
#: Cooldown after 3 wrong answers in a row (~5 minutes).
COOLDOWN_TTL_SECONDS: Final = 300
#: The error counter outlives the task hash: "3 in a row" within 30 minutes.
ERRORS_TTL_SECONDS: Final = 1800
ERRORS_LIMIT: Final = 3
#: Anti CPU flood: a repeated /start regenerates at most once per 10 seconds ...
RATE_LIMIT_TTL_SECONDS: Final = 10
#: ... and a regeneration caused by a button press (wrong/stale token) once per 3 seconds.
REGENERATE_SLOT_TTL_SECONDS: Final = 3
#: The raw /start payload outlives the task: it must reach the registration (referral hook).
PAYLOAD_TTL_SECONDS: Final = 1800
#: Telegram deep-link payload limit.
PAYLOAD_MAX_LENGTH: Final = 64
#: The tenant toggle is cached per tenant; a settings change applies within a minute.
ENABLED_CACHE_TTL_SECONDS: Final = 60
OPTION_COUNT: Final = 6
_ROW_SIZE: Final = 3
_FONT_SIZE: Final = 44
_IMAGE_SIZE: Final = (480, 120)
#: Blank frame around the glyph row (E1: nothing is ever clipped).
_MARGIN: Final = 8
_GAP_RANGE: Final = (2, 8)
_BACKGROUND: Final = (246, 245, 238)
_INK: Final = (28, 28, 38)
_LINE: Final = (96, 96, 120)
_FONT: Final = Path(str(files("app").joinpath("resources/fonts/DejaVuSans-Bold.ttf")))
_PAYLOAD_FIELD: Final = "payload"
_CREATED_FIELD: Final = "created"
_MESSAGE_FIELD: Final = "msg"


@dataclass(frozen=True, slots=True)
class Challenge:
    """One drawn task: the PNG, the example and the shuffled answer options."""

    png: bytes
    text: str
    answer: int
    #: 6 values (the answer + 5 decoys) in the shuffled keyboard order.
    options: tuple[int, ...]
    #: ``tokens[i]`` is the one-shot token of ``options[i]``.
    tokens: tuple[str, ...]

    @property
    def correct_token(self) -> str:
        return self.tokens[self.options.index(self.answer)]


class TokenCheck(Enum):
    """Result of a button press: the token is consumed in any case."""

    CORRECT = "correct"
    WRONG = "wrong"
    EXPIRED = "expired"


def _glyph(ch: str, font: ImageFont.FreeTypeFont, rng: random.Random) -> Image.Image:
    """One character on its transparent tile, rotated by a small random angle."""
    left, top, right, bottom = (int(value) for value in font.getbbox(ch))
    tile = Image.new("RGBA", (right - left + 16, bottom - top + 16), (0, 0, 0, 0))
    ImageDraw.Draw(tile).text((8 - left, 8 - top), ch, font=font, fill=_INK)
    return tile.rotate(rng.uniform(-14, 14), resample=Image.Resampling.BICUBIC, expand=True)


def layout_glyphs(
    text: str,
    font: ImageFont.FreeTypeFont,
    rng: random.Random,
    *,
    size: tuple[int, int] = _IMAGE_SIZE,
) -> tuple[tuple[Image.Image, ...], tuple[int, ...], tuple[int, ...]]:
    """``(tiles, xs, ys)`` of the glyph row: centred, every tile inside ``size`` (review E1).

    The tiles are built first (rotation with ``expand=True`` changes their size), then the
    row width is known: ``x0 = (W - total) // 2``. A row wider than ``W - 2 * margin``
    first loses its gaps and is then scaled down as a whole - the last glyph is never
    clipped (the old "x += tile.width + gap" layout clipped it in ~60% of renders).
    """
    width, height = size
    tiles = list(_glyph(ch, font, rng) for ch in text)

    def gaps() -> list[int]:
        return [rng.randint(*_GAP_RANGE) for _ in range(len(tiles) - 1)]

    def total_width(row: list[Image.Image], gap: list[int]) -> int:
        return sum(tile.width for tile in row) + sum(gap)

    gap = gaps()
    if total_width(tiles, gap) + 2 * _MARGIN > width:  # no room: drop the gaps
        gap = [0] * (len(tiles) - 1)
    room = width - 2 * _MARGIN
    if total_width(tiles, gap) > room and total_width(tiles, [0] * (len(tiles) - 1)) > room:
        factor = room / max(sum(tile.width for tile in tiles), 1)
        tiles = [
            tile.resize((max(int(tile.width * factor), 1), max(int(tile.height * factor), 1)))
            for tile in tiles
        ]
        gap = [0] * (len(tiles) - 1)
    x = max((width - total_width(tiles, gap)) // 2, 0)
    xs: list[int] = []
    for index, tile in enumerate(tiles):
        xs.append(x)
        x += tile.width + (gap[index] if index < len(gap) else 0)
    ys = [
        min(max((height - tile.height) // 2 + rng.randint(-6, 6), 0), max(height - tile.height, 0))
        for tile in tiles
    ]
    return tuple(tiles), tuple(xs), tuple(ys)


def render_png(text: str, rng: random.Random) -> bytes:
    """Light background, slightly rotated glyphs, 3-5 strike-through lines, noise dots."""
    width, height = _IMAGE_SIZE
    image = Image.new("RGB", _IMAGE_SIZE, _BACKGROUND)
    font = ImageFont.truetype(str(_FONT), _FONT_SIZE)
    tiles, xs, ys = layout_glyphs(text, font, rng)
    for tile, x, y in zip(tiles, xs, ys, strict=True):
        image.paste(tile, (x, y), tile)
    draw = ImageDraw.Draw(image)
    for _ in range(rng.randint(3, 5)):
        draw.line(
            [
                (rng.randint(0, width), rng.randint(0, height)),
                (rng.randint(0, width), rng.randint(0, height)),
            ],
            fill=_LINE,
            width=2,
        )
    for _ in range(rng.randint(120, 200)):
        shade = rng.randint(70, 200)
        draw.point((rng.randint(0, width - 1), rng.randint(0, height - 1)), fill=(shade,) * 3)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def build_options(answer: int, rng: random.Random) -> tuple[int, ...]:
    """The answer + 5 decoys picked ANEW at random in the neighbourhood, then shuffled.

    Every decoy is ``answer ± (1..12)`` (mirrored to the positive side), unique and > 0.
    Nothing depends on an attempt number: two calls never share a layout by design.
    """
    decoys: set[int] = set()
    while len(decoys) < OPTION_COUNT - 1:
        delta = rng.randint(1, 12) * rng.choice((-1, 1))
        decoys.add(answer + delta if answer + delta > 0 else answer - delta)
    options = [answer, *decoys]
    rng.shuffle(options)  # the position of the answer is random on every generation
    return tuple(options)


def build_challenge(*, rng: random.Random | None = None) -> Challenge:
    """New example -> new answer -> new decoys -> new layout; a fresh token per button."""
    rng = rng or random.Random()  # noqa: S311 - layout noise only; tokens come from secrets
    a, b = rng.randint(10, 89), rng.randint(1, 9)
    operator = rng.choice(("+", "-"))
    answer = a + b if operator == "+" else a - b
    options = build_options(answer, rng)
    text = f"{a} {operator} {b}"
    return Challenge(
        png=render_png(text, rng),
        text=text,
        answer=answer,
        options=options,
        tokens=tuple(secrets.token_hex(8) for _ in options),
    )


async def draw_challenge() -> Challenge:
    """CPU-bound rendering off the event loop (``asyncio.to_thread``)."""
    return await asyncio.to_thread(build_challenge)


def captcha_keyboard(challenge: Challenge) -> InlineKeyboardMarkup:
    """2x3: the shuffled options, every button carrying its own one-shot token."""
    buttons = [
        InlineKeyboardButton(text=str(option), callback_data=f"{CAPTCHA_CALLBACK_PREFIX}{token}")
        for option, token in zip(challenge.options, challenge.tokens, strict=True)
    ]
    return InlineKeyboardMarkup(inline_keyboard=[buttons[:_ROW_SIZE], buttons[_ROW_SIZE:]])


def challenge_key(bot_id: UUID, telegram_user_id: int) -> str:
    """Keyed by telegram_user_id: the ``customers`` row does not exist yet."""
    return f"{CHALLENGE_KEY_PREFIX}{bot_id}:{telegram_user_id}"


def cooldown_key(bot_id: UUID, telegram_user_id: int) -> str:
    return f"{COOLDOWN_KEY_PREFIX}{bot_id}:{telegram_user_id}"


def errors_key(bot_id: UUID, telegram_user_id: int) -> str:
    return f"{ERRORS_KEY_PREFIX}{bot_id}:{telegram_user_id}"


def rate_limit_key(bot_id: UUID, telegram_user_id: int) -> str:
    return f"{RATE_LIMIT_KEY_PREFIX}{bot_id}:{telegram_user_id}"


def regenerate_slot_key(bot_id: UUID, telegram_user_id: int) -> str:
    return f"{REGENERATE_SLOT_KEY_PREFIX}{bot_id}:{telegram_user_id}"


def payload_key(bot_id: UUID, telegram_user_id: int) -> str:
    return f"{PAYLOAD_KEY_PREFIX}{bot_id}:{telegram_user_id}"


def enabled_key(tenant_id: UUID) -> str:
    return f"{ENABLED_KEY_PREFIX}{tenant_id}"


def _token_field(token: str) -> str:
    return f"t:{token}"


def _text(raw: bytes | str | None) -> str:
    if raw is None:
        return ""
    return raw.decode() if isinstance(raw, bytes) else raw


async def save_challenge(
    redis: Redis, key: str, challenge: Challenge, *, payload: str | None
) -> None:
    """DEL + HSET + EXPIRE in one transaction: the previous tokens die, the TTL is set."""
    mapping: dict[str, str] = {
        _token_field(token): "1" if token == challenge.correct_token else "0"
        for token in challenge.tokens
    }
    mapping[_PAYLOAD_FIELD] = payload or ""
    mapping[_CREATED_FIELD] = str(int(time.time()))
    async with redis.pipeline(transaction=True) as pipe:
        pipe.delete(key)
        for field, value in mapping.items():
            pipe.hset(key, field, value)
        pipe.expire(key, CHALLENGE_TTL_SECONDS)
        await pipe.execute()


async def save_payload(
    redis: Redis, bot_id: UUID, telegram_user_id: int, payload: str | None
) -> None:
    """The raw ``/start`` argument outlives the task hash (review WW7); the latest wins."""
    key = payload_key(bot_id, telegram_user_id)
    if payload:
        await redis.set(key, payload, ex=PAYLOAD_TTL_SECONDS)
    else:
        await redis.delete(key)


async def get_payload(redis: Redis, key: str, *, bot_id: UUID, telegram_user_id: int) -> str | None:
    """Raw ``/start`` argument: the task hash first, the long-lived ``sf:captcha:pl:*`` key
    when the task already expired."""
    stored = _text(await redis.hget(key, _PAYLOAD_FIELD))
    if stored:
        return stored
    return _text(await redis.get(payload_key(bot_id, telegram_user_id))) or None


async def delete_payload(redis: Redis, bot_id: UUID, telegram_user_id: int) -> None:
    await redis.delete(payload_key(bot_id, telegram_user_id))


async def get_cached_enabled(redis: Redis, tenant_id: UUID) -> bool | None:
    """Tenant toggle from the 60 s cache: ``None`` = not cached (review W3)."""
    raw = await redis.get(enabled_key(tenant_id))
    if raw is None:
        return None
    return _text(raw) == "1"


async def cache_enabled(
    redis: Redis, tenant_id: UUID, enabled: bool, *, ttl_seconds: int = ENABLED_CACHE_TTL_SECONDS
) -> None:
    await redis.set(enabled_key(tenant_id), "1" if enabled else "0", ex=ttl_seconds)


async def remember_message(redis: Redis, key: str, message_id: int) -> None:
    """Id of the sent picture: a regeneration deletes it (delete+send_photo UX)."""
    await redis.hset(key, _MESSAGE_FIELD, str(message_id))


async def get_message_id(redis: Redis, key: str) -> int | None:
    try:
        return int(_text(await redis.hget(key, _MESSAGE_FIELD)))
    except ValueError:
        return None


async def delete_challenge(redis: Redis, key: str) -> None:
    await redis.delete(key)


async def check_token(redis: Redis, key: str, token: str) -> TokenCheck:
    """GETDEL semantics: the token is read and removed atomically (one shot).

    ``EXPIRED`` = the hash is gone (TTL) or the token belongs to a previous challenge.
    Raises ``RedisError``: the caller must treat it as a failure (fail-closed).
    """
    field = _token_field(token)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.hget(key, field)
        pipe.hdel(key, field)
        raw, _removed = await pipe.execute()
    if raw is None:
        return TokenCheck.EXPIRED
    return TokenCheck.CORRECT if _text(raw) == "1" else TokenCheck.WRONG


async def cooldown_remaining(redis: Redis, bot_id: UUID, telegram_user_id: int) -> int:
    """Seconds until the end of the cooldown, 0 when there is none."""
    return max(await redis.ttl(cooldown_key(bot_id, telegram_user_id)), 0)


async def start_cooldown(redis: Redis, bot_id: UUID, telegram_user_id: int) -> None:
    await redis.set(
        cooldown_key(bot_id, telegram_user_id),
        str(int(time.time())),
        nx=True,
        ex=COOLDOWN_TTL_SECONDS,
    )


async def register_error(redis: Redis, bot_id: UUID, telegram_user_id: int) -> int:
    """INCR + EXPIRE atomically: the counter of wrong answers within 30 minutes."""
    key = errors_key(bot_id, telegram_user_id)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.incr(key)
        pipe.expire(key, ERRORS_TTL_SECONDS)
        count, _refreshed = await pipe.execute()
    return int(count)


async def clear_errors(redis: Redis, bot_id: UUID, telegram_user_id: int) -> None:
    await redis.delete(errors_key(bot_id, telegram_user_id))


async def take_regeneration_slot(redis: Redis, bot_id: UUID, telegram_user_id: int) -> bool:
    """SETNX EX 10 (repeated /start): True = may draw, False = rate limited (no CPU)."""
    return bool(
        await redis.set(
            rate_limit_key(bot_id, telegram_user_id), "1", nx=True, ex=RATE_LIMIT_TTL_SECONDS
        )
    )


async def take_regenerate_slot(redis: Redis, bot_id: UUID, telegram_user_id: int) -> bool:
    """SETNX EX 3 (regeneration from a button press, review W2): separate from the
    ``/start`` slot - a double tap or a stale/unknown token never draws twice."""
    return bool(
        await redis.set(
            regenerate_slot_key(bot_id, telegram_user_id),
            "1",
            nx=True,
            ex=REGENERATE_SLOT_TTL_SECONDS,
        )
    )
