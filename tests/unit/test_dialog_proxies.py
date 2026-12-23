"""Acceptance checks for the proxy section via aiogram-dialog test_tools."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock
from uuid import UUID, uuid4

import pytest
from aiogram.exceptions import ClientDecodeError, TelegramBadRequest
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import DeleteMessage
from aiogram.types import Message
from aiogram_dialog import setup_dialogs
from aiogram_dialog.context.storage import StorageProxy
from aiogram_dialog.test_tools import BotClient
from structlog.testing import capture_logs

from app.entrypoints.master_bot import app as master_app
from app.entrypoints.master_bot.middlewares import AuthMiddleware, MaintenanceMiddleware
from app.entrypoints.master_bot.texts import Texts
from app.modules.bot_manager.models import (
    PROXY_STATUS_ACTIVE,
    PROXY_STATUS_BANNED,
    PROXY_STATUS_QUARANTINE,
)
from app.modules.bot_manager.presentation.tg_master import proxies
from app.modules.bot_manager.presentation.tg_master.states import ProxiesSG
from app.modules.bot_manager.proxy_service import (
    INVALID_PROXY_URL,
    PROXY_CAPACITY_BELOW_LOAD,
    PROXY_EXISTS,
    PROXY_IN_USE,
    PROXY_STATUS_CHANGED,
    ProxyPoolService,
    ProxySummary,
    ProxyVersion,
)
from app.modules.iam.permissions import PROXIES_MANAGE, SETTINGS_MANAGE
from app.modules.iam.snapshot import PermissionSnapshot
from app.shared_kernel.domain.exceptions import DomainError, PermissionDeniedError
from app.shared_kernel.presentation.tg_master.common import set_notice
from tests.unit._master_bot_env import ACTOR, VIEWER, Env, Forged

pytestmark = pytest.mark.req("R-II.14")

_SECRET = "socks5://sample-login:sample-password@proxy.invalid:1080"
_ADDRESS = "socks5://proxy.invalid:1080"
_MOMENT = datetime(2026, 1, 2, 3, 4, tzinfo=UTC)
_STALE = "Карточка прокси устарела. Повторите действие."


@pytest.fixture
def proxy() -> ProxySummary:
    return ProxySummary(
        id=uuid4(),
        label="Тестовый прокси",
        masked_url=_ADDRESS,
        version=ProxyVersion(PROXY_STATUS_ACTIVE, _MOMENT),
        strike_count=2,
        bot_count=3,
        bot_limit=20,
        last_ban_at=_MOMENT,
        purpose="store_bot",
        max_bindings=20,
        reserved=False,
    )


async def _open(
    *proxies: ProxySummary, purpose: str | None = "Боты магазина", proxy_limit: int = 37
) -> tuple[Env, AsyncMock]:
    service = AsyncMock(spec=ProxyPoolService)
    service.list_proxies.return_value = list(proxies)
    index = {proxy.id: proxy for proxy in proxies}

    async def get(proxy_id: UUID, actor: int) -> ProxySummary:
        assert actor == ACTOR
        return index[proxy_id]

    service.get_proxy.side_effect = get
    env = Env(
        PermissionSnapshot(user_id=uuid4(), global_allow=frozenset({PROXIES_MANAGE})),
        proxy_pool_service=service,
        proxy_limit=proxy_limit,
    )
    await env.start()
    await env.press("Прокси")
    if purpose is not None:
        await env.press(purpose)
        service.list_proxies.assert_awaited_once_with(ACTOR)
    return env, service


def _assert_no_secret(*surfaces: str) -> None:
    for surface in surfaces:
        assert _SECRET not in surface
        assert "sample-login" not in surface
        assert "sample-password" not in surface


def _assert_no_fsm_secret(env: Env) -> None:
    storage = env.client.dp.fsm.storage
    assert isinstance(storage, MemoryStorage)
    _assert_no_secret(repr(storage.storage))


def _assert_secret_is_hidden(env: Env) -> None:
    _assert_no_secret(env.text(), "\n".join(env.buttons()))
    _assert_no_fsm_secret(env)


async def _open_card(env: Env, proxy: ProxySummary) -> None:
    await env.client.click(env.messages.last_message(), Forged(env._data(f"px:{proxy.id.hex}")))


async def test_proxy_menu_requires_global_permission() -> None:
    service = AsyncMock(spec=ProxyPoolService)
    env = Env(VIEWER, proxy_pool_service=service)
    await env.start()
    assert "Прокси" not in env.buttons()
    await env.forge("logs", "logs", "proxies")
    service.list_proxies.assert_not_awaited()


async def test_proxy_list_and_card_render_masked_details(proxy: ProxySummary) -> None:
    legacy = replace(proxy, id=uuid4(), label=_SECRET)
    env, service = await _open(proxy, legacy)
    details = "Боты магазина\n🟢 —\n" + (
        f"{_ADDRESS}\nштрафы: 2\nботы: 3/20\nбан: 02.01.2026 03:04 UTC"
    )
    assert f"🟢 — {proxy.label} ⚡2 3/20" in env.buttons()
    assert "🟢 — — ⚡2 3/20" in env.buttons()
    _assert_secret_is_hidden(env)

    await env.press("🟢 — — ⚡2 3/20")
    service.get_proxy.assert_awaited_with(legacy.id, ACTOR)
    assert env.text() == "<b>Прокси</b>\n" + details
    _assert_secret_is_hidden(env)


@pytest.mark.parametrize("window", ["list", "card"])
async def test_open_proxy_dialog_hides_data_when_read_is_denied(
    proxy: ProxySummary, window: str
) -> None:
    env, service = await _open(proxy)
    if window == "list":
        await _open_card(env, proxy)
        service.list_proxies.side_effect = PermissionDeniedError("internal detail")
        await env.press("Назад")
        service.list_proxies.assert_awaited_with(ACTOR)
        assert "➕ Добавить прокси" not in env.buttons()
    else:
        await _open_card(env, proxy)
        service.get_proxy.side_effect = PermissionDeniedError("internal detail")
        await env.press("Заблокировать")
        service.get_proxy.assert_awaited_with(proxy.id, ACTOR)
        assert "✅ Да" not in env.buttons()
        service.ban.assert_not_awaited()
        # A denied callback also refreshes the window through its getter.
        assert "Заблокировать" not in env.buttons()
    assert "Нет доступа." in env.text()
    assert _ADDRESS not in env.text() + repr(env.buttons())
    assert "internal detail" not in env.text()


async def test_proxy_input_deletes_before_add_and_renders_masked(
    monkeypatch: pytest.MonkeyPatch, proxy: ProxySummary
) -> None:
    env, service = await _open(proxy)
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(Message, "delete", delete)

    async def add(url: str, label: str, actor: int, *, purpose: str, max_bindings: int) -> UUID:
        delete.assert_awaited_once()
        assert (url, label, actor) == (_SECRET, proxy.label, ACTOR)
        assert (purpose, max_bindings) == ("store_bot", 20)
        _assert_no_fsm_secret(env)
        return proxy.id

    service.add.side_effect = add
    await env.press("➕ Добавить прокси")
    await env.send(_SECRET)  # Wrong step: never a label.
    assert "Некорректное название" in env.text()
    _assert_secret_is_hidden(env)
    delete.assert_awaited_once()
    delete.reset_mock()
    service.add.assert_not_awaited()
    await env.send(proxy.label or "")
    await env.send("20")
    await env.send(_SECRET)
    service.add.assert_awaited_once()
    assert _ADDRESS in env.text()
    _assert_secret_is_hidden(env)


@pytest.mark.parametrize("api_error", [False, True])
async def test_proxy_input_does_not_write_when_delete_fails(
    monkeypatch: pytest.MonkeyPatch, api_error: bool
) -> None:
    env, service = await _open()
    delete = AsyncMock(return_value=False)
    if api_error:
        delete.side_effect = TelegramBadRequest(DeleteMessage(chat_id=ACTOR, message_id=1), _SECRET)
    monkeypatch.setattr(Message, "delete", delete)
    await env.press("➕ Добавить прокси")
    await env.send("Тестовый прокси")
    await env.send("20")
    await env.send(f"/start {_SECRET}")
    delete.assert_awaited_once()
    service.add.assert_not_awaited()
    assert "Не удалось удалить сообщение" in env.text()
    assert "Отправьте URL прокси" in env.text()
    _assert_secret_is_hidden(env)


async def test_add_url_prompt_shows_examples_and_deletion_notice() -> None:
    """Customer feedback: the URL prompt shows both scheme examples and the deletion note."""
    env, service = await _open()
    await env.press("➕ Добавить прокси")
    await env.send("Тестовый прокси")
    await env.send("20")
    text = env.text()
    assert "Отправьте URL прокси:" in text
    assert "http://login:password@ip:port" in text
    assert "socks5://login:password@ip:port" in text
    assert "Сообщение будет удалено перед сохранением." in text


@pytest.mark.parametrize("case", ["deleted", "telegram_refused", "ordinary_window"])
async def test_maintenance_deletes_only_pending_proxy_url(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    env, service = await _open()
    assert env.snapshot.decide(PROXIES_MANAGE).allowed
    assert not env.snapshot.decide(SETTINGS_MANAGE).allowed
    loader = AsyncMock(return_value=env.snapshot)
    gate = AsyncMock()
    gate.is_on.return_value = False
    env.client.dp.update.outer_middleware(AuthMiddleware(loader))
    env.client.dp.update.outer_middleware(MaintenanceMiddleware(gate))
    if case != "ordinary_window":
        await env.press("➕ Добавить прокси")
        await env.send("Тестовый прокси")
        await env.send("20")
        assert "Отправьте URL прокси" in env.text()
    else:
        assert "Пул прокси пуст." in env.text()

    gate.is_on.return_value = True
    delete, send_stub = AsyncMock(return_value=True), AsyncMock()
    message_id = env.client.last_message_id + 1
    if case == "telegram_refused":
        delete.side_effect = TelegramBadRequest(
            DeleteMessage(chat_id=ACTOR, message_id=message_id), _SECRET
        )
    monkeypatch.setattr(env.client.bot, "delete_message", delete)
    monkeypatch.setattr(env.client.bot, "send_message", send_stub)
    service.reset_mock()
    await env.client.send(_SECRET)

    loader.assert_awaited_with(ACTOR)
    assert service.mock_calls == []
    expected = Texts.maintenance()
    if case == "ordinary_window":
        delete.assert_not_awaited()
    else:
        delete.assert_awaited_once_with(ACTOR, message_id)
        if case == "telegram_refused":
            expected += "\n\nНе удалось удалить сообщение. Удалите его вручную."
    send_stub.assert_awaited_once_with(ACTOR, expected)
    _assert_no_secret(send_stub.call_args.args[1])
    _assert_no_fsm_secret(env)


@pytest.mark.parametrize(
    ("text", "should_delete", "force_parse_error"),
    [
        (_SECRET.replace("@", "@["), True, False),
        ("so\tck\rs\n5://proxy.invalid:1080", True, True),
        ("Тестовый прокси @ склад", False, False),
        ("Тестовый прокси @ склад", False, True),
    ],
    ids=["unparseable_url", "normalized_url", "invalid_label", "invalid_label_fallback"],
)
async def test_proxy_label_step_deletes_malformed_url_but_not_ordinary_label(
    monkeypatch: pytest.MonkeyPatch, text: str, should_delete: bool, force_parse_error: bool
) -> None:
    if force_parse_error:
        parse = Mock(side_effect=ValueError("synthetic parser error"))
        monkeypatch.setattr(proxies, "urlsplit", parse)
    env, service = await _open()
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(Message, "delete", delete)
    await env.press("➕ Добавить прокси")
    await env.send(text)

    if force_parse_error:
        parse.assert_called_once_with(text)
    if should_delete:
        delete.assert_awaited_once()
    else:
        delete.assert_not_awaited()
    service.add.assert_not_awaited()
    assert "Некорректное название" in env.text()
    assert "Введите название прокси" in env.text()
    _assert_secret_is_hidden(env)


async def test_proxy_delete_decode_error_does_not_write_or_log_response(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env, service = await _open()
    detail = "synthetic decode detail"
    delete = AsyncMock(side_effect=ClientDecodeError(detail, ValueError(detail), {"url": _SECRET}))
    monkeypatch.setattr(Message, "delete", delete)
    await env.press("➕ Добавить прокси")
    await env.send("Тестовый прокси")
    await env.send("20")
    with capture_logs() as logs:
        await env.send(_SECRET)

    delete.assert_awaited_once()
    service.add.assert_not_awaited()
    assert "Не удалось удалить сообщение. Удалите его вручную и повторите ввод." in env.text()
    assert "Отправьте URL прокси" in env.text()
    diagnostic = repr(logs) + caplog.text
    _assert_no_secret(diagnostic)
    assert detail not in diagnostic + env.text()
    assert all("exc_info" not in entry and "exception" not in entry for entry in logs)
    assert all(record.exc_info is None for record in caplog.records)
    _assert_secret_is_hidden(env)


@pytest.mark.parametrize("case", ["auth_denied", "state_changes_under_lock", "deletion_holds_lock"])
async def test_dispatcher_maintenance_respects_auth_and_dialog_lock(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Keep production router, middleware order and dialog setup; only replace I/O.
    setup = Mock(wraps=setup_dialogs)
    monkeypatch.setattr(master_app, "setup_dialogs", setup)
    storage = MemoryStorage()
    monkeypatch.setattr(master_app, "RedisStorage", Mock(return_value=storage))
    admitted = PermissionSnapshot(user_id=uuid4(), global_allow=frozenset({PROXIES_MANAGE}))
    loader = AsyncMock(return_value=admitted)
    at_gate = asyncio.Event()

    async def maintenance_on() -> bool:
        at_gate.set()
        return True

    gate = Mock(is_on=AsyncMock(side_effect=maintenance_on))
    service = AsyncMock(spec=ProxyPoolService)
    container = MagicMock()
    container.return_value.__aenter__.return_value.get = AsyncMock(return_value=service)
    activity = Mock()
    dispatcher = master_app.build_dispatcher(
        redis=Mock(),
        container=container,
        loader=loader,
        gate=gate,
        activity=activity,
        telegram_bot_id=1,
    )
    client = BotClient(dispatcher, user_id=ACTOR, chat_id=ACTOR)
    delete, send = AsyncMock(return_value=True), AsyncMock()
    monkeypatch.setattr(client.bot, "delete_message", delete)
    monkeypatch.setattr(client.bot, "send_message", send)

    # Seed the open input step and acquire the lock using the isolation supplied to dialogs.
    dialog_storage = StorageProxy(
        storage=storage,
        events_isolation=setup.call_args.kwargs["events_isolation"],
        bot=client.bot,
        user_id=ACTOR,
        chat_id=ACTOR,
        thread_id=None,
        business_connection_id=None,
        state_groups={ProxiesSG.__name__: ProxiesSG},
    )
    stack = await dialog_storage.load_stack()
    try:
        context = stack.push(ProxiesSG.add_url, None)
        context.dialog_data["label"] = "Тестовый прокси"
        await dialog_storage.save_context(context)
        await dialog_storage.save_stack(stack)
    finally:
        await dialog_storage.unlock()  # type: ignore[no-untyped-call]

    if case == "auth_denied":
        loader.return_value = PermissionSnapshot(user_id=None)
        await client.send(_SECRET)
        loader.assert_awaited_once_with(ACTOR)
        gate.is_on.assert_not_awaited()
        send.assert_not_awaited()
        delete.assert_not_awaited()
        assert service.mock_calls == []
        activity.log.assert_not_called()
        # Positive control: the same open step deletes when Auth admits the operator.
        loader.return_value = admitted
        await client.send(_SECRET)
        delete.assert_awaited_once_with(ACTOR, client.last_message_id)
        activity.log.assert_called_once()
    elif case == "deletion_holds_lock":
        deleting, finish_delete, deleted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        acquiring, acquired = asyncio.Event(), asyncio.Event()

        async def pause_delete(chat_id: int, message_id: int) -> bool:
            deleting.set()
            await finish_delete.wait()
            deleted.set()
            return True

        async def compete_for_lock() -> None:
            acquiring.set()
            try:
                await dialog_storage.load_stack()
                assert deleted.is_set(), "dialog acquired its FSM lock before deletion finished"
                acquired.set()
            finally:
                await dialog_storage.unlock()  # type: ignore[no-untyped-call]

        delete.side_effect = pause_delete
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            tasks.create_task(client.send(_SECRET))
            try:
                await deleting.wait()
                tasks.create_task(compete_for_lock())
                await acquiring.wait()
                assert not deleted.is_set()
                assert not acquired.is_set()
            finally:
                finish_delete.set()
            await acquired.wait()
        delete.assert_awaited_once_with(ACTOR, client.last_message_id)
    else:
        async with asyncio.TaskGroup() as tasks:
            await dialog_storage.load_stack()
            try:
                update = tasks.create_task(client.send(_SECRET))
                await asyncio.wait_for(at_gate.wait(), timeout=2)
                assert not update.done()
                send.assert_not_awaited()
                delete.assert_not_awaited()
                context.state = ProxiesSG.add_label
                await dialog_storage.save_context(context)
            finally:
                await dialog_storage.unlock()  # type: ignore[no-untyped-call]
            await asyncio.wait_for(update, timeout=2)
        delete.assert_not_awaited()

    send.assert_awaited_once_with(ACTOR, Texts.maintenance())
    assert service.mock_calls == []
    _assert_no_secret(repr(storage.storage))


async def test_proxy_url_on_label_step_stays_unsaved_when_telegram_refuses_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env, service = await _open()
    delete = AsyncMock(
        side_effect=TelegramBadRequest(DeleteMessage(chat_id=ACTOR, message_id=1), _SECRET)
    )
    monkeypatch.setattr(Message, "delete", delete)
    await env.press("➕ Добавить прокси")
    await env.send(_SECRET.replace("socks5://", "ftp://"))

    delete.assert_awaited_once()
    service.add.assert_not_awaited()
    assert "Некорректное название прокси. Не вводите здесь URL." in env.text()
    assert "Не удалось удалить сообщение. Удалите его вручную." in env.text()
    assert "Введите название прокси" in env.text()
    _assert_secret_is_hidden(env)


async def test_unexpected_proxy_add_error_is_logged_without_secret_or_traceback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env, service = await _open()
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(Message, "delete", delete)

    async def fail(url: str, label: str, actor: int, *, purpose: str, max_bindings: int) -> UUID:
        delete.assert_awaited_once()
        raise RuntimeError(f"synthetic add failure: {url}")

    service.add.side_effect = fail
    await env.press("➕ Добавить прокси")
    await env.send("Тестовый прокси")
    await env.send("20")
    with capture_logs() as logs:
        await env.send(_SECRET)

    delete.assert_awaited_once()
    service.add.assert_awaited_once_with(
        _SECRET, "Тестовый прокси", ACTOR, purpose="store_bot", max_bindings=20
    )
    assert [log for log in logs if log["event"] == "proxy_url_input_failed"] == [
        {"event": "proxy_url_input_failed", "log_level": "warning"}
    ]
    _assert_no_secret(repr(logs), caplog.text)
    assert all("exc_info" not in log and "exception" not in log for log in logs)
    assert all(record.exc_info is None for record in caplog.records)
    assert "Traceback" not in repr(logs) + caplog.text
    assert "Не удалось выполнить действие." in env.text()
    assert "Отправьте URL прокси" in env.text()
    assert "synthetic add failure" not in env.text()
    _assert_secret_is_hidden(env)


@pytest.mark.parametrize(
    ("code", "notice"),
    [
        (INVALID_PROXY_URL, "Неверный адрес прокси. Допустимые схемы: socks5, socks4 и http."),
        (PROXY_EXISTS, "Такой прокси уже добавлен."),
    ],
)
async def test_proxy_add_errors_are_localized_without_echoing_input(
    monkeypatch: pytest.MonkeyPatch, code: str, notice: str
) -> None:
    env, service = await _open()
    delete = AsyncMock(return_value=True)
    monkeypatch.setattr(Message, "delete", delete)
    service.add.side_effect = DomainError(_SECRET, code=code)
    label = "Тестовый прокси"
    await env.press("➕ Добавить прокси")
    await env.send(label)
    await env.send("20")
    url = _SECRET.replace("socks5://", "ftp://") if code == INVALID_PROXY_URL else _SECRET
    await env.send(url)
    delete.assert_awaited_once()
    service.add.assert_awaited_once_with(url, label, ACTOR, purpose="store_bot", max_bindings=20)
    assert notice in env.text()
    assert "Отправьте URL прокси" in env.text()
    _assert_secret_is_hidden(env)


@pytest.mark.parametrize(
    ("status", "button", "method", "question"),
    [
        (PROXY_STATUS_ACTIVE, "Заблокировать", "ban", "Заблокировать прокси?"),
        (PROXY_STATUS_BANNED, "Активировать", "activate", "Вернуть прокси в активный пул?"),
    ],
)
async def test_proxy_confirmation_cancel_and_old_nonce_cannot_apply(
    proxy: ProxySummary, status: str, button: str, method: str, question: str
) -> None:
    proxy = replace(proxy, version=ProxyVersion(status, _MOMENT))
    env, service = await _open(proxy)
    await _open_card(env, proxy)
    await env.press(button)
    assert question in env.text()
    if method == "ban":
        assert env.text().splitlines() == [
            "<b>Заблокировать прокси?</b>",
            "Боты магазина",
            "🟢 Тестовый прокси",
            _ADDRESS,
            "штрафы: 2",
            "боты: 3/20",
            "⚠️ После блокировки прокси все назначенные боты будут отвязаны!",
        ]
    else:
        assert env.text().splitlines() == [
            "Вернуть прокси в активный пул?",
            "Боты магазина",
            "⚪ Тестовый прокси",
            _ADDRESS,
            "штрафы: 2",
            "боты: 3/20",
            "бан: 02.01.2026 03:04 UTC",
        ]
    _assert_secret_is_hidden(env)
    old = env._data("\x1dpc")
    await env.press("Нет")
    assert button in env.buttons()
    service.ban.assert_not_awaited()
    service.activate.assert_not_awaited()

    # «Да» is a plain Button: the callback carries no token, the fresh ``pending`` entry
    # of the dialog data is the single source (a stale card is refused by ``_apply``).
    await env.press(button)
    assert env._data("\x1dpc") == old
    service.ban.assert_not_awaited()
    service.activate.assert_not_awaited()
    await env.press("Да")
    getattr(service, method).assert_awaited_once_with(proxy.id, ACTOR, expected=proxy.version)
    assert "Статус прокси обновлён." in env.text()


async def test_proxy_confirmation_sends_original_version_after_concurrent_change(
    proxy: ProxySummary,
) -> None:
    env, service = await _open(proxy)
    await _open_card(env, proxy)
    await env.press("Заблокировать")
    assert "✅ Да" in env.buttons()
    newer = replace(proxy.version, updated_at=_MOMENT + timedelta(seconds=1))
    changed = replace(proxy, version=newer)
    service.get_proxy.side_effect = None
    service.get_proxy.return_value = changed
    service.ban.side_effect = DomainError("internal stale version", code=PROXY_STATUS_CHANGED)

    await env.press("Да")
    service.ban.assert_awaited_once_with(proxy.id, ACTOR, expected=proxy.version)
    service.activate.assert_not_awaited()
    assert _STALE in env.text()
    assert "Статус прокси обновлён." not in env.text()
    assert "internal stale version" not in env.text()


@pytest.mark.parametrize("bot_count", [3, 0])
async def test_ban_confirmation_repeats_card_lines_and_warns_only_with_bots(
    proxy: ProxySummary, bot_count: int
) -> None:
    proxy = replace(proxy, bot_count=bot_count)
    env, _ = await _open(proxy)
    await _open_card(env, proxy)
    await env.press("Заблокировать")
    lines = [
        "<b>Заблокировать прокси?</b>",
        "Боты магазина",
        "🟢 Тестовый прокси",
        _ADDRESS,
        "штрафы: 2",
        f"боты: {bot_count}/20",
    ]
    if bot_count:
        lines.append("⚠️ После блокировки прокси все назначенные боты будут отвязаны!")
    assert env.text().splitlines() == lines
    assert "бан:" not in env.text()
    _assert_secret_is_hidden(env)


async def test_ban_confirmation_hides_unsafe_legacy_label(proxy: ProxySummary) -> None:
    legacy = replace(proxy, id=uuid4(), label=_SECRET, bot_count=0)
    env, _ = await _open(legacy)
    await _open_card(env, legacy)
    await env.press("Заблокировать")
    assert "🟢 —" in env.text().splitlines()
    assert "⚠️" not in env.text()
    _assert_secret_is_hidden(env)


# --- task 13a: purpose and capacity (R-II.18) ----------------------------------------------


async def _open_add(env: Env, purpose: str = "Боты магазина") -> None:
    if purpose != "Боты магазина":
        await env.press("Назад")
        await env.press(purpose)
    await env.press("➕ Добавить прокси")


@pytest.mark.req("R-II.18", "S-II.17")
async def test_add_userbot_skips_capacity_and_is_strictly_one(
    monkeypatch: pytest.MonkeyPatch, proxy: ProxySummary
) -> None:
    userbot = replace(proxy, purpose="userbot", max_bindings=1, bot_count=0, bot_limit=1)
    env, service = await _open(proxy, userbot, purpose=None)
    monkeypatch.setattr(Message, "delete", AsyncMock(return_value=True))
    service.add.return_value = userbot.id
    await env.press("Подключение аккаунта Telegram (1 сессия)")
    assert env.buttons()[0] == f"🟢 — {userbot.label} ⚡2 0/1"
    await env.press("➕ Добавить прокси")
    await env.send("Тестовый прокси")
    assert "Отправьте URL прокси" in env.text()  # capacity step skipped for userbot
    await env.send(_SECRET)
    service.add.assert_awaited_once_with(
        _SECRET, "Тестовый прокси", ACTOR, purpose="userbot", max_bindings=1
    )
    assert "сессии: 0/1" in env.text()
    _assert_secret_is_hidden(env)
    await env.press("Назад")
    assert f"🟢 — {userbot.label} ⚡2 0/1" in env.buttons()
    assert not any("3/20" in button for button in env.buttons())


@pytest.mark.req("R-II.18", "S-II.17")
async def test_store_add_keeps_individual_capacity_and_returns_to_store_list(
    monkeypatch: pytest.MonkeyPatch, proxy: ProxySummary
) -> None:
    # The global cap is not a maximum for the individual capacity input.
    stored = replace(proxy, max_bindings=16, bot_limit=11)
    env, service = await _open(stored, purpose=None, proxy_limit=11)
    monkeypatch.setattr(Message, "delete", AsyncMock(return_value=True))
    service.list_proxies.return_value = []
    service.add.return_value = stored.id
    await env.press("Боты магазина")
    env.assert_html_heading("<b>Боты магазина</b>")
    assert "Пул прокси пуст." in env.text()
    await env.press("➕ Добавить прокси")
    await env.send(stored.label or "")
    assert "PROXY_MAX_BOTS_PER_IP=11." in env.text()
    await env.send("16")
    assert "Отправьте URL прокси" in env.text()
    await env.send(_SECRET)
    service.add.assert_awaited_once_with(
        _SECRET, stored.label, ACTOR, purpose="store_bot", max_bindings=16
    )
    assert "боты: 3/11" in env.text()
    service.list_proxies.return_value = [stored]
    await env.press("Назад")
    env.assert_html_heading("<b>Боты магазина</b>")
    assert f"🟢 — {stored.label} ⚡2 3/11" in env.buttons()
    await env.press("Назад")
    env.assert_html_heading("<b>Прокси</b>")


@pytest.mark.req("R-II.18")
@pytest.mark.parametrize("bad", ["0", "-3", "12a", " 5", "١٢", "10000"])
async def test_capacity_input_accepts_only_positive_ascii_digits(
    monkeypatch: pytest.MonkeyPatch, proxy: ProxySummary, bad: str
) -> None:
    env, service = await _open(proxy)
    monkeypatch.setattr(Message, "delete", AsyncMock(return_value=True))
    service.add.return_value = proxy.id
    await _open_add(env)
    await env.send("Тестовый прокси")
    assert "PROXY_MAX_BOTS_PER_IP=37." in env.text()  # the global cap is disclosed
    await env.send(bad)
    assert "Введите положительное число" in env.text()
    service.add.assert_not_awaited()
    await env.send("3")
    assert "Отправьте URL прокси" in env.text()
    await env.send(_SECRET)
    service.add.assert_awaited_once_with(
        _SECRET, "Тестовый прокси", ACTOR, purpose="store_bot", max_bindings=3
    )


@pytest.mark.req("R-II.18")
async def test_forged_purpose_item_is_rejected() -> None:
    # `when`/items are render-only: a forged item_id must not advance the flow.
    env, service = await _open(purpose=None)
    forged = env._data("pp:store").replace("store", "bogus")
    await env.client.click(env.messages.last_message(), Forged(forged))
    assert "Выберите назначение прокси." in env.text()
    assert "Введите название прокси" not in env.text()


@pytest.mark.req("R-II.18", "S-II.17")
async def test_edit_store_capacity_sends_version_and_new_limit(proxy: ProxySummary) -> None:
    env, service = await _open(proxy)
    await _open_card(env, proxy)
    await env.press("✏️ Изменить")
    assert env.text().splitlines() == [
        "<b>Назначение прокси</b>",
        "Боты магазина",
        "Выберите новое назначение.",
        "Смена назначения занятого прокси запрещена.",
    ]
    await env.press("Боты магазина")
    assert "Введите максимум ботов" in env.text()
    assert "PROXY_MAX_BOTS_PER_IP=37." in env.text()
    assert "Использовать 37" in env.buttons()
    await env.send("5")
    service.update_proxy.assert_awaited_once_with(
        proxy.id, ACTOR, purpose="store_bot", max_bindings=5, expected=proxy.version
    )
    assert "Параметры прокси обновлены." in env.text()


@pytest.mark.req("R-II.18", "S-II.17")
async def test_edit_to_userbot_applies_single_binding(proxy: ProxySummary) -> None:
    env, service = await _open(proxy)
    await _open_card(env, proxy)
    await env.press("✏️ Изменить")
    await env.press("Подключение аккаунта Telegram (1 сессия)")
    service.update_proxy.assert_awaited_once_with(
        proxy.id, ACTOR, purpose="userbot", max_bindings=1, expected=proxy.version
    )
    assert "Параметры прокси обновлены." in env.text()


@pytest.mark.req("R-II.18")
@pytest.mark.parametrize(
    ("code", "notice"),
    [
        (PROXY_IN_USE, "Нельзя сменить назначение занятого прокси."),
        (PROXY_CAPACITY_BELOW_LOAD, "Нельзя уменьшить ёмкость ниже текущей занятости."),
    ],
)
async def test_edit_bans_are_localized(proxy: ProxySummary, code: str, notice: str) -> None:
    env, service = await _open(proxy)
    service.update_proxy.side_effect = DomainError("internal", code=code)
    await _open_card(env, proxy)
    await env.press("✏️ Изменить")
    await env.press("Подключение аккаунта Telegram (1 сессия)")
    assert notice in env.text()
    assert "internal" not in env.text()
    assert "Параметры прокси обновлены." not in env.text()


@pytest.mark.req("R-II.18")
async def test_edit_window_denied_read_hides_data(proxy: ProxySummary) -> None:
    env, service = await _open(proxy)
    await _open_card(env, proxy)
    service.get_proxy.side_effect = PermissionDeniedError("internal detail")
    await env.press("✏️ Изменить")
    assert "Нет доступа." in env.text()
    assert "Боты магазина" not in env.buttons()
    assert "internal detail" not in env.text()
    service.update_proxy.assert_not_awaited()


async def test_edit_store_uses_current_global_capacity_snapshot(
    monkeypatch: pytest.MonkeyPatch, proxy: ProxySummary
) -> None:
    env, service = await _open(proxy, proxy_limit=37)
    await _open_card(env, proxy)
    await env.press("✏️ Изменить")
    await env.press("Боты магазина")
    limit = AsyncMock(return_value=43)
    monkeypatch.setattr(proxies, "_global_capacity", limit)
    service.require_manage.reset_mock()
    service.get_proxy.reset_mock()
    await env.press("Использовать 37")
    assert service.require_manage.await_args_list[0].args == (ACTOR,)
    assert service.get_proxy.await_args_list[0].args == (proxy.id, ACTOR)
    assert limit.await_count == 1
    service.update_proxy.assert_awaited_once_with(
        proxy.id, ACTOR, purpose="store_bot", max_bindings=43, expected=proxy.version
    )


@pytest.mark.parametrize("failure", ["read", "write", "below_load"])
async def test_edit_global_capacity_keeps_draft_only_on_read_failure(
    proxy: ProxySummary, failure: str
) -> None:
    env, service = await _open(proxy)
    await _open_card(env, proxy)
    await env.press("✏️ Изменить")
    await env.press("Боты магазина")
    edit = _stored_proxy_context(env)["dialog_data"]["edit"]
    service.require_manage.reset_mock()
    if failure == "read":
        service.require_manage.side_effect = PermissionDeniedError("denied")
    else:
        service.update_proxy.side_effect = (
            PermissionDeniedError("denied")
            if failure == "write"
            else DomainError("below load", code=PROXY_CAPACITY_BELOW_LOAD)
        )
    await env.press("Использовать 37")
    assert "Параметры прокси обновлены." not in env.text()
    if failure == "read":
        assert _stored_proxy_context(env)["dialog_data"]["edit"] == edit
    else:
        assert "edit" not in _stored_proxy_context(env)["dialog_data"]
        assert _stored_proxy_context(env)["state"] == "ProxiesSG:card"
        assert "Параметры прокси обновлены." not in env.text()
    assert service.require_manage.await_args_list[0].args == (ACTOR,)
    if failure != "read":
        service.update_proxy.assert_awaited_once_with(
            proxy.id, ACTOR, purpose="store_bot", max_bindings=37, expected=proxy.version
        )


@pytest.mark.parametrize("target", ["store", "userbot"])
async def test_edit_global_capacity_rejects_wrong_target_and_stale_callback(
    proxy: ProxySummary, target: str
) -> None:
    env, service = await _open(proxy)
    await _open_card(env, proxy)
    await env.press("✏️ Изменить")
    await env.press("Боты магазина")
    old_data = Forged(env._data("use_edit_cap"))
    _stored_proxy_context(env)["dialog_data"]["edit"]["purpose"] = target
    service.get_proxy.reset_mock()
    await env.client.click(env.messages.last_message(), old_data)
    assert "Использовать 37" not in env.buttons()
    # The target check rejects before any mutation; only the getter re-reads the card.
    assert _stored_proxy_context(env)["state"] == "ProxiesSG:edit_capacity"
    service.update_proxy.assert_not_awaited()
    await env.press("Назад")
    await env.client.click(env.messages.last_message(), old_data)
    assert _stored_proxy_context(env)["state"] == "ProxiesSG:card"
    service.update_proxy.assert_not_awaited()


async def test_edit_free_userbot_to_store_uses_global_capacity(
    monkeypatch: pytest.MonkeyPatch, proxy: ProxySummary
) -> None:
    userbot = replace(proxy, purpose="userbot", bot_count=0, bot_limit=1, max_bindings=1)
    env, service = await _open(userbot, purpose="Подключение аккаунта Telegram (1 сессия)")
    await _open_card(env, userbot)
    await env.press("✏️ Изменить")
    await env.press("Боты магазина")
    assert "Использовать 37" in env.buttons()
    old_data = Forged(env._data("use_edit_cap"))
    limit = AsyncMock(return_value=43)
    monkeypatch.setattr(proxies, "_global_capacity", limit)
    moved = replace(userbot, purpose="store_bot", bot_limit=43, max_bindings=43)
    service.get_proxy.side_effect = None
    service.get_proxy.return_value = moved
    service.list_proxies.return_value = [moved]
    await env.press("Использовать 37")
    limit.assert_awaited_once()
    service.update_proxy.assert_awaited_once_with(
        userbot.id, ACTOR, purpose="store_bot", max_bindings=43, expected=userbot.version
    )
    assert "Параметры прокси обновлены." in env.text()
    assert _stored_proxy_context(env)["dialog_data"]["pool_purpose"] == "store_bot"
    # The old callback from the capacity step cannot re-apply from the card.
    await env.client.click(env.messages.last_message(), old_data)
    service.update_proxy.assert_awaited_once()


@pytest.mark.parametrize("getter", [proxies._list, proxies._card])
async def test_html_error_fallback_escapes_pending_notice(
    monkeypatch: pytest.MonkeyPatch, getter: Any
) -> None:
    manager = AsyncMock(dialog_data={"pool_purpose": "store_bot"})
    set_notice(manager, "Notice <>&")
    error = DomainError("internal", code=PROXY_IN_USE)
    monkeypatch.setattr(proxies, "_service", AsyncMock(side_effect=error))
    monkeypatch.setattr(proxies, "_error", lambda _: "Error <>&")
    result = await getter(manager)
    assert result["text"] == "Notice &lt;&gt;&amp;\n\nError &lt;&gt;&amp;"
    assert "notice" not in manager.dialog_data


async def test_proxy_card_without_ban_shows_dash(proxy: ProxySummary) -> None:
    never_banned = replace(proxy, last_ban_at=None, strike_count=0)
    env, _service_mock = await _open(never_banned)
    await _open_card(env, never_banned)
    assert env.text().splitlines()[-1] == "бан: —"


async def test_edit_global_capacity_button_rechecks_permission_after_render(
    proxy: ProxySummary,
) -> None:
    env, service = await _open(proxy)
    await _open_card(env, proxy)
    await env.press("✏️ Изменить")
    await env.press("Боты магазина")
    service.require_manage.side_effect = PermissionDeniedError("denied")
    await env.send("Обновить")
    assert "Использовать 37" not in env.buttons()
    assert "Нет доступа." in env.text()
    service.update_proxy.assert_not_awaited()


@pytest.mark.req("R-II.18", "S-II.17")
async def test_userbot_card_shows_reservation_occupancy(proxy: ProxySummary) -> None:
    userbot = replace(
        proxy, purpose="userbot", max_bindings=1, reserved=True, bot_count=1, bot_limit=1
    )
    env, _service_mock = await _open(userbot, purpose="Подключение аккаунта Telegram (1 сессия)")
    assert "🟢 — Тестовый прокси ⚡2 1/1" in env.buttons()
    await _open_card(env, userbot)
    assert env.text().splitlines()[1:] == [
        "Подключение аккаунта Telegram (1 сессия)",
        "🟢 Тестовый прокси",
        _ADDRESS,
        "штрафы: 2",
        "сессии: 1/1",
        "бан: 02.01.2026 03:04 UTC",
    ]


async def test_proxy_card_escapes_dynamic_values_without_exposing_credentials(
    proxy: ProxySummary,
) -> None:
    unsafe = replace(proxy, label="A&B<C", masked_url="socks5://proxy.invalid:1080?a=<b>&c=d")
    env, _service_mock = await _open(unsafe)
    await _open_card(env, unsafe)
    assert env.text().splitlines()[1:] == [
        "Боты магазина",
        "🟢 —",
        "socks5://proxy.invalid:1080?a=&lt;b&gt;&amp;c=d",
        "штрафы: 2",
        "боты: 3/20",
        "бан: 02.01.2026 03:04 UTC",
    ]
    assert "user:pass" not in env.text()
    assert "A&B<C" not in env.text()


@pytest.mark.req("R-II.18")
async def test_back_from_url_to_userbot_resets_stale_capacity(
    monkeypatch: pytest.MonkeyPatch, proxy: ProxySummary
) -> None:
    # Leaving the store add flow and starting a userbot add must not retain capacity=5.
    env, service = await _open(proxy)
    monkeypatch.setattr(Message, "delete", AsyncMock(return_value=True))
    service.add.return_value = proxy.id
    await _open_add(env)  # store_bot
    await env.send("Тестовый прокси")
    await env.send("5")
    assert "Отправьте URL прокси" in env.text()
    await env.press("Назад")  # add_url -> add_capacity
    assert "Введите максимум ботов" in env.text()
    await env.press("Назад")  # add_capacity -> add_label
    await env.press("Назад")  # add_label -> list
    await env.press("Назад")  # list -> types
    await env.press("Подключение аккаунта Telegram (1 сессия)")
    await env.press("➕ Добавить прокси")
    await env.send("Тестовый прокси")
    await env.send(_SECRET)
    service.add.assert_awaited_once_with(
        _SECRET, "Тестовый прокси", ACTOR, purpose="userbot", max_bindings=1
    )
    _assert_secret_is_hidden(env)


async def test_proxy_types_filter_rows_and_reject_cross_type_selection(proxy: ProxySummary) -> None:
    userbot = replace(
        proxy,
        id=uuid4(),
        purpose="userbot",
        label="А" * 54 + "Резерв",
        version=ProxyVersion(PROXY_STATUS_BANNED, _MOMENT),
        bot_count=0,
        bot_limit=1,
    )
    quarantined = replace(
        proxy,
        id=uuid4(),
        label="Карантин",
        version=ProxyVersion(PROXY_STATUS_QUARANTINE, _MOMENT),
        strike_count=12,
        bot_count=7,
        bot_limit=24,
    )
    env, service = await _open(proxy, userbot, quarantined, purpose=None)
    env.assert_html_heading("<b>Прокси</b>")
    assert "➕ Добавить прокси" not in env.buttons()
    await env.press("Боты магазина")
    assert f"🟢 — {proxy.label} ⚡2 3/20" in env.buttons()
    assert "⚪ ⚠️ Карантин ⚡12 7/24" in env.buttons()
    assert not any("Резерв" in button for button in env.buttons())
    await env.forge(f"px:{proxy.id.hex}", proxy.id.hex, userbot.id.hex)
    assert "<b>Боты магазина</b>" in env.text()
    await env.press("Назад")
    await env.press("Подключение аккаунта Telegram (1 сессия)")
    assert f"⚪ ⛔ {'А' * 17}…Резерв ⚡2 0/1" in env.buttons()
    assert not any("3/20" in button for button in env.buttons())
    await env.press("➕ Добавить прокси")
    assert "Введите название прокси" in env.text()
    service.add.assert_not_awaited()


async def test_proxy_type_selection_rechecks_permission() -> None:
    env, service = await _open(purpose=None)
    service.require_manage.side_effect = PermissionDeniedError("internal detail")
    await env.press("Боты магазина")
    assert "Нет доступа." in env.text()
    service.list_proxies.assert_not_awaited()


async def test_proxy_add_button_rechecks_permission_after_list_render(proxy: ProxySummary) -> None:
    env, service = await _open(proxy)
    service.require_manage.reset_mock()
    service.require_manage.side_effect = PermissionDeniedError("internal detail")
    service.list_proxies.side_effect = PermissionDeniedError("internal detail")
    await env.press("➕ Добавить прокси")
    assert service.require_manage.await_args_list[0].args == (ACTOR,)
    assert "Нет доступа." in env.text()
    assert "Введите название прокси" not in env.text()
    assert "➕ Добавить прокси" not in env.buttons()
    assert "internal detail" not in env.text()
    service.add.assert_not_awaited()


def _stored_proxy_context(env: Env) -> dict[str, Any]:
    storage = env.client.dp.fsm.storage
    assert isinstance(storage, MemoryStorage)
    return next(
        record.data
        for record in storage.storage.values()
        if str(record.data.get("state", "")).startswith("ProxiesSG:")
    )


@pytest.mark.parametrize("allowed", [True, False])
async def test_legacy_add_purpose_callback_opens_filtered_list_only_with_permission(
    proxy: ProxySummary, allowed: bool
) -> None:
    env, service = await _open(proxy, purpose=None)
    _stored_proxy_context(env)["state"] = "ProxiesSG:add_purpose"
    if not allowed:
        service.require_manage.side_effect = PermissionDeniedError("denied")
    await env.press("Боты магазина")  # old persisted state and original pp:store callback
    service.add.assert_not_awaited()
    if allowed:
        assert _stored_proxy_context(env)["state"] == "ProxiesSG:list"
        assert f"🟢 — {proxy.label} ⚡2 3/20" in env.buttons()
    else:
        assert "Нет доступа." in env.text()
        assert "Боты магазина" not in env.buttons()
        service.list_proxies.assert_not_awaited()


@pytest.mark.parametrize("allowed", [True, False])
async def test_legacy_add_label_back_uses_current_list_transition(
    proxy: ProxySummary, allowed: bool
) -> None:
    env, service = await _open(proxy)
    await _open_add(env)
    _stored_proxy_context(env)["dialog_data"].pop("pool_purpose")
    assert env.buttons() == ["⬅️ Назад", "🏠 В меню"]
    legacy_data = env._data("list").removesuffix("list") + "purpose_back"
    assert len(legacy_data.encode()) <= 64
    service.list_proxies.reset_mock()
    if not allowed:
        service.require_manage.side_effect = PermissionDeniedError("denied")

    await env.client.click(env.messages.last_message(), Forged(legacy_data))

    assert _stored_proxy_context(env)["state"] == "ProxiesSG:list"
    assert ("Боты магазина" in env.buttons()) is allowed
    assert ("Нет доступа." in env.text()) is not allowed
    service.list_proxies.assert_not_awaited()
    service.add.assert_not_awaited()


@pytest.mark.parametrize("window", ["list", "card"])
async def test_old_proxy_windows_without_pool_purpose_return_to_type_picker(
    proxy: ProxySummary, window: str
) -> None:
    env, service = await _open(proxy)
    if window == "card":
        await _open_card(env, proxy)
    data = _stored_proxy_context(env)["dialog_data"]
    data.pop("pool_purpose")
    data["purpose"] = "store_bot"
    service.list_proxies.reset_mock()
    await env.press("Назад" if window == "card" else "➕ Добавить прокси")
    assert "Боты магазина" in env.buttons()
    assert "➕ Добавить прокси" not in env.buttons()
    service.list_proxies.assert_not_awaited()
    await env.press("Боты магазина")
    assert f"🟢 — {proxy.label} ⚡2 3/20" in env.buttons()


async def test_old_proxy_list_without_pool_purpose_renders_picker_and_rechecks_permission(
    proxy: ProxySummary,
) -> None:
    env, service = await _open(proxy)
    data = _stored_proxy_context(env)["dialog_data"]
    data.pop("pool_purpose")
    data["purpose"] = "store_bot"
    service.list_proxies.reset_mock()
    await env.send("Обновить")
    assert "Боты магазина" in env.buttons()
    service.list_proxies.assert_not_awaited()
    service.require_manage.side_effect = PermissionDeniedError("denied")
    await env.press("Боты магазина")
    assert "Нет доступа." in env.text()
    assert "Боты магазина" not in env.buttons()
    service.list_proxies.assert_not_awaited()


async def test_proxy_pool_page_survives_card_back_but_resets_on_each_type_pick(
    proxy: ProxySummary,
) -> None:
    store = [replace(proxy, id=uuid4(), label=f"Магазин {i}") for i in range(7)]
    user = [
        replace(
            proxy, id=uuid4(), purpose="userbot", label=f"Аккаунт {i}", bot_count=0, bot_limit=1
        )
        for i in range(7)
    ]
    env, _service = await _open(*store, *user)
    await env.client.click(env.messages.last_message(), Forged(env._data("pool:1")))
    assert any("Магазин 6" in button for button in env.buttons())
    await _open_card(env, store[-1])
    await env.press("Назад")
    assert any("Магазин 6" in button for button in env.buttons())
    await env.client.click(env.messages.last_message(), Forged(env._data("types")))
    await env.press("Боты магазина")
    assert any("Магазин 0" in button for button in env.buttons())
    await env.client.click(env.messages.last_message(), Forged(env._data("pool:1")))
    await env.client.click(env.messages.last_message(), Forged(env._data("types")))
    await env.press("Подключение аккаунта Telegram (1 сессия)")
    assert any("Аккаунт 0" in button for button in env.buttons())
    assert not any("Аккаунт 6" in button for button in env.buttons())


@pytest.mark.parametrize("userbot", [True, False])
async def test_back_from_proxy_url_preserves_draft(proxy: ProxySummary, userbot: bool) -> None:
    env, service = await _open(proxy)
    await _open_add(env, "Подключение аккаунта Telegram (1 сессия)" if userbot else "Боты магазина")
    await env.send("Черновик")
    if not userbot:
        await env.send("5")
    assert "Отправьте URL прокси" in env.text()
    await env.press("Назад")
    assert ("Введите название прокси" if userbot else "Введите максимум ботов") in env.text()
    draft = _stored_proxy_context(env)["dialog_data"]
    assert draft["label"] == "Черновик"
    assert draft.get("capacity") == (None if userbot else 5)
    service.add.assert_not_awaited()


async def test_store_add_can_use_current_global_capacity(
    monkeypatch: pytest.MonkeyPatch, proxy: ProxySummary
) -> None:
    env, service = await _open(proxy, proxy_limit=37)
    monkeypatch.setattr(Message, "delete", AsyncMock(return_value=True))
    service.add.return_value = proxy.id
    await _open_add(env)
    await env.send("Черновик")
    assert "Использовать 37" in env.buttons()

    limit = AsyncMock(return_value=43)
    monkeypatch.setattr(proxies, "_global_capacity", limit)
    await env.press("Использовать 37")
    assert "Отправьте URL прокси" in env.text()
    assert _stored_proxy_context(env)["dialog_data"]["capacity"] == 43
    limit.return_value = 59
    await env.send(_SECRET)
    service.add.assert_awaited_once_with(
        _SECRET, "Черновик", ACTOR, purpose="store_bot", max_bindings=43
    )


async def test_use_global_capacity_rechecks_permission_after_render(proxy: ProxySummary) -> None:
    env, service = await _open(proxy)
    await _open_add(env)
    await env.send("Черновик")
    service.require_manage.reset_mock()
    service.require_manage.side_effect = PermissionDeniedError("internal detail")
    await env.press("Использовать 37")
    assert service.require_manage.await_args_list[0].args == (ACTOR,)
    assert "Нет доступа." in env.text()
    assert "Использовать 37" not in env.buttons()
    assert "capacity" not in _stored_proxy_context(env)["dialog_data"]
    assert _stored_proxy_context(env)["state"] == "ProxiesSG:add_capacity"
    service.add.assert_not_awaited()


async def test_use_global_capacity_rejects_wrong_purpose_and_stale_callback(
    proxy: ProxySummary,
) -> None:
    env, service = await _open(proxy)
    await _open_add(env)
    await env.send("Черновик")
    old_data = Forged(env._data("use_cap"))
    _stored_proxy_context(env)["dialog_data"]["purpose"] = "userbot"
    await env.client.click(env.messages.last_message(), old_data)
    assert _stored_proxy_context(env)["state"] == "ProxiesSG:add_capacity"
    assert "Использовать 37" not in env.buttons()
    await env.press("Назад")
    await env.client.click(env.messages.last_message(), old_data)
    assert _stored_proxy_context(env)["state"] == "ProxiesSG:add_label"
    assert "capacity" not in _stored_proxy_context(env)["dialog_data"]
    service.add.assert_not_awaited()


async def test_old_pool_cancel_callback_closes_instead_of_showing_types(
    proxy: ProxySummary,
) -> None:
    env, service = await _open(proxy)
    assert env.buttons().count("⬅️ Назад") == 1
    service.list_proxies.reset_mock()
    await env.forge("types", "types", "__cancel__")
    env.assert_html_heading("<b>Панель управления платформой</b>")
    service.list_proxies.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["type_changed", "capacity_only", "error"])
async def test_edit_proxy_preserves_page_unless_type_changes(
    proxy: ProxySummary, outcome: str
) -> None:
    stores = [replace(proxy, id=uuid4(), label=f"Магазин {i}") for i in range(7)]
    users = [
        replace(proxy, id=uuid4(), purpose="userbot", label=f"Аккаунт {i}", bot_limit=1)
        for i in range(7)
    ]
    env, service = await _open(*stores, *users)
    await env.client.click(env.messages.last_message(), Forged(env._data("pool:1")))
    await _open_card(env, stores[-1])
    await env.press("✏️ Изменить")
    if outcome == "capacity_only":
        await env.press("Боты магазина")
        await env.send("8")
    else:
        if outcome == "error":
            service.update_proxy.side_effect = DomainError("busy", code=PROXY_IN_USE)
        else:
            moved = replace(stores[-1], purpose="userbot", bot_limit=1)
            service.list_proxies.return_value = [*stores[:-1], *users, moved]
        await env.press("Подключение аккаунта Telegram (1 сессия)")
    service.update_proxy.assert_awaited_once()
    await env.press("Назад")
    if outcome == "type_changed":
        assert "Аккаунт 0" in " ".join(env.buttons())
        assert "Аккаунт 6" not in " ".join(env.buttons())
    else:
        assert "Магазин 6" in " ".join(env.buttons())
        assert "Магазин 0" not in " ".join(env.buttons())


@pytest.mark.parametrize("outcome", ["changed", "same", "stale", "read_denied", "write_denied"])
async def test_legacy_edit_capacity_preserves_version_and_changes_pool_only_on_success(
    monkeypatch: pytest.MonkeyPatch, proxy: ProxySummary, outcome: str
) -> None:
    target = proxy if outcome == "same" else replace(proxy, purpose="userbot", bot_limit=1)
    source = "Боты магазина" if outcome == "same" else "Подключение аккаунта Telegram (1 сессия)"
    source_rows = [replace(target, id=uuid4(), label=f"Исходный {i}") for i in range(6)]
    stores = [replace(proxy, id=uuid4(), label=f"Магазин {i}") for i in range(7)]
    env, service = await _open(*source_rows, target, *stores, purpose=source)
    await env.client.click(env.messages.last_message(), Forged(env._data("pool:1")))
    await _open_card(env, target)
    await env.press("✏️ Изменить")
    await env.press("Боты магазина")
    data = _stored_proxy_context(env)["dialog_data"]
    data.pop("pool_purpose")
    data["edit"].pop("original_purpose")
    data["purpose"] = "store_bot"  # An unrelated add draft is not the source of truth.
    service.get_proxy.reset_mock()
    reset_page = AsyncMock(wraps=proxies._reset_pool_page)
    monkeypatch.setattr(proxies, "_reset_pool_page", reset_page)
    current = target
    if outcome == "stale":
        current = replace(
            target, version=replace(target.version, updated_at=_MOMENT + timedelta(1))
        )
    service.get_proxy.side_effect = None
    service.get_proxy.return_value = current
    if outcome == "read_denied":
        service.get_proxy.side_effect = PermissionDeniedError("denied")

    async def update(
        proxy_id: UUID, actor: int, *, purpose: str, max_bindings: int, expected: ProxyVersion
    ) -> None:
        service.get_proxy.assert_awaited_once_with(proxy_id, actor)
        if outcome == "write_denied":
            raise PermissionDeniedError("denied")
        if expected != current.version:
            raise DomainError("stale", code=PROXY_STATUS_CHANGED)
        moved = replace(current, purpose=purpose, max_bindings=max_bindings, bot_limit=max_bindings)
        service.get_proxy.return_value = moved
        service.list_proxies.return_value = [*stores, moved, *source_rows]

    service.update_proxy.side_effect = update
    await env.send("8")

    if outcome == "read_denied":
        service.get_proxy.assert_any_await(target.id, ACTOR)
        service.update_proxy.assert_not_awaited()
    else:
        service.update_proxy.assert_awaited_once_with(
            target.id, ACTOR, purpose="store_bot", max_bindings=8, expected=target.version
        )
    if outcome == "changed":
        assert data["pool_purpose"] == "store_bot"
        reset_page.assert_awaited_once()
        await env.press("Назад")
        assert "Магазин 0" in " ".join(env.buttons())
        assert "Магазин 6" not in " ".join(env.buttons())
    else:
        assert "pool_purpose" not in data
        reset_page.assert_not_awaited()
        notice = {
            "same": "Параметры прокси обновлены.",
            "stale": _STALE,
            "read_denied": "Нет доступа.",
            "write_denied": "Нет доступа.",
        }[outcome]
        assert notice in env.text()
        await env.press("Назад")
        assert _stored_proxy_context(env)["state"] == "ProxiesSG:types"


async def test_proxy_confirm_replayed_callback_does_not_apply_twice(
    proxy: ProxySummary,
) -> None:
    """F4: after the first «Да» the ``pending`` entry is gone - a replayed confirm callback
    (same data) is refused instead of applying the action a second time."""
    env, service = await _open(proxy)
    await _open_card(env, proxy)
    await env.press("Заблокировать")
    data = env._data("\x1dpc")
    await env.client.click(env.messages.last_message(), Forged(data))
    service.ban.assert_awaited_once()
    await env.client.click(env.messages.last_message(), Forged(data))
    service.ban.assert_awaited_once()
    service.activate.assert_not_awaited()
