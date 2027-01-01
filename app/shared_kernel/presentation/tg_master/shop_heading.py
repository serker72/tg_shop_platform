"""Shared HTML heading of the selected shop for Master Bot dialogs.

``shared_kernel`` never imports ``app.modules.*``: IAM registers the tenant loader via
:func:`register_tenant_loader`, and Catalog registers its optional second-line product
heading via :func:`register_product_heading_builder`.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from html import escape
from typing import Any, Final, cast
from uuid import UUID

from aiogram_dialog import DialogManager

from app.core.i18n import gettext as _
from app.shared_kernel.presentation.tg_master.wizard_nav import nav_wizard_texts

__all__ = [
    "TENANT_CACHE_KEY",
    "format_shop_heading",
    "load_tenant_cached",
    "make_shop_heading_getter",
    "register_product_heading_builder",
    "register_tenant_loader",
    "shop_heading_for",
    "shop_nav_getter",
]


def _parse_uuid(value: Any) -> UUID | None:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        return None


#: ``middleware_data`` key of the per-update tenant cache (kept identical for Catalog tests).
TENANT_CACHE_KEY: Final = "catalog_tenant_cache"

TenantLoader = Callable[[DialogManager, Any], Awaitable[tuple[Any, Any] | None]]
ProductHeadingBuilder = Callable[[DialogManager, UUID], Awaitable[str]]

_tenant_loader: TenantLoader | None = None
_product_heading_builder: ProductHeadingBuilder | None = None


def register_tenant_loader(loader: TenantLoader) -> None:
    """Register the IAM tenant reader used by :func:`load_tenant_cached`."""
    global _tenant_loader
    _tenant_loader = loader


def register_product_heading_builder(builder: ProductHeadingBuilder) -> None:
    """Register the Catalog product-context heading appended by :func:`shop_nav_getter`."""
    global _product_heading_builder
    _product_heading_builder = builder


SHOP_HEADING_MAX_NAME_LEN: Final = 120


def _truncate_code_points(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return f"{text[: max(0, limit - 1)]}…"


def format_shop_heading(name: str) -> str:
    """Canonical first line of every shop-scoped Master Bot window (HTML, trailing newline)."""
    label = _("Магазин: {name}").format(name=_truncate_code_points(name, SHOP_HEADING_MAX_NAME_LEN))
    return f"<b>{escape(label)}</b>\n"


async def load_tenant_cached(manager: DialogManager, tenant_id: Any) -> tuple[Any, Any] | None:
    """Per-update cached call to the registered tenant loader (``None`` cached too)."""
    if _tenant_loader is None:
        return None
    parsed = _parse_uuid(tenant_id)
    if parsed is None:
        return None
    middleware: dict[str, Any] = cast(dict[str, Any], manager.middleware_data)
    cache: dict[str, tuple[Any, Any] | None] = middleware.setdefault(TENANT_CACHE_KEY, {})
    key = str(parsed)
    if key not in cache:
        cache[key] = await _tenant_loader(manager, parsed)
    return cache[key]


async def shop_heading_for(manager: DialogManager, tenant_id: Any) -> str:
    """HTML heading of ``tenant_id`` (``""`` when missing, invalid, or denied)."""
    parsed = _parse_uuid(tenant_id)
    if parsed is None:
        return ""
    loaded = await load_tenant_cached(manager, parsed)
    if loaded is None:
        return ""
    return format_shop_heading(loaded[0].name)


def make_shop_heading_getter(
    tenant_id_of: Callable[[DialogManager], Any],
) -> Callable[..., Awaitable[dict[str, str]]]:
    """Window getter exposing ``shop_heading`` resolved via ``tenant_id_of(manager)``."""

    async def _getter(dialog_manager: DialogManager, **_kwargs: Any) -> dict[str, str]:
        tid = tenant_id_of(dialog_manager)
        return {"shop_heading": await shop_heading_for(dialog_manager, tid)}

    return _getter


async def shop_nav_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, str]:
    """Wizard navigation texts + ``shop_heading`` + ``product_heading`` (empty if unreadable)."""
    data = nav_wizard_texts()
    data["shop_heading"] = ""
    data["product_heading"] = ""
    start_data = dialog_manager.start_data
    parsed = _parse_uuid(start_data.get("tenant_id") if isinstance(start_data, dict) else None)
    if parsed is None:
        return data
    loaded = await load_tenant_cached(dialog_manager, parsed)
    if loaded is not None:
        data["shop_heading"] = format_shop_heading(loaded[0].name)
        if _product_heading_builder is not None:
            data["product_heading"] = await _product_heading_builder(dialog_manager, parsed)
    return data
