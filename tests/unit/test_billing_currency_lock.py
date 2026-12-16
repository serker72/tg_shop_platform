"""BF1 A1: money transactions read the shop currency ``FOR SHARE``.

``TenantAdminService.update_settings`` locks ``tenant_settings`` ``FOR UPDATE`` before it may
change the currency; a payment that read the currency with a plain SELECT could commit in the
old currency between that guard and the UPDATE. The locked read serializes both transactions.
"""

from __future__ import annotations

import inspect
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from app.modules.billing.currency_lock import tenant_currency_stmt
from app.shared_kernel.domain.exceptions import DomainError


def test_tenant_currency_is_read_for_share() -> None:
    sql = str(
        tenant_currency_stmt(uuid4()).compile(
            dialect=cast(Any, postgresql).dialect(), compile_kwargs={"literal_binds": True}
        )
    )
    assert sql.startswith("SELECT tenant_settings.currency")
    assert sql.endswith("FOR SHARE")  # a shared lock: readers do not block each other


def test_money_paths_use_the_locked_currency_read() -> None:
    """Every money path reads the currency through the locked statement (topup: create
    invoice, confirm paid, Binance create; adjustments; the purchase of an order)."""
    from app.modules.billing.adjustments import AdjustmentService
    from app.modules.billing.topup import BinanceTopupService, TopupService
    from app.modules.orders.service import PurchaseService

    topup = inspect.getsource(TopupService)
    binance = inspect.getsource(BinanceTopupService)
    adjustment = inspect.getsource(AdjustmentService)
    purchase = inspect.getsource(PurchaseService)
    # BinanceTopupService lives in the same module: TopupService holds two reads (create
    # invoice, confirm paid), BinanceTopupService two (before and after its HTTP calls, F2),
    # PurchaseService one (the order + PURCHASE ledger row, F1).
    assert topup.count("tenant_currency_stmt(") == 2
    assert binance.count("tenant_currency_stmt(") == 2
    assert purchase.count("tenant_currency_stmt(") == 1
    assert "select(TenantSettings.currency)" not in purchase
    assert "select(TenantSettings.currency)" not in topup + binance
    assert adjustment.count("tenant_currency_stmt(") == 1
    assert "select(TenantSettings.currency)" not in adjustment


@pytest.mark.parametrize(
    ("reread", "refused"), [("RUB", False), ("USD", True)], ids=["same-currency", "changed"]
)
async def test_create_deposit_rereads_the_currency_after_http(
    monkeypatch: pytest.MonkeyPatch, reread: str, refused: bool
) -> None:
    """F2 (BF2 addendum): the commit before the HTTP calls released the FOR SHARE lock;
    ``create_deposit`` takes it again before the insert. A currency that changed in between
    refuses the deposit (``price_changed``: the client repeats it), nothing is added."""
    from app.modules.billing import topup as topup_module
    from app.modules.billing.topup import BinanceTopupService
    from app.modules.catalog.service_storefront import StorefrontService

    settings = SimpleNamespace(is_enabled=True, fee_percent=Decimal("1"))
    platform = SimpleNamespace(is_enabled=True, address_cache={})
    monkeypatch.setattr(
        topup_module.PaymentSettingsService, "get", AsyncMock(return_value=settings)
    )
    monkeypatch.setattr(
        topup_module.BinancePlatformService, "get", AsyncMock(return_value=platform)
    )
    monkeypatch.setattr(StorefrontService, "context", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(topup_module, "binance_fiat_rate", lambda platform, currency: Decimal("90"))
    provider = SimpleNamespace(
        get_price=AsyncMock(return_value=Decimal("100000")),
        get_deposit_address=AsyncMock(return_value={"address": "bc1qtest"}),
    )
    session = SimpleNamespace(
        scalar=AsyncMock(side_effect=["RUB", reread]),  # the locked read, then the re-read
        scalars=AsyncMock(return_value=SimpleNamespace(all=MagicMock(return_value=[]))),
        commit=AsyncMock(),
        rollback=AsyncMock(),
        add=MagicMock(),
    )
    service = BinanceTopupService(
        cast(Any, session), outbox=SimpleNamespace(), audit=SimpleNamespace()
    )
    if refused:
        with pytest.raises(DomainError) as info:
            await service.create_deposit(
                uuid4(), uuid4(), Decimal("100.00"), "BTC", provider=provider
            )
        assert info.value.code == "price_changed"
        session.add.assert_not_called()
    else:
        payment = await service.create_deposit(
            uuid4(), uuid4(), Decimal("100.00"), "BTC", provider=provider
        )
        assert payment.currency == "RUB" and payment.status == "PENDING"
        session.add.assert_called_once()
    locked_reads = [
        call for call in session.scalar.await_args_list if "tenant_settings" in str(call.args[0])
    ]
    assert len(locked_reads) == 2  # FOR SHARE before and after the HTTP calls
