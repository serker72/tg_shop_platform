"""Shared helpers of the catalog Master Bot dialogs (``catalog.py`` / ``items.py``).

* :func:`shop_nav_getter` - the «Магазин: …» heading of every window of both dialogs
  (fix-wave III, task 2) and the «Позиция: …» context line of the windows of ONE product
  (fix-wave III review, stages B/C);
* :func:`load_tenant_cached` - the read-access check of the current update: the answer of
  ``load_tenant`` is cached in ``middleware_data`` (one dict per update, key by tenant id),
  so the heading and the window getter of ONE render do not load the tenant twice.
* :func:`compose_plain` - escaped notice + lines without a bold window title (the window
  of ONE product takes its bold title from the product context line).
"""

from __future__ import annotations

from html import escape
from typing import Any, Final, cast
from uuid import UUID

from aiogram_dialog import DialogManager

from app.core.i18n import gettext as _
from app.modules.catalog.presentation.tg_master.states import CatalogSG, ItemsSG
from app.modules.catalog.service import CatalogService
from app.modules.catalog.service_items import CatalogItemsService
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.iam.presentation.tg_master.common import load_tenant, parse_uuid
from app.shared_kernel.domain.exceptions import DomainError
from app.shared_kernel.domain.localization import get_localized
from app.shared_kernel.presentation.tg_master.common import (
    NOTICE_KEY,
    actor_id,
    resolve,
)
from app.shared_kernel.presentation.tg_master.wizard_nav import nav_wizard_texts

__all__ = [
    "TENANT_CACHE_KEY",
    "compose_plain",
    "load_tenant_cached",
    "shop_nav_getter",
]

#: ``middleware_data`` key of the per-update tenant cache.
TENANT_CACHE_KEY: Final = "catalog_tenant_cache"

LoadedTenant = tuple[Tenant, TenantSettings | None]

#: Windows of ONE product: ``dialog_data["product_id"]``.
PRODUCT_STATES: Final[frozenset[Any]] = frozenset(
    {
        CatalogSG.product_card,
        CatalogSG.product_rename,
        CatalogSG.product_description,
        CatalogSG.product_price_currency,
        CatalogSG.product_prices,
        CatalogSG.product_media,
        CatalogSG.placements,
        CatalogSG.placement_pick,
        CatalogSG.placement_bulk,
        CatalogSG.placement_bulk_prices_currency,
        CatalogSG.placement_bulk_prices,
    }
)
#: Windows of ONE placement: ``dialog_data["placement_id"]`` -> the product of the placement.
PLACEMENT_STATES: Final[frozenset[Any]] = frozenset(
    {
        CatalogSG.placement_card,
        CatalogSG.placement_price_currency,
        CatalogSG.placement_prices,
        CatalogSG.placement_description,
        CatalogSG.placement_sort_order,
        CatalogSG.placement_copy,
    }
)
#: Product-items windows: ``start_data["product_id"]`` (``item_id`` fallback on card/description).
ITEM_STATES: Final[frozenset[Any]] = frozenset(
    {ItemsSG.list, ItemsSG.upload, ItemsSG.card, ItemsSG.description}
)


async def load_tenant_cached(manager: DialogManager, tenant_id: Any) -> LoadedTenant | None:
    """``load_tenant`` of one update: the first lookup is stored (``None`` included) and
    every later lookup of the same tenant in this update answers from the cache."""
    middleware: dict[str, Any] = cast(dict[str, Any], manager.middleware_data)
    cache: dict[str, LoadedTenant | None] = middleware.setdefault(TENANT_CACHE_KEY, {})
    key = str(tenant_id)
    if key not in cache:
        cache[key] = await load_tenant(manager, tenant_id)
    return cache[key]


def compose_plain(manager: DialogManager, *lines: str) -> str:
    """Like ``compose_heading`` without a title: escaped notice and escaped lines."""
    notice = manager.dialog_data.pop(NOTICE_KEY, "") or ""
    body = "\n".join(escape(line) for line in lines if line)
    return f"{escape(notice)}\n{body}" if notice else body


def _start_data(manager: DialogManager) -> dict[str, Any]:
    data = manager.start_data
    return data if isinstance(data, dict) else {}


async def _product_heading(manager: DialogManager, tenant_id: UUID) -> str:
    """«Позиция: …» of the current window (``""`` outside the product / placement / items
    windows; an unreadable product also gives ``""`` - the window getter reports access)."""
    state = manager.current_context().state
    if state not in PRODUCT_STATES and state not in PLACEMENT_STATES and state not in ITEM_STATES:
        return ""
    try:
        service = await resolve(manager, CatalogService)
        actor = actor_id(manager)
        if state in ITEM_STATES:
            product_id = parse_uuid(_start_data(manager).get("product_id"))
            if product_id is None and state in (ItemsSG.card, ItemsSG.description):
                item_id = parse_uuid(manager.dialog_data.get("item_id"))
                if item_id is None:
                    return ""
                item = await (await resolve(manager, CatalogItemsService)).get_item(
                    actor, tenant_id, item_id
                )
                product_id = item.product_id
        elif state in PLACEMENT_STATES:
            placement_id = parse_uuid(manager.dialog_data.get("placement_id"))
            if placement_id is None:
                return ""
            placement = await service.get_placement(actor, tenant_id, placement_id)
            product_id = placement.product_id
        else:
            product_id = parse_uuid(manager.dialog_data.get("product_id"))
        if product_id is None:
            return ""
        product = await service.get_product(actor, tenant_id, product_id)
        lang = await service.shop_language(actor, tenant_id)
    except DomainError:
        return ""
    name = get_localized(product.name_i18n, lang, lang)
    return f"<b>{escape(_('Позиция: {name}').format(name=name))}</b>\n"


async def shop_nav_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, str]:
    """Wizard navigation texts + ``shop_heading`` + ``product_heading`` (both empty when
    the shop is not readable)."""
    data = nav_wizard_texts()
    data["shop_heading"] = ""
    data["product_heading"] = ""
    start_data = dialog_manager.start_data
    parsed = parse_uuid(start_data.get("tenant_id") if isinstance(start_data, dict) else None)
    if parsed is None:
        return data
    loaded = await load_tenant_cached(dialog_manager, parsed)
    if loaded is not None:
        label = _("Магазин: {name}").format(name=loaded[0].name)
        data["shop_heading"] = f"<b>{escape(label)}</b>\n"
        data["product_heading"] = await _product_heading(dialog_manager, parsed)
    return data
