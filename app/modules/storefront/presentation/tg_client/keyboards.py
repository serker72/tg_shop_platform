"""Inline keyboards of the client bot (greeting, language choice, timezone profile)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.i18n import gettext as _
from app.shared_kernel.timezones import TIMEZONE_PRESETS

__all__ = [
    "LANG_CALLBACK_PREFIX",
    "PROFILE_BACK_CALLBACK",
    "PROFILE_CALLBACK",
    "TZ_CALLBACK_PREFIX",
    "greeting_keyboard",
    "language_keyboard",
    "timezone_keyboard",
]

#: Callback-data prefix of a language choice button (``lang:<code>``).
LANG_CALLBACK_PREFIX: Final = "lang:"
#: Callback data of the profile button under the greeting (task 12a).
PROFILE_CALLBACK: Final = "profile:open"
#: Callback data of the back-to-greeting button of the profile screen.
PROFILE_BACK_CALLBACK: Final = "profile:back"
#: Callback-data prefix of a timezone preset button (``tz:<IANA>``).
TZ_CALLBACK_PREFIX: Final = "tz:"


def language_keyboard(languages: Sequence[tuple[str, str]]) -> InlineKeyboardMarkup:
    """One button per live language: ``(code, name)`` pairs, name as the button text."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=name, callback_data=f"{LANG_CALLBACK_PREFIX}{code}")]
            for code, name in languages
        ]
    )


def greeting_keyboard(languages: Sequence[tuple[str, str]]) -> InlineKeyboardMarkup:
    """Language rows + a separate profile row under the greeting (task 12a)."""
    keyboard = language_keyboard(languages)
    keyboard.inline_keyboard.append(
        [InlineKeyboardButton(text=_("Профиль"), callback_data=PROFILE_CALLBACK)]
    )
    return keyboard


def timezone_keyboard() -> InlineKeyboardMarkup:
    """Whitelisted IANA presets (no manual input, decision of task 12a) + back button."""
    rows = [
        [InlineKeyboardButton(text=zone, callback_data=f"{TZ_CALLBACK_PREFIX}{zone}")]
        for zone in TIMEZONE_PRESETS
    ]
    rows.append([InlineKeyboardButton(text=_("Назад"), callback_data=PROFILE_BACK_CALLBACK)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
