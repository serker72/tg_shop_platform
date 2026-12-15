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


def _utf16_cut(text: str, limit: int) -> tuple[str, str]:
    """``(head, rest)`` with ``head`` of at most ``limit`` UTF-16 code units.

    A dangling half of a surrogate pair at the cut is dropped (``errors="ignore"``), so the
    head never ends inside an astral character.
    """
    head = text.encode("utf-16-le")[: limit * 2].decode("utf-16-le", errors="ignore")
    return head, text[len(head) :]


def split_text(text: str, limit: int = TEXT_MAX_CHARS) -> list[str]:
    """Split ``text`` into parts of at most ``limit`` UTF-16 code units (Telegram text limit).

    Paragraph breaks (``\\n\\n``) are preferred, then line breaks, then spaces; a token
    longer than the limit (no whitespace at all) is cut hard without breaking a surrogate
    pair. The separator at a part boundary is dropped, nothing else changes. Empty text
    gives ``[]``.
    """
    if limit < 1:
        raise ValueError("limit must be a positive integer")
    parts: list[str] = []
    current = ""

    def emit(piece: str) -> None:
        nonlocal current
        if current and utf16_len(current) + utf16_len(piece) <= limit:
            current += piece
            return
        if current:
            parts.append(current)
        # A part never starts with the separator that introduced the piece.
        current = piece if not parts else piece.lstrip("\n ")

    def flush() -> None:
        nonlocal current
        if current:
            parts.append(current)
            current = ""

    for i, paragraph in enumerate(text.split("\n\n")):
        piece = ("\n\n" if i and (parts or current) else "") + paragraph
        if utf16_len(piece) <= limit:
            emit(piece)
            continue
        flush()
        for j, line in enumerate(paragraph.split("\n")):
            piece = ("\n" if j and (parts or current) else "") + line
            if utf16_len(piece) <= limit:
                emit(piece)
                continue
            flush()
            for k, word in enumerate(line.split(" ")):
                piece = (" " if k and (parts or current) else "") + word
                if utf16_len(piece) <= limit:
                    emit(piece)
                    continue
                flush()
                rest = word
                while utf16_len(rest) > limit:
                    head, rest = _utf16_cut(rest, limit)
                    parts.append(head)
                emit(rest)
    flush()
    return parts
