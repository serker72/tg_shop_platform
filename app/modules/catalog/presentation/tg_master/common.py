"""Shared helpers of the catalog Master Bot dialogs (``catalog.py`` / ``items.py``).

* :func:`shop_nav_getter` - the «Магазин: …» heading of every window of both dialogs
  (fix-wave III, task 2);
* :func:`load_tenant_cached` - the read-access check of the current update: the answer of
  ``load_tenant`` is cached in ``middleware_data`` (one dict per update, key by tenant id),
  so the heading and the window getter of ONE render do not load the tenant twice.
"""

from __future__ import annotations

from html import escape
from typing import Any, Final, cast

from aiogram_dialog import DialogManager

from app.core.i18n import gettext as _
from app.modules.iam.models import Tenant, TenantSettings
from app.modules.iam.presentation.tg_master.common import load_tenant, parse_uuid
from app.shared_kernel.presentation.tg_master.wizard_nav import nav_wizard_texts

__all__ = ["TENANT_CACHE_KEY", "load_tenant_cached", "shop_nav_getter"]

#: ``middleware_data`` key of the per-update tenant cache.
TENANT_CACHE_KEY: Final = "catalog_tenant_cache"

LoadedTenant = tuple[Tenant, TenantSettings | None]


async def load_tenant_cached(manager: DialogManager, tenant_id: Any) -> LoadedTenant | None:
    """``load_tenant`` of one update: the first lookup is stored (``None`` included) and
    every later lookup of the same tenant in this update answers from the cache."""
    middleware: dict[str, Any] = cast(dict[str, Any], manager.middleware_data)
    cache: dict[str, LoadedTenant | None] = middleware.setdefault(TENANT_CACHE_KEY, {})
    key = str(tenant_id)
    if key not in cache:
        cache[key] = await load_tenant(manager, tenant_id)
    return cache[key]


async def shop_nav_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, str]:
    """Wizard navigation texts + ``shop_heading`` (empty when the shop is not readable)."""
    data = nav_wizard_texts()
    data["shop_heading"] = ""
    start_data = dialog_manager.start_data
    parsed = parse_uuid(start_data.get("tenant_id") if isinstance(start_data, dict) else None)
    if parsed is None:
        return data
    loaded = await load_tenant_cached(dialog_manager, parsed)
    if loaded is not None:
        label = _("Магазин: {name}").format(name=loaded[0].name)
        data["shop_heading"] = f"<b>{escape(label)}</b>\n"
    return data
