"""Dishka provider of the billing module (task-08), pattern of ``catalog/ioc.py``."""

from __future__ import annotations

from dishka import Provider, Scope, provide
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing.service import BalanceService


class BillingProvider(Provider):
    """Request-scoped balance/ledger service."""

    @provide(scope=Scope.REQUEST)
    def provide_balance_service(self, session: AsyncSession) -> BalanceService:
        return BalanceService(session)


__all__ = ["BillingProvider"]
