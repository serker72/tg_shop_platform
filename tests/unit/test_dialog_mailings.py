"""UI tests of the mailings sections (task 13b, R-II.19 / S-II.18).

Drives the real dialogs through aiogram-dialog test_tools; the service is a fake that
enforces the tenant scope server-side (foreign ids raise, like the real service).
CheckedMessageManager asserts callback_data <= 64 bytes on every rendered keyboard.
"""

from __future__ import annotations

from datetime import UTC, datetime
from io import BytesIO
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from aiogram.enums import ParseMode
from aiogram.fsm.state import State
from aiogram_dialog import DialogManager

from app.modules.iam.snapshot import PermissionSnapshot
from app.modules.mailings.presentation.tg_master import buttons as buttons_ui
from app.modules.mailings.presentation.tg_master import mailings as ui
from app.modules.mailings.presentation.tg_master.states import MailingsSG
from app.modules.mailings.service import PHOTO_MAX_BYTES, MailingService
from app.shared_kernel.domain.exceptions import EntityNotFoundError, ValidationError
from app.shared_kernel.presentation.tg_master.common import NOTICE_KEY, set_notice
from tests.unit._master_bot_env import ACTOR, Env, _tenant

pytestmark = pytest.mark.req("R-II.19", "S-II.18")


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


def _mailing(tenant_id: UUID, status: str = "COMPLETED", **kw: Any) -> SimpleNamespace:
    base = {
        "id": uuid4(),
        "tenant_id": tenant_id,
        "status": status,
        "text": "Hello",
        "media_type": "text",
        "media_ref": None,
        "buttons_snapshot": [],
        "total_recipients": 5,
        "sent_count": 4,
        "blocked_count": 1,
        "failed_count": 0,
        "created_at": datetime(2026, 12, 12, tzinfo=UTC),
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _service(
    tenant_id: UUID, *, buttons: Any = (), bots: Any = (), mailings: Any = ()
) -> AsyncMock:
    service = AsyncMock()
    buttons = list(buttons)
    mailings = list(mailings)

    def check(tid: UUID) -> None:
        if tid != tenant_id:
            raise EntityNotFoundError("Tenant not found", code="tenant_not_found")

    async def list_buttons(actor: int, tid: UUID) -> list[Any]:
        check(tid)
        return list(buttons)

    async def create_button(
        actor: int, tid: UUID, *, label: str, button_type: str, target_value: str
    ) -> SimpleNamespace:
        check(tid)
        if button_type == "link" and not target_value.startswith(("http://", "https://")):
            raise ValidationError("url", code="invalid_button_url")
        button = _button(label, button_type, target_value)
        buttons.append(button)
        return button

    async def delete_button(actor: int, tid: UUID, bid: UUID) -> None:
        check(tid)
        for button in buttons:
            if button.id == bid:
                buttons.remove(button)
                return
        raise EntityNotFoundError("x", code="mailing_button_not_found")

    async def list_mailings(
        actor: int, tid: UUID, *, limit: int, offset: int
    ) -> tuple[list[Any], int]:
        check(tid)
        return mailings[offset : offset + limit], len(mailings)

    async def get_mailing(actor: int, mid: UUID) -> SimpleNamespace:
        for mailing in mailings:
            if mailing.id == mid and mailing.tenant_id == tenant_id:
                return cast(SimpleNamespace, mailing)
        raise EntityNotFoundError("x", code="mailing_not_found")

    async def list_bots(actor: int, tid: UUID) -> list[Any]:
        check(tid)
        return list(bots)

    async def create_mailing(actor: int, tid: UUID, **kw: Any) -> SimpleNamespace:
        check(tid)
        mailing = _mailing(
            tid,
            status="DRAFT",
            text=kw["text"],
            total_recipients=0,
            sent_count=0,
            blocked_count=0,
        )
        mailing.media_type = kw.get("media_type", "text")
        mailing.buttons_snapshot = [
            {
                "id": str(b.id),
                "label": b.label,
                "button_type": b.button_type,
                "target_value": b.target_value,
            }
            for b in buttons
            if b.id in kw.get("button_ids", [])
        ]
        mailings.append(mailing)
        return mailing

    async def update_draft(actor: int, mid: UUID, **kw: Any) -> SimpleNamespace:
        mailing = await get_mailing(actor, mid)
        mailing.text = kw["text"]
        return mailing

    async def launch(actor: int, mid: UUID) -> SimpleNamespace:
        mailing = await get_mailing(actor, mid)
        if mailing.status == "DRAFT":
            mailing.status = "QUEUED"
        return mailing

    service.list_buttons.side_effect = list_buttons
    service.create_button.side_effect = create_button
    service.delete_button.side_effect = delete_button
    service.list_mailings.side_effect = list_mailings
    service.get_mailing.side_effect = get_mailing
    service.list_bots.side_effect = list_bots
    service.create_mailing.side_effect = create_mailing
    service.update_draft.side_effect = update_draft
    service.launch.side_effect = launch
    return service


async def _open(env: Env, section: str) -> None:
    await env.start()
    await env.press("Магазины")
    await env.press("Shop (shop)")
    await env.press(section)


async def test_shop_card_gates_mailings_sections() -> None:
    tenant = _tenant("Shop", "shop")
    env = Env(_snapshot(tenant, mailings=False, bots=True), [tenant])
    await env.start()
    await env.press("Магазины")
    await env.press("Shop (shop)")
    assert "📨 Рассылки" not in env.buttons()
    assert "🔘 Кнопки рассылок" not in env.buttons()
    # Forged callback of a hidden section: server re-check denies it.
    await env.forge("t_bots", "t_bots", "t_mailings")
    assert "Рассылки" not in env.text()


async def test_buttons_link_validation_stub_and_delete() -> None:
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки рассылок")
    assert "Кнопки рассылок" in env.text()
    await env.press("➕ Добавить кнопку")
    await env.send("Магазин")
    await env.press("Ссылка")
    await env.send("ftp://bad")
    assert "Нужна ссылка" in env.text()
    await env.send("https://shop.example")
    assert "Кнопка создана." in env.text()
    assert any("Магазин · Ссылка" in b for b in env.buttons())
    # Stub type: created with the "available later" mark.
    await env.press("➕ Добавить кнопку")
    await env.send("Каталог")
    await env.press("Категория")
    assert "заглушка" in env.text()
    await env.send("42")
    assert any("Каталог · Категория · доступно позже" in b for b in env.buttons())
    # Delete with confirmation.
    await env.press("Каталог · Категория · доступно позже")
    assert "Удалить кнопку?" in env.text()
    await env.press("Да, удалить")
    assert not any("Каталог" in b for b in env.buttons())


async def _reach_preview(env: Env, *, text: str = "Привет") -> Any:
    await env.press("➕ Новая рассылка")
    await env.send(text)
    await env.press("Без медиа")
    await env.press("Shop · link")
    await env.press("Каталог · category · доступно позже")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    return env.client.bot


async def test_mailing_preview_launch_and_cleanup() -> None:
    tenant = _tenant("Shop", "shop")
    link = _button()
    stub = _button("Каталог", "category", "42")
    service = _service(tenant.id, buttons=[link, stub], bots=[_bot_row()])
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9001)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📨 Рассылки")
    await _reach_preview(env)
    service.create_mailing.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args is not None
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    assert markup.inline_keyboard[0][0].url == "https://shop.example"
    stub_data = markup.inline_keyboard[1][0].callback_data
    assert stub_data.startswith("preview_btn:category:")
    assert len(stub_data.encode()) <= 64
    assert "🚀 Запустить" in env.buttons()
    assert "✏️ Редактировать" in env.buttons()
    assert "Предпросмотр отправлен выше" in env.text()
    await env.press("🚀 Запустить")
    service.launch.assert_awaited_once()
    bot.delete_message.assert_awaited_with(ACTOR, 9001)
    assert "поставлена в очередь" in env.text()


async def test_preview_edit_and_exit_delete_message() -> None:
    tenant = _tenant("Shop", "shop")
    service = _service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9002)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📨 Рассылки")
    await _reach_preview(env)
    await env.press("✏️ Редактировать")
    bot.delete_message.assert_awaited_with(ACTOR, 9002)
    assert "Отправьте текст рассылки" in env.text()
    await env.send("Новый текст")
    await env.press("Без медиа")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    service.update_draft.assert_awaited_once()
    await env.press("Назад")
    assert bot.delete_message.await_count == 2


async def test_history_and_report_counters() -> None:
    tenant = _tenant("Shop", "shop")
    mailing = _mailing(tenant.id)
    service = _service(tenant.id, mailings=[mailing])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📨 Рассылки")
    assert any("✅" in b and "4/5" in b for b in env.buttons())
    await env.press("✅ 12.12 00:00 · 4/5")
    assert "Получателей: 5" in env.text()
    assert "Отправлено: 4" in env.text()
    assert "Заблокировано: 1" in env.text()
    assert "Ошибок: 0" in env.text()


async def test_foreign_mailing_callback_rejected() -> None:
    tenant = _tenant("Shop", "shop")
    mailing = _mailing(tenant.id)
    service = _service(tenant.id, mailings=[mailing])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📨 Рассылки")
    await env.forge(mailing.id.hex, mailing.id.hex, uuid4().hex)
    assert "Получателей" not in env.text()


async def test_download_media_rejects_oversized_photo() -> None:
    message = SimpleNamespace(
        photo=[SimpleNamespace(file_id="f", file_size=100)],
        video=None,
        animation=None,
        document=None,
        bot=AsyncMock(),
    )
    message.bot.get_file.return_value = SimpleNamespace(file_path="p")
    message.bot.download_file.return_value = BytesIO(b"x" * (PHOTO_MAX_BYTES + 1))
    with pytest.raises(ValueError, match="слишком большой"):
        await ui._download_media(cast(Any, message))


async def test_download_media_prechecks_bot_api_20mb_limit() -> None:
    message = SimpleNamespace(
        photo=[SimpleNamespace(file_id="f", file_size=ui.UI_MEDIA_MAX_BYTES + 1)],
        video=None,
        animation=None,
        document=None,
        bot=AsyncMock(),
    )
    with pytest.raises(ValueError, match="20 МБ"):
        await ui._download_media(cast(Any, message))
    message.bot.get_file.assert_not_awaited()


async def test_preview_stub_callback_answers_alert_without_navigation() -> None:
    tenant = _tenant("Shop", "shop")
    stub = _button("Каталог", "category", "42")
    service = _service(tenant.id, buttons=[stub], bots=[_bot_row()])
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9003)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📨 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await env.press("Без медиа")
    await env.press("Каталог · category · доступно позже")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    before = env.text()
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    stub_data = markup.inline_keyboard[0][0].callback_data
    from aiogram.types import Chat, Message

    from tests.unit._master_bot_env import Forged

    preview = Message(
        message_id=9003,
        date=datetime.fromtimestamp(1234567890),
        chat=Chat(id=ACTOR, type="private"),
        text="preview",
    )
    await env.client.click(preview, Forged(stub_data))
    assert env.text() == before  # no navigation, alert only


async def test_preview_failure_offers_retry_not_dead_end() -> None:
    """F5/F6: a failed preview hides launch/edit and offers an explicit retry."""
    from aiogram.exceptions import TelegramAPIError

    tenant = _tenant("Shop", "shop")
    service = _service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramAPIError(Mock(), "telegram down")
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📨 Рассылки")
    await _reach_preview(env)
    assert "🔄 Повторить предпросмотр" in env.buttons()
    assert "🚀 Запустить" not in env.buttons()
    assert "✏️ Редактировать" not in env.buttons()
    # Recover and retry -> preview succeeds, launch available.
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=9010)
    await env.press("🔄 Повторить предпросмотр")
    assert "🚀 Запустить" in env.buttons()
    assert "Предпросмотр отправлен выше" in env.text()


async def test_preview_storage_error_offers_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """W3/F5: MinIO unavailable in preview -> notice, can_launch=False, can_retry=True."""
    from app.shared_kernel.domain.exceptions import StorageError

    tenant = _tenant("Shop", "shop")
    service = _service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    orig = service.create_mailing.side_effect

    async def create_media(actor: int, tid: UUID, **kw: Any) -> Any:
        mailing = await orig(actor, tid, **kw)
        mailing.media_type = "photo"
        mailing.media_ref = "mailings/t/m/a.jpg"
        return mailing

    service.create_mailing.side_effect = create_media

    async def boom(manager: Any, mailing: Any) -> bytes:
        raise StorageError("minio down")

    monkeypatch.setattr(ui, "_preview_media", boom)
    bot = AsyncMock()
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📨 Рассылки")
    await _reach_preview(env)
    assert "Хранилище недоступно" in env.text()
    assert "🔄 Повторить предпросмотр" in env.buttons()
    assert "🚀 Запустить" not in env.buttons()
    assert "✏️ Редактировать" not in env.buttons()


async def test_retry_preview_deletes_old_message() -> None:
    """W3/F6: retry deletes the stale preview message before re-rendering a new one."""
    bot = AsyncMock()
    manager = SimpleNamespace(
        middleware_data={"bot": bot, "event_chat": SimpleNamespace(id=ACTOR)},
        dialog_data={"preview_message_id": 9001},
        switch_to=AsyncMock(),
    )
    await ui.retry_preview(Mock(), Mock(), cast(Any, manager))
    bot.delete_message.assert_awaited_with(ACTOR, 9001)
    manager.switch_to.assert_awaited_once()
    assert "preview_message_id" not in manager.dialog_data


def test_media_cache_ttl_evicts_abandoned_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    """F7: expired draft media is dropped even without an explicit close."""
    ui._MEDIA_CACHE.clear()
    clock = {"now": 1000.0}
    monkeypatch.setattr(ui, "time", SimpleNamespace(monotonic=lambda: clock["now"]))
    ui._media_cache_put("tok", "photo", "a.jpg", b"img")
    assert ui._media_cache_get("tok") is not None
    clock["now"] += ui._MEDIA_CACHE_TTL + 1
    assert ui._media_cache_get("tok") is None
    assert "tok" not in ui._MEDIA_CACHE
    ui._MEDIA_CACHE.clear()


@pytest.mark.parametrize("window", [MailingsSG.list, MailingsSG.report], ids=["list", "report"])
async def test_html_error_fallback_escapes_pending_notice(
    monkeypatch: pytest.MonkeyPatch, window: State
) -> None:
    tenant = _tenant("Shop", "shop")
    mailing = _mailing(tenant.id)
    service = _service(tenant.id, mailings=[mailing])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    original_service = ui._service
    dialog_data: dict[str, Any] | None = None

    async def fail_in_target_window(manager: DialogManager) -> MailingService:
        nonlocal dialog_data
        if manager.current_context().state != window:
            return await original_service(manager)
        dialog_data = manager.dialog_data
        set_notice(manager, "Notice <>&")
        raise EntityNotFoundError("Error <>&", code="mailing_not_found")

    monkeypatch.setattr(ui, "_service", fail_in_target_window)
    monkeypatch.setattr(ui, "_error", str)
    await _open(env, "📨 Рассылки")
    if window == MailingsSG.report:
        await env.press("✅ 12.12 00:00 · 4/5")
        service.get_mailing.assert_awaited_once_with(ACTOR, mailing.id)

    assert env.text() == "Notice &lt;&gt;&amp;\n\nError &lt;&gt;&amp;"
    assert env.messages.last_parse_mode == ParseMode.HTML
    assert dialog_data is not None
    assert NOTICE_KEY not in dialog_data


async def test_buttons_html_error_fallback_escapes_pending_notice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = AsyncMock(dialog_data={})
    set_notice(manager, "Notice <>&")
    error = EntityNotFoundError("not found", code="tenant_not_found")
    monkeypatch.setattr(buttons_ui, "_service", AsyncMock(side_effect=error))
    monkeypatch.setattr(buttons_ui, "_error", lambda _: "Error <>&")
    result = await buttons_ui.list_getter(manager)
    assert result["text"] == "Notice &lt;&gt;&amp;\n\nError &lt;&gt;&amp;"
    assert "notice" not in manager.dialog_data
