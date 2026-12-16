"""Unit tests of BillingSG provider tabs / toggle / _save (task-01a fix-1)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.modules.billing.presentation.tg_master import settings as billing_settings
from app.shared_kernel.domain.exceptions import ValidationError

pytestmark = pytest.mark.req("R-III.2")


class FakeService:
    def __init__(self, row: Any = None) -> None:
        self.row = row
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get(self, tenant_id: Any, provider: str = "btcpay") -> Any:
        return self.row

    async def upsert(self, tenant_id: Any, provider: str = "btcpay", **fields: Any) -> Any:
        self.calls.append((provider, fields))
        return SimpleNamespace(**fields)


def _manager() -> Any:
    return SimpleNamespace(
        dialog_data={},
        start_data={"tenant_id": str(uuid4())},
        switch_to=AsyncMock(),
    )


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> Any:
    service = FakeService()

    async def _resolve(manager: Any, cls: Any) -> Any:
        return service

    monkeypatch.setattr(billing_settings, "_allowed", lambda manager, tenant_id: True)
    monkeypatch.setattr(billing_settings, "resolve", _resolve)
    return service


async def test_provider_tabs_switch(wired: Any) -> None:
    manager = _manager()
    await billing_settings.on_provider_cryptobot(None, None, manager)
    assert manager.dialog_data["billing_provider"] == "cryptobot"
    assert billing_settings._provider(manager) == "cryptobot"
    await billing_settings.on_provider_btcpay(None, None, manager)
    assert billing_settings._provider(manager) == "btcpay"
    manager.dialog_data["billing_provider"] = "unknown-provider"
    assert billing_settings._provider(manager) == "btcpay"


async def test_save_uses_selected_provider(wired: Any) -> None:
    manager = _manager()
    await billing_settings.on_provider_cryptobot(None, None, manager)
    await billing_settings._save(manager, url="https://testnet-pay.crypt.bot/api")
    assert wired.calls == [("cryptobot", {"url": "https://testnet-pay.crypt.bot/api"})]
    manager.switch_to.assert_awaited()


async def test_save_validation_error_shown(wired: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _reject(*args: Any, **kwargs: Any) -> Any:
        raise ValidationError("CryptoBot URL must be https", code="invalid_url")

    monkeypatch.setattr(wired, "upsert", _reject)
    manager = _manager()
    await billing_settings._save(manager, url="http://evil")
    assert "Некорректный URL CryptoBot" in manager.dialog_data["billing_error"]  # P6: Russian
    assert "CryptoBot URL" not in manager.dialog_data["billing_error"]
    manager.switch_to.assert_awaited()


async def test_toggle_cryptobot_requires_token_only(wired: Any) -> None:
    manager = _manager()
    await billing_settings.on_provider_cryptobot(None, None, manager)
    wired.row = SimpleNamespace(is_enabled=False, url=None, store_id=None, api_key=None)
    await billing_settings.on_toggle(None, None, manager)
    assert wired.calls == []
    assert "API-токен" in manager.dialog_data["billing_error"]
    # url/store_id are NOT required for cryptobot - the token alone suffices
    wired.row = SimpleNamespace(is_enabled=False, url=None, store_id=None, api_key="tok")
    await billing_settings.on_toggle(None, None, manager)
    assert wired.calls == [("cryptobot", {"is_enabled": True})]
