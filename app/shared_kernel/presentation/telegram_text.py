"""Telegram text limits counted in UTF-16 code units (W5 п.14, single source).

Telegram counts caption/text length in UTF-16 code units, not Python characters:
an astral emoji costs 2 units, so a naive ``len()`` check lets an over-limit
caption through to ``TelegramBadRequest``. Pure helpers only (shared-kernel
style: no imports from ``app.modules``); ``orders/tasks.py`` re-exports them for
import compatibility.
"""

from __future__ import annotations

from typing import Final

#: Telegram hard limits: photo caption 1024, text message 4096 UTF-16 code units.
CAPTION_MAX_CHARS: Final = 1024
TEXT_MAX_CHARS: Final = 4096


def utf16_len(text: str) -> int:
    """Length of ``text`` in UTF-16 code units - what Telegram actually counts."""
    return len(text.encode("utf-16-le")) // 2


def truncate_caption(text: str, limit: int = CAPTION_MAX_CHARS) -> str:
    """Cut to ``limit`` UTF-16 code units + ellipsis; never split a surrogate pair.

    The ellipsis takes the last unit, so the cut keeps at most ``limit - 1`` units;
    decoding with ``errors="ignore"`` drops a half surrogate pair at the boundary.
    """
    if utf16_len(text) <= limit:
        return text
    cut = text.encode("utf-16-le")[: (limit - 1) * 2].decode("utf-16-le", errors="ignore")
    return cut + "…"
