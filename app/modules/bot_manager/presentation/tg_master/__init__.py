from uuid import UUID

from aiogram_dialog import DialogManager

from app.core.i18n import gettext as _
from app.modules.bot_manager.presentation.tg_master.bots import bots_dialog
from app.modules.bot_manager.presentation.tg_master.states import BotsSG
from app.modules.iam.permissions import BOTS_MANAGE
from app.shared_kernel.presentation.tg_master.tenant_card import (
    TenantCardAction,
    register_tenant_card_action,
)

__all__ = ["BotsSG", "bots_dialog"]


async def _open_bots(manager: DialogManager, tenant_id: UUID) -> None:
    await manager.start(BotsSG.list, data={"tenant_id": str(tenant_id)})


# The shop-card button of the module (BF2 P3): registered when the package is imported.
register_tenant_card_action(
    TenantCardAction(
        id="t_bots",
        label=lambda: _("🤖 Боты"),
        order=10,
        permission=BOTS_MANAGE,
        open=_open_bots,
        flag="can_bots",
    )
)
