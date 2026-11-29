"""Inline keyboards of the client bot stub."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

__all__ = ["LANG_CALLBACK_PREFIX", "language_keyboard"]

#: Callback-data prefix of a language choice button (``lang:<code>``).
LANG_CALLBACK_PREFIX: Final = "lang:"


def language_keyboard(languages: Sequence[tuple[str, str]]) -> InlineKeyboardMarkup:
    """One button per live language: ``(code, name)`` pairs, name as the button text."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=name, callback_data=f"{LANG_CALLBACK_PREFIX}{code}")]
            for code, name in languages
        ]
    )
