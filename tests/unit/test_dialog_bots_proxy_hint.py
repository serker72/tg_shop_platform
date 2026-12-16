"""BF2 P7: the bot card explains «Прокси: —» and localizes ``no_proxy_available`` (the runtime
assigns a proxy by itself; only the UX is changed)."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.modules.bot_manager.presentation.tg_master import bots

NO_PROXY = "no_proxy_available"


def _bot(**changes: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "id": uuid4(),
        "telegram_bot_id": 1,
        "name": "Bot",
        "username": None,
        "status": "running",
        "is_active": True,
        "last_error": None,
        "proxy_id": uuid4(),
    }
    return SimpleNamespace(**{**fields, **changes})


def test_proxy_hint_follows_proxy_binding_and_pool_state() -> None:
    assert bots._proxy_hint(_bot(), use_proxy=True) is None
    assert (
        bots._proxy_hint(_bot(proxy_id=None), use_proxy=False) is None
    )  # direct polling by design
    released = bots._proxy_hint(_bot(proxy_id=None), use_proxy=True)
    assert released is not None and "назначится автоматически" in released
    stuck = bots._proxy_hint(
        _bot(proxy_id=None, status="error", last_error=NO_PROXY), use_proxy=True
    )
    assert stuck is not None and "Нет свободного прокси" in stuck and "запустится сам" in stuck


def test_card_error_is_localized() -> None:
    assert bots._card_error(_bot(last_error=NO_PROXY)) == "Нет свободного прокси."
    assert bots._card_error(_bot(last_error="tenant_inactive")) == "Магазин деактивирован."
    assert bots._card_error(_bot(last_error="weird_code")) == "weird_code"
    assert bots._card_error(_bot(last_error=None)) == "—"


@pytest.mark.parametrize("use_proxy", [True, False])
async def test_card_shows_the_proxy_hint(monkeypatch: pytest.MonkeyPatch, use_proxy: bool) -> None:
    bot = _bot(proxy_id=None, status="error", last_error=NO_PROXY)
    service = SimpleNamespace(
        tenant_is_read_only=AsyncMock(return_value=False),
        proxy_display=AsyncMock(return_value=None),
        tenants_use_proxy=use_proxy,
    )

    async def fake_service(manager: Any) -> Any:
        return service

    async def fake_find(manager: Any, bot_id: Any) -> Any:
        return bot

    monkeypatch.setattr(bots, "_service", fake_service)
    monkeypatch.setattr(bots, "_find", fake_find)
    manager = SimpleNamespace(
        dialog_data={"bot_id": bot.id.hex},
        start_data={"tenant_id": uuid4().hex},
        middleware_data={"event_from_user": SimpleNamespace(id=1)},
    )
    data = await bots.card_getter(cast(Any, manager))
    assert "Прокси: —" in data["text"] and "Ошибка: Нет свободного прокси." in data["text"]
    assert ("Нет свободного прокси: бот активен" in data["text"]) is use_proxy


async def test_card_keeps_the_bound_proxy_without_a_hint_when_proxies_are_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Should-test gap: with ``tenants_use_proxy=False`` the worker never binds a proxy; a
    lingering ``proxy_id`` is still displayed, and no hint is shown (direct polling by design)."""
    bot = _bot(proxy_id=uuid4())
    service = SimpleNamespace(
        tenant_is_read_only=AsyncMock(return_value=False),
        proxy_display=AsyncMock(return_value="socks5://host:1080"),
        tenants_use_proxy=False,
    )

    async def fake_service(manager: Any) -> Any:
        return service

    async def fake_find(manager: Any, bot_id: Any) -> Any:
        return bot

    monkeypatch.setattr(bots, "_service", fake_service)
    monkeypatch.setattr(bots, "_find", fake_find)
    manager = SimpleNamespace(
        dialog_data={"bot_id": bot.id.hex},
        start_data={"tenant_id": uuid4().hex},
        middleware_data={"event_from_user": SimpleNamespace(id=1)},
    )
    data = await bots.card_getter(cast(Any, manager))
    assert "Прокси: socks5://host:1080" in data["text"]
    assert "назначится автоматически" not in data["text"]
