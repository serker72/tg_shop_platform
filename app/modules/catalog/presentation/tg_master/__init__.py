"""Catalog admin dialogs of the Master Bot (task-05)."""

from uuid import UUID

from aiogram_dialog import DialogManager

from app.core.i18n import gettext as _
from app.modules.catalog.presentation.tg_master.catalog import catalog_dialog
from app.modules.catalog.presentation.tg_master.items import items_dialog
from app.modules.catalog.presentation.tg_master.states import CatalogSG
from app.modules.iam.permissions import PRODUCTS_VIEW
from app.shared_kernel.presentation.tg_master.tenant_card import (
    TenantCardAction,
    register_tenant_card_action,
)

__all__ = ["catalog_dialog", "items_dialog"]


async def _open_catalog(manager: DialogManager, tenant_id: UUID) -> None:
    """Catalog admin dialog of the shop (``products.view``)."""
    await manager.start(CatalogSG.main, data={"tenant_id": str(tenant_id)})


# The shop-card button of the module (BF2 P3): registered when the package is imported.
register_tenant_card_action(
    TenantCardAction(
        id="open_catalog",
        label=lambda: _("🛍 Каталог"),
        order=40,
        permission=PRODUCTS_VIEW,
        open=_open_catalog,
        flag="can_catalog",
    )
)
