"""Master Bot dialogs of the mailings module (tenant-scoped, task 13b)."""

from uuid import UUID

from aiogram_dialog import DialogManager

from app.core.i18n import gettext as _
from app.modules.iam.permissions import MAILINGS_MANAGE
from app.modules.mailings.presentation.tg_master.buttons import buttons_dialog
from app.modules.mailings.presentation.tg_master.mailings import mailings_dialog
from app.modules.mailings.presentation.tg_master.states import MailingButtonsSG, MailingsSG
from app.shared_kernel.presentation.tg_master.tenant_card import (
    TenantCardAction,
    register_tenant_card_action,
)

__all__ = ["MailingButtonsSG", "MailingsSG", "buttons_dialog", "mailings_dialog"]


async def _open_mailings(manager: DialogManager, tenant_id: UUID) -> None:
    await manager.start(MailingsSG.list, data={"tenant_id": str(tenant_id)})


async def _open_mailing_buttons(manager: DialogManager, tenant_id: UUID) -> None:
    await manager.start(MailingButtonsSG.list, data={"tenant_id": str(tenant_id)})


# The shop-card buttons of the module (BF2 P3): registered when the package is imported.
register_tenant_card_action(
    TenantCardAction(
        id="t_mailings",
        label=lambda: _("📨 Рассылки"),
        order=30,
        permission=MAILINGS_MANAGE,
        open=_open_mailings,
        flag="can_mailings",
    )
)
register_tenant_card_action(
    TenantCardAction(
        id="t_mailing_buttons",
        label=lambda: _("🔘 Кнопки рассылок"),
        order=35,
        permission=MAILINGS_MANAGE,
        open=_open_mailing_buttons,
        flag="can_mailings",
    )
)
