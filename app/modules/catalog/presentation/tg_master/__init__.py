"""Catalog admin dialogs of the Master Bot (task-05).

task-01b: the intermediate «Каталог» screen is gone. The shop card registers six buttons
that start the catalog windows directly (every one requires ``products.view`` for the
shop of the card; the window getters re-check the access on the server).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Final
from uuid import UUID

from aiogram_dialog import DialogManager

from app.core.i18n import gettext as _
from app.modules.catalog.presentation.tg_master.catalog import catalog_dialog
from app.modules.catalog.presentation.tg_master.items import items_dialog
from app.modules.catalog.presentation.tg_master.states import CatalogSG, ItemsSG
from app.modules.iam.permissions import PRODUCTS_VIEW
from app.shared_kernel.presentation.tg_master.tenant_card import (
    TenantCardAction,
    register_tenant_card_action,
)

__all__ = ["catalog_dialog", "items_dialog"]

#: Card buttons of the catalog: (id, label, order, target state). The target window is
#: started with ``tenant_id`` (both dialogs read it from ``start_data``).
_CARD_ENTRIES: Final[tuple[tuple[str, str, int, Any], ...]] = (
    ("open_sections", _("🗂 Разделы"), 40, CatalogSG.sections),
    ("open_categories", _("🏷 Категории"), 41, CatalogSG.categories),
    ("open_subcategories", _("📁 Подкатегории"), 42, CatalogSG.subcategories),
    ("open_products", _("📦 Позиции"), 43, CatalogSG.products),
    ("open_approvals", _("✅ Одобрения"), 44, ItemsSG.pending),
)


def _opener(state: Any) -> Callable[[DialogManager, UUID], Awaitable[None]]:
    async def open(manager: DialogManager, tenant_id: UUID) -> None:
        await manager.start(state, data={"tenant_id": str(tenant_id)})

    return open


def _label_of(text: str) -> Callable[[], str]:
    return lambda: text


for _id, _label, _order, _state in _CARD_ENTRIES:
    register_tenant_card_action(
        TenantCardAction(
            id=_id,
            label=_label_of(_label),
            order=_order,
            permission=PRODUCTS_VIEW,
            open=_opener(_state),
            flag="can_catalog",
        )
    )

# A1 (task-01b п.5): diagnostics sits on the shop card top level (live shops only, products.view)
# instead of inside IAM's «⚙️ Управление», keeping IAM free of catalog presentation imports.
register_tenant_card_action(
    TenantCardAction(
        id="t_diagnostics",
        label=_label_of(_("🩺 Диагностика")),
        order=45,
        permission=PRODUCTS_VIEW,
        open=_opener(CatalogSG.diagnostics),
        flag="can_diagnostics",
        require_live=True,
    )
)
