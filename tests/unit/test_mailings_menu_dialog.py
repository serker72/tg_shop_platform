"""Unit tests for the hierarchical mailings menu and button relocation (task-01e, stage A)."""

from __future__ import annotations

import inspect
from collections.abc import Iterable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.modules.iam.presentation.tg_master import TenantsSG, tenants_dialog
from app.modules.iam.snapshot import PermissionSnapshot
from app.modules.mailings.models import (
    MAILING_STATUS_COMPLETED,
    MAILING_STATUS_DRAFT,
    MAILING_STATUS_FAILED,
    MAILING_STATUS_QUEUED,
    MAILING_STATUS_RUNNING,
)
from app.modules.mailings.presentation.tg_master import (
    MailingButtonsSG,
    MailingsSG,
    mailings_dialog,
)
from app.modules.mailings.repository import MailingRepository
from app.modules.mailings.service import MailingService
from app.shared_kernel.domain.exceptions import EntityNotFoundError, PermissionDeniedError
from tests.unit._master_bot_env import Env, _tenant

DRAFT_STATUSES = (MAILING_STATUS_DRAFT,)
HISTORY_STATUSES = (
    MAILING_STATUS_QUEUED,
    MAILING_STATUS_RUNNING,
    MAILING_STATUS_COMPLETED,
    MAILING_STATUS_FAILED,
)


def _snapshot(
    tenant: SimpleNamespace, *, mailings: bool = True, bots: bool = False
) -> PermissionSnapshot:
    perms: dict[str, frozenset[str]] = {}
    if mailings:
        perms["mailings.manage"] = frozenset({"moderator"})
    if bots:
        perms["bots.manage"] = frozenset({"moderator"})
    return PermissionSnapshot(
        user_id=uuid4(), role_permissions=perms, tenants=frozenset({tenant.id})
    )


def _button(
    label: str = "Shop", button_type: str = "link", target: str = "https://shop.example"
) -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), label=label, button_type=button_type, target_value=target)


def _bot_row(name: str = "Sender", username: str = "sender_bot") -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), name=name, username=username, telegram_bot_id=123)


def _mailing(tenant_id: UUID, status: str, *, text: str, hour: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid4(),
        tenant_id=tenant_id,
        bot_id=uuid4(),
        status=status,
        text=text,
        media_type="text",
        media_ref=None,
        buttons_snapshot=[],
        total_recipients=5,
        sent_count=4 if status == MAILING_STATUS_COMPLETED else 0,
        blocked_count=0,
        failed_count=1 if status == MAILING_STATUS_FAILED else 0,
        created_at=datetime(2026, 12, 12, hour, 0, tzinfo=UTC),
        started_at=None,
        completed_at=None,
        last_error=None,
    )


def _collect_widgets(widget: Any) -> list[Any]:
    found: list[Any] = [widget]
    for child in getattr(widget, "buttons", ()) or ():
        found.extend(_collect_widgets(child))
    return found


def _window_by_state(dialog: Any, state: Any) -> Any:
    return next(w for w in dialog.windows.values() if w.state == state)


def _widget_map(window: Any) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for widget in _collect_widgets(window.keyboard):
        wid = getattr(widget, "widget_id", None)
        if wid:
            result[wid] = widget
    return result


def _service(
    tenant_id: UUID,
    *,
    buttons: Iterable[SimpleNamespace] = (),
    bots: Iterable[SimpleNamespace] = (),
    mailings: Iterable[SimpleNamespace] = (),
    deny_list: bool = False,
) -> tuple[AsyncMock, list[tuple[Any, ...]]]:
    service = AsyncMock()
    service.count_invalid_buttons = AsyncMock(return_value=0)
    buttons_list = list(buttons)
    mailings_list = list(mailings)
    recorded_statuses: list[tuple[Any, ...]] = []

    def check(tid: UUID) -> None:
        if tid != tenant_id:
            raise EntityNotFoundError("Tenant not found", code="tenant_not_found")

    async def list_buttons(actor: int, tid: UUID) -> list[Any]:
        check(tid)
        return list(buttons_list)

    async def list_mailings(
        actor: int,
        tid: UUID,
        *,
        limit: int,
        offset: int,
        statuses: tuple[str, ...] | list[str] | None = None,
    ) -> tuple[list[Any], int]:
        check(tid)
        if deny_list:
            raise PermissionDeniedError("Forbidden", code="forbidden")
        recorded_statuses.append(tuple(statuses) if statuses is not None else ())
        filtered = (
            [m for m in mailings_list if m.status in statuses]
            if statuses is not None
            else list(mailings_list)
        )
        return filtered[offset : offset + limit], len(filtered)

    async def get_mailing(actor: int, mid: UUID) -> SimpleNamespace:
        for mailing in mailings_list:
            if mailing.id == mid and mailing.tenant_id == tenant_id:
                return mailing
        raise EntityNotFoundError("Mailing not found", code="mailing_not_found")

    async def list_bots(actor: int, tid: UUID) -> list[Any]:
        check(tid)
        return list(bots)

    async def create_mailing(actor: int, tid: UUID, **kw: Any) -> SimpleNamespace:
        check(tid)
        mailing = _mailing(tid, MAILING_STATUS_DRAFT, text=kw["text"], hour=20)
        mailings_list.append(mailing)
        return mailing

    async def launch(actor: int, mid: UUID) -> SimpleNamespace:
        mailing = await get_mailing(actor, mid)
        mailing.status = MAILING_STATUS_QUEUED
        return mailing

    service.list_buttons.side_effect = list_buttons
    service.list_mailings.side_effect = list_mailings
    service.get_mailing.side_effect = get_mailing
    service.list_bots.side_effect = list_bots
    service.create_mailing.side_effect = create_mailing
    service.launch.side_effect = launch
    return service, recorded_statuses


def _all_status_mailings(tenant_id: UUID) -> list[SimpleNamespace]:
    return [
        _mailing(tenant_id, MAILING_STATUS_DRAFT, text="Draft tpl", hour=10),
        _mailing(tenant_id, MAILING_STATUS_QUEUED, text="Queued msg", hour=11),
        _mailing(tenant_id, MAILING_STATUS_RUNNING, text="Running msg", hour=12),
        _mailing(tenant_id, MAILING_STATUS_COMPLETED, text="Done msg", hour=13),
        _mailing(tenant_id, MAILING_STATUS_FAILED, text="Failed msg", hour=14),
    ]


async def _open_shop_card(env: Env, name: str = "Shop (shop)") -> None:
    await env.start()
    await env.press("Магазины")
    await env.press(name)


def test_mailings_menu_and_send_menu_states_and_widget_ids() -> None:
    """Contract check: relocated card button, menu/send_menu states and exact widget IDs."""
    card_widgets = _widget_map(_window_by_state(tenants_dialog(), TenantsSG.card))
    assert "t_mailing_buttons" not in card_widgets
    assert "t_mailings" in card_widgets
    assert "t_cur_values" in card_widgets

    assert MailingsSG.menu is not None
    assert MailingsSG.send_menu is not None

    dialog = mailings_dialog()
    menu_widgets = _widget_map(_window_by_state(dialog, MailingsSG.menu))
    assert {"ml_m_buttons", "ml_m_templates", "ml_m_history", "ml_m_send"} <= set(menu_widgets)
    assert menu_widgets["ml_m_send"].condition is not None
    assert menu_widgets["ml_m_buttons"].condition is not None
    assert menu_widgets["ml_m_templates"].condition is not None
    assert menu_widgets["ml_m_history"].condition is not None

    send_widgets = _widget_map(_window_by_state(dialog, MailingsSG.send_menu))
    assert {"ml_s_tpl", "ml_s_new"} <= set(send_widgets)

    # list_mailings / repository filter signatures accept statuses
    assert "statuses" in inspect.signature(MailingService.list_mailings).parameters
    assert "statuses" in inspect.signature(MailingRepository.page_for_tenant).parameters
    assert "statuses" in inspect.signature(MailingRepository.count_for_tenant).parameters


@pytest.mark.asyncio
async def test_shop_card_has_mailings_without_buttons_and_opens_menu() -> None:
    tenant = _tenant("Shop", "shop")
    service, _ = _service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open_shop_card(env)

    card_buttons = env.buttons()
    assert "🔘 Кнопки" not in card_buttons
    assert "📢 Рассылки" in card_buttons

    await env.press("📢 Рассылки")
    menu_buttons = env.buttons()
    assert "🔘 Кнопки" in menu_buttons
    assert "📄 Шаблоны" in menu_buttons
    assert "📜 История" in menu_buttons
    assert "📤 Отправить" in menu_buttons
    assert "⬅️ Назад" in menu_buttons
    assert "🏠 В меню" in menu_buttons


@pytest.mark.asyncio
async def test_mailings_menu_buttons_opens_buttons_list_and_returns_to_menu() -> None:
    tenant = _tenant("Shop", "shop")
    service, _ = _service(tenant.id, buttons=[_button("Каталог", "link", "https://ex.test")])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open_shop_card(env)
    await env.press("📢 Рассылки")

    await env.press("🔘 Кнопки")
    service.list_buttons.assert_awaited()
    assert "Каталог · 🔗 Ссылка" in env.buttons()
    assert MailingButtonsSG.list is not None

    await env.press("⬅️ Назад")
    menu_buttons = env.buttons()
    assert "📄 Шаблоны" in menu_buttons
    assert "📜 История" in menu_buttons
    assert "📤 Отправить" in menu_buttons


@pytest.mark.asyncio
async def test_mailings_menu_templates_filters_draft_only() -> None:
    tenant = _tenant("Shop", "shop")
    service, recorded = _service(tenant.id, mailings=_all_status_mailings(tenant.id))
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open_shop_card(env)
    await env.press("📢 Рассылки")

    await env.press("📄 Шаблоны")
    assert recorded, "list_mailings must be called when opening Templates"
    assert recorded[-1] == DRAFT_STATUSES
    rendered = " | ".join(env.buttons())
    assert "10:00" in rendered
    assert "11:00" not in rendered
    assert "12:00" not in rendered
    assert "13:00" not in rendered
    assert "14:00" not in rendered


@pytest.mark.asyncio
async def test_mailings_menu_history_filters_non_draft_statuses() -> None:
    tenant = _tenant("Shop", "shop")
    service, recorded = _service(tenant.id, mailings=_all_status_mailings(tenant.id))
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open_shop_card(env)
    await env.press("📢 Рассылки")

    await env.press("📜 История")
    assert recorded, "list_mailings must be called when opening History"
    assert set(recorded[-1]) == set(HISTORY_STATUSES)
    assert MAILING_STATUS_DRAFT not in recorded[-1]
    rendered = " | ".join(env.buttons())
    assert "10:00" not in rendered
    assert "11:00" in rendered
    assert "12:00" in rendered
    assert "13:00" in rendered
    assert "14:00" in rendered


@pytest.mark.asyncio
async def test_mailings_send_menu_and_cancel_paths_do_not_launch() -> None:
    tenant = _tenant("Shop", "shop")
    service, recorded = _service(
        tenant.id,
        buttons=[_button()],
        bots=[_bot_row()],
        mailings=_all_status_mailings(tenant.id),
    )
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9001)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open_shop_card(env)
    await env.press("📢 Рассылки")

    await env.press("📤 Отправить")
    send_buttons = env.buttons()
    assert "📄 Из шаблона" in send_buttons
    assert "✏️ Новый текст" in send_buttons
    assert "⬅️ Назад" in send_buttons
    assert "🏠 В меню" in send_buttons

    # Cancel on template selection step
    await env.press("📄 Из шаблона")
    assert recorded and recorded[-1] == DRAFT_STATUSES
    await env.press("⬅️ Назад")
    assert "📄 Из шаблона" in env.buttons()
    service.launch.assert_not_awaited()

    # Cancel on create_text step
    await env.press("✏️ Новый текст")
    await env.press("⬅️ Назад")
    service.launch.assert_not_awaited()

    # Cancel on preview step
    await env.press("✏️ Новый текст")
    await env.send("Тестовая рассылка")
    await env.press("Без медиа")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    assert "🚀 Запустить" in env.buttons()
    await env.press("⬅️ Назад")
    service.launch.assert_not_awaited()


@pytest.mark.asyncio
async def test_mailings_menu_hides_send_without_can_mutate() -> None:
    tenant = _tenant("Shop", "shop")
    service, _ = _service(tenant.id, deny_list=True)
    env = Env(_snapshot(tenant, mailings=False, bots=True), [tenant], mailing_service=service)
    await _open_shop_card(env)
    assert "📢 Рассылки" not in env.buttons()

    # Even if a user enters MailingsSG.menu while can_mutate is False, Send button is hidden.
    menu_widgets = _widget_map(_window_by_state(mailings_dialog(), MailingsSG.menu))
    send_btn = menu_widgets["ml_m_send"]
    assert send_btn.condition is not None

    env_ro = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open_shop_card(env_ro)
    await env_ro.press("📢 Рассылки")
    assert "📤 Отправить" not in env_ro.buttons()
    assert "🔘 Кнопки" not in env_ro.buttons()
    assert "📄 Шаблоны" not in env_ro.buttons()
    assert "📜 История" not in env_ro.buttons()


@pytest.mark.asyncio
async def test_mailings_menu_preserves_notice_on_domain_error() -> None:
    from unittest.mock import patch

    from app.modules.mailings.presentation.tg_master import mailings as ml_ui
    from app.shared_kernel.presentation.tg_master.common import NOTICE_KEY, set_notice

    tenant = _tenant("Shop", "shop")
    service, _ = _service(tenant.id, deny_list=True)
    manager = AsyncMock()
    manager.start_data = {"tenant_id": str(tenant.id)}
    manager.dialog_data = {}
    manager.middleware_data = {}
    set_notice(manager, "Сохранённый notice")
    with (
        patch.object(ml_ui, "_service", AsyncMock(return_value=service)),
        patch.object(ml_ui, "actor_id", return_value=1),
    ):
        result = await ml_ui.menu_getter(manager)
    assert "Сохранённый notice" in result["text"]
    assert NOTICE_KEY not in manager.dialog_data
    assert result["can_mutate"] is False
    assert result["can_open"] is False


@pytest.mark.asyncio
async def test_open_buttons_invalid_tenant_id_answers_alert() -> None:
    from unittest.mock import patch

    from app.modules.mailings.presentation.tg_master import mailings as ml_ui

    manager = AsyncMock()
    manager.start_data = {"tenant_id": "not-a-uuid"}
    manager.dialog_data = {}
    alert = AsyncMock()
    with patch.object(ml_ui, "answer_alert", alert):
        await ml_ui.open_buttons(AsyncMock(), AsyncMock(), manager)
    alert.assert_awaited_once()
    manager.start.assert_not_awaited()


@pytest.mark.asyncio
async def test_mailings_add_hidden_in_history_and_send_template() -> None:
    tenant = _tenant("Shop", "shop")
    service, _ = _service(tenant.id, mailings=_all_status_mailings(tenant.id))
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open_shop_card(env)
    await env.press("📢 Рассылки")

    await env.press("📄 Шаблоны")
    assert "➕ Новая рассылка" in env.buttons()
    await env.press("⬅️ Назад")

    await env.press("📜 История")
    assert "➕ Новая рассылка" not in env.buttons()
    await env.press("⬅️ Назад")

    await env.press("📤 Отправить")
    await env.press("📄 Из шаблона")
    assert "➕ Новая рассылка" not in env.buttons()


@pytest.mark.asyncio
async def test_launch_sets_history_mode_and_clears_create_from() -> None:
    from unittest.mock import patch

    from app.modules.mailings.presentation.tg_master import mailings as ml_ui

    tenant = _tenant("Shop", "shop")
    draft = _mailing(tenant.id, MAILING_STATUS_DRAFT, text="Draft", hour=10)
    service, _ = _service(tenant.id, mailings=[draft])

    # launch_saved
    m_saved = AsyncMock()
    m_saved.start_data = {"tenant_id": str(tenant.id)}
    m_saved.dialog_data = {"mailing_id": draft.id.hex, "create_from": "send_menu", "page": 3}
    with (
        patch.object(ml_ui, "_service", AsyncMock(return_value=service)),
        patch.object(ml_ui, "actor_id", return_value=1),
        patch.object(ml_ui, "notice_and_alert", AsyncMock()),
    ):
        await ml_ui.launch_saved(AsyncMock(), AsyncMock(), m_saved)
    assert m_saved.dialog_data["list_mode"] == "history"
    assert m_saved.dialog_data["page"] == 0
    assert "create_from" not in m_saved.dialog_data
    m_saved.switch_to.assert_awaited_once_with(MailingsSG.list)

    # launch_draft
    draft2 = _mailing(tenant.id, MAILING_STATUS_DRAFT, text="Draft 2", hour=11)
    service2, _ = _service(tenant.id, mailings=[draft2])
    m_draft = AsyncMock()
    m_draft.start_data = {"tenant_id": str(tenant.id)}
    m_draft.dialog_data = {
        "draft_mailing_id": draft2.id.hex,
        "edit_mailing": True,
        "create_from": "send_menu",
        "page": 2,
    }
    with (
        patch.object(ml_ui, "_service", AsyncMock(return_value=service2)),
        patch.object(ml_ui, "actor_id", return_value=1),
        patch.object(ml_ui, "_delete_preview", AsyncMock()),
        patch.object(ml_ui, "notice_and_alert", AsyncMock()),
    ):
        await ml_ui.launch_draft(AsyncMock(), AsyncMock(), m_draft)
    assert m_draft.dialog_data["list_mode"] == "history"
    assert m_draft.dialog_data["page"] == 0
    assert "create_from" not in m_draft.dialog_data
    m_draft.switch_to.assert_awaited_once_with(MailingsSG.list)


@pytest.mark.asyncio
async def test_enter_create_and_edit_saved_clear_stale_create_from() -> None:
    from unittest.mock import patch

    from app.modules.mailings.presentation.tg_master import mailings as ml_ui

    tenant = _tenant("Shop", "shop")
    draft = _mailing(tenant.id, MAILING_STATUS_DRAFT, text="Draft", hour=10)
    service, _ = _service(tenant.id, mailings=[draft])

    # enter_create
    m_create = AsyncMock()
    m_create.dialog_data = {"create_from": "send_menu"}
    await ml_ui.enter_create(AsyncMock(), AsyncMock(), m_create)
    assert "create_from" not in m_create.dialog_data
    m_create.switch_to.assert_awaited_once_with(MailingsSG.create_text)

    # edit_saved
    m_edit = AsyncMock()
    m_edit.start_data = {"tenant_id": str(tenant.id)}
    m_edit.dialog_data = {"mailing_id": draft.id.hex, "create_from": "send_menu"}
    with (
        patch.object(ml_ui, "_service", AsyncMock(return_value=service)),
        patch.object(ml_ui, "actor_id", return_value=1),
        patch.object(ml_ui, "_seed_media", AsyncMock()),
    ):
        await ml_ui.edit_saved(AsyncMock(), AsyncMock(), m_edit)
    assert "create_from" not in m_edit.dialog_data
    m_edit.switch_to.assert_awaited_once_with(MailingsSG.create_text)
