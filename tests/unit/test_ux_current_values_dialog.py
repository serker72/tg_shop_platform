"""Unit tests for unloaded headers and current-values windows (task-01e, stage A)."""

from __future__ import annotations

from typing import Any

import pytest

from app.modules.iam.presentation.tg_master import TenantsSG, tenants_dialog
from app.modules.system.presentation.tg_master import SettingsSG, settings_dialog
from tests.unit._master_bot_env import SUPER, Env, _tenant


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


def test_current_values_states_and_button_ids_contract() -> None:
    """Contract check: SettingsSG/TenantsSG current_values states and exact trigger IDs."""
    assert SettingsSG.current_values is not None
    assert TenantsSG.current_values is not None

    s_main_widgets = _widget_map(_window_by_state(settings_dialog(), SettingsSG.main))
    assert "s_cur" in s_main_widgets

    t_dialog = tenants_dialog()
    t_card_widgets = _widget_map(_window_by_state(t_dialog, TenantsSG.card))
    assert "t_cur_values" in t_card_widgets

    t_settings_widgets = _widget_map(_window_by_state(t_dialog, TenantsSG.settings))
    assert "t_set_cur" in t_settings_widgets


@pytest.mark.asyncio
async def test_settings_main_unloaded_and_current_values_roundtrip() -> None:
    env = Env(SUPER)
    env.system_settings.is_maintenance_mode = True
    env.system_settings.global_requires_moderation = True
    env.system_settings.iam_cache_ttl_seconds = 12345
    env.system_settings.user_activity_retention_months = 11
    env.system_settings.audit_logs_retention_months = 22
    env.system_settings.file_logs_retention_days = 333

    await env.start()
    await env.press("Настройки")

    main_text = env.text()
    assert "Системные настройки" in main_text
    assert "Технические работы:" not in main_text
    assert "Глобальная модерация:" not in main_text
    assert "12345" not in main_text
    assert "11" not in main_text
    assert "22" not in main_text
    assert "333" not in main_text
    assert "📋 Текущие значения" in env.buttons()

    await env.press("📋 Текущие значения")
    cur_text = env.text()
    assert "Технические работы: включены" in cur_text
    assert "Глобальная модерация: включена" in cur_text
    assert "12345" in cur_text
    assert "11" in cur_text
    assert "22" in cur_text
    assert "333" in cur_text
    assert "⬅️ Назад" in env.buttons()
    assert "🏠 В меню" in env.buttons()

    await env.press("⬅️ Назад")
    back_text = env.text()
    assert "Системные настройки" in back_text
    assert "12345" not in back_text
    assert "📋 Текущие значения" in env.buttons()


@pytest.mark.asyncio
async def test_tenant_card_unloaded_and_current_values_roundtrip() -> None:
    tenant = _tenant("Shop", "shop")
    tenant.timezone = "Europe/Moscow"
    tenant.requires_moderation = True
    env = Env(SUPER, [tenant])

    await env.start()
    await env.press("Магазины")
    await env.press("Shop (shop)")

    card_text = env.text()
    assert "Shop" in card_text
    assert "shop" in card_text
    assert "Статус:" in card_text
    assert "Часовой пояс:" not in card_text
    assert "Europe/Moscow" not in card_text
    assert "Язык по умолчанию:" not in card_text
    assert "Валюта:" not in card_text
    assert "Магазин открыт:" not in card_text
    assert "Покупки включены:" not in card_text
    assert "💬 Чат поддержки:" not in card_text
    assert "📋 Текущие значения" in env.buttons()

    await env.press("📋 Текущие значения")
    cur_text = env.text()
    assert "Часовой пояс:" in cur_text
    assert "Europe/Moscow" in cur_text
    assert "Модерация:" in cur_text
    assert "Язык по умолчанию:" in cur_text
    assert "Валюта:" in cur_text
    assert "Магазин открыт:" in cur_text
    assert "Покупки включены:" in cur_text
    assert "💬 Чат поддержки:" in cur_text
    assert "⬅️ Назад" in env.buttons()
    assert "🏠 В меню" in env.buttons()

    await env.press("⬅️ Назад")
    returned_text = env.text()
    assert "Shop" in returned_text
    assert "Europe/Moscow" not in returned_text
    assert "📢 Рассылки" in env.buttons()
    assert "📋 Текущие значения" in env.buttons()


@pytest.mark.asyncio
async def test_tenant_settings_unloaded_and_current_values_roundtrip() -> None:
    tenant = _tenant("Shop", "shop")
    tenant.timezone = "Europe/Moscow"
    tenant.requires_moderation = True
    env = Env(SUPER, [tenant])

    await env.start()
    await env.press("Магазины")
    await env.press("Shop (shop)")
    await env.press("⚙️ Управление")
    await env.press("⚙️ Настройки")

    settings_text = env.text()
    assert "Настройки магазина" in settings_text
    assert "Модерация:" not in settings_text
    assert "Язык по умолчанию:" not in settings_text
    assert "Валюта:" not in settings_text
    assert "Часовой пояс:" not in settings_text
    assert "Europe/Moscow" not in settings_text
    assert "📋 Текущие значения" in env.buttons()

    await env.press("📋 Текущие значения")
    cur_text = env.text()
    assert "Часовой пояс:" in cur_text
    assert "Europe/Moscow" in cur_text
    assert "Модерация:" in cur_text
    assert "Язык по умолчанию:" in cur_text
    assert "Валюта:" in cur_text
    assert "Магазин открыт:" in cur_text
    assert "Покупки включены:" in cur_text
    assert "💬 Чат поддержки:" in cur_text
    assert "⬅️ Назад" in env.buttons()
    assert "🏠 В меню" in env.buttons()

    await env.press("⬅️ Назад")
    returned_text = env.text()
    assert "Настройки магазина" in returned_text
    assert "Europe/Moscow" not in returned_text
    assert "🌐 Язык" in env.buttons()
    assert "💱 Валюта" in env.buttons()
    assert "📋 Текущие значения" in env.buttons()


@pytest.mark.asyncio
async def test_settings_not_found_includes_btn_current_values() -> None:
    from unittest.mock import AsyncMock, patch

    from app.modules.iam.presentation.tg_master import tenants as tenants_ui

    manager = AsyncMock()
    manager.dialog_data = {}
    with patch.object(tenants_ui, "_current", AsyncMock(return_value=None)):
        result = await tenants_ui.settings_getter(manager)
    assert result["btn_current_values"] == ""
    assert result["can_show_cur"] is False


@pytest.mark.asyncio
async def test_current_values_hides_settings_fields_without_permission_and_when_deleted() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch
    from uuid import uuid4

    from app.modules.iam.permissions import TENANTS_VIEW_ALL
    from app.modules.iam.presentation.tg_master import tenants as tenants_ui
    from app.modules.iam.snapshot import PermissionSnapshot

    tenant = _tenant("Shop", "shop")
    tenant.timezone = "Europe/Moscow"
    tenant.requires_moderation = True
    settings = SimpleNamespace(
        is_store_open=True,
        is_buy_enabled=True,
        is_refill_enabled=False,
        is_referral_enabled=False,
        is_captcha_enabled=False,
        is_notifications_enabled=True,
        default_language_code="ru",
        currency="USD",
        support_chat_id=None,
        news_chat_id=None,
    )
    viewer = PermissionSnapshot(
        user_id=uuid4(),
        role_permissions={TENANTS_VIEW_ALL: frozenset({"viewer"})},
        tenants=frozenset({tenant.id}),
    )
    env = Env(viewer, [tenant])
    env.system_settings.global_requires_moderation = True
    manager = AsyncMock()
    manager.dialog_data = {"cv_back": "settings"}
    with (
        patch.object(tenants_ui, "_current", AsyncMock(return_value=(tenant, settings))),
        patch.object(tenants_ui, "snapshot_of", return_value=viewer),
        patch.object(tenants_ui, "resolve", AsyncMock()) as mock_resolve,
    ):
        result = await tenants_ui.current_values_getter(manager)
    mock_resolve.assert_not_awaited()
    assert "Часовой пояс:" not in result["text"]
    assert "Europe/Moscow" not in result["text"]
    assert "Модерация:" not in result["text"]
    assert "Валюта:" not in result["text"]
    assert "принудительно включена глобально" not in result["text"]
    assert "Язык по умолчанию: ru" in result["text"]

    # Back without SHOP_SETTINGS falls back to TenantsSG.card
    with (
        patch.object(tenants_ui, "_current", AsyncMock(return_value=(tenant, settings))),
        patch.object(tenants_ui, "snapshot_of", return_value=viewer),
    ):
        await tenants_ui.on_current_values_back(AsyncMock(), AsyncMock(), manager)
    manager.switch_to.assert_awaited_once_with(TenantsSG.card)

    # Deleted tenant even for SUPER hides settings fields and does not resolve SystemSettingsService
    tenant_del = _tenant("Del", "del", deleted=True)
    tenant_del.timezone = "Europe/Moscow"
    tenant_del.requires_moderation = True
    manager_del = AsyncMock()
    manager_del.dialog_data = {"cv_back": "settings"}
    with (
        patch.object(tenants_ui, "_current", AsyncMock(return_value=(tenant_del, settings))),
        patch.object(tenants_ui, "snapshot_of", return_value=env.snapshot),
        patch.object(tenants_ui, "resolve", AsyncMock()) as mock_resolve_del,
    ):
        result_del = await tenants_ui.current_values_getter(manager_del)
    mock_resolve_del.assert_not_awaited()
    assert "Часовой пояс:" not in result_del["text"]
    assert "Модерация:" not in result_del["text"]
    assert "Валюта:" not in result_del["text"]


@pytest.mark.asyncio
async def test_current_values_timezone_none_defaults_to_utc_and_escapes_html() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, patch

    from app.modules.iam.presentation.tg_master import tenants as tenants_ui

    tenant = _tenant("Shop", "shop")
    tenant.timezone = None
    tenant.requires_moderation = False
    settings = SimpleNamespace(
        is_store_open=True,
        is_buy_enabled=True,
        is_refill_enabled=False,
        is_referral_enabled=False,
        is_captcha_enabled=False,
        is_notifications_enabled=True,
        default_language_code="<en&ru>",
        currency="USD",
        support_chat_id=None,
        news_chat_id=None,
    )
    sys_service = AsyncMock()
    sys_service.get = AsyncMock(return_value=SimpleNamespace(global_requires_moderation=False))
    manager = AsyncMock()
    manager.dialog_data = {}
    with (
        patch.object(tenants_ui, "_current", AsyncMock(return_value=(tenant, settings))),
        patch.object(tenants_ui, "snapshot_of", return_value=SUPER),
        patch.object(tenants_ui, "resolve", AsyncMock(return_value=sys_service)),
    ):
        result = await tenants_ui.current_values_getter(manager)
    assert "Часовой пояс: UTC" in result["text"]
    assert "&lt;en&amp;ru&gt;" in result["text"]
    assert "<en&ru>" not in result["text"]
