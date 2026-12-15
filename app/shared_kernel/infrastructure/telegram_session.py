"""aiogram HTTP sessions of the bots: one ``AiohttpSession`` per bot (research §5).

Shared kernel (task 13b, T5-a): reused by ``bot_manager`` (polling runtime, token checks)
and by the mailings delivery in ``bot_worker``. The proxy is a property of the aiohttp
connector, so a session can not be shared by bots of different proxies. Logs, exceptions
and ``repr`` show only ``scheme://host:port``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession

from app.core.proxy_url import mask_proxy_url, validate_proxy_url

if TYPE_CHECKING:
    from app.core.config import Settings

__all__ = [
    "BOT_SESSION_CONNECTION_LIMIT",
    "build_bot_session",
    "build_log_bot_session",
    "mask_proxy_url",
    "master_bot_proxy_url",
]

#: Connector limit of one bot (long polling + replies).
BOT_SESSION_CONNECTION_LIMIT: Final = 20


def master_bot_proxy_url(settings: Settings) -> str | None:
    """Proxy URL of the Master Bot when its proxy is enabled, else ``None`` (direct).

    The tenant log service bot uses the same proxy (user decision 1, tenant-log-streams).
    """
    proxy = settings.proxy
    if proxy.master_bot_use_proxy and proxy.master_bot_proxy_url is not None:
        return proxy.master_bot_proxy_url.get_secret_value()
    return None


async def build_log_bot_session(settings: Settings) -> Bot | None:
    """``Bot`` of the tenant log service bot (``LOG_BOT_TOKEN``), logged in with ``get_me``.

    ``None`` when the token is empty: the 3 tenant log streams are off and the caller skips
    the send (the UI test-send reports "not configured", the consumer ACKs and warns).
    Proxy: the Master Bot one. One dedicated session per call - the caller closes it
    (``await bot.session.close()``, pattern of ``_send_report`` in ``bot_worker/mailings.py``).
    A failed login closes the session and re-raises.
    """
    token = settings.telegram.log_bot_token
    if token is None:
        return None
    bot = Bot(token.get_secret_value(), session=build_bot_session(master_bot_proxy_url(settings)))
    try:
        await bot.get_me()
    except BaseException:
        await bot.session.close()
        raise
    return bot


def build_bot_session(
    proxy_url: str | None, *, limit: int = BOT_SESSION_CONNECTION_LIMIT
) -> AiohttpSession:
    """Session of one bot; ``proxy_url=None`` - direct connection.

    Raises ``ValueError`` (credentials masked) for an unsupported/malformed proxy URL.
    """
    if proxy_url is None:
        return AiohttpSession(limit=limit)
    url = validate_proxy_url(proxy_url)
    try:
        return AiohttpSession(proxy=url, limit=limit)
    except (ValueError, RuntimeError) as error:
        raise ValueError(
            f"Can not build a bot session for proxy {mask_proxy_url(url)}: {type(error).__name__}"
        ) from None
