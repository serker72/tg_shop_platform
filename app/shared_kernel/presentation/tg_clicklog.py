"""Shared click-log / maintenance-stub mechanics of the Telegram bots (task 12, A2).

Used by the Master Bot (``app/entrypoints/master_bot/middlewares.py``) and the client bot
(``app/modules/storefront/presentation/tg_client/middlewares.py``): the update description
never carries free user text, the maintenance flag/result keys are the same for every bot,
captcha button presses are masked (``sf:captcha:*`` / button ``*``: neither the one-shot token
nor the pressed number reach the click-log). ``send_stub`` raises Telegram API errors as is -
callers decide their own best-effort policy.
"""

from __future__ import annotations

from typing import Final

from aiogram import Bot
from aiogram.types import CallbackQuery, Message, TelegramObject, Update

__all__ = [
    "CAPTCHA_CALLBACK_MASK",
    "MAINTENANCE_BLOCKED_KEY",
    "MAINTENANCE_RESULT",
    "TEXT_MARKER",
    "describe_update",
    "send_stub",
]

#: ``callback_data`` of the first-/start captcha buttons (``sf:captcha:<one-shot token>``) -
#: never stored raw: both the token and the pressed number stay out of the click-log.
CAPTCHA_CALLBACK_PREFIX: Final = "sf:captcha:"
CAPTCHA_CALLBACK_MASK: Final = "sf:captcha:*"
#: ``button`` of a masked captcha press (the pressed number is not recorded either).
CAPTCHA_BUTTON_MASK: Final = "*"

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


def _callback_button(cb: CallbackQuery) -> str | None:
    """Visible text of the pressed button (aiogram-dialog renders it before sending).

    Guard: ``cb.message`` may be None (inline) or an InaccessibleMessage (no keyboard);
    the message may have been edited between render and click - then the button is not
    found and the caller falls back to the shortened callback_data.
    """
    message = cb.message
    if cb.data is None:  # url/CopyText buttons have callback_data None: never match None==None
        return None
    if not isinstance(message, Message) or message.reply_markup is None:
        return None
    for row in message.reply_markup.inline_keyboard:
        for button in row:
            if button.callback_data == cb.data:
                return button.text[:48]
    return None


def describe_update(update: Update) -> tuple[str, str | None, str | None]:
    """``(action_type, callback_data, button)`` without free text of the user.

    ``/start@BotName`` (group command mention) is the ``/start`` command as well.
    """
    if update.callback_query is not None:
        cb = update.callback_query
        if cb.data is not None and cb.data.startswith(CAPTCHA_CALLBACK_PREFIX):
            return "callback", CAPTCHA_CALLBACK_MASK, CAPTCHA_BUTTON_MASK
        button = _callback_button(cb)
        if button is None:
            button = (cb.data or "")[:32] or None
        return "callback", cb.data, button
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
