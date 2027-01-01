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
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.state import State
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, SendMessage
from aiogram.types import Message, PhotoSize, Update
from aiogram_dialog import DialogManager
from aiogram_dialog.test_tools.bot_client import FakeBot
from structlog.testing import capture_logs

from app.modules.iam.snapshot import PermissionSnapshot
from app.modules.mailings.presentation.tg_master import buttons as buttons_ui
from app.modules.mailings.presentation.tg_master import mailings as ui
from app.modules.mailings.presentation.tg_master.states import MailingsSG
from app.modules.mailings.service import PHOTO_MAX_BYTES, MailingService
from app.shared_kernel.domain.exceptions import (
    EntityNotFoundError,
    PermissionDeniedError,
    ValidationError,
)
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
        "bot_id": uuid4(),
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
    service.count_invalid_buttons = AsyncMock(return_value=0)  # F19 R28: nothing invalid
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
        if not target_value.strip():
            raise ValidationError("target", code="invalid_button_target")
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

    async def update_button(
        actor: int, tid: UUID, bid: UUID, *, label: str, button_type: str, target_value: str
    ) -> SimpleNamespace:
        check(tid)
        if not target_value.strip():
            raise ValidationError("target", code="invalid_button_target")
        if button_type == "link" and not target_value.startswith(("http://", "https://")):
            raise ValidationError("url", code="invalid_button_url")
        for button in buttons:
            if button.id == bid:
                button.label = label
                button.button_type = button_type
                button.target_value = target_value
                return cast(SimpleNamespace, button)
        raise EntityNotFoundError("x", code="mailing_button_not_found")

    async def delete_mailing(actor: int, mid: UUID) -> None:
        mailing = await get_mailing(actor, mid)
        if mailing.status != "DRAFT":
            raise ValidationError("not a draft", code="mailing_not_draft")
        mailings.remove(mailing)

    async def list_mailings(
        actor: int,
        tid: UUID,
        *,
        limit: int,
        offset: int,
        statuses: Any = None,
    ) -> tuple[list[Any], int]:
        check(tid)
        rows = (
            [m for m in mailings if m.status in statuses]
            if statuses is not None
            else list(mailings)
        )
        return rows[offset : offset + limit], len(rows)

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
    service.update_button.side_effect = update_button
    service.delete_mailing.side_effect = delete_mailing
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
    if section == "🔘 Кнопки":
        await env.press("📢 Рассылки")
        await env.press("🔘 Кнопки")
    elif section == "📢 Рассылки":
        await env.press("📢 Рассылки")
        await env.press("📄 Шаблоны")
    else:
        await env.press(section)


async def test_shop_card_gates_mailings_sections() -> None:
    tenant = _tenant("Shop", "shop")
    env = Env(_snapshot(tenant, mailings=False, bots=True), [tenant])
    await env.start()
    await env.press("Магазины")
    await env.press("Shop (shop)")
    assert "📢 Рассылки" not in env.buttons()
    assert "🔘 Кнопки" not in env.buttons()
    # Forged callback of a hidden section: server re-check denies it.
    await env.forge("t_bots", "t_bots", "t_mailings")
    assert "Рассылки" not in env.text()


async def test_buttons_link_validation_stub_and_delete() -> None:
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    assert "Кнопки рассылок" in env.text()
    await env.press("➕ Добавить кнопку")
    await env.send("Магазин")
    await env.press("🔗 Ссылка")
    await env.send("ftp://bad")
    assert "Нужна ссылка" in env.text()
    await env.send("https://shop.example")
    assert "Кнопка создана." in env.text()
    assert any("Магазин · 🔗 Ссылка" in b for b in env.buttons())
    # Stub type: created with the "available later" mark.
    await env.press("➕ Добавить кнопку")
    await env.send("Каталог")
    await env.press("Категория")
    assert "Отправьте ID цели:" in env.text()
    await env.send("42")
    assert any("Каталог · 🏷 Категория" in b for b in env.buttons())
    # Card -> delete with confirmation.
    await env.press("Каталог · 🏷 Категория")
    assert "Кнопка рассылки" in env.text()
    assert "Цель: 42" in env.text()
    await env.press("🗑 Удалить")
    assert "Удалить кнопку?" in env.text()
    await env.press("Да, удалить")
    assert not any("Каталог" in b for b in env.buttons())


async def _reach_preview(env: Env, *, text: str = "Привет") -> Any:
    await env.press("➕ Новая рассылка")
    await env.send(text)
    await env.press("Без медиа")
    await env.press("Shop · link")
    await env.press("Каталог · category")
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
    await _open(env, "📢 Рассылки")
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
    await _open(env, "📢 Рассылки")
    await _reach_preview(env)
    await env.press("✏️ Редактировать")
    bot.delete_message.assert_awaited_with(ACTOR, 9002)
    assert "Текущий текст:" in env.text()  # round 5: edit shows the current text
    await env.send("Новый текст")
    await env.press("Без медиа")
    await env.press("Далее")
    await env.press("✅ Sender @sender_bot")
    service.update_draft.assert_awaited_once()
    await env.press("Назад")
    assert bot.delete_message.await_count == 2


async def test_create_back_walks_constructor_steps() -> None:
    """Milestone II feedback: stepwise back bot -> buttons -> media -> text -> list."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await env.press("Без медиа")
    await env.press("Далее")
    assert "Выберите бота-отправителя:" in env.text()
    await env.press("Назад")
    assert "Выберите кнопки рассылки:" in env.text()
    await env.press("Назад")
    assert "Без медиа" in env.buttons()  # media step
    await env.press("Назад")
    assert "Отправьте текст рассылки:" in env.text()
    await env.press("Назад")
    assert "➕ Новая рассылка" in env.buttons()  # list
    service.create_mailing.assert_not_awaited()


async def test_exit_preview_returns_to_bot_step_and_cleans_preview() -> None:
    """Milestone II feedback: ml_exit switches to the sender step (the preview entrance)
    instead of closing the dialog; the preview message is deleted explicitly."""
    tenant = _tenant("Shop", "shop")
    service = _service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9003)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📢 Рассылки")
    await _reach_preview(env)
    await env.press("Назад")  # ml_exit
    bot.delete_message.assert_awaited_with(ACTOR, 9003)  # explicit cleanup before switch
    assert "Выберите бота-отправителя:" in env.text()  # dialog NOT closed
    assert "➕ Новая рассылка" not in env.buttons()


async def test_exit_preview_restores_media_and_edit_marker() -> None:
    """Review fix: «Назад» from preview re-seeds the stored media and the edit marker;
    a repeated sender choice saves the media again (no silent media_type="text")."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    orig = service.create_mailing.side_effect

    async def create_media(actor: int, tid: UUID, **kw: Any) -> Any:
        mailing = await orig(actor, tid, **kw)
        mailing.media_type = "photo"
        mailing.media_ref = "mailings/t/m/a.jpg"
        return mailing

    service.create_mailing.side_effect = create_media
    storage = AsyncMock()
    storage.get.return_value = b"img"
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(message_id=9300)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, storage=storage, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await env.press("Без медиа")
    await env.press("Shop · link")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    assert "Предпросмотр отправлен выше" in env.text()
    await env.press("Назад")  # ml_exit: restore the draft, not drop it
    assert "Выберите бота-отправителя:" in env.text()
    assert "Оставить бота" in env.buttons()  # edit marker restored
    storage.get.assert_awaited_with("mailings/t/m/a.jpg")
    await env.press("✅ Sender @sender_bot")
    service.update_draft.assert_awaited_once()
    assert service.update_draft.await_args is not None
    kwargs = service.update_draft.await_args.kwargs
    assert kwargs["media"] == b"img"
    assert kwargs["media_type"] == "photo"
    storage.delete.assert_not_called()  # the stored object is not wiped


async def test_exit_preview_storage_error_stays_in_preview() -> None:
    """Review fix: StorageError while re-seeding media - notice, stay in preview."""
    from app.shared_kernel.domain.exceptions import StorageError

    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    orig = service.create_mailing.side_effect

    async def create_media(actor: int, tid: UUID, **kw: Any) -> Any:
        mailing = await orig(actor, tid, **kw)
        mailing.media_type = "photo"
        mailing.media_ref = "mailings/t/m/a.jpg"
        return mailing

    service.create_mailing.side_effect = create_media
    storage = AsyncMock()
    storage.get.side_effect = StorageError("minio down")
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(message_id=9301)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, storage=storage, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await env.press("Без медиа")
    await env.press("Shop · link")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    await env.press("Назад")
    assert "Хранилище недоступно" in env.text()
    assert "Выберите бота-отправителя:" not in env.text()  # stayed in preview
    assert "🔄 Ещё раз" in env.buttons()
    service.update_draft.assert_not_awaited()


async def test_button_create_back_walks_steps() -> None:
    """Milestone II feedback: create mode back target -> type -> label -> list."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    await env.press("➕ Добавить кнопку")
    await env.send("Магазин")
    assert "Выберите тип кнопки:" in env.text()
    await env.press("Назад")
    assert "Отправьте название кнопки:" in env.text()
    await env.send("Магазин")
    await env.press("🔗 Ссылка")
    assert "Отправьте ссылку" in env.text()
    await env.press("Назад")
    assert "Выберите тип кнопки:" in env.text()
    await env.press("Назад")
    assert "Отправьте название кнопки:" in env.text()
    await env.press("Назад")
    assert "➕ Добавить кнопку" in env.buttons()  # list
    service.create_button.assert_not_awaited()


async def test_history_and_report_counters() -> None:
    tenant = _tenant("Shop", "shop")
    mailing = _mailing(tenant.id)
    service = _service(tenant.id, mailings=[mailing])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("⬅️ Назад")
    await env.press("📜 История")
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
    await _open(env, "📢 Рассылки")
    await env.press("⬅️ Назад")
    await env.press("📜 История")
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
    """task-10: only contest keeps the stub alert; catalog previews resolve names."""
    tenant = _tenant("Shop", "shop")
    stub = _button("Конкурс", "contest", "42")
    service = _service(tenant.id, buttons=[stub], bots=[_bot_row()])
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9003)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await env.press("Без медиа")
    await env.press("Конкурс · contest")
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
    """F5/F6: a failed preview hides launch (edit stays) and offers an explicit retry."""
    from aiogram.exceptions import TelegramAPIError

    tenant = _tenant("Shop", "shop")
    service = _service(
        tenant.id, buttons=[_button(), _button("Каталог", "category", "42")], bots=[_bot_row()]
    )
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramAPIError(Mock(), "telegram down")
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📢 Рассылки")
    with capture_logs() as logs:
        await _reach_preview(env)
    entry = next(e for e in logs if e["event"] == "mailing_preview_send_failed")
    assert entry["error_type"] == "TelegramAPIError"
    assert "telegram down" in entry["detail"]
    assert all("exc_info" not in e and "exception" not in e for e in logs)
    assert "🔄 Ещё раз" in env.buttons()
    assert "🚀 Запустить" not in env.buttons()
    # Round 3 item 9: editing a DRAFT stays available even after a failed preview.
    assert "✏️ Редактировать" in env.buttons()
    assert "Telegram недоступен" in env.text()  # generic notice for a network error
    # Recover and retry -> preview succeeds, launch available.
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=9010)
    await env.press("🔄 Ещё раз")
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
    await _open(env, "📢 Рассылки")
    with capture_logs() as logs:
        await _reach_preview(env)
    assert any(
        e["event"] == "mailing_preview_storage_failed" and e["error_type"] == "StorageError"
        for e in logs
    )
    assert "Хранилище недоступно" in env.text()
    assert "🔄 Ещё раз" in env.buttons()
    assert "🚀 Запустить" not in env.buttons()
    assert "✏️ Редактировать" in env.buttons()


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
    await _open(env, "📢 Рассылки")
    if window == MailingsSG.report:
        await env.press("⬅️ Назад")
        await env.press("📜 История")
        await env.press("✅ 12.12 00:00 · 4/5")
        service.get_mailing.assert_awaited_once_with(ACTOR, mailing.id)

    assert (
        env.text() == f"<b>Магазин: {tenant.name}</b>\nNotice &lt;&gt;&amp;\n\nError &lt;&gt;&amp;"
    )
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


async def test_draft_delete_confirmation_and_status_guard() -> None:
    """Round 3 item 9: DRAFT delete with confirmation; non-DRAFT refused server-side."""
    tenant = _tenant("Shop", "shop")
    draft = _mailing(tenant.id, status="DRAFT", total_recipients=0, sent_count=0, blocked_count=0)
    done = _mailing(tenant.id)
    service = _service(tenant.id, mailings=[done, draft])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("⬅️ Назад")
    await env.press("📜 История")
    # COMPLETED card: no delete button; a forged ml_delete callback is refused.
    await env.press("✅ 12.12 00:00 · 4/5")
    assert "🗑 Удалить" not in env.buttons()
    await env.forge("back", "back", "ml_delete")
    assert "Удалить рассылку?" not in env.text()
    service.delete_mailing.assert_not_awaited()
    await env.press("Назад")
    await env.press("⬅️ Назад")
    await env.press("📄 Шаблоны")
    # DRAFT card: delete -> confirm -> decline keeps it, confirm removes it.
    await env.press("📝 12.12 00:00 · 0/0")
    assert "🗑 Удалить" in env.buttons()
    await env.press("🗑 Удалить")
    assert "Удалить рассылку?" in env.text()
    await env.press("Нет")
    assert "Получателей" in env.text()
    await env.press("🗑 Удалить")
    await env.press("Да, удалить")
    service.delete_mailing.assert_awaited_once_with(ACTOR, draft.id)
    assert "Рассылка удалена." in env.text()
    assert not any("📝" in b for b in env.buttons())


async def test_draft_delete_permission_denied_keeps_mailing() -> None:
    tenant = _tenant("Shop", "shop")
    draft = _mailing(tenant.id, status="DRAFT", total_recipients=0, sent_count=0, blocked_count=0)
    service = _service(tenant.id, mailings=[draft])
    service.delete_mailing.side_effect = PermissionDeniedError("denied", code="permission_denied")
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("🗑 Удалить")
    await env.press("Да, удалить")
    assert "Удалить рассылку?" in env.text()  # stays on the confirmation
    assert "Рассылка удалена." not in env.text()


async def test_button_edit_flow_reuses_create_windows() -> None:
    """Round 4: card -> edit with prefill -> label/type/target -> back to the card."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    await env.press("➕ Добавить кнопку")
    await env.send("Магазин")
    await env.press("🔗 Ссылка")
    await env.send("https://shop.example")
    await env.press("Магазин · 🔗 Ссылка")
    assert "Название: Магазин" in env.text()
    await env.press("✏️ Редактировать")
    assert "Текущее название: Магазин" in env.text()
    assert "Оставить" in env.buttons()
    await env.send("Новый магазин")
    assert "Текущий тип: 🔗 Ссылка" in env.text()
    await env.press("🔗 Ссылка")
    assert "Текущая цель: https://shop.example" in env.text()
    await env.send("ftp://bad")
    assert "Нужна ссылка" in env.text()
    await env.send("https://new.example")
    assert "Кнопка обновлена." in env.text()
    # Round 4: after saving the flow lands on the card, not the list.
    assert "Название: Новый магазин" in env.text()
    assert "Цель: https://new.example" in env.text()
    # Two awaits: the invalid ftp target (refused) and the successful retry.
    assert service.update_button.await_count == 2
    service.create_button.assert_awaited_once()
    await env.press("Назад")
    assert any("Новый магазин · 🔗 Ссылка" in b for b in env.buttons())


async def test_button_card_escapes_html_and_foreign_id_rejected() -> None:
    tenant = _tenant("Shop", "shop")
    button = _button("<b>&", "link", "https://x.example/?a=1&b=2")
    service = _service(tenant.id, buttons=[button])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    # Forged row callback with a foreign button id: server re-check denies it.
    await env.forge(button.id.hex, button.id.hex, uuid4().hex)
    assert "Кнопка рассылки" not in env.text()
    await env.press("<b>& · 🔗 Ссылка")
    assert "Название: &lt;b&gt;&amp;" in env.text()
    assert "a=1&amp;b=2" in env.text()
    assert env.messages.last_parse_mode == ParseMode.HTML


async def test_delete_last_item_on_page_resets_to_first_page() -> None:
    """Fix-wave C finding 1: deleting the only item of the last page must not leave
    the list empty (page is reset before the next fetch)."""
    tenant = _tenant("Shop", "shop")
    rows = [_mailing(tenant.id, status="DRAFT") for _ in range(8)]
    draft = _mailing(tenant.id, status="DRAFT", total_recipients=0, sent_count=0, blocked_count=0)
    service = _service(tenant.id, mailings=[*rows, draft])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("›")  # page 1 holds only the draft
    assert "📝 12.12 00:00 · 0/0" in env.buttons()
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("🗑 Удалить")
    await env.press("Да, удалить")
    assert "Рассылка удалена." in env.text()
    assert any("📝" in b for b in env.buttons())  # first page rendered, not empty
    assert "1" not in env.buttons()


async def test_stale_last_page_clamps_offset_before_render() -> None:
    """Fix-wave E finding 1: concurrent deletes must not leave an empty «N/N» page."""
    tenant = _tenant("Shop", "shop")
    rows = [_mailing(tenant.id) for _ in range(9)]
    service = _service(tenant.id, mailings=rows)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("⬅️ Назад")
    await env.press("📜 История")
    await env.press("2")
    assert "2/2" in env.buttons()
    live = rows[:1]  # all but one row deleted between the render and the click

    async def shrunk(
        actor: int, tid: UUID, *, limit: int, offset: int, statuses: Any = None
    ) -> tuple[list[Any], int]:
        return live[offset : offset + limit], len(live)

    service.list_mailings.side_effect = shrunk
    await env.press("2/2")  # the no-op caption click re-renders with the stale page
    assert any("✅" in b for b in env.buttons())  # real last page with data, not empty
    assert "Рассылок пока нет." not in env.text()
    assert not ({"›", "1", "1/1"} & set(env.buttons()))


async def test_single_page_list_has_no_pager() -> None:
    """Fix-wave E finding 4: a single page hides the pager entirely."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, mailings=[_mailing(tenant.id) for _ in range(3)])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("⬅️ Назад")
    await env.press("📜 История")
    assert any("✅" in b for b in env.buttons())
    assert not ({"›", "1", "1/1"} & set(env.buttons()))


async def test_media_received_logs_delete_and_download_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fix-wave C findings 4/6: media branches log type, detail and actor/tenant."""
    from aiogram.exceptions import TelegramAPIError

    tenant_id = uuid4()
    manager = SimpleNamespace(
        dialog_data={},
        start_data={"tenant_id": tenant_id.hex},
        middleware_data={"event_from_user": SimpleNamespace(id=ACTOR)},
        switch_to=AsyncMock(),
    )
    message = SimpleNamespace(delete=AsyncMock(side_effect=TelegramAPIError(Mock(), "del down")))
    with capture_logs() as logs:
        await ui.media_received(cast(Any, message), Mock(), cast(Any, manager))
    entry = next(e for e in logs if e["event"] == "mailing_media_message_delete_failed")
    assert entry["error_type"] == "TelegramAPIError"
    assert entry["step"] == "receive"
    assert "del down" in entry["detail"]
    assert entry["actor"] == ACTOR
    assert entry["tenant_id"] == str(tenant_id)
    assert "Не удалось удалить сообщение" in manager.dialog_data["notice"]

    message.delete = AsyncMock()

    async def boom(_message: Any) -> Any:
        raise TelegramAPIError(Mock(), "get_file down")

    monkeypatch.setattr(ui, "_download_media", boom)
    with capture_logs() as logs:
        await ui.media_received(cast(Any, message), Mock(), cast(Any, manager))
    entry = next(e for e in logs if e["event"] == "mailing_media_download_failed")
    assert entry["error_type"] == "TelegramAPIError"
    assert "get_file down" in entry["detail"]
    assert entry["actor"] == ACTOR


async def test_edit_marker_reset_by_enter_create() -> None:
    """Fix-wave C finding 7: edit -> back -> create must not update the old button."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    await env.press("Shop · 🔗 Ссылка")
    await env.press("✏️ Редактировать")
    await env.press("Назад")
    assert "Кнопка рассылки" in env.text()  # round 4: back from edit lands on the card
    await env.press("Назад")
    await env.press("➕ Добавить кнопку")
    await env.send("Другая")
    await env.press("🔗 Ссылка")
    await env.send("https://other.example")
    assert "Кнопка создана." in env.text()
    service.update_button.assert_not_awaited()
    service.create_button.assert_awaited_once()


async def test_button_edit_empty_input_keeps_current_values() -> None:
    """Round 4: an empty input on edit never wipes the stored label/target."""
    tenant = _tenant("Shop", "shop")
    stub = _button("Каталог", "category", "42")
    service = _service(tenant.id, buttons=[stub])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    await env.press("Каталог · 🏷 Категория")
    await env.press("✏️ Редактировать")
    await env.send("   ")  # empty label -> keeps «Каталог»
    await env.press("Категория")
    await env.send("   ")  # empty target -> keeps «42»
    assert "Кнопка обновлена." in env.text()
    assert stub.label == "Каталог"
    assert stub.target_value == "42"


async def test_button_edit_skip_all_steps_keeps_values() -> None:
    """Round 4: «Оставить текущее» on every step saves the unchanged values."""
    tenant = _tenant("Shop", "shop")
    button = _button()
    service = _service(tenant.id, buttons=[button])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    await env.press("Shop · 🔗 Ссылка")
    await env.press("✏️ Редактировать")
    assert "Текущее название: Shop" in env.text()
    await env.press("Оставить")  # label
    assert "Текущий тип: 🔗 Ссылка" in env.text()
    await env.press("Оставить")  # type
    assert "Текущая цель: https://shop.example" in env.text()
    await env.press("Оставить")  # target -> save
    assert "Кнопка обновлена." in env.text()
    assert "Кнопка рассылки" in env.text()  # saved -> card
    service.update_button.assert_awaited_once()
    assert service.update_button.await_args is not None
    assert service.update_button.await_args.kwargs == {
        "label": "Shop",
        "button_type": "link",
        "target_value": "https://shop.example",
    }


async def test_button_edit_change_only_url() -> None:
    tenant = _tenant("Shop", "shop")
    button = _button()
    service = _service(tenant.id, buttons=[button])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    await env.press("Shop · 🔗 Ссылка")
    await env.press("✏️ Редактировать")
    await env.press("Оставить")  # label
    await env.press("Оставить")  # type
    await env.send("https://new.example")
    assert "Кнопка обновлена." in env.text()
    assert button.label == "Shop"
    assert button.target_value == "https://new.example"
    assert "Цель: https://new.example" in env.text()


async def test_button_edit_back_from_every_step_returns_card() -> None:
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    await env.press("Shop · 🔗 Ссылка")
    await env.press("✏️ Редактировать")
    await env.press("Назад")  # label step
    assert "Кнопка рассылки" in env.text()
    await env.press("✏️ Редактировать")
    await env.send("Другое")
    await env.press("Назад")  # type step
    assert "Кнопка рассылки" in env.text()
    assert "Название: Shop" in env.text()  # the cancelled edit changed nothing
    await env.press("✏️ Редактировать")
    await env.press("Оставить")
    await env.press("Оставить")
    await env.press("Назад")  # target step
    assert "Кнопка рассылки" in env.text()
    service.update_button.assert_not_awaited()


async def test_keep_buttons_ignored_without_edit_marker() -> None:
    callback = AsyncMock()
    manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock())
    await buttons_ui.keep_label(callback, Mock(), cast(Any, manager))
    await buttons_ui.keep_type(callback, Mock(), cast(Any, manager))
    await buttons_ui.keep_target(callback, Mock(), cast(Any, manager))
    manager.switch_to.assert_not_awaited()
    assert callback.answer.await_count == 3  # wave D (B4): no hanging client spinner


async def test_empty_mailing_list_shows_placeholder() -> None:
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    assert "Рассылок пока нет." in env.text()


async def test_preview_button_url_invalid_gets_targeted_notice() -> None:
    from aiogram.exceptions import TelegramBadRequest

    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    bot = AsyncMock()
    # Round 5: the REAL aiogram description - the BUTTON_URL_INVALID token never appears.
    bot.send_message.side_effect = TelegramBadRequest(
        Mock(),
        "Telegram server says - Bad Request: inline keyboard button URL "
        "'https://localhost:8000' is invalid: Wrong HTTP URL",
    )
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await env.press("Без медиа")
    await env.press("Shop · link")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    assert "URL кнопки недействителен — замените URL кнопки." in env.text()
    assert "Telegram недоступен" not in env.text()


async def test_report_draft_edit_seeds_draft_and_keeps_media() -> None:
    """Round 4: the DRAFT card offers edit; seeding keeps text/buttons/media."""
    tenant = _tenant("Shop", "shop")
    link = _button()
    sender = _bot_row()
    draft = _mailing(
        tenant.id,
        status="DRAFT",
        total_recipients=0,
        sent_count=0,
        blocked_count=0,
        text="Старый текст",
        media_type="photo",
        media_ref=f"mailings/{tenant.id}/m/a.jpg",
        bot_id=sender.id,
        buttons_snapshot=[
            {
                "id": str(link.id),
                "label": link.label,
                "button_type": link.button_type,
                "target_value": link.target_value,
            }
        ],
    )
    service = _service(tenant.id, buttons=[link], bots=[sender], mailings=[draft])
    storage = AsyncMock()
    storage.get.return_value = b"img"
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(message_id=9100)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, storage=storage, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    assert "✏️ Редактировать" in env.buttons()
    await env.press("✏️ Редактировать")
    storage.get.assert_awaited_once_with(draft.media_ref)
    assert "Текущий текст:" in env.text()  # round 5: edit shows the current text
    await env.send("Новый текст")
    assert "Оставить медиа" in env.buttons()
    await env.press("Оставить медиа")
    assert "✅ Shop · link" in env.buttons()  # кнопки засижены из snapshot
    await env.press("Далее")
    await env.press("✅ Sender @sender_bot")
    service.update_draft.assert_awaited_once()
    assert service.update_draft.await_args is not None
    kwargs = service.update_draft.await_args.kwargs
    assert kwargs["text"] == "Новый текст"
    assert kwargs["media_type"] == "photo"
    assert kwargs["media"] == b"img"
    assert kwargs["media_filename"] == "a.jpg"
    assert kwargs["button_ids"] == [link.id]
    bot.send_photo.assert_awaited_once()  # превью с сохранённым медиа


async def test_report_non_draft_has_no_edit_and_forged_refused() -> None:
    tenant = _tenant("Shop", "shop")
    done = _mailing(tenant.id)
    service = _service(tenant.id, mailings=[done])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("⬅️ Назад")
    await env.press("📜 История")
    await env.press("✅ 12.12 00:00 · 4/5")
    assert "✏️ Редактировать" not in env.buttons()
    await env.forge("back", "back", "ml_edit")
    assert "Отправьте текст рассылки" not in env.text()
    service.update_draft.assert_not_awaited()


async def test_keep_media_hidden_without_media() -> None:
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    assert "Без медиа" in env.buttons()
    assert "Оставить медиа" not in env.buttons()


async def test_report_edit_storage_failure_stays_in_report() -> None:
    """Wave D (A1): StorageError is caught before DomainError - notice + log, no jump."""
    from app.shared_kernel.domain.exceptions import StorageError

    tenant = _tenant("Shop", "shop")
    draft = _mailing(
        tenant.id,
        status="DRAFT",
        total_recipients=0,
        sent_count=0,
        blocked_count=0,
        media_type="photo",
        media_ref="mailings/t/m/a.jpg",
    )
    service = _service(tenant.id, mailings=[draft])
    storage = AsyncMock()
    storage.get.side_effect = StorageError("minio down")
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, storage=storage)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    with capture_logs() as logs:
        await env.press("✏️ Редактировать")
    assert any(e["event"] == "mailing_edit_media_load_failed" for e in logs)
    assert "Хранилище недоступно. Повторите редактирование." in env.text()
    assert "Получателей" in env.text()  # stays in the report window
    service.update_draft.assert_not_awaited()


async def test_report_edit_draft_without_media_skips_storage() -> None:
    tenant = _tenant("Shop", "shop")
    draft = _mailing(tenant.id, status="DRAFT", total_recipients=0, sent_count=0, blocked_count=0)
    service = _service(tenant.id, mailings=[draft], bots=[_bot_row()])
    storage = AsyncMock()
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, storage=storage)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("✏️ Редактировать")
    storage.get.assert_not_awaited()
    await env.send("Новый текст")
    assert "Оставить медиа" not in env.buttons()


async def test_preview_edit_seeds_media_from_storage() -> None:
    """Wave D (B3): edit from preview seeds stored media; «Без медиа» is not forced."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    orig = service.create_mailing.side_effect

    async def create_media(actor: int, tid: UUID, **kw: Any) -> Any:
        mailing = await orig(actor, tid, **kw)
        mailing.media_type = "photo"
        mailing.media_ref = "mailings/t/m/a.jpg"
        return mailing

    service.create_mailing.side_effect = create_media
    storage = AsyncMock()
    storage.get.return_value = b"img"
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(message_id=9200)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, storage=storage, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await env.press("Без медиа")
    await env.press("Shop · link")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    assert "Предпросмотр отправлен выше" in env.text()
    await env.press("✏️ Редактировать")
    storage.get.assert_awaited_with("mailings/t/m/a.jpg")
    await env.send("Новый текст")
    assert "Оставить медиа" in env.buttons()
    await env.press("Оставить медиа")
    await env.press("Далее")
    await env.press("✅ Sender @sender_bot")
    service.update_draft.assert_awaited_once()
    assert service.update_draft.await_args is not None
    kwargs = service.update_draft.await_args.kwargs
    assert kwargs["media"] == b"img"
    assert kwargs["media_type"] == "photo"


async def test_stale_keep_target_callback_after_back_is_inert() -> None:
    """Wave D: a real keep callback replayed after cancel (marker cleared) changes nothing."""
    from tests.unit._master_bot_env import Forged

    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    await env.press("Shop · 🔗 Ссылка")
    await env.press("✏️ Редактировать")
    await env.press("Оставить")  # label
    await env.press("Оставить")  # type
    data = env._data("mb_keep_target")
    await env.press("Назад")  # cancel -> card, the edit marker is cleared
    await env.client.click(env.messages.last_message(), Forged(data))
    service.update_button.assert_not_awaited()
    assert "Кнопка рассылки" in env.text()


async def test_double_click_keep_target_updates_once() -> None:
    from tests.unit._master_bot_env import Forged

    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "🔘 Кнопки")
    await env.press("Shop · 🔗 Ссылка")
    await env.press("✏️ Редактировать")
    await env.press("Оставить")
    await env.press("Оставить")
    data = env._data("mb_keep_target")
    await env.client.click(env.messages.last_message(), Forged(data))
    assert "Кнопка обновлена." in env.text()
    await env.client.click(env.messages.last_message(), Forged(data))
    service.update_button.assert_awaited_once()


async def test_edit_text_step_prefill_skip_and_combined_save() -> None:
    """Round 5: the text step shows the full current text; skip keeps text+media+buttons."""
    tenant = _tenant("Shop", "shop")
    link = _button()
    sender = _bot_row()
    draft = _mailing(
        tenant.id,
        status="DRAFT",
        total_recipients=0,
        sent_count=0,
        blocked_count=0,
        text="Старый текст",
        media_type="photo",
        media_ref="mailings/t/m/a.jpg",
        bot_id=sender.id,
        buttons_snapshot=[
            {
                "id": str(link.id),
                "label": link.label,
                "button_type": link.button_type,
                "target_value": link.target_value,
            }
        ],
    )
    service = _service(tenant.id, buttons=[link], bots=[sender], mailings=[draft])
    storage = AsyncMock()
    storage.get.return_value = b"img"
    bot = AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(message_id=9300)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, storage=storage, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("✏️ Редактировать")
    assert "Текущий текст:" in env.text()
    assert "Старый текст" in env.text()
    assert "Оставить" in env.buttons()
    await env.press("Оставить")  # text skip
    await env.press("Оставить медиа")
    await env.press("Далее")
    await env.press("✅ Sender @sender_bot")
    service.update_draft.assert_awaited_once()
    assert service.update_draft.await_args is not None
    kwargs = service.update_draft.await_args.kwargs
    assert kwargs["text"] == "Старый текст"
    assert kwargs["media"] == b"img"
    assert kwargs["button_ids"] == [link.id]


async def test_edit_text_empty_input_keeps_current() -> None:
    tenant = _tenant("Shop", "shop")
    draft = _mailing(
        tenant.id,
        status="DRAFT",
        total_recipients=0,
        sent_count=0,
        blocked_count=0,
        text="Старый текст",
    )
    service = _service(tenant.id, mailings=[draft], bots=[_bot_row()])
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9302)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("✏️ Редактировать")
    await env.send("   ")  # empty input must not wipe the current text
    assert "Без медиа" in env.buttons()
    await env.press("Без медиа")
    await env.press("Далее")
    # the fake draft's bot_id is not the listed sender: no ✅ mark, plain click
    await env.press("Sender @sender_bot")
    service.update_draft.assert_awaited_once()
    assert service.update_draft.await_args is not None
    assert service.update_draft.await_args.kwargs["text"] == "Старый текст"


async def test_create_text_step_has_no_prefill_or_skip() -> None:
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    assert "Отправьте текст рассылки:" in env.text()
    assert "Текущий текст" not in env.text()
    assert "Оставить" not in env.buttons()
    await env.send("Привет")
    assert "Без медиа" in env.buttons()


async def test_keep_text_forged_without_marker_answers_only() -> None:
    callback = AsyncMock()
    manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock())
    await ui.keep_text(callback, Mock(), cast(Any, manager))
    manager.switch_to.assert_not_awaited()
    callback.answer.assert_awaited_once()


async def test_stale_keep_text_callback_after_save_is_inert() -> None:
    from tests.unit._master_bot_env import Forged

    tenant = _tenant("Shop", "shop")
    draft = _mailing(tenant.id, status="DRAFT", total_recipients=0, sent_count=0, blocked_count=0)
    service = _service(tenant.id, mailings=[draft], bots=[_bot_row()])
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9301)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("✏️ Редактировать")
    data = env._data("ml_keep_text")
    await env.send("Новый текст")
    await env.press("Без медиа")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    service.update_draft.assert_awaited_once()
    await env.client.click(env.messages.last_message(), Forged(data))
    service.update_draft.assert_awaited_once()  # the replayed keep changes nothing


async def test_preview_bad_request_without_url_pattern_gets_generic_notice() -> None:
    from aiogram.exceptions import TelegramBadRequest

    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramBadRequest(Mock(), "Bad Request: message text is empty")
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await env.press("Без медиа")
    await env.press("Shop · link")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    assert "Telegram недоступен" in env.text()
    assert "URL кнопки недействителен" not in env.text()


async def test_edit_text_prompt_truncates_long_draft() -> None:
    """Review fix 1: a 4096-char draft must not blow the Telegram message limit."""
    tenant = _tenant("Shop", "shop")
    draft = _mailing(
        tenant.id,
        status="DRAFT",
        total_recipients=0,
        sent_count=0,
        blocked_count=0,
        text="X" * 4096,
    )
    service = _service(tenant.id, mailings=[draft], bots=[_bot_row()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("✏️ Редактировать")
    assert "Текущий текст:" in env.text()
    assert "показаны первые 3500 символов" in env.text()
    assert "X" * 3501 not in env.text()
    assert len(env.text()) <= 4096


async def test_preview_url_notice_matches_description_without_quoted_url() -> None:
    from aiogram.exceptions import TelegramBadRequest

    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    bot = AsyncMock()
    bot.send_message.side_effect = TelegramBadRequest(Mock(), "Bad Request: button URL is invalid")
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await env.press("Без медиа")
    await env.press("Shop · link")
    await env.press("Далее")
    await env.press("Sender @sender_bot")
    assert "URL кнопки недействителен — замените URL кнопки." in env.text()


async def test_edit_back_clears_marker_and_reentry_reseeds() -> None:
    """Review fix 3: «Назад» from an edit step cancels the edit (marker cleared)."""
    from tests.unit._master_bot_env import Forged

    tenant = _tenant("Shop", "shop")
    draft = _mailing(
        tenant.id,
        status="DRAFT",
        total_recipients=0,
        sent_count=0,
        blocked_count=0,
        text="Старый текст",
    )
    service = _service(tenant.id, mailings=[draft], bots=[_bot_row()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("✏️ Редактировать")
    data = env._data("ml_keep_text")
    await env.press("Назад")
    assert "➕ Новая рассылка" in env.buttons()  # back on the list
    await env.client.click(env.messages.last_message(), Forged(data))
    assert "➕ Новая рассылка" in env.buttons()  # the replayed keep is inert
    service.update_draft.assert_not_awaited()
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("✏️ Редактировать")
    assert "Текущий текст:" in env.text()  # re-entry seeds the prefill again
    assert "Старый текст" in env.text()
    assert "Оставить" in env.buttons()


async def test_bot_step_marks_current_and_keep_saves() -> None:
    """Approved extension: ✅ on the seeded sender + «Оставить текущего» saves the draft."""
    tenant = _tenant("Shop", "shop")
    sender = _bot_row()
    draft = _mailing(
        tenant.id,
        status="DRAFT",
        total_recipients=0,
        sent_count=0,
        blocked_count=0,
        text="Старый текст",
        bot_id=sender.id,
    )
    service = _service(tenant.id, mailings=[draft], bots=[sender])
    bot = AsyncMock()
    bot.send_message.return_value = SimpleNamespace(message_id=9400)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("✏️ Редактировать")
    await env.press("Оставить")  # text skip
    await env.press("Без медиа")
    await env.press("Далее")
    assert "✅ Sender @sender_bot" in env.buttons()
    assert "Оставить бота" in env.buttons()
    await env.press("Оставить бота")
    service.update_draft.assert_awaited_once()
    assert service.update_draft.await_args is not None
    assert service.update_draft.await_args.kwargs["bot_id"] == sender.id
    assert "Предпросмотр отправлен выше" in env.text()


async def test_keep_bot_forged_without_marker_answers_only() -> None:
    callback = AsyncMock()
    manager = SimpleNamespace(dialog_data={}, switch_to=AsyncMock())
    await ui.keep_bot(callback, Mock(), cast(Any, manager))
    manager.switch_to.assert_not_awaited()
    callback.answer.assert_awaited_once()


async def test_create_bot_step_has_no_mark_or_keep() -> None:
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, bots=[_bot_row()])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await env.press("Без медиа")
    await env.press("Далее")
    assert "Sender @sender_bot" in env.buttons()
    assert not any("✅" in b for b in env.buttons())
    assert "Оставить бота" not in env.buttons()


# --- round 6: media step hygiene ---------------------------------------------------------


class _MediaBot(FakeBot):
    """FakeBot that records DeleteMessage calls and can fail chosen message ids."""

    def __init__(self, *, fail: set[int] | None = None) -> None:
        super().__init__()  # type: ignore[no-untyped-call]
        self.deleted: list[int] = []
        self.fail = fail or set()
        #: F6/BF3: the replies to the user's text / media inputs (``Message.reply``).
        self.replies: list[str] = []

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        if isinstance(method, AnswerCallbackQuery):
            return True
        if isinstance(method, SendMessage):
            self.replies.append(str(method.text or ""))
            return True
        if isinstance(method, DeleteMessage):
            if method.message_id in self.fail:
                raise TelegramAPIError(method, "message to delete not found")
            self.deleted.append(method.message_id)
            return True
        raise RuntimeError(f"unexpected telegram call: {type(method).__name__}")


async def _send_photo(env: Env, message_id: int, *, media_group_id: str | None = None) -> None:
    client = env.client
    message = Message(
        message_id=message_id,
        date=datetime.fromtimestamp(1234567890),
        chat=client.chat,
        from_user=client.user,
        photo=[
            PhotoSize(file_id=f"f{message_id}", file_unique_id=f"u{message_id}", width=8, height=8)
        ],
        media_group_id=media_group_id,
    ).as_(client.bot)
    await client.dp.feed_update(client.bot, Update(update_id=10000 + message_id, message=message))


async def test_two_photos_in_create_both_deleted_first_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 6: the second photo arrives after the switch to buttons — still deleted."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()])
    bot = _MediaBot()
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    download = AsyncMock(return_value=("photo", "a.jpg", b"img"))
    monkeypatch.setattr(ui, "_download_media", download)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await _send_photo(env, 901)
    assert "Выберите кнопки рассылки:" in env.text()
    await _send_photo(env, 902)
    assert bot.deleted == [901, 902]
    download.assert_awaited_once()
    assert download.await_args is not None
    assert download.await_args.args[0].message_id == 901  # media = the first photo
    # once the user interacts with the buttons step, later media is not touched
    await env.press("Shop · link")
    await _send_photo(env, 903)
    assert bot.deleted == [901, 902]


async def test_album_of_two_photos_both_deleted_first_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 6: every album item is deleted; the accepted media stays the first one."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()])
    bot = _MediaBot()
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    download = AsyncMock(return_value=("photo", "a.jpg", b"img"))
    monkeypatch.setattr(ui, "_download_media", download)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await _send_photo(env, 901, media_group_id="grp1")
    await _send_photo(env, 902, media_group_id="grp1")
    assert bot.deleted == [901, 902]
    download.assert_awaited_once()
    assert download.await_args is not None
    assert download.await_args.args[0].message_id == 901


async def test_photo_after_next_or_back_is_not_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Review polish: «Далее» clears the flag; stepwise «Назад» keeps the draft and
    clears the markers only when leaving the constructor from its first step."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()], bots=[_bot_row()])
    bot = _MediaBot()
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    download = AsyncMock(return_value=("photo", "a.jpg", b"img"))
    monkeypatch.setattr(ui, "_download_media", download)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await _send_photo(env, 901)
    await env.press("Далее")  # buttons_next clears the hygiene flag
    await _send_photo(env, 902)
    assert bot.deleted == [901]
    await env.press("Назад")  # bot -> buttons (stepwise back)
    assert "Выберите кнопки рассылки:" in env.text()
    await env.press("Назад")  # buttons -> media
    await env.press("Назад")  # media -> text
    await env.press("Назад")  # text -> list: create_back clears the markers
    await _send_photo(env, 904)
    assert bot.deleted == [901]


async def test_second_photo_delete_failure_logs_and_survives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Round 6: a failed late deletion is logged best effort; the flow does not crash."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()])
    bot = _MediaBot(fail={902})
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    download = AsyncMock(return_value=("photo", "a.jpg", b"img"))
    monkeypatch.setattr(ui, "_download_media", download)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    await _send_photo(env, 901)
    with capture_logs() as logs:
        await _send_photo(env, 902)
    entry = next(e for e in logs if e["event"] == "mailing_media_message_delete_failed")
    assert entry["error_type"] == "TelegramAPIError"
    assert entry["step"] == "hygiene"
    assert entry["actor"] == ACTOR
    assert bot.deleted == [901]
    download.assert_awaited_once()
    assert "Выберите кнопки рассылки:" in env.text()  # still on the buttons step


async def test_two_photos_in_edit_both_deleted_first_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 6: the edit flow shares the media step — the same hygiene applies."""
    tenant = _tenant("Shop", "shop")
    draft = _mailing(tenant.id, status="DRAFT", total_recipients=0, sent_count=0, blocked_count=0)
    service = _service(tenant.id, mailings=[draft], buttons=[_button()])
    bot = _MediaBot()
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    download = AsyncMock(return_value=("photo", "a.jpg", b"img"))
    monkeypatch.setattr(ui, "_download_media", download)
    await _open(env, "📢 Рассылки")
    await env.press("📝 12.12 00:00 · 0/0")
    await env.press("✏️ Редактировать")
    await env.send("Новый текст")
    await _send_photo(env, 901)
    await _send_photo(env, 902)
    assert bot.deleted == [901, 902]
    download.assert_awaited_once()
    assert download.await_args is not None
    assert download.await_args.args[0].message_id == 901


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("text", "unsupported_kind"),
        ("oversized", "too_large_for_bot_api"),
        ("no_bot", "telegram_unavailable"),
    ],
)
async def test_download_media_names_the_reason(kind: str, reason: str) -> None:
    """Error-fix: every refusal of the helper is ``MediaNotAccepted`` with a reason for the log
    and its own fixed text for the user; nothing is downloaded in these branches."""
    photo = None
    if kind == "oversized":
        photo = [SimpleNamespace(file_id="f", file_size=ui.UI_MEDIA_MAX_BYTES + 1)]
    elif kind == "no_bot":
        photo = [SimpleNamespace(file_id="f", file_size=1)]
    bot = None if kind == "no_bot" else AsyncMock()
    message = SimpleNamespace(photo=photo, video=None, animation=None, document=None, bot=bot)
    with pytest.raises(ui.MediaNotAccepted) as rejected:
        await ui._download_media(cast(Any, message))
    assert rejected.value.reason == reason and str(rejected.value) == rejected.value.text
    if bot is not None:
        bot.get_file.assert_not_awaited()


async def test_media_refusal_shows_the_reason_text_and_logs_the_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Error-fix: the user sees the text of the concrete refusal (not the generic one), the
    log names its reason; the refused media is still removed from the chat."""
    tenant = _tenant("Shop", "shop")
    service = _service(tenant.id, buttons=[_button()])
    bot = _MediaBot()
    env = Env(_snapshot(tenant), [tenant], mailing_service=service, bot=bot)
    text = "Файл больше 20 МБ — Bot API не отдаст его. Уменьшите файл."
    download = AsyncMock(side_effect=ui.MediaNotAccepted("too_large_for_bot_api", text))
    monkeypatch.setattr(ui, "_download_media", download)
    await _open(env, "📢 Рассылки")
    await env.press("➕ Новая рассылка")
    await env.send("Привет")
    with capture_logs() as logs:
        await _send_photo(env, 911)
    assert text in env.text() and "Медиа не принято" not in env.text()
    event = next(log for log in logs if log["event"] == "mailing_media_rejected")
    assert event["reason"] == "too_large_for_bot_api"
    assert bot.deleted == [911]  # the refused media is removed from the chat
    assert bot.replies == [text]  # and answered with one reply quoting it


async def test_report_card_lists_dropped_and_invalid_buttons() -> None:
    """F19 R28 (TP-5): tombstones -> «Пропущено удалённых кнопок»; the «невалидных» line is
    a live re-validation shown for a non-DRAFT mailing only; nothing when both are 0."""
    tenant = _tenant("Shop", "shop")
    tombstone = {
        "id": str(uuid4()),
        "label": "Каталог",
        "button_type": "category",
        "target_value": "42",
        "dropped": True,
    }
    live = {
        "id": str(uuid4()),
        "label": "Товар",
        "button_type": "product",
        "target_value": str(uuid4()),
    }

    draft = _mailing(tenant.id, status="DRAFT", buttons_snapshot=[tombstone, live])
    service = _service(tenant.id, mailings=[draft])
    service.count_invalid_buttons = AsyncMock(return_value=1)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press(r".*· 4/5", regex=True)
    assert "Пропущено удалённых кнопок: 1." in env.text()
    assert "Пропущено невалидных кнопок" not in env.text()  # DRAFT: no delivery-time line
    service.count_invalid_buttons.assert_not_awaited()

    done = _mailing(tenant.id, status="COMPLETED", buttons_snapshot=[tombstone, live])
    service = _service(tenant.id, mailings=[done])
    service.count_invalid_buttons = AsyncMock(return_value=1)
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("⬅️ Назад")
    await env.press("📜 История")
    await env.press(r".*· 4/5", regex=True)
    assert "Пропущено удалённых кнопок: 1." in env.text()
    assert "Пропущено невалидных кнопок: 1." in env.text()

    clean = _mailing(tenant.id, status="COMPLETED")
    service = _service(tenant.id, mailings=[clean])
    env = Env(_snapshot(tenant), [tenant], mailing_service=service)
    await _open(env, "📢 Рассылки")
    await env.press("⬅️ Назад")
    await env.press("📜 История")
    await env.press(r".*· 4/5", regex=True)
    assert "Пропущено" not in env.text()
