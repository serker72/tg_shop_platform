"""BF2 fix-wave B2/B3: ``purchase`` reads the currency FOR SHARE BEFORE the balance lock (every
money path: ``tenant_settings`` (S) -> balance (X)), and a currency that changed since the
storefront context (a plain SELECT) refuses the purchase with ``price_changed`` before any write.
"""

from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.modules.orders import service as orders_service
from app.modules.orders.service import PurchaseService
from app.shared_kernel.domain.exceptions import DomainError

_CALLS: list[str] = []


class _Stop(Exception):
    """Stops the flow right after the balance lock (the tail of the purchase is not under test)."""


def _record(name: str) -> AsyncMock:
    """A mocked balance call that records its place in the lock order."""
    return AsyncMock(side_effect=lambda *args: _CALLS.append(name))


def _lock(*args: Any) -> None:
    _CALLS.append("get_locked")
    raise _Stop


def _service(monkeypatch: pytest.MonkeyPatch, locked: str | None) -> tuple[PurchaseService, Any]:
    _CALLS.clear()

    async def scalar(stmt: Any) -> Any:
        if "is_buy_enabled" in str(stmt):
            _CALLS.append("buy_enabled")
            return True
        _CALLS.append("currency")  # tenant_currency_stmt: FOR SHARE
        return locked

    session = SimpleNamespace(
        scalar=scalar,
        rollback=AsyncMock(),
        add=MagicMock(),
        add_all=MagicMock(),
    )
    service = PurchaseService(
        cast(Any, session),
        audit=SimpleNamespace(record=AsyncMock()),
        activity=SimpleNamespace(log=MagicMock()),
    )
    storefront = SimpleNamespace(
        context=AsyncMock(return_value=SimpleNamespace(currency="RUB", default_language="ru")),
        get_card=AsyncMock(
            return_value=SimpleNamespace(
                price=Decimal("10.00"), is_unlimited=False, product_id=uuid4()
            )
        ),
    )
    monkeypatch.setattr(orders_service, "StorefrontService", lambda session: storefront)
    monkeypatch.setattr(
        service, "_get_or_create_customer", AsyncMock(return_value=SimpleNamespace(id=uuid4()))
    )
    monkeypatch.setattr(
        service,
        "_balances",
        SimpleNamespace(get_or_create=_record("get_or_create"), get_locked=_lock),
    )
    return service, session


async def test_purchase_refuses_a_currency_changed_since_the_showcase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B3: the prices of the card are in the OLD currency - the new one must not be booked with
    them; nothing is locked or written."""
    service, session = _service(monkeypatch, locked="USD")
    with pytest.raises(DomainError) as info:
        await service.purchase(uuid4(), 1, uuid4(), 1)
    assert info.value.code == "price_changed"
    assert _CALLS == ["buy_enabled", "currency"]
    session.rollback.assert_awaited_once()
    session.add.assert_not_called()
    session.add_all.assert_not_called()


@pytest.mark.parametrize("locked", ["RUB", None], ids=["same-currency", "no-settings-row"])
async def test_purchase_locks_the_currency_before_the_balance(
    monkeypatch: pytest.MonkeyPatch, locked: str | None
) -> None:
    """B2: the order of the locks is settings (FOR SHARE) -> balance (FOR UPDATE); without a
    settings row the showcase currency is used (the legacy fallback)."""
    service, _session = _service(monkeypatch, locked=locked)
    with pytest.raises(_Stop):
        await service.purchase(uuid4(), 1, uuid4(), 1)
    assert _CALLS == ["buy_enabled", "currency", "get_or_create", "get_locked"]
