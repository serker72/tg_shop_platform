"""Dishka provider of the billing module (task-08), pattern of ``catalog/ioc.py``."""

from __future__ import annotations

from dishka import Provider, Scope, provide
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing.service import BalanceService
from app.modules.billing.topup import BinancePlatformService, PaymentSettingsService


class BillingProvider(Provider):
    """Request-scoped balance/ledger and payment-settings services."""

    @provide(scope=Scope.REQUEST)
    def provide_balance_service(self, session: AsyncSession) -> BalanceService:
        return BalanceService(session)

    @provide(scope=Scope.REQUEST)
    def provide_payment_settings_service(self, session: AsyncSession) -> PaymentSettingsService:
        return PaymentSettingsService(session)

    @provide(scope=Scope.REQUEST)
    def provide_binance_platform_service(self, session: AsyncSession) -> BinancePlatformService:
        return BinancePlatformService(session)


__all__ = ["BillingProvider"]
