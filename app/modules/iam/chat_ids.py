"""Telegram chat / message thread id rules of the IAM module.

Shared by :class:`~app.modules.iam.log_channel_service.TenantLogChannelService` and the
Master Bot dialogs (``TextInput`` of the shop settings and of the log channels), so the UI can
never accept an id the service rejects. Ids are stored in PostgreSQL ``bigint``.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = [
    "BIGINT_MAX",
    "CHAT_ID_CLEAR",
    "parse_chat_id",
    "parse_thread_id",
    "validate_chat_id",
    "validate_thread_id",
]

#: Telegram ids are stored in PostgreSQL ``bigint``.
BIGINT_MAX: Final = 2**63
#: Text that clears an optional id (``support_chat_id``, ``message_thread_id``).
CHAT_ID_CLEAR: Final = "-"
_CHAT_ID_RE = re.compile(r"-?[0-9]{1,19}")
_THREAD_ID_RE = re.compile(r"[0-9]{1,19}")


def validate_chat_id(value: int) -> int:
    """Non-zero ``bigint`` (groups and channels are negative); ``ValueError`` otherwise."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("invalid chat id")
    if value == 0 or not -BIGINT_MAX < value < BIGINT_MAX:
        raise ValueError("chat id out of range")
    return value


def parse_chat_id(text: str) -> int | None:
    """Chat id from a dialog input (``-100…`` allowed), ``-`` clears; 0 and values outside
    bigint are rejected."""
    value = text.strip()
    if value == CHAT_ID_CLEAR:
        return None
    if not _CHAT_ID_RE.fullmatch(value):
        raise ValueError("invalid chat id")
    return validate_chat_id(int(value))


def validate_thread_id(value: int | None) -> int | None:
    """Forum topic id: ``None`` or a positive ``bigint``; ``ValueError`` otherwise."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("invalid thread id")
    if not 0 < value < BIGINT_MAX:
        raise ValueError("thread id out of range")
    return value


def parse_thread_id(text: str) -> int | None:
    """Topic id from a dialog input, ``-`` clears (``None``); 0, negative and out-of-range
    values are rejected."""
    value = text.strip()
    if value == CHAT_ID_CLEAR:
        return None
    if not _THREAD_ID_RE.fullmatch(value):
        raise ValueError("invalid thread id")
    return validate_thread_id(int(value))
