"""Telethon auth/logout adapter of the Master Bot onboarding (task-03 UI wave).

Stable 1.45 flow (D2): ``send_code_request`` -> ``sign_in`` (code) ->
``sign_in(password=...)`` on ``SessionPasswordNeededError``. The StringSession is
returned to the caller for encrypted storage and is NEVER logged. The client
connects only through the bound userbot proxy. Tests inject a mock factory.
"""

from __future__ import annotations

from typing import Any, Protocol, cast
from urllib.parse import urlsplit

from telethon import errors as tg_errors

__all__ = [
    "AuthClient",
    "AuthFactory",
    "SessionPasswordNeeded",
    "build_auth_client",
]

#: Re-exported so the UI layer does not import telethon directly.
SessionPasswordNeeded = tg_errors.SessionPasswordNeededError


class AuthClient(Protocol):
    async def connect(self) -> None: ...
    async def disconnect(self) -> None: ...
    async def send_code_request(self, phone: str) -> str: ...
    async def sign_in(self, phone: str, code: str, phone_code_hash: str) -> str: ...
    async def sign_in_password(self, phone: str, phone_code_hash: str, password: str) -> str: ...
    async def get_entity(self, chat: Any) -> Any: ...
    async def warm_dialogs(self) -> None: ...
    async def log_out(self) -> None: ...


#: (api_id, api_hash, proxy_url, string_session|None) -> client.
AuthFactory = Any


def _proxy_dict(proxy_url: str) -> dict[str, Any]:
    parts = urlsplit(proxy_url)
    return {
        "proxy_type": parts.scheme,
        "addr": parts.hostname,
        "port": parts.port,
        "username": parts.username,
        "password": parts.password,
        "rdns": True,
    }


def build_auth_client(
    api_id: int, api_hash: str, proxy_url: str | None, string_session: str | None = None
) -> AuthClient:
    from telethon import TelegramClient
    from telethon.sessions import StringSession

    client = TelegramClient(
        StringSession(string_session or ""),
        api_id,
        api_hash,
        proxy=_proxy_dict(proxy_url) if proxy_url else None,
        receive_updates=False,
    )

    class _Adapter:
        async def connect(self) -> None:
            await client.connect()

        async def disconnect(self) -> None:
            await client.disconnect()

        async def send_code_request(self, phone: str) -> str:
            sent = await client.send_code_request(phone)
            return str(sent.phone_code_hash)

        async def sign_in(self, phone: str, code: str, phone_code_hash: str) -> str:
            await client.sign_in(phone=phone, code=code, phone_code_hash=phone_code_hash)
            return str(client.session.save())

        async def sign_in_password(self, phone: str, phone_code_hash: str, password: str) -> str:
            await client.sign_in(phone=phone, password=password, phone_code_hash=phone_code_hash)
            return str(client.session.save())

        async def get_entity(self, chat: Any) -> Any:
            return await client.get_entity(chat)

        async def warm_dialogs(self) -> None:
            # C2-3: StringSession does not persist the entity cache; warming
            # iter_dialogs populates it for THIS connection so marked channel
            # ids resolve (access_hash) instead of raising ValueError.
            # F3: no hard 200 cap - paginate (safety total 5000) so groups beyond
            # the first page still resolve instead of a false consent refusal.
            async for _ in client.iter_dialogs(limit=5000):
                pass

        async def log_out(self) -> None:
            await client.log_out()

    return cast(AuthClient, _Adapter())
