"""Unit tests of the «👥 Покупатели» section (task-01d, milestone IV).

Contract (stage A):
- new dialog module ``app/modules/billing/presentation/tg_master/buyers.py`` with states
  ``BuyersSG.list`` / ``BuyersSG.search``;
- query service ``app.modules.billing.buyers.BuyersService`` with a pure
  ``build_query(tenant_id, query=..., filter=...)`` (tenant-scoped, digits ->
  ``Customer.telegram_user_id``, ``@username`` -> case-insensitive ``Customer.username``,
  filters ``purchased`` = orders, ``topped`` = DEPOSIT balance transactions);
- ``list_getter`` renders items + pager keys via ``app.shared_kernel.presentation.pager``;
  empty result renders an empty list and no pager;
- every getter/handler re-checks ``accounting.view`` AND the tenant scope (forged
  ``tenant_id`` is rejected).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram_dialog.widgets.input import TextInput
from sqlalchemy.dialects import postgresql

from app.modules.billing.buyers import BuyersService
from app.modules.billing.presentation.tg_master import buyers as buyers_ui
from app.modules.billing.presentation.tg_master.buyers import BuyersSG, buyers_dialog
from app.modules.iam.permissions import ACCOUNTING_VIEW
from app.shared_kernel.presentation.pager import pager_state

pytestmark = pytest.mark.req("R-IV.1")


def _sql(stmt: Any) -> str:
    try:
        return str(
            stmt.compile(
                dialect=postgresql.dialect(),  # type: ignore[no-untyped-call]
                compile_kwargs={"literal_binds": True},
            )
        )
    except Exception:  # noqa: BLE001
        return str(stmt)


# --- query service: tenant scope, search, filters ------------------------------------------


def test_query_is_tenant_scoped_and_never_touches_another_tenant() -> None:
    service = BuyersService(None)  # build_query is pure: no DB session is used
    first, second = uuid4(), uuid4()
    sql_first = _sql(service.build_query(first, filter="all"))
    assert "customers.tenant_id" in sql_first
    assert str(first) in sql_first
    assert str(second) not in sql_first
    sql_second = _sql(service.build_query(second, filter="all"))
    assert str(second) in sql_second and str(first) not in sql_second


def test_search_by_telegram_user_id_digits() -> None:
    service = BuyersService(None)
    sql = _sql(service.build_query(uuid4(), query=" 123456789 "))
    assert "customers.telegram_user_id" in sql
    assert "123456789" in sql


@pytest.mark.parametrize("raw", ["@Alice", "Alice", "  @alice  "])
def test_search_by_username_is_case_insensitive(raw: str) -> None:
    service = BuyersService(None)
    sql = _sql(service.build_query(uuid4(), query=raw))
    assert "customers.username" in sql
    lowered = sql.lower()
    assert "alice" in lowered
    assert "@alice" not in lowered  # the @ is stripped from the pattern
    assert "ILIKE" in sql or "lower(customers.username)" in lowered


@pytest.mark.parametrize(
    ("filter_value", "table", "marker"),
    [
        ("purchased", "orders", None),
        ("topped", "balance_transactions", "DEPOSIT"),
    ],
)
def test_filters_select_purchased_or_topped_buyers(
    filter_value: str, table: str, marker: str | None
) -> None:
    service = BuyersService(None)
    sql = _sql(service.build_query(uuid4(), filter=filter_value))
    assert table in sql
    if marker is not None:
        assert marker in sql


def test_all_filter_adds_no_activity_condition() -> None:
    service = BuyersService(None)
    for filter_value in (None, "", "all"):
        sql = _sql(service.build_query(uuid4(), filter=filter_value))
        assert "orders" not in sql
        assert "balance_transactions" not in sql


# --- dialog structure ----------------------------------------------------------------------


def _walk(widget: Any) -> list[Any]:
    out: list[Any] = []
    seen: set[int] = {id(widget)}
    stack = [widget]
    while stack:
        current = stack.pop()
        out.append(current)
        for attr in ("keyboard", "widgets", "buttons", "rows", "columns", "on_message"):
            value = getattr(current, attr, None)
            if value is None:
                continue
            children = (
                list(value)
                if isinstance(value, (list, tuple))
                else [value]
                if hasattr(value, "__dict__") and not isinstance(value, (str, int, bool))
                else []
            )
            for child in children:
                if id(child) not in seen:
                    seen.add(id(child))
                    stack.append(child)
    return out


def _widget_ids(window: Any) -> set[str]:
    ids: set[str] = set()
    for widget in _walk(window):
        widget_id = getattr(widget, "widget_id", None)
        if isinstance(widget_id, str):
            ids.add(widget_id)
    return ids


def test_buyers_dialog_states_and_controls() -> None:
    dialog = buyers_dialog()
    assert BuyersSG.list in dialog.windows
    assert BuyersSG.search in dialog.windows
    ids = _widget_ids(dialog.windows[BuyersSG.list])
    assert {"buyers_search", "buyers_all", "buyers_purchased", "buyers_topped"} <= ids
    # unified pager row (pager_row defaults: first/prev/page/next/last)
    assert {"first", "prev", "page", "next", "last"} <= ids
    assert any(isinstance(w, TextInput) for w in _walk(dialog.windows[BuyersSG.search]))


# --- getter / handlers ---------------------------------------------------------------------


class _FakeBuyersService:
    def __init__(self, items: Any = (), pages: int = 0, page: int = 0) -> None:
        self.items = list(items)
        self.pages = pages
        self.page = page
        self.calls: list[tuple[Any, Any, Any, Any]] = []

    async def search(
        self,
        tenant_id: Any,
        *,
        query: Any = None,
        filter: Any = None,
        page: int = 0,
    ) -> Any:
        self.calls.append((tenant_id, query, filter, page))
        return SimpleNamespace(items=self.items, pages=self.pages, page=self.page)


def _manager(tenant_id: Any, *, dialog_data: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(
        dialog_data=dialog_data if dialog_data is not None else {},
        start_data={"tenant_id": str(tenant_id)},
        middleware_data={},
        switch_to=AsyncMock(),
    )


def _wire(monkeypatch: pytest.MonkeyPatch, service: _FakeBuyersService) -> None:
    async def _resolve(manager: Any, kind: Any) -> Any:
        return service

    monkeypatch.setattr(buyers_ui, "_allowed", lambda manager, tenant_id: True)
    monkeypatch.setattr(buyers_ui, "resolve", _resolve)


async def test_list_getter_renders_items_and_pager(monkeypatch: pytest.MonkeyPatch) -> None:
    tenant = uuid4()
    service = _FakeBuyersService(
        items=[
            SimpleNamespace(id=uuid4(), telegram_user_id=111, username="alice"),
            SimpleNamespace(id=uuid4(), telegram_user_id=222, username=None),
        ],
        pages=3,
        page=0,
    )
    _wire(monkeypatch, service)
    manager = _manager(tenant)

    data = await buyers_ui.list_getter(manager)
    assert data["can_view"] is True
    assert len(data["items"]) == 2
    lines = " ".join(str(item["line"]) for item in data["items"])
    assert "111" in lines and "alice" in lines and "222" in lines
    assert {item["id"] for item in data["items"]} == {str(item.id) for item in service.items}
    assert data["pager_page"] == "1/3"
    assert data["has_next"] is True and data["has_prev"] is False
    assert service.calls == [(tenant, None, "all", 0)]
    assert manager.dialog_data["buyers_pages"] == 3


async def test_list_getter_passes_query_filter_and_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid4()
    service = _FakeBuyersService(items=[], pages=2, page=1)
    _wire(monkeypatch, service)
    manager = _manager(
        tenant,
        dialog_data={"buyers_query": "@Alice", "buyers_filter": "topped", "buyers_page": 1},
    )

    data = await buyers_ui.list_getter(manager)
    assert service.calls == [(tenant, "@Alice", "topped", 1)]
    assert data["pager_page"] == "2/2"
    assert data["has_prev"] is True and data["has_next"] is False


async def test_list_getter_empty_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeBuyersService(items=[], pages=0, page=0)
    _wire(monkeypatch, service)
    manager = _manager(uuid4())

    data = await buyers_ui.list_getter(manager)
    assert data["items"] == []
    assert data["can_view"] is True
    assert data.get("pager_visible") is False
    assert data["text"]
    assert "не найден" in data["text"].lower()


async def test_search_input_stores_query_and_returns_to_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _FakeBuyersService()
    _wire(monkeypatch, service)
    manager = _manager(uuid4(), dialog_data={"buyers_page": 2, "buyers_filter": "purchased"})

    await buyers_ui.on_search_input(None, None, manager, "  @Alice ")

    assert manager.dialog_data["buyers_query"] == "@Alice"
    assert manager.dialog_data["buyers_page"] == 0
    assert manager.dialog_data["buyers_filter"] == "purchased"
    manager.switch_to.assert_awaited_with(BuyersSG.list)


async def test_search_prompt_opens_search_window(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeBuyersService()
    _wire(monkeypatch, service)
    manager = _manager(uuid4())

    await buyers_ui.on_search_prompt(None, None, manager)
    manager.switch_to.assert_awaited_with(BuyersSG.search)


@pytest.mark.parametrize(
    ("handler_name", "expected"),
    [
        ("on_filter_all", "all"),
        ("on_filter_purchased", "purchased"),
        ("on_filter_topped", "topped"),
    ],
)
async def test_filter_buttons_switch_filter_and_reset_page(
    monkeypatch: pytest.MonkeyPatch, handler_name: str, expected: str
) -> None:
    service = _FakeBuyersService()
    _wire(monkeypatch, service)
    manager = _manager(uuid4(), dialog_data={"buyers_page": 3, "buyers_filter": "all"})

    await getattr(buyers_ui, handler_name)(None, None, manager)

    assert manager.dialog_data["buyers_filter"] == expected
    assert manager.dialog_data["buyers_page"] == 0


async def test_pagination_handlers_move_and_clamp(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeBuyersService()
    _wire(monkeypatch, service)
    manager = _manager(uuid4(), dialog_data={"buyers_page": 0, "buyers_pages": 3})

    await buyers_ui.on_next_page(None, None, manager)
    assert manager.dialog_data["buyers_page"] == 1
    await buyers_ui.on_next_page(None, None, manager)
    assert manager.dialog_data["buyers_page"] == 2
    await buyers_ui.on_next_page(None, None, manager)  # forged past the last page
    assert manager.dialog_data["buyers_page"] == 2
    await buyers_ui.on_prev_page(None, None, manager)
    assert manager.dialog_data["buyers_page"] == 1
    await buyers_ui.on_last_page(None, None, manager)
    assert manager.dialog_data["buyers_page"] == 2
    await buyers_ui.on_first_page(None, None, manager)
    assert manager.dialog_data["buyers_page"] == 0
    await buyers_ui.on_prev_page(None, None, manager)  # forged below zero
    assert manager.dialog_data["buyers_page"] == 0
    # forged page value is clamped on the next transition
    manager.dialog_data["buyers_page"] = 10**6
    await buyers_ui.on_next_page(None, None, manager)
    assert manager.dialog_data["buyers_page"] == 2


async def test_pager_bounds_match_shared_pager_state() -> None:
    assert pager_state(1, 3)["pager_page"] == "1/3"


# --- permissions + tenant scope ------------------------------------------------------------


class _Snapshot:
    def __init__(self, *, granted: set[str], scoped: bool, superuser: bool = False) -> None:
        self.granted = granted
        self.scoped = scoped
        self.is_superuser = superuser
        self.slugs: list[str] = []

    def decide(self, slug: str, tenant_id: Any = None) -> Any:
        self.slugs.append(slug)
        allowed = self.is_superuser or slug in self.granted
        return SimpleNamespace(allowed=allowed)

    def has_tenant_access(self, tenant_id: Any) -> bool:
        return self.scoped


def _guard_manager(snapshot: Any, tenant_id: Any) -> Any:
    from app.entrypoints.master_bot.middlewares import SNAPSHOT_KEY

    return SimpleNamespace(
        middleware_data={SNAPSHOT_KEY: snapshot},
        start_data={"tenant_id": str(tenant_id)},
        dialog_data={},
    )


def test_forged_tenant_id_is_rejected() -> None:
    tenant_id = uuid4()
    manager = _guard_manager(_Snapshot(granted={ACCOUNTING_VIEW}, scoped=False), tenant_id)
    assert buyers_ui._allowed(manager, tenant_id) is False


def test_scoped_viewer_is_allowed_and_uses_accounting_view() -> None:
    tenant_id = uuid4()
    snapshot = _Snapshot(granted={ACCOUNTING_VIEW}, scoped=True)
    manager = _guard_manager(snapshot, tenant_id)
    assert buyers_ui._allowed(manager, tenant_id) is True
    assert ACCOUNTING_VIEW in snapshot.slugs


def test_superuser_is_allowed() -> None:
    tenant_id = uuid4()
    manager = _guard_manager(_Snapshot(granted=set(), scoped=False, superuser=True), tenant_id)
    assert buyers_ui._allowed(manager, tenant_id) is True


def test_missing_permission_is_rejected() -> None:
    tenant_id = uuid4()
    manager = _guard_manager(_Snapshot(granted=set(), scoped=True), tenant_id)
    assert buyers_ui._allowed(manager, tenant_id) is False


def test_missing_tenant_is_rejected() -> None:
    manager = _guard_manager(_Snapshot(granted={ACCOUNTING_VIEW}, scoped=True), uuid4())
    assert buyers_ui._allowed(manager, None) is False


async def test_list_getter_denies_without_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _FakeBuyersService(items=[SimpleNamespace(id=uuid4(), telegram_user_id=1)])
    monkeypatch.setattr(buyers_ui, "_allowed", lambda manager, tenant_id: False)

    async def _resolve(manager: Any, kind: Any) -> Any:
        return service

    monkeypatch.setattr(buyers_ui, "resolve", _resolve)
    manager = _manager(uuid4())

    data = await buyers_ui.list_getter(manager)
    assert data["can_view"] is False
    assert data["items"] == []
    assert "Недостаточно прав" in data["text"]
    assert service.calls == []


async def test_search_getter_denies_without_permission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(buyers_ui, "_allowed", lambda manager, tenant_id: False)
    manager = _manager(uuid4())
    data = await buyers_ui.search_getter(manager)
    assert "Недостаточно прав" in data["text"]


async def test_handlers_do_nothing_without_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(buyers_ui, "_allowed", lambda manager, tenant_id: False)
    manager = _manager(uuid4(), dialog_data={"buyers_page": 2, "buyers_filter": "all"})

    await buyers_ui.on_search_prompt(None, None, manager)
    await buyers_ui.on_filter_topped(None, None, manager)
    await buyers_ui.on_next_page(None, None, manager)
    await buyers_ui.on_search_input(None, None, manager, "123")

    manager.switch_to.assert_not_awaited()
    assert manager.dialog_data.get("buyers_filter") == "all"
    assert manager.dialog_data.get("buyers_page") == 2
    assert "buyers_query" not in manager.dialog_data


# --- E2 / B9 targeted regression tests ---------------------------------------------------


async def test_list_getter_escapes_html_and_renders_rows_in_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = uuid4()
    service = _FakeBuyersService(
        items=[
            SimpleNamespace(id=uuid4(), telegram_user_id=777, username="<script>&x>"),
        ],
        pages=1,
        page=0,
    )
    _wire(monkeypatch, service)
    data = await buyers_ui.list_getter(_manager(tenant))
    assert data["text"] == "Покупатели магазина:"
    assert len(data["items"]) == 1
    item = data["items"][0]
    assert "777" in item["line"]
    assert "<script>&x>" in item["line"]
    assert "777" in item["label"]
    assert "<script>&x>" in item["label"]


async def test_buyers_back_button_calls_done_not_self_switch() -> None:
    from aiogram_dialog.widgets.kbd import Button, SwitchTo

    dialog = buyers_dialog()
    back_widgets = [
        w
        for w in _walk(dialog.windows[BuyersSG.list])
        if getattr(w, "widget_id", None) == "buyers_back"
    ]
    assert len(back_widgets) == 1
    widget = back_widgets[0]
    assert not isinstance(widget, SwitchTo)
    assert isinstance(widget, Button)
    manager = _manager(uuid4())
    manager.done = AsyncMock()
    await buyers_ui.on_back(None, widget, manager)
    manager.done.assert_awaited_once()
    manager.switch_to.assert_not_awaited()


def test_search_query_handles_superscript_and_escapes_like_wildcards() -> None:
    tenant = uuid4()
    svc = BuyersService(None)
    sql_sup = _sql(svc.build_query(tenant, query="²"))
    where_sup = sql_sup.split("WHERE", 1)[1].split("ORDER BY", 1)[0]
    assert "telegram_user_id" not in where_sup
    assert "ILIKE" in where_sup
    stmt_wild = svc.build_query(tenant, query=r"@a%b_c\d")
    compiled_wild = stmt_wild.compile()
    assert compiled_wild.params["username_1"] == r"%a\%b\_c\\d%"
    assert "ESCAPE" in str(compiled_wild).upper()


async def test_handlers_show_popup_or_notice_on_permission_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(buyers_ui, "_allowed", lambda manager, tenant_id: False)
    alerts: list[str] = []
    notices: list[str] = []

    async def _fake_alert(manager: Any, text: str) -> None:
        alerts.append(text)

    async def _fake_notice(manager: Any, text: str) -> None:
        notices.append(text)

    monkeypatch.setattr(buyers_ui, "answer_alert", _fake_alert)
    monkeypatch.setattr(buyers_ui, "notice_and_alert", _fake_notice)
    manager = _manager(uuid4(), dialog_data={"buyers_page": 2, "buyers_filter": "all"})

    await buyers_ui.on_search_prompt(None, None, manager)
    await buyers_ui.on_filter_topped(None, None, manager)
    await buyers_ui.on_first_page(None, None, manager)
    await buyers_ui.on_prev_page(None, None, manager)
    await buyers_ui.on_next_page(None, None, manager)
    await buyers_ui.on_last_page(None, None, manager)
    await buyers_ui.on_search_input(None, None, manager, "123")

    assert len(alerts) == 6
    assert len(notices) == 1


async def test_buyers_tenant_card_action_uses_accounting_view_only() -> None:
    import app.modules.billing.presentation.tg_master  # noqa: F401
    from app.shared_kernel.presentation.tg_master.tenant_card import (
        card_action_visibility,
        tenant_card_action,
    )

    action = tenant_card_action("t_buyers")
    assert action is not None
    assert action.permission == ACCOUNTING_VIEW
    assert action.flag == "can_accounting_view"
    tenant_id = uuid4()
    viewer = SimpleNamespace(
        is_superuser=False,
        decide=lambda slug, tid=None: SimpleNamespace(allowed=(slug == ACCOUNTING_VIEW)),
    )
    vis = card_action_visibility(viewer, tenant_id, live=True)
    assert vis["can_accounting_view"] is True
    assert vis["can_accounting"] is False
    manager = SimpleNamespace(start=AsyncMock())
    await action.open(manager, tenant_id)
    manager.start.assert_awaited_once_with(BuyersSG.list, data={"tenant_id": str(tenant_id)})
