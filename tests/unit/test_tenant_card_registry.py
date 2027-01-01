"""BF2 P3: the shop-card button registry (dependency inversion, iam -> other dialogs)."""

import ast
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest

import app.entrypoints.master_bot.menu  # noqa: F401 - imports every presentation package
from app.modules.iam.presentation.tg_master.tenants import tenants_dialog
from app.shared_kernel.presentation.tg_master import tenant_card
from app.shared_kernel.presentation.tg_master.common import NOTICE_KEY, denied_text
from app.shared_kernel.presentation.tg_master.tenant_card import (
    TenantCardAction,
    _open,
    card_action_buttons,
    card_action_visibility,
    register_tenant_card_action,
    set_tenant_card_context,
    tenant_card_action,
    tenant_card_actions,
)

#: Registered card actions in the operator order (task-01b: the catalog lists replace
#: ``open_catalog``; ``t_manage`` replaces ``t_log_channels`` on the card;
#: task-01d/E2: ``t_buyers`` is a standalone entry guarded by ``accounting.view``;
#: A1 (task-01b п.5): ``t_diagnostics`` sits on the card top level (live shops, ``products.view``)).
CARD_IDS = [
    "t_bots",
    "t_btcpay",
    "t_buyers",
    "t_mailings",
    "open_sections",
    "open_categories",
    "open_subcategories",
    "open_products",
    "open_approvals",
    "t_diagnostics",
    "t_manage",
]
IAM = Path(__file__).resolve().parents[2] / "app/modules/iam/presentation/tg_master"


def _foreign_presentation(module: str) -> bool:
    """``app.modules.<not iam>....presentation``: IAM dialogs must not import other modules'
    dialogs."""
    return (
        module.startswith("app.modules.")
        and not module.startswith("app.modules.iam.")
        and not module.startswith("app.modules.iam\n")
        and module != "app.modules.iam"
        and ".presentation" in module
    )


async def _noop(manager: Any, tenant_id: Any) -> None:
    return None


def _snapshot(allowed: set[str]) -> Any:
    return SimpleNamespace(decide=lambda slug, tenant_id: SimpleNamespace(allowed=slug in allowed))


def _widget_ids(keyboard: Any) -> set[str]:
    ids: set[str] = set()
    for button in getattr(keyboard, "buttons", []):
        if getattr(button, "widget_id", None):
            ids.add(button.widget_id)
        ids |= _widget_ids(button)
    return ids


def test_card_action_ids_keep_the_operator_order() -> None:
    assert [action.id for action in tenant_card_actions()] == CARD_IDS
    assert [action.id for action in tenant_card_actions(ids=("t_manage", "t_bots"))] == [
        "t_bots",
        "t_manage",
    ]


def test_registration_is_idempotent_and_rejects_a_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tenant_card, "_actions", {})
    action = TenantCardAction("x", lambda: "X", 1, None, _noop, "can_x")
    register_tenant_card_action(action)
    register_tenant_card_action(action)  # the same action again (a re-import) is a no-op
    assert tenant_card_actions() == (action,)
    with pytest.raises(ValueError, match="'x' is already registered"):
        register_tenant_card_action(replace(action, order=2))
    assert tenant_card_actions() == (action,)


def test_visibility_follows_permission_and_live_state() -> None:
    tenant_id = uuid4()
    live = card_action_visibility(_snapshot({"bots.manage"}), tenant_id, live=True)
    assert live["can_bots"] is True and live["btn_t_bots"] == "🤖 Боты"
    assert live["can_accounting"] is False
    assert live["can_accounting_view"] is False
    assert live["can_mailings"] is False and live["can_catalog"] is False
    # task-01b: «Лог-каналы» moved into «⚙️ Управление» (no card action of its own any more).
    assert live["btn_t_manage"] == "⚙️ Управление"
    deleted = card_action_visibility(_snapshot(set()), tenant_id, live=False)
    # task-01b: the subsection stays reachable for a deleted shop («♻️ Восстановить»).
    assert deleted["can_manage_section"] is True and deleted["btn_t_btcpay"] == "💳 Оплата"


@pytest.mark.parametrize(
    ("allowed", "deleted", "opened"),
    [
        (set(), False, False),  # no right: refused before the dialog is opened
        ({"p"}, False, True),
        ({"p"}, True, False),  # a deleted shop: the live-only button is refused
    ],
)
async def test_click_rechecks_live_tenant_and_permission(
    monkeypatch: pytest.MonkeyPatch, allowed: set[str], deleted: bool, opened: bool
) -> None:
    monkeypatch.setattr(tenant_card, "_actions", {})
    monkeypatch.setattr(tenant_card, "_context", {"current": None, "snapshot_of": None})
    seen: list[Any] = []

    async def open(manager: Any, tenant_id: Any) -> None:
        seen.append(tenant_id)

    action = TenantCardAction("x", lambda: "X", 1, "p", open, "can_x", require_live=True)
    register_tenant_card_action(action)
    tenant = SimpleNamespace(id=uuid4(), is_deleted=deleted)

    async def current(manager: Any) -> tuple[Any, ...] | None:
        return (tenant, None)

    set_tenant_card_context(current=current, snapshot_of=lambda manager: _snapshot(allowed))
    manager = SimpleNamespace(event=None, dialog_data={})
    await _open(action)(None, None, manager)
    assert seen == ([tenant.id] if opened else [])
    # B9(a): a refusal is notice + popup: the window shows the text too.
    assert manager.dialog_data == ({} if opened else {NOTICE_KEY: denied_text()})


async def test_click_refuses_without_a_tenant_or_a_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B9(b): a vanished tenant (``current`` -> None) and a missing snapshot reader both refuse
    with the notice before ``open`` is called."""
    monkeypatch.setattr(tenant_card, "_actions", {})
    monkeypatch.setattr(tenant_card, "_context", {"current": None, "snapshot_of": None})
    seen: list[Any] = []

    async def open(manager: Any, tenant_id: Any) -> None:
        seen.append(tenant_id)

    action = TenantCardAction("x", lambda: "X", 1, "p", open, "can_x")
    register_tenant_card_action(action)
    tenant = SimpleNamespace(id=uuid4(), is_deleted=False)
    gone = SimpleNamespace(event=None, dialog_data={})
    await _open(action)(None, None, gone)  # no context at all: nothing is known -> refused
    assert gone.dialog_data == {NOTICE_KEY: denied_text()}

    async def current(manager: Any) -> tuple[Any, ...] | None:
        return None  # the tenant vanished / a forged id

    set_tenant_card_context(current=current, snapshot_of=lambda manager: _snapshot({"p"}))
    vanished = SimpleNamespace(event=None, dialog_data={})
    await _open(action)(None, None, vanished)
    assert vanished.dialog_data == {NOTICE_KEY: denied_text()}

    async def found(manager: Any) -> tuple[Any, ...] | None:
        return (tenant, None)

    set_tenant_card_context(current=found, snapshot_of=None)  # type: ignore[arg-type]
    no_snapshot = SimpleNamespace(event=None, dialog_data={})
    await _open(action)(None, None, no_snapshot)
    assert no_snapshot.dialog_data == {NOTICE_KEY: denied_text()}
    assert seen == []


def test_registration_survives_a_reload_and_rejects_other_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B9(c): a re-import / ``importlib.reload`` of a module package creates new lambdas - the
    same metadata is a no-op (the first registration wins), other metadata is a conflict."""
    import importlib

    saved = dict(tenant_card._actions)
    monkeypatch.setattr(tenant_card, "_actions", saved)
    first = tenant_card_action("t_bots")
    assert first is not None
    importlib.reload(importlib.import_module("app.modules.bot_manager.presentation.tg_master"))
    assert tenant_card_action("t_bots") is first
    monkeypatch.setattr(tenant_card, "_actions", {})
    action = TenantCardAction("x", lambda: "X", 1, None, _noop, "can_x")
    register_tenant_card_action(action)
    register_tenant_card_action(replace(action, open=_noop))  # another handler, same metadata
    assert tenant_card_action("x") is action
    with pytest.raises(ValueError):
        register_tenant_card_action(replace(action, label=lambda: "Other"))


def test_card_dialog_keeps_the_registered_button_ids() -> None:
    ids: set[str] = set()
    for window in tenants_dialog().windows.values():
        ids |= _widget_ids(getattr(window, "keyboard", None))
    assert set(CARD_IDS) <= ids
    assert {button.widget_id for button in card_action_buttons().buttons} == set(CARD_IDS)


def test_iam_dialogs_do_not_import_other_modules_presentation() -> None:
    offenders: list[str] = []
    for path in sorted(IAM.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):  # B9(d): ``import app.modules.x.presentation...``
                offenders.extend(
                    f"{path.name}:{node.lineno} {alias.name}"
                    for alias in node.names
                    if _foreign_presentation(alias.name)
                )
            elif (
                isinstance(node, ast.ImportFrom)
                and node.module
                and _foreign_presentation(node.module)
            ):
                offenders.append(f"{path.name}:{node.lineno} {node.module}")
    assert not offenders, offenders
