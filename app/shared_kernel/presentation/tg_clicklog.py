"""Shared click-log / maintenance-stub mechanics of the Telegram bots (task 12, A2).

Used by the Master Bot (``app/entrypoints/master_bot/middlewares.py``) and the client bot
(``app/modules/storefront/presentation/tg_client/middlewares.py``): the update description
never carries free user text, the maintenance flag/result keys are the same for every bot.
``send_stub`` raises Telegram API errors as is - callers decide their own best-effort policy.
"""

from __future__ import annotations

from typing import Final

from aiogram import Bot
from aiogram.types import TelegramObject, Update

__all__ = [
    "MAINTENANCE_BLOCKED_KEY",
    "MAINTENANCE_RESULT",
    "TEXT_MARKER",
    "describe_update",
    "send_stub",
]

#: ``data`` flag set by a maintenance middleware when it blocked the update.
MAINTENANCE_BLOCKED_KEY: Final = "maintenance_blocked"
#: ``user_activity.result`` of an update blocked by maintenance.
MAINTENANCE_RESULT: Final = "maintenance"
#: Logged instead of a free text message (tokens, PII never reach the click-log).
TEXT_MARKER: Final = "<text>"


async def send_stub(event: TelegramObject, bot: Bot | None, text: str) -> None:
    """Maintenance stub: alert on a callback, a message otherwise."""
    if bot is None or not isinstance(event, Update):
        return
    if event.callback_query is not None:
        await bot.answer_callback_query(event.callback_query.id, text=text, show_alert=True)
    elif event.message is not None:
        await bot.send_message(event.message.chat.id, text)


def describe_update(update: Update) -> tuple[str, str | None, str | None]:
    """``(action_type, callback_data, button)`` without free text of the user.

    ``/start@BotName`` (group command mention) is the ``/start`` command as well.
    """
    if update.callback_query is not None:
        return "callback", update.callback_query.data, None
    if update.message is not None:
        text = update.message.text or update.message.caption or ""
        if update.message.text:
            # Whitespace-only text (real via MTProto) splits into [] - never index [0].
            parts = update.message.text.split(maxsplit=1)
            command = parts[0].split("@", 1)[0] if parts else ""
            if command == "/start":
                return "command", None, "/start"
        return "message", None, TEXT_MARKER if text else None
    return update.event_type, None, None
