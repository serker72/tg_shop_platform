"""Dishka provider of the billing module (task-08), pattern of ``catalog/ioc.py``."""

from __future__ import annotations

from dishka import Provider, Scope, provide
from faststream_outbox import OutboxBroker
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing.adjustments import AdjustmentService
from app.modules.billing.binance_ops import BinanceOpsService
from app.modules.billing.buyers import BuyersService
from app.modules.billing.service import BalanceService
from app.modules.billing.topup import BinancePlatformService, PaymentSettingsService
from app.shared_kernel.infrastructure.tenant_log_events import TenantLogPublisher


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

    @provide(scope=Scope.REQUEST)
    def provide_buyers_service(self, session: AsyncSession) -> BuyersService:
        return BuyersService(session)

    @provide(scope=Scope.REQUEST)
    def provide_binance_ops_service(self, session: AsyncSession) -> BinanceOpsService:
        return BinanceOpsService(session)

    @provide(scope=Scope.REQUEST)
    def provide_adjustment_service(
        self, session: AsyncSession, outbox_broker: OutboxBroker
    ) -> AdjustmentService:
        return AdjustmentService(session, tenant_log=TenantLogPublisher(outbox_broker))


__all__ = ["BillingProvider"]
