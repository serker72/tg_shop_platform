"""Unified wizard navigation row (task 05): «В список»/«В меню» cleanup, edit rows,
first-step «Назад» semantics and the /start preview-reset gap.

Reuses the fakes and driving helpers of the existing dialog test modules; draft cleanup
is asserted against the stored dialog_data (like the proxy secret tests) and against the
process-global media/preview registries of the mailings dialog. TextInput widget_data is
NOT the wizard draft and is intentionally out of the cleanup matrix.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import DeleteMessage

from app.modules.bot_manager.models import PROXY_STATUS_ACTIVE
from app.modules.bot_manager.proxy_service import ProxySummary, ProxyVersion
from app.modules.iam.permissions import ACCOUNTING_MANAGE
from app.modules.mailings.presentation.tg_master import mailings as ui
from tests.unit._master_bot_env import ACTOR, SUPER, Env, _tenant, _user
from tests.unit.test_dialog_bots import _service as _bots_service
from tests.unit.test_dialog_mailings import (
    _bot_row,
    _button,
    _mailing,
    _MediaBot,
    _reach_preview,
    _send_photo,
    _snapshot,
)
from tests.unit.test_dialog_mailings import (
    _open as _open_shop,
)
from tests.unit.test_dialog_mailings import (
    _service as _mail_service,
)
from tests.unit.test_dialog_proxies import _MOMENT
from tests.unit.test_dialog_proxies import _open as _open_proxies
from tests.unit.test_dialogs_rbac import ROLES_ADMIN, STAFF, _global_override, _overrides, _row

pytestmark = pytest.mark.req("R-II.4")

_NAV_ROW = ["⬅️ Назад", "📋 В список", "🏠 В меню"]
_FIRST_STEP_ROW = ["⬅️ Назад", "🏠 В меню"]


def _contexts(env: Env) -> list[dict[str, Any]]:
    """Stored aiogram-dialog contexts (raw FSM data dicts)."""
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


def _dd(env: Env, group: str) -> dict[str, Any]:
    """dialog_data of the single stored context of the dialog state group."""
    matches: list[dict[str, Any]] = [
        c["dialog_data"] for c in _contexts(env) if str(c["state"]).startswith(f"{group}:")
    ]
    assert len(matches) == 1, f"expected one {group} context, got {len(matches)}"
    return matches[0]


def _seed_dialog_data(env: Env, state: str, **values: str) -> None:
    """Inject draft keys into the stored context of the current wizard step."""
    matches = [c for c in _contexts(env) if c["state"] == state]
    assert len(matches) == 1, f"no stored context of {state}"
    matches[0]["dialog_data"].update(values)


# --- overrides ---------------------------------------------------------------------------


async def test_wizard_nav_overrides_module_back_is_list_and_cleans_draft() -> None:
    """First step: no «В список», «Назад» = list + DRAFT pop (walked back from step 2)."""
    env = Env(SUPER, users=[_user(STAFF)])
    await _overrides(env)
    await env.press("Добавить персональное право")
    assert "📋 В список" not in env.buttons()
    assert env.buttons()[-2:] == _FIRST_STEP_ROW
    await env.press("Позиции")  # permission step: DRAFT holds the module
    assert "draft" in _dd(env, "OverridesSG")
    await env.press("Назад")  # stepwise: permission -> module
    await env.press("Назад")  # first step: module -> list + cleanup
    assert "Добавить персональное право" in env.buttons()
    assert "draft" not in _dd(env, "OverridesSG")
    assert not any(call[0] == "upsert_override" for call in env.access.calls)


async def test_wizard_nav_overrides_scoped_list_from_scope_cleans_draft() -> None:
    """Scoped slug shows the scope step; «В список» from it drops the whole DRAFT."""
    shop = _tenant("Shop A", "shop-a")
    env = Env(SUPER, [shop], users=[_user(STAFF)])
    await _overrides(env)
    await env.press("Добавить персональное право")
    await env.press("Позиции")
    await env.press("Просмотр позиций")
    await env.press("Разрешить")
    assert "Все магазины" in env.buttons()  # scope step shown for the scoped slug
    assert env.buttons()[-3:] == _NAV_ROW
    assert "draft" in _dd(env, "OverridesSG")
    await env.press("В список")
    assert "Добавить персональное право" in env.buttons()
    assert "draft" not in _dd(env, "OverridesSG")
    assert not any(call[0] == "upsert_override" for call in env.access.calls)


async def test_wizard_nav_overrides_global_skip_keeps_row_and_back_to_effect() -> None:
    """Global slug skips scope: the row is intact and «Назад» goes to effect, not scope."""
    env = Env(SUPER, users=[_user(STAFF)])
    await _global_override(env)  # roles.manage: effect -> expires (scope skipped)
    assert "Бессрочно" in env.buttons()
    assert env.buttons()[-3:] == _NAV_ROW
    await env.press("Назад")
    assert "Разрешить" in env.buttons()  # effect, not scope
    assert "Все магазины" not in env.buttons()
    await env.press("В список")
    assert "Добавить персональное право" in env.buttons()
    assert "draft" not in _dd(env, "OverridesSG")
    assert not any(call[0] == "upsert_override" for call in env.access.calls)


# --- mailings ------------------------------------------------------------------------------


async def test_wizard_nav_mailings_list_from_media_drops_media_and_markers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """«В список» with an uploaded media: token evicted from the process cache, draft
    markers popped; nothing was saved yet."""
    tenant = _tenant("Shop", "shop")
    service = _mail_service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    bot = _MediaBot()
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    monkeypatch.setattr(ui, "_download_media", AsyncMock(return_value=("photo", "a.jpg", b"img")))
    await _open_shop(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await _send_photo(env, 901)
    await env.press("Назад")  # buttons -> media, the draft media is kept
    assert "Оставить текущее медиа" in env.buttons()
    token = str(_dd(env, "MailingsSG")["media_token"])
    assert token in ui._MEDIA_CACHE
    await env.press("В список")
    assert "➕ Новая рассылка" in env.buttons()
    assert token not in ui._MEDIA_CACHE
    draft = _dd(env, "MailingsSG")
    for key in ("media_token", "draft_text", "media_hygiene", "edit_mailing", "draft_mailing_id"):
        assert key not in draft
    service.create_mailing.assert_not_awaited()


async def test_wizard_nav_mailings_list_from_preview_keeps_saved_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """«В список» from preview: the preview message is deleted, media/markers dropped,
    but the saved DRAFT mailing stays in the database (visible in the list)."""
    tenant = _tenant("Shop", "shop")
    service = _mail_service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(message_id=9300)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    monkeypatch.setattr(ui, "_download_media", AsyncMock(return_value=("photo", "a.jpg", b"img")))
    await _open_shop(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await _send_photo(env, 901)
    await env.press("Shop · link")
    token = str(_dd(env, "MailingsSG")["media_token"])
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    assert "Предпросмотр отправлен выше" in env.text()
    assert ui._PREVIEW_IDS.get(ACTOR) == [9300]
    await env.press("В список")
    bot.delete_message.assert_awaited_with(ACTOR, 9300)
    assert not ui._PREVIEW_IDS.get(ACTOR)
    assert token not in ui._MEDIA_CACHE
    draft = _dd(env, "MailingsSG")
    for key in (
        "media_token",
        "draft_text",
        "edit_mailing",
        "draft_mailing_id",
        "preview_message_id",
    ):
        assert key not in draft
    assert any("📝" in button for button in env.buttons())  # the saved DRAFT is still listed
    service.launch.assert_not_awaited()


async def test_wizard_nav_mailings_menu_from_preview_cleans_and_resets() -> None:
    """«В меню» runs the same cleanup and lands on MainMenu (RESET_STACK)."""
    tenant = _tenant("Shop", "shop")
    service = _mail_service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9001)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open_shop(env, "📢 Рассылки")
    await _reach_preview(env)
    await env.press("В меню")
    bot.delete_message.assert_awaited_with(ACTOR, 9001)
    assert not ui._PREVIEW_IDS.get(ACTOR)
    assert "Магазины" in env.buttons()  # MainMenu (scoped snapshot: own shops only)
    assert "Часовой пояс" in env.buttons()
    assert not any(
        "draft_text" in c["dialog_data"] or "edit_mailing" in c["dialog_data"]
        for c in _contexts(env)
    )


async def test_wizard_nav_mailings_start_deletes_preview_idempotent() -> None:
    """/start gap: RESET_STACK skips on_close, the reset hook deletes the preview;
    a second /start does not repeat the deletion."""
    tenant = _tenant("Shop", "shop")
    service = _mail_service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9001)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open_shop(env, "📢 Рассылки")
    await _reach_preview(env)
    await env.send("/start")
    bot.delete_message.assert_awaited_with(ACTOR, 9001)
    assert ui._PREVIEW_IDS == {}
    assert "Магазины" in env.buttons()  # MainMenu after RESET_STACK
    await env.send("/start")
    assert bot.delete_message.await_count == 1  # idempotent
    assert "Магазины" in env.buttons()


async def test_wizard_nav_mailings_edit_row_and_stepwise_back() -> None:
    """Edit mode shares the row: first step [Назад][В меню], further steps add «В список»;
    «Назад» stays stepwise; «В список» drops the edit draft but keeps the saved mailing."""
    tenant = _tenant("Shop", "shop")
    draft = _mailing(tenant.id, status="DRAFT", total_recipients=0, sent_count=0, blocked_count=0)
    service = _mail_service(tenant.id, mailings=[draft], buttons=[_button()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open_shop(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("✏️ Редактировать")
    assert "Текущий текст:" in env.text()
    assert "Оставить текущее" in env.buttons()  # keep button intact
    assert env.buttons()[-2:] == _FIRST_STEP_ROW
    await env.send("Новый текст")
    assert env.buttons()[-3:] == _NAV_ROW  # media step of the edit chain
    assert "edit_mailing" in _dd(env, "MailingsSG")
    await env.press("Назад")
    assert "Текущий текст:" in env.text()  # stepwise edit back, not a cancel
    await env.send("Новый текст")
    await env.press("В список")
    assert "➕ Новая рассылка" in env.buttons()
    data = _dd(env, "MailingsSG")
    assert "edit_mailing" not in data and "draft_text" not in data
    assert any("📝" in button for button in env.buttons())  # saved DRAFT untouched
    service.update_draft.assert_not_awaited()


# --- mailing buttons -------------------------------------------------------------------------


async def test_wizard_nav_buttons_edit_row_back_cancel_and_list_cleanup() -> None:
    """Buttons edit: the row complements the keep buttons, «Назад» stays cancel->card,
    «В список» clears the whole edit draft without saving."""
    tenant = _tenant("Shop", "shop")
    service = _mail_service(tenant.id)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open_shop(env, "🔘 Кнопки")
    await env.press("➕ Добавить кнопку")
    await env.send("Магазин")
    await env.press("Ссылка")
    await env.send("https://shop.example")
    await env.press("Магазин · Ссылка")
    await env.press("✏️ Редактировать")
    assert "Оставить текущее" in env.buttons()
    assert env.buttons()[-2:] == _FIRST_STEP_ROW
    await env.send("Новый магазин")
    assert "Оставить текущее" in env.buttons()  # keep_type
    assert env.buttons()[-3:] == _NAV_ROW
    await env.press("Назад")  # intentional edit cancel -> card
    assert "Название: Магазин" in env.text()
    service.update_button.assert_not_awaited()
    await env.press("✏️ Редактировать")
    await env.send("Другой магазин")
    await env.press("В список")
    assert "➕ Добавить кнопку" in env.buttons()
    data = _dd(env, "MailingButtonsSG")
    for key in ("edit_button", "draft_label", "draft_type", "draft_target"):
        assert key not in data
    service.update_button.assert_not_awaited()


# --- bots ------------------------------------------------------------------------------------


async def test_wizard_nav_bots_list_from_token_cleans_pending_bot() -> None:
    """Token step: full row; «В список» returns to the list and pops pending_bot."""
    tenant = _tenant("My shop", "my-shop")
    service = _bots_service([])
    env = Env(SUPER, [tenant], bot_control_service=service)
    await env.start()
    for label in ("Магазины", "My shop (my-shop)", "🤖 Боты", "➕ Добавить бота"):
        await env.press(label)
    assert env.buttons()[-2:] == _FIRST_STEP_ROW  # instruction step
    await env.press("Ввести токен")
    assert env.buttons() == _NAV_ROW
    _seed_dialog_data(env, "BotsSG:add_token", pending_bot=uuid4().hex)
    assert "pending_bot" in _dd(env, "BotsSG")
    await env.press("В список")
    assert "➕ Добавить бота" in env.buttons()
    assert "pending_bot" not in _dd(env, "BotsSG")
    service.add_bot.assert_not_awaited()


# --- tenants / roles ---------------------------------------------------------------------------


async def test_wizard_nav_tenants_first_step_back_and_list_cleanup() -> None:
    """create_name: «Назад» = list; «В список» from the slug step pops new_name and the
    next entry starts clean at the name step."""
    env = Env(SUPER)
    await env.start()
    await env.press("Магазины")
    await env.press("Создать магазин")
    assert env.buttons() == _FIRST_STEP_ROW
    await env.press("Назад")
    assert "Создать магазин" in env.buttons()  # first-step back = list
    await env.press("Создать магазин")
    await env.send("Shop One")
    assert "new_name" in _dd(env, "TenantsSG")
    assert "📋 В список" in env.buttons()  # slug step
    await env.press("В список")
    assert "Создать магазин" in env.buttons()
    data = _dd(env, "TenantsSG")
    assert "new_name" not in data and "Shop One" not in repr(data)
    assert not any(call[0] == "create" for call in env.tenants.calls)
    await env.press("Создать магазин")
    await env.send("   ")
    assert "от 1 до 128 символов" in env.text()  # clean re-entry: name step, not slug


async def test_wizard_nav_roles_first_step_back_and_list_cleanup() -> None:
    """roles create_name: same first-step semantics; «В список» pops new_name."""
    env = Env(ROLES_ADMIN)
    await env.start()
    await env.press("Роли")
    await env.press("Создать роль")
    assert env.buttons() == _FIRST_STEP_ROW
    await env.press("Назад")
    assert "Создать роль" in env.buttons()
    await env.press("Создать роль")
    await env.send("Поддержка")
    assert "Введите slug роли" in env.text()
    assert "new_name" in _dd(env, "RolesSG")
    await env.press("В список")
    assert "Создать роль" in env.buttons()
    data = _dd(env, "RolesSG")
    assert "new_name" not in data and "Поддержка" not in repr(data)
    assert env.roles.calls == []
    await env.press("Создать роль")
    assert "Введите название новой роли" in env.text()  # clean re-entry


# --- proxies -----------------------------------------------------------------------------------


async def test_wizard_nav_proxies_list_cleans_label_and_capacity() -> None:
    """Store wizard: label step has no «В список»; from the URL step «В список» returns
    to the pool list and pops label/capacity/purpose."""
    proxy = ProxySummary(
        id=uuid4(),
        label="Тестовый прокси",
        masked_url="socks5://proxy.invalid:1080",
        version=ProxyVersion(PROXY_STATUS_ACTIVE, _MOMENT),
        strike_count=2,
        bot_count=3,
        bot_limit=20,
        last_ban_at=_MOMENT,
        purpose="store_bot",
        max_bindings=20,
        reserved=False,
    )
    env, service = await _open_proxies(proxy)
    await env.press("➕ Добавить прокси")
    assert env.buttons() == _FIRST_STEP_ROW  # label step
    await env.send("Черновик")
    assert "📋 В список" in env.buttons()  # capacity step
    assert "label" in _dd(env, "ProxiesSG")
    await env.send("5")
    assert "Отправьте URL прокси" in env.text()
    await env.press("В список")
    env.assert_html_heading("<b>Боты магазина</b>")
    assert "➕ Добавить прокси" in env.buttons()
    data = _dd(env, "ProxiesSG")
    for key in ("label", "capacity", "purpose"):
        assert key not in data
    assert "Черновик" not in repr(data)
    service.add.assert_not_awaited()


# --- hardening (review fix-wave) -----------------------------------------------------------


async def test_wizard_nav_mailings_cleanup_error_keeps_id_and_navigates() -> None:
    """A failing preview deletion must not block «В список»: navigation proceeds and the
    id stays registered until a later /start deletes it successfully."""
    tenant = _tenant("Shop", "shop")
    service = _mail_service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9001)
    bot.delete_message.side_effect = TelegramBadRequest(
        DeleteMessage(chat_id=ACTOR, message_id=9001), "retry later"
    )
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open_shop(env, "📢 Рассылки")
    await _reach_preview(env)
    assert ui._PREVIEW_IDS.get(ACTOR) == [9001]
    await env.press("В список")  # cleanup delete fails -> swallowed, navigation continues
    assert "➕ Новая рассылка" in env.buttons()
    assert ui._PREVIEW_IDS.get(ACTOR) == [9001]  # id kept for retry, not lost
    bot.delete_message.side_effect = None
    bot.delete_message.return_value = True
    await env.send("/start")
    bot.delete_message.assert_awaited_with(ACTOR, 9001)
    assert ui._PREVIEW_IDS == {}


async def test_wizard_nav_mailings_start_deletes_multiple_previews() -> None:
    """Multi-preview: every registered id of the chat is deleted by the /start hook."""
    tenant = _tenant("Shop", "shop")
    service = _mail_service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    bot = AsyncMock()
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open_shop(env, "📢 Рассылки")
    ui._track_preview(ACTOR, 9001)
    ui._track_preview(ACTOR, 9002)
    await env.send("/start")
    assert bot.delete_message.await_args_list == [call(ACTOR, 9001), call(ACTOR, 9002)]
    assert ui._PREVIEW_IDS == {}


async def test_wizard_nav_overrides_edit_list_pops_draft() -> None:
    """Edit mode shares the row: «В список» from effect pops the whole DRAFT (edit flag)."""
    shop = _tenant("Shop A", "shop-a")
    staff = _user(STAFF)
    env = Env(SUPER, [shop], users=[staff])
    env.overrides[staff.id] = [_row(ACCOUNTING_MANAGE, granted=True, tenant=shop.id)]
    await _overrides(env)
    await env.press("Управление бухгалтерией · Shop A")
    await env.press("Изменить")
    assert "Разрешить" in env.buttons()  # edit enters directly at effect
    assert _dd(env, "OverridesSG")["draft"].get("edit") is True
    assert env.buttons()[-3:] == _NAV_ROW
    await env.press("В список")
    assert "Добавить персональное право" in env.buttons()
    assert "draft" not in _dd(env, "OverridesSG")
    assert not any(call[0] == "upsert_override" for call in env.access.calls)


async def test_wizard_nav_staff_add_first_step_row() -> None:
    """staff.add is single-step: the exact first-step row [Назад][В меню], no «В список»."""
    env = Env(SUPER, users=[_user(STAFF)])
    await env.start()
    await env.press("Сотрудники")
    await env.press("Добавить сотрудника")
    assert env.buttons() == _FIRST_STEP_ROW
    await env.press("Назад")
    assert "Добавить сотрудника" in env.buttons()  # first-step back = list
