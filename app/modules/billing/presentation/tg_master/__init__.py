"""Master Bot dialogs of the billing module (task-09)."""

from uuid import UUID

from aiogram_dialog import DialogManager

from app.modules.billing.presentation.tg_master.settings import billing_dialog
from app.modules.billing.presentation.tg_master.states import BillingSG
from app.modules.iam.permissions import ACCOUNTING_MANAGE
from app.shared_kernel.presentation.tg_master.tenant_card import (
    TenantCardAction,
    register_tenant_card_action,
)

__all__ = ["BillingSG", "billing_dialog"]


async def _open_btcpay(manager: DialogManager, tenant_id: UUID) -> None:
    """BTCPay settings of the shop (``accounting.manage`` is re-checked in every window)."""
    await manager.start(BillingSG.menu, data={"tenant_id": str(tenant_id)})


# The shop-card button of the module (BF2 P3): registered when the package is imported.
register_tenant_card_action(
    TenantCardAction(
        id="t_btcpay",
        label=lambda: "💳 BTCPay",
        order=20,
        permission=ACCOUNTING_MANAGE,
        open=_open_btcpay,
        flag="can_accounting",
    )
)
