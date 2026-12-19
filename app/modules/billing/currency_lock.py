"""Shop currency read of money transactions (BF1 A1).

``TenantAdminService.update_settings`` locks the ``tenant_settings`` row ``FOR UPDATE`` before
it changes the currency (guarded by the shop's money history). A payment / ledger transaction
that reads the currency with a plain SELECT could commit in the OLD currency between that guard
and the UPDATE; so every money path reads the currency ``FOR SHARE`` in its own transaction -
both transactions serialize on the settings row. Read-only display (storefront) keeps plain
selects.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import Select, select

from app.modules.iam.models import TenantSettings

__all__ = ["tenant_currency_stmt"]


def tenant_currency_stmt(tenant_id: UUID) -> Select[Any]:
    """``tenant_settings.currency`` of the shop, locked ``FOR SHARE`` for the money transaction."""
    return (
        select(TenantSettings.currency)
        .where(TenantSettings.tenant_id == tenant_id)
        .with_for_update(read=True)
    )
