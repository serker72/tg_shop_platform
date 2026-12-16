"""Registry of the shop-card buttons (dependency inversion).

A module registers its card button when its ``presentation/tg_master`` package is imported; the
IAM shop card renders whatever is registered, so ``iam`` no longer imports other modules'
dialogs. ``when`` flags are cosmetic only (aiogram-dialog checks them at render time, a forged
``callback_data`` reaches hidden buttons): the shared click handler re-checks the live tenant and
the permission on the server before calling the action.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from aiogram.types import CallbackQuery
from aiogram_dialog import DialogManager
from aiogram_dialog.widgets.kbd import Button, Column
from aiogram_dialog.widgets.text import Format

from app.shared_kernel.presentation.tg_master.common import denied_text, notice_and_alert

__all__ = [
    "TenantCardAction",
    "TenantCardContext",
    "card_action_buttons",
    "card_action_visibility",
    "register_tenant_card_action",
    "set_tenant_card_context",
    "tenant_card_action",
    "tenant_card_actions",
]

#: ``current(manager)`` -> ``(tenant, settings) | None`` of the card (``load_tenant``: a forged
#: ``tenant_id`` or a hidden card -> ``None``); ``snapshot_of(manager)`` -> the permission snapshot.
TenantCardContext = Callable[[DialogManager], Awaitable[tuple[Any, ...] | None]]


@dataclass(frozen=True, slots=True)
class TenantCardAction:
    """One button of the shop card.

    * ``id`` - widget id = ``callback_data`` (stable: tests and operators' muscle memory);
    * ``label`` - caption, ``gettext`` on every render;
    * ``order`` - position in the card (then by id);
    * ``permission`` - slug checked for the shop (``None`` - only the live check);
    * ``open`` - opens the module dialog (``manager.start(..., data={"tenant_id": ...})``);
    * ``flag`` - ``dialog_data`` key read by the button's ``when`` (several actions may share one);
    * ``require_live`` - hidden (and refused) for a deleted shop.
    """

    id: str
    label: Callable[[], str]
    order: int
    permission: str | None
    open: Callable[[DialogManager, UUID], Awaitable[None]]
    flag: str
    require_live: bool = False


_actions: dict[str, TenantCardAction] = {}
_context: dict[str, Any] = {"current": None, "snapshot_of": None}


def _metadata(action: TenantCardAction) -> tuple[Any, ...]:
    """What makes two registrations of one ``id`` the same button (the handler callable is not
    part of it: a re-import / ``importlib.reload`` creates new lambdas)."""
    return (
        action.id,
        action.label(),
        action.order,
        action.permission,
        action.flag,
        action.require_live,
    )


def register_tenant_card_action(action: TenantCardAction) -> None:
    """Register a card button. The same metadata under the same ``id`` is a no-op (a re-import or
    ``importlib.reload`` of a module package: the first registration wins); another metadata under
    the same ``id`` is a conflict (``ValueError``)."""
    existing = _actions.get(action.id)
    if existing is not None:
        if _metadata(existing) != _metadata(action):
            raise ValueError(f"tenant card action {action.id!r} is already registered")
        return
    _actions[action.id] = action


def set_tenant_card_context(*, current: TenantCardContext, snapshot_of: Callable[..., Any]) -> None:
    """IAM supplies the card readers (shared_kernel never imports ``app.modules.*``)."""
    _context.update(current=current, snapshot_of=snapshot_of)


def tenant_card_action(action_id: str) -> TenantCardAction | None:
    return _actions.get(action_id)


def tenant_card_actions(*, ids: tuple[str, ...] | None = None) -> tuple[TenantCardAction, ...]:
    """Registered actions by ``order`` (then id); ``ids`` keeps only the given ones, same order."""
    actions = sorted(_actions.values(), key=lambda action: (action.order, action.id))
    return tuple(a for a in actions if ids is None or a.id in ids)


def card_action_visibility(snapshot: Any, tenant_id: UUID, *, live: bool) -> dict[str, Any]:
    """Visibility flags and button labels of every registered action (the card ``dialog_data``)."""
    data: dict[str, Any] = {}
    for action in tenant_card_actions():
        allowed = live or not action.require_live
        if action.permission is not None:
            allowed = allowed and bool(snapshot.decide(action.permission, tenant_id).allowed)
        data[action.flag] = allowed
        data[f"btn_{action.id}"] = action.label()
    return data


def _open(action: TenantCardAction) -> Callable[..., Awaitable[None]]:
    async def on_click(callback: CallbackQuery, widget: Any, manager: DialogManager) -> None:
        current = _context["current"]
        found = await current(manager) if current is not None else None
        tenant = found[0] if found else None
        if tenant is None or (action.require_live and tenant.is_deleted):
            await notice_and_alert(manager, denied_text())
            return
        snapshot_of = _context["snapshot_of"]
        if action.permission is not None and (
            snapshot_of is None
            or not snapshot_of(manager).decide(action.permission, tenant.id).allowed
        ):
            await notice_and_alert(manager, denied_text())
            return
        await action.open(manager, tenant.id)

    return on_click


def card_action_buttons(*, ids: tuple[str, ...] | None = None) -> Column:
    """Buttons of the registered actions (``ids`` - a subset of the card, e.g. its lower part)."""
    return Column(
        *(
            Button(
                Format(f"{{btn_{action.id}}}"),
                id=action.id,
                on_click=_open(action),
                when=action.flag,
            )
            for action in tenant_card_actions(ids=ids)
        )
    )
