"""Master Bot dialogs of the billing module (task-09)."""

from uuid import UUID

from aiogram_dialog import DialogManager

from app.modules.billing.presentation.tg_master.buyers import BuyersSG
from app.modules.billing.presentation.tg_master.settings import billing_dialog
from app.modules.billing.presentation.tg_master.states import BillingSG
from app.modules.iam.permissions import ACCOUNTING_MANAGE, ACCOUNTING_VIEW
from app.shared_kernel.presentation.tg_master.tenant_card import (
    TenantCardAction,
    register_tenant_card_action,
)

__all__ = ["BillingSG", "billing_dialog"]


async def _open_btcpay(manager: DialogManager, tenant_id: UUID) -> None:
    """Payment systems of the shop (``accounting.manage`` is re-checked in every window):
    the provider choice first, then the provider parameters (F20 5b). The action id stays
    ``t_btcpay`` as an alias (stable callback_data of the shop card)."""
    await manager.start(BillingSG.providers, data={"tenant_id": str(tenant_id)})


async def _open_buyers(manager: DialogManager, tenant_id: UUID) -> None:
    """Buyers list of the shop (task-01d/E2, ``accounting.view`` is re-checked in every window)."""
    await manager.start(BuyersSG.list, data={"tenant_id": str(tenant_id)})


# The shop-card buttons of the module (BF2 P3): registered when the package is imported.
register_tenant_card_action(
    TenantCardAction(
        id="t_btcpay",
        label=lambda: "💳 Оплата",
        order=20,
        permission=ACCOUNTING_MANAGE,
        open=_open_btcpay,
        flag="can_accounting",
    )
)
register_tenant_card_action(
    TenantCardAction(
        id="t_buyers",
        label=lambda: "👥 Покупатели",
        order=25,
        permission=ACCOUNTING_VIEW,
        open=_open_buyers,
        flag="can_accounting_view",
    )
)
