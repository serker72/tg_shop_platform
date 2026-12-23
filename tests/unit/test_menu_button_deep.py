"""F2 (menu-button review fix-wave): «В меню» from DEEP stacks -> MainMenu + empty
dialog_data of every intent, plus the items/userbot registry cleanups (preview delete,
album timers, login context, draft media) with BadRequest idempotency and double cleanup.

userbot/adjustment/binance_ops have no dedicated dialog harness: the service layer is
faked (Env + AsyncMock / monkeypatched resolvers), the dialogs and navigation are real.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import DeleteMessage
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.logging.query import ActivityQueryRepository, Page
from app.modules.userbot.models import MAILING_STATUS_IDLE, SESSION_STATUS_ACTIVE
from app.modules.userbot.presentation.tg_master import userbot as ub
from app.shared_kernel.presentation.tg_master.wizard_nav import run_reset_cleanups
from tests.unit._master_bot_env import ACTOR, SUPER, Env, _tenant
from tests.unit.test_dialog_catalog import (
    FakeCatalog,
    _open_catalog,
    _placement,
    _product,
    _row,
    _snapshot,
)
from tests.unit.test_dialog_items import FakeItems, _open_items, _unit

pytestmark = pytest.mark.req("R-II.4")


def _contexts(env: Env) -> list[dict[str, Any]]:
    storage = env.client.dp.fsm.storage
    assert isinstance(storage, MemoryStorage)
    found: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if "dialog_data" in node and "state" in node:
                found.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    for record in storage.storage.values():
        walk(record.data)
    return found


async def _assert_reset(env: Env) -> None:
    assert "Магазины" in env.buttons()  # MainMenu
    assert "Часовой пояс" in env.buttons()
    assert all(not c["dialog_data"] for c in _contexts(env))


# --- (a) deep stacks ------------------------------------------------------------------------


async def test_deep_catalog_placement_bulk_prices_resets() -> None:
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    sc = _row(tenant.id, name_i18n={"ru": "Source"})
    fake.subcategories[sc.id] = sc
    placement = _placement(tenant.id, product.id, sc.id)
    fake.placements[placement.id] = placement
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press(".*ассово.*", regex=True)  # placement_bulk
    await env.press(".*Source.*", regex=True)  # toggle a placement into the bulk set
    await env.press(".*ены.*", regex=True)  # placement_bulk_prices_currency
    assert "🏠 В меню" in env.buttons()
    assert "📋 В список" not in env.buttons()  # currency step: only [Назад][В меню]
    await env.press("В меню")
    await _assert_reset(env)


async def test_deep_catalog_placement_bulk_one_price_resets() -> None:
    """The one-price step of the placement bulk prices (fix-wave III, task 2)."""
    tenant = _tenant("Shop", "shop-1")
    fake = FakeCatalog(tenant.id)
    product = _product(tenant.id, "Товар")
    fake.products[product.id] = product
    sc = _row(tenant.id, name_i18n={"ru": "Source"})
    fake.subcategories[sc.id] = sc
    placement = _placement(tenant.id, product.id, sc.id)
    fake.placements[placement.id] = placement
    env = Env(_snapshot(tenant), tenants=[tenant], catalog_service=fake)
    await _open_catalog(env, tenant)
    await env.press("Позиции")
    await env.press(".*Товар.*", regex=True)
    await env.press("Размещения")
    await env.press(".*ассово.*", regex=True)  # placement_bulk
    await env.press(".*Source.*", regex=True)  # toggle a placement into the bulk set
    await env.press(".*ены.*", regex=True)  # placement_bulk_prices_currency
    await env.press("USD")  # placement_bulk_prices
    assert "USD" in env.text()
    assert "🏠 В меню" in env.buttons()
    assert "📋 В список" not in env.buttons()  # price step: only [Назад][В меню]
    await env.press("В меню")
    await _assert_reset(env)


async def test_deep_logs_input_resets() -> None:
    repo = AsyncMock(spec=ActivityQueryRepository)
    repo.search.return_value = Page([], None, None, False, 0)
    options = AsyncMock()
    options.page.return_value = ([], False)
    env = Env(SUPER, activity_repository=repo, filter_options=options)
    await env.start()
    await env.press("Логи")
    await env.press("Фильтры")
    await env.press("Пользователи")
    await env.press("Telegram ID")  # LogsSG.input
    assert "🏠 В меню" in env.buttons()
    await env.press("В меню")
    await _assert_reset(env)


async def _patch_platform_menu(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.billing.presentation.tg_master import platform as plat

    async def menu_getter(dialog_manager: Any, **kwargs: Any) -> dict[str, Any]:
        return {"text": "Binance", "can_edit": True, "toggle": "Вкл/Выкл"}

    monkeypatch.setattr(plat, "menu_getter", menu_getter)
    monkeypatch.setattr(plat, "_allowed", lambda manager: True)


async def test_deep_adjustment_confirm_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.billing.presentation.tg_master import adjustments as adj

    tenant = _tenant("Shop", "shop")

    async def fake_service(manager: Any) -> Any:
        service = AsyncMock()
        service.list_tenants.return_value = [SimpleNamespace(id=tenant.id, name="Shop")]
        service.find_customer.return_value = SimpleNamespace(id=uuid4(), telegram_user_id=777)
        service.get_currency.return_value = "RUB"
        service.get_balance_amount.return_value = Decimal("5")
        return service

    monkeypatch.setattr(adj, "_service", fake_service)
    await _patch_platform_menu(monkeypatch)
    env = Env(SUPER, tenants=[tenant])
    await env.start()
    await env.press("Настройки")
    await env.press(".*Binance.*", regex=True)
    await env.press("Корректировка баланса")
    await env.press("Shop")
    await env.send("777")
    await env.press("Пополнить")
    await env.send("10")
    await env.send("причина")
    await env.press("Пропустить")  # AdjustmentSG.confirm
    assert "🏠 В меню" in env.buttons()
    await env.press("В меню")
    await _assert_reset(env)


async def test_deep_binance_ops_withdraw_confirm_resets(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.billing.presentation.tg_master import platform_ops as ops
    from app.modules.billing.providers.binance import COIN_NETWORKS

    coin = "USDT"
    row = SimpleNamespace(
        id=uuid4(), coin=coin, network=COIN_NETWORKS[coin], address="addr1", label="L"
    )

    async def fake_service(manager: Any) -> Any:
        service = AsyncMock()
        service.list_allowlist.return_value = [row]
        service.get_allowlist_entry.return_value = row
        return service

    monkeypatch.setattr(ops, "_service", fake_service)
    await _patch_platform_menu(monkeypatch)
    env = Env(SUPER)
    await env.start()
    await env.press("Операции")  # IA menu A (F20): top-level superuser section
    await env.press("Вывод")
    await env.press(f"{coin} {COIN_NETWORKS[coin]}")  # full name, allowlist-filtered
    await env.press(".*addr1.*", regex=True)
    await env.send("1")  # BinanceOpsSG.withdraw_confirm
    assert "🏠 В меню" in env.buttons()
    await env.press("В меню")
    await _assert_reset(env)


def _fake_userbot(monkeypatch: pytest.MonkeyPatch, tenant: Any) -> tuple[Any, Any]:
    sid, mid, pid = uuid4(), uuid4(), uuid4()
    session_row = SimpleNamespace(
        id=sid,
        phone_masked="+7999***67",
        status=SESSION_STATUS_ACTIVE,
        encrypted_session="x",
        proxy_id=pid,
        last_error=None,
    )
    mailing_row = SimpleNamespace(
        id=mid,
        session_id=sid,
        status=MAILING_STATUS_IDLE,
        frequency_minutes=60,
        interval_minutes=10,
        chat_ids=[-1001],
        next_run_at=datetime.now(UTC),
        last_error=None,
    )

    class FakeRepo:
        def __init__(self, session: Any) -> None:
            pass

        async def list_sessions(self, tenant_id: Any) -> list[Any]:
            return [session_row]

        async def get_session(self, session_id: Any, tenant_id: Any) -> Any:
            return session_row

        async def list_mailings(self, tenant_id: Any) -> list[Any]:
            return [mailing_row]

        async def get_mailing(self, mailing_id: Any, tenant_id: Any) -> Any:
            return mailing_row

        async def active_count(self, session_id: Any) -> int:
            return 0

    class FakeProxyRepo:
        def __init__(self, session: Any) -> None:
            pass

        async def get(self, proxy_id: Any) -> Any:
            return SimpleNamespace(url="socks5://x")

    session = AsyncMock()
    session.scalars.return_value = [SimpleNamespace(id=tenant.id, name="Shop", is_deleted=False)]
    redis = AsyncMock()
    redis.ttl.return_value = -2

    async def fake_resolve(manager: Any, kind: Any) -> Any:
        if kind is AsyncSession:
            return session
        return redis

    monkeypatch.setattr(ub, "resolve", fake_resolve)
    monkeypatch.setattr(ub, "UserbotRepository", FakeRepo)
    monkeypatch.setattr(ub, "ProxyRepository", FakeProxyRepo)
    return session, redis


async def _open_userbot_edit_schedule(env: Env) -> None:
    await env.start()
    await env.press("Группы")
    await env.press("Shop")
    await env.press(".*7999.*", regex=True)
    await env.press("Рассылки")
    await env.press(".*IDLE.*", regex=True)
    await env.press("Изменить частоту")  # UserbotSG.edit_schedule


async def test_deep_userbot_edit_schedule_resets_and_cleans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = _tenant("Shop", "shop")
    _session, redis = _fake_userbot(monkeypatch, tenant)
    bot = AsyncMock()
    env = Env(SUPER, tenants=[tenant], bot=bot)
    await _open_userbot_edit_schedule(env)
    ub._PREVIEWS[ACTOR] = [9200]
    ub._DRAFT_MEDIA[ACTOR] = "userbot/ref"
    assert "🏠 В меню" in env.buttons()
    await env.press("В меню")
    bot.delete_message.assert_awaited_with(ACTOR, 9200)  # cleanup_userbot_previews
    assert not ub._PREVIEWS.get(ACTOR)  # cleanup_userbot_previews popped the registry
    assert not ub._DRAFT_MEDIA.get(ACTOR)  # cleanup_userbot_draft_media
    # cleanup_userbot_login dropped the one-shot LOGIN key (not the draft-media key).
    assert any(c.args[0].startswith(ub._LOGIN_KEY_PREFIX) for c in redis.delete.await_args_list)
    await _assert_reset(env)


async def test_userbot_preview_already_deleted_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant = _tenant("Shop", "shop")
    _fake_userbot(monkeypatch, tenant)
    bot = AsyncMock()
    bot.delete_message.side_effect = TelegramBadRequest(
        method=DeleteMessage(chat_id=ACTOR, message_id=9201),
        message="Bad Request: message to delete not found",
    )
    env = Env(SUPER, tenants=[tenant], bot=bot)
    await _open_userbot_edit_schedule(env)
    ub._PREVIEWS[ACTOR] = [9201]
    await env.press("В меню")  # must not raise
    bot.delete_message.assert_awaited_with(ACTOR, 9201)
    await _assert_reset(env)
    assert not ub._PREVIEWS.get(ACTOR)
    deletes = bot.delete_message.await_count
    await env.send("/start")  # double cleanup: popped registry -> no second delete
    await _assert_reset(env)
    assert bot.delete_message.await_count == deletes


# --- (b) items registry cleanup -------------------------------------------------------------


def _items_env(tenant: Any, catalog: FakeCatalog, items: FakeItems, bot: Any) -> Env:
    from dataclasses import replace

    storage = SimpleNamespace(
        get=AsyncMock(return_value=b"img"), save=AsyncMock(), delete=AsyncMock()
    )
    snapshot = replace(
        _snapshot(tenant),
        role_permissions={
            **_snapshot(tenant).role_permissions,
            "stock.view": frozenset({"admin"}),
            "stock.manage": frozenset({"admin"}),
        },
    )
    return Env(
        snapshot,
        tenants=[tenant],
        catalog_service=catalog,
        items_service=items,
        storage=storage,
        bot=bot,
    )


async def test_items_menu_cleanup_previews_and_timers() -> None:
    from app.modules.catalog.presentation.tg_master import items as items_ui

    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    bot = AsyncMock()
    env = _items_env(tenant, catalog, items, bot)
    await _open_items(env, tenant, product)
    items_ui._PREVIEWS[ACTOR] = [9100]
    items_ui._ALBUMS[(ACTOR, "g1")] = {"parts": [("f1", "photo")]}
    assert "🏠 В меню" in env.buttons()
    await env.press("В меню")
    bot.delete_message.assert_awaited_with(ACTOR, 9100)
    assert not items_ui._PREVIEWS.get(ACTOR)
    assert (ACTOR, "g1") not in items_ui._ALBUMS  # the album buffer is dropped (F7 A)
    await _assert_reset(env)


async def test_items_preview_already_deleted_is_idempotent() -> None:
    from app.modules.catalog.presentation.tg_master import items as items_ui

    tenant = _tenant("Shop", "shop-1")
    catalog, items = FakeCatalog(tenant.id), FakeItems(tenant.id)
    product = _product(tenant.id, "Товар")
    catalog.products[product.id] = product
    unit = _unit(tenant.id, product.id)
    items.units[unit.id] = unit
    bot = AsyncMock()
    bot.delete_message.side_effect = TelegramBadRequest(
        method=DeleteMessage(chat_id=ACTOR, message_id=9101),
        message="Bad Request: message to delete not found",
    )
    env = _items_env(tenant, catalog, items, bot)
    await _open_items(env, tenant, product)
    items_ui._PREVIEWS[ACTOR] = [9101]
    await env.press("В меню")  # must not raise
    await _assert_reset(env)
    assert not items_ui._PREVIEWS.get(ACTOR)
    deletes = bot.delete_message.await_count
    await env.send("/start")  # double cleanup: popped registry -> no second delete
    await _assert_reset(env)
    assert bot.delete_message.await_count == deletes


# --- (c) bot_of: no "bot" in middleware_data / no bot at all --------------------------------


def _fake_manager(bot: Any, dialog_data: dict[str, Any] | None = None) -> SimpleNamespace:
    """Harness fake WITHOUT ``"bot"`` in middleware_data: ``bot_of`` must use ``manager.bot``
    (the real manager always carries ``middleware_data["bot"]``; the fallback is fakes-only)."""
    return SimpleNamespace(
        middleware_data={"event_chat": SimpleNamespace(id=ACTOR)},
        dialog_data={} if dialog_data is None else dialog_data,
        bot=bot,
    )


def _registries() -> tuple[dict[int, list[int]], ...]:
    from app.modules.catalog.presentation.tg_master import items as items_ui
    from app.modules.mailings.presentation.tg_master import mailings as ml

    return ub._PREVIEWS, items_ui._PREVIEWS, ml._PREVIEW_IDS


class _LogRecorder:
    """Stand-in for a module's structlog ``_log``: records (level, event, kwargs) deterministically
    (``capture_logs`` misses the loggers bound earlier in the session; ``caplog`` only sees the
    stdlib factory of the Docker test image - the host harness uses PrintLogger)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        def _record(event: str, **kwargs: Any) -> None:
            self.calls.append((level, event, kwargs))

        return _record


def _record_logs(monkeypatch: pytest.MonkeyPatch) -> dict[str, _LogRecorder]:
    """Route ``_log`` of items / mailings / userbot / wizard_nav into recorders."""
    from app.modules.catalog.presentation.tg_master import items as items_ui
    from app.modules.mailings.presentation.tg_master import mailings as ml
    from app.shared_kernel.presentation.tg_master import wizard_nav

    recorders = {name: _LogRecorder() for name in ("items", "mailings", "userbot", "wizard_nav")}
    monkeypatch.setattr(items_ui, "_log", recorders["items"])
    monkeypatch.setattr(ml, "_log", recorders["mailings"])
    monkeypatch.setattr(ub, "_log", recorders["userbot"])
    monkeypatch.setattr(wizard_nav, "_log", recorders["wizard_nav"])
    return recorders


def _logged(recorder: _LogRecorder, event: str) -> list[tuple[str, dict[str, Any]]]:
    """(level, kwargs) of every recorded call of the event."""
    return [(level, kwargs) for level, name, kwargs in recorder.calls if name == event]


async def test_reset_cleanups_delete_previews_via_manager_bot_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All three preview cleanups (items / mailings / userbot) reach the bot of a fake manager
    that has ``bot`` only as an attribute."""
    from app.modules.catalog.presentation.tg_master import items as items_ui
    from app.modules.mailings.presentation.tg_master import mailings as ml

    bot = AsyncMock()
    logs = _record_logs(monkeypatch)
    registries = _registries()
    try:
        ub._PREVIEWS[ACTOR] = [9300]
        items_ui._PREVIEWS[ACTOR] = [9301, 9302]
        ml._PREVIEW_IDS[ACTOR] = [9303]
        await run_reset_cleanups(_fake_manager(bot))
        assert not logs["wizard_nav"].calls  # no cleanup raised
        assert bot.delete_message.await_count == 4
        assert sorted(c.args for c in bot.delete_message.await_args_list) == [
            (ACTOR, 9300),
            (ACTOR, 9301),
            (ACTOR, 9302),
            (ACTOR, 9303),
        ]
        assert not ub._PREVIEWS.get(ACTOR)
        assert not items_ui._PREVIEWS.get(ACTOR)
        assert not ml._PREVIEW_IDS.get(ACTOR)
    finally:
        for registry in registries:
            registry.pop(ACTOR, None)


async def test_reset_cleanups_without_bot_keep_ids_and_warn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No bot in any source: items/mailings/userbot keep their ids (dialog_data + registries) and
    warn instead of raising or silently skipping."""
    from app.modules.catalog.presentation.tg_master import items as items_ui
    from app.modules.mailings.presentation.tg_master import mailings as ml

    registries = _registries()
    logs = _record_logs(monkeypatch)
    manager = _fake_manager(None, dialog_data={"preview_ids": [11, 12], "preview_message_id": 21})
    del manager.bot  # no attribute either: bot_of has no source at all, so no delete is possible
    try:
        ub._PREVIEWS[ACTOR] = [31]
        items_ui._PREVIEWS[ACTOR] = [11, 12]
        ml._PREVIEW_IDS[ACTOR] = [21, 22]
        await items_ui._delete_preview(manager)  # dialog_data path (back/cancel/upload)
        await run_reset_cleanups(manager)
        assert not logs["wizard_nav"].calls  # no cleanup raised
        assert _logged(logs["items"], "catalog_preview_delete_skipped_no_bot") == [
            ("warning", {"preview_ids": [11, 12]})
        ]
        assert _logged(logs["items"], "catalog_preview_cleanup_skipped_no_bot") == [
            ("warning", {"chat_id": ACTOR, "reason": "no_bot"})
        ]
        assert _logged(logs["mailings"], "mailing_preview_cleanup_skipped_no_bot") == [
            ("warning", {"chat_id": ACTOR})
        ]
        assert _logged(logs["userbot"], "userbot_preview_cleanup_skipped_no_bot") == [
            ("warning", {"chat_id": ACTOR, "preview_ids": [31]})
        ]
        assert not _logged(logs["userbot"], "userbot_preview_delete_skipped_no_bot")  # event gone
        assert not _logged(logs["mailings"], "mailing_preview_delete_skipped_no_bot")  # not touched
        assert manager.dialog_data["preview_ids"] == [11, 12]  # kept for a retry
        assert items_ui._PREVIEWS[ACTOR] == [11, 12]
        assert ml._PREVIEW_IDS[ACTOR] == [21, 22]
        assert ub._PREVIEWS[ACTOR] == [31]  # guard before the pop: kept for a retry
    finally:
        for registry in registries:
            registry.pop(ACTOR, None)


async def test_userbot_cleanup_without_bot_warns_once_and_keeps_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """userbot: ONE warning with chat_id + preview_ids, the registry intact; an empty registry
    is silent (nothing to retry)."""
    logs = _record_logs(monkeypatch)
    manager = _fake_manager(None, dialog_data={})
    del manager.bot
    ub._PREVIEWS[ACTOR] = [41, 42]
    try:
        await ub.cleanup_userbot_previews(manager)
        await ub.cleanup_userbot_previews(manager)  # second /start: still kept, warned again
        assert _logged(logs["userbot"], "userbot_preview_cleanup_skipped_no_bot") == [
            ("warning", {"chat_id": ACTOR, "preview_ids": [41, 42]}),
            ("warning", {"chat_id": ACTOR, "preview_ids": [41, 42]}),
        ]
        assert ub._PREVIEWS[ACTOR] == [41, 42]
        ub._PREVIEWS.pop(ACTOR)
        logs["userbot"].calls.clear()
        await ub.cleanup_userbot_previews(manager)
        assert not logs["userbot"].calls  # empty registry: no warning
        assert ACTOR not in ub._PREVIEWS
    finally:
        ub._PREVIEWS.pop(ACTOR, None)


async def test_mailings_delete_preview_without_bot_keeps_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.mailings.presentation.tg_master import mailings as ml

    logs = _record_logs(monkeypatch)
    manager = _fake_manager(None, dialog_data={"preview_message_id": 21})
    del manager.bot
    ml._PREVIEW_IDS[ACTOR] = [21, 22]
    try:
        await ml._delete_preview(manager)
        assert _logged(logs["mailings"], "mailing_preview_delete_skipped_no_bot") == [
            ("warning", {"message_id": 21})
        ]
        assert manager.dialog_data["preview_message_id"] == 21  # not popped: retry later
        assert ml._PREVIEW_IDS[ACTOR] == [21, 22]
    finally:
        ml._PREVIEW_IDS.pop(ACTOR, None)


async def test_items_delete_preview_without_chat_keeps_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.modules.catalog.presentation.tg_master import items as items_ui

    logs = _record_logs(monkeypatch)
    manager = _fake_manager(AsyncMock(), dialog_data={"preview_ids": [13]})
    manager.middleware_data = {}  # no event_chat either
    await items_ui._delete_preview(manager)
    assert _logged(logs["items"], "catalog_preview_delete_skipped_no_chat") == [
        ("warning", {"preview_ids": [13]})
    ]
    assert manager.dialog_data["preview_ids"] == [13]  # kept for a retry
