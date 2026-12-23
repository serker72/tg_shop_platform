from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from aiogram.methods import SendMessage, TelegramMethod
from aiogram_dialog.test_tools.bot_client import FakeBot

from app.modules.logging.filter_options import FilterOption
from app.modules.logging.models import UserActivity
from app.modules.logging.presentation.tg_master.logs import (
    _buttons,
    _filter,
    _freeze,
    _line,
    _parse_value,
    _summary,
)
from app.modules.logging.query import (
    ActivityFilter,
    ActivityQueryRepository,
    ActivityRow,
    ActivityScope,
    Page,
)
from tests.unit._master_bot_env import ACTOR, SUPER, VIEWER, Env, Forged, _user


def _result_row(result: str | None) -> ActivityRow:
    return ActivityRow(
        UserActivity(
            id=uuid4(),
            created_at=datetime(2026, 11, 21, 11, 54, tzinfo=UTC),
            telegram_bot_id=1,
            username="name",
            action_type="command",
            button="/start",
            result=result,
        )
    )


def test_line_marks_a_result_as_the_fifth_segment() -> None:
    """BF2 P4: `⚠ <result>` is a separate 5th segment, only when the row has a result."""
    # W2: the icon comes from RESULT_ICONS - a success is not a warning.
    assert str(_line(_result_row("success"), 1, "UTC")).endswith("| ✅ success")
    assert str(_line(_result_row("unknown"), 1, "UTC")).endswith("| ⚠ unknown")
    assert str(_line(_result_row("captcha"), 1, "UTC")) == (
        "21.11 11:54:00 | Master | @name | cmd: /start | ⚠ captcha"
    )
    assert (
        str(_line(_result_row(None), 1, "UTC")) == "21.11 11:54:00 | Master | @name | cmd: /start"
    )
    assert _line(_result_row(""), 1, "UTC").split(" | ") == [
        "21.11 11:54:00",
        "Master",
        "@name",
        "cmd: /start",
    ]
    # escaped like the other segments: `|` -> `/`, HTML special characters
    assert _line(_result_row("<&|x"), 1, "UTC").split(" | ")[-1] == "⚠ &lt;&amp;/x"


async def test_result_filter_values() -> None:
    """BF2 P4: captcha / maintenance - the exact value; any / none - the presence of a result."""
    scope = ActivityScope(frozenset())
    nothing: Any = object()  # the result branch resolves no options
    exact, labels = await _filter(nothing, _freeze({"result": "captcha"}), scope)
    assert exact.result == "captcha" and exact.result_present is None
    assert labels == {"result": "⚠ captcha"}
    success, labels = await _filter(nothing, _freeze({"result": "success"}), scope)
    assert success.result == "success" and labels == {"result": "✅ success"}  # W2
    any_result, labels = await _filter(nothing, _freeze({"result": "any"}), scope)
    assert any_result.result is None and any_result.result_present is True
    assert labels == {"result": "есть"}
    none, labels = await _filter(nothing, _freeze({"result": "none"}), scope)
    assert none.result is None and none.result_present is False
    assert labels == {"result": "нет"}
    with pytest.raises(ValueError):
        await _filter(nothing, _freeze({"result": "bogus"}), scope)
    assert "Результат: ⚠ captcha" in _summary(
        _freeze({"result": "captcha"}), {"result": "⚠ captcha"}, "UTC"
    )


@pytest.mark.req("R-II.6")
async def test_result_filter_in_the_dialog(tmp_path: Path) -> None:
    """«Результат» is a preset category like «Период»: buttons in the existing windows, no new
    window; the applied filter reaches the query and the export."""
    rows = [_result_row(result) for result in (None, "captcha", "maintenance")]
    calls = []

    async def search(
        f: Any, order: str, cursor: Any = None, *, scope: Any, backward: bool = False
    ) -> Page:
        calls.append(f)
        return Page([ActivityRow(row.activity) for row in rows], None, None, False, 3)

    exported = tmp_path / "logs.txt"
    exported.write_text("log", encoding="utf-8")
    repository = AsyncMock(search=search, decode_cursor=ActivityQueryRepository.decode_cursor)
    exporter = AsyncMock()
    exporter.export_txt.return_value = exported
    env = Env(
        SUPER, activity_repository=repository, export_service=exporter, master_telegram_bot_id=1
    )
    await env.start()
    await env.press("Логи")
    assert env.text().splitlines()[-3:] == [
        "21.11 11:54:00 | Master | @name | cmd: /start",
        "21.11 11:54:00 | Master | @name | cmd: /start | ⚠ captcha",
        "21.11 11:54:00 | Master | @name | cmd: /start | ⚠ maintenance",
    ]
    await env.press("🔍 Фильтры")
    assert "☑️ Результат" in env.buttons()
    await env.press("☑️ Результат")
    assert [
        text
        for text in (
            "С результатом",
            "⬜ Без результата",
            "⚠ Каптча",
            "⚠ Техработы",
            "✅ Успех",
        )
        if text not in env.buttons()
    ] == []
    await env.press("⚠ Каптча")
    # the stored value and the 5th segment stay raw; only the button label is translated
    assert "Результат: ⚠ captcha" in env.text()
    await env.press("Назад")
    await env.press("✅ Применить")
    assert calls[-1].result == "captcha" and calls[-1].result_present is None
    assert "Результат: ⚠ captcha" in env.text()
    with patch.object(env.client.bot, "send_document", new=AsyncMock()):
        await env.press("📤 Экспорт TXT")
    assert exporter.export_txt.await_args.args[1] == calls[-1]

    async def preset(button: str) -> ActivityFilter:
        await env.press("🔍 Фильтры")
        assert "✓ ☑️ Результат" in env.buttons()
        await env.press("✓ ☑️ Результат")  # the marked category button
        await env.press(button)
        await env.press("Назад")
        await env.press("✅ Применить")
        return cast(ActivityFilter, calls[-1])

    only = await preset("С результатом")
    assert only.result is None and only.result_present is True and "Результат: есть" in env.text()
    empty = await preset("⬜ Без результата")
    assert empty.result_present is False and "Результат: нет" in env.text()
    await env.press("🔍 Фильтры")
    await env.press("✓ ☑️ Результат")
    await env.press("🧹 Очистить")
    assert "Результат: " not in env.text()
    await env.press("Назад")
    await env.press("✅ Применить")
    assert calls[-1].result is None and calls[-1].result_present is None


def test_input_and_bounded_html() -> None:
    assert _parse_value("uid", "123") == 123
    assert _parse_value("username", "@A_B") == "a_b"
    assert _parse_value("start_at", "2026-11-21 00:00Z") == "2026-11-21T00:00:00+00:00"
    for field, value in [("uid", str(2**63)), ("username", "@%"), ("end_at", "2026-11-21")]:
        with pytest.raises(ValueError):
            _parse_value(field, value)
    a = UserActivity(
        id=uuid4(),
        created_at=datetime(2026, 11, 21, 11, 54, tzinfo=UTC),
        telegram_bot_id=1,
        username="name",
        action_type="command",
        button="/start",
    )
    row = ActivityRow(a)
    assert _line(row, 1, "UTC") == "21.11 11:54:00 | Master | @name | cmd: /start"
    a.button = "<&" * 400
    line = _line(row, None, "UTC")
    assert "<" not in line and "&lt;" in line and str(a.id) not in line
    assert len(line) * 12 < 3000


def test_line_callback_rendering_clamp_and_fallback() -> None:
    """task-07 fix: label clamped to 36 BEFORE the «…» wrapper (closing quote visible),
    fallback to callback_data<=32, bare callback when both empty, HTML escaping."""

    def _row(**kw: Any) -> ActivityRow:
        return ActivityRow(
            UserActivity(
                id=uuid4(),
                created_at=datetime(2026, 11, 21, 11, 54, tzinfo=UTC),
                telegram_bot_id=1,
                username="name",
                action_type="callback",
                **kw,
            )
        )

    assert _line(_row(button="Магазины"), 1, "UTC").endswith("callback: «Магазины»")
    # 48-char button (middleware cap) -> clamp to 36, closing «» still visible
    assert _line(_row(button="A" * 48), 1, "UTC").endswith("callback: «" + "A" * 35 + "…»")
    # old row: button=None + callback_data -> fallback <=32
    assert _line(_row(button=None, callback_data="x" * 50), 1, "UTC").endswith(
        "callback: «" + "x" * 32 + "»"
    )
    # both None -> bare action_type
    assert _line(_row(button=None, callback_data=None), 1, "UTC").endswith(" | callback")
    # HTML special chars escaped
    line = _line(_row(button='<b>&"x"'), 1, "UTC")
    assert "&lt;b&gt;&amp;" in line and "<b>" not in line


def test_line_timestamp_has_seconds() -> None:
    """task-08: screen timestamp carries seconds (DD.MM HH:MM:SS)."""
    a = UserActivity(
        id=uuid4(),
        created_at=datetime(2026, 11, 21, 11, 54, 33, tzinfo=UTC),
        telegram_bot_id=1,
        username="name",
        action_type="command",
        button="/start",
    )
    assert _line(ActivityRow(a), 1, "UTC") == "21.11 11:54:33 | Master | @name | cmd: /start"


@pytest.mark.req("R-II.6")
async def test_applied_filters_navigation_and_export(tmp_path: Path) -> None:
    a = UserActivity(
        id=uuid4(),
        created_at=datetime(2026, 11, 21, 11, 54, tzinfo=UTC),
        telegram_bot_id=1,
        username="name",
        action_type="command",
        button="/start",
    )
    marker = f"{a.created_at.isoformat()}|{a.id}"
    rows = [
        UserActivity(
            id=uuid4(),
            created_at=a.created_at,
            telegram_bot_id=1,
            username=f"viewer_{i:02d}",
            action_type="command",
            button="/start",
        )
        for i in range(12)
    ]
    rows.append(a)
    calls = []

    async def search(
        f: Any, order: str, cursor: Any = None, *, scope: Any, backward: bool = False
    ) -> Page:
        calls.append((f, order, cursor, scope, backward))
        ordered = rows if order == "newest" else rows[::-1]
        items = ordered[-1:] if cursor and not backward else ordered[:12]
        return Page(
            [ActivityRow(row) for row in items],
            marker if not cursor or backward else None,
            marker if cursor and not backward else None,
            not cursor or backward,
            13,
        )

    exported = tmp_path / "logs.txt"
    exported.write_text("log", encoding="utf-8")
    repository = AsyncMock(search=search, decode_cursor=ActivityQueryRepository.decode_cursor)
    repository.count.side_effect = AssertionError("render must obtain total from search")
    exporter = AsyncMock()
    exporter.export_txt.return_value = exported
    env = Env(
        SUPER, activity_repository=repository, export_service=exporter, master_telegram_bot_id=1
    )
    await env.start()
    await env.press("Логи")
    assert "1/2" in env.text()
    assert "Порядок по времени события: сначала новые" in env.text()
    assert "Сначала старые" in env.buttons()
    assert env.text().splitlines()[-12:] == [
        f"21.11 11:54:00 | Master | @viewer_{i:02d} | cmd: /start" for i in range(12)
    ]
    assert env.text().count("cmd: /start") == 12
    assert all(str(row.id) not in env.text() for row in rows)
    before = calls[-1][0]
    assert before.end_at - before.start_at == timedelta(hours=24)
    await env.press("›")
    assert "2/2" in env.text() and "@name" in env.text() and "@viewer_00" not in env.text()
    before_back = len(calls)
    await env.press("‹")
    assert "1/2" in env.text() and calls[-1][-1]
    assert len(calls) == before_back + 1
    await env.press("›")
    queries_before_draft = len(calls)
    await env.press("🔍 Фильтры")
    assert "ID товара" not in env.buttons()
    await env.press("👥 Пользователи")
    await env.press("🆔 Telegram ID")
    assert "Пример: 123456789" in env.text()
    await env.send("123")
    await env.press("Назад")
    assert "✓ 👥 Пользователи" in env.buttons()
    await env.press("🧹 Очистить")
    assert "👥 Пользователи" in env.buttons()
    assert len(calls) == queries_before_draft
    await env.press("❌ Отмена")
    assert calls[-1][0] == before and "2/2" in env.text()
    await env.press("🔍 Фильтры")
    await env.press("👥 Пользователи")
    await env.press("🆔 Telegram ID")
    await env.send("456")
    await env.press("Назад")
    await env.press("⚡ Действие")
    await env.press("⚡ Тип действия")
    await env.send("command")
    await env.press("Назад")
    await env.press("✅ Применить")
    assert (calls[-1][0].telegram_user_id, calls[-1][0].action_type) == (456, "command")
    assert calls[-1][2] is None and "1/2" in env.text()
    applied, order, _, scope, _ = calls[-1]
    assert order == "newest"
    await env.press("›")
    assert "2/2" in env.text() and calls[-1][2] is not None
    await env.press("Сначала старые")
    assert calls[-1] == (applied, "oldest", None, scope, False)
    assert "Порядок по времени события: сначала старые" in env.text()
    assert "1/2" in env.text() and env.text().splitlines()[-12].endswith("@name | cmd: /start")
    assert "1" not in env.buttons() and "Сначала новые" in env.buttons()
    await env.press("›")
    assert "2/2" in env.text() and calls[-1][2] is not None
    await env.press("Сначала новые")
    assert calls[-1] == (applied, "newest", None, scope, False)
    assert "Порядок по времени события: сначала новые" in env.text()
    assert "1/2" in env.text() and "@viewer_00" in env.text()
    assert "1" not in env.buttons() and "Сначала старые" in env.buttons()
    with patch.object(env.client.bot, "send_document", new=AsyncMock()) as send:
        await env.press("📤 Экспорт TXT")
    send.assert_awaited_once()
    assert exporter.export_txt.await_args.args[1] == calls[-1][0]
    exporter.record_delivery_success.assert_awaited_once()
    assert not exported.exists()


@pytest.mark.req("R-II.6")
@pytest.mark.parametrize("change", ["late_insert", "deleted_row"])
async def test_return_to_first_page_recovers_shifted_window(change: str) -> None:
    moment = datetime(2026, 11, 21, 11, 54, tzinfo=UTC)
    cursor = f"{moment.isoformat()}|{uuid4()}"
    decoded = ActivityQueryRepository.decode_cursor(cursor)

    def row(username: str) -> ActivityRow:
        return ActivityRow(
            UserActivity(
                id=uuid4(),
                created_at=moment,
                telegram_bot_id=1,
                action_type="command",
                username=username,
            )
        )

    before = [row(f"viewer_{i:02d}") for i in range(12)]
    tail = row("tail")
    if change == "late_insert":
        initial_total = 13
        tail_rows = [tail]
        backward_page = Page(before, cursor, cursor, True, 14)
        first_page = [row("late_record"), *before[:11]]
        recovered_user, excluded_user = "late_record", "viewer_11"
    else:
        initial_total = 14
        tail_rows = [tail, row("last")]
        backward_page = Page(before[1:], cursor, None, True, 13)
        first_page = [*before[1:], tail]
        recovered_user, excluded_user = "tail", "viewer_00"
    repo = AsyncMock(decode_cursor=ActivityQueryRepository.decode_cursor)
    repo.search.side_effect = [
        Page(before, cursor, None, True, initial_total),
        Page(tail_rows, None, cursor, False, initial_total),
        backward_page,
        Page(first_page, cursor, None, True, backward_page.total),
    ]
    env = Env(VIEWER, activity_repository=repo, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    await env.press("›")
    assert "2/2" in env.text()
    await env.client.click(env.messages.last_message(), Forged(env._data("prev")))
    assert "1/2" in env.text() and f"@{recovered_user}" in env.text()
    assert f"@{excluded_user}" not in env.text() and "1" not in env.buttons()
    assert env.text().count(" | command") == 12
    initial, _, back, reload = repo.search.await_args_list
    assert back.args == (*initial.args[:2], decoded)
    assert back.kwargs == {"scope": initial.kwargs["scope"], "backward": True}
    assert reload.args == initial.args[:2]
    assert reload.kwargs == {"scope": initial.kwargs["scope"]}


@pytest.mark.req("R-II.6")
async def test_back_empty_page_keeps_back_and_resets_cursor_on_retry() -> None:
    moment = datetime(2026, 11, 21, 11, 54, tzinfo=UTC)
    cursor = f"{moment.isoformat()}|{uuid4()}"
    row = ActivityRow(
        UserActivity(id=uuid4(), created_at=moment, telegram_bot_id=1, username="viewer")
    )
    repo = AsyncMock(decode_cursor=ActivityQueryRepository.decode_cursor)
    repo.search.side_effect = [
        Page([row], cursor, None, True, 13),
        Page([row], None, cursor, False, 13),
        Page([], None, None, False, 0),
        Page([row], None, None, False, 1),
    ]
    env = Env(VIEWER, activity_repository=repo, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    await env.press("›")
    assert "2/2" in env.text()
    await env.client.click(env.messages.last_message(), Forged(env._data("prev")))
    assert repo.search.await_count == 3
    initial, _, back = repo.search.await_args_list
    assert back.args == (*initial.args[:2], ActivityQueryRepository.decode_cursor(cursor))
    assert back.kwargs == {"scope": initial.kwargs["scope"], "backward": True}
    assert "Нет событий" in env.text() and "1" in env.buttons()
    await env.client.click(env.messages.last_message(), Forged(env._data("prev")))
    assert repo.search.await_count == 4
    reset = repo.search.await_args_list[-1]
    assert reset.args == (*initial.args[:2], None)
    assert reset.kwargs == {"scope": initial.kwargs["scope"], "backward": False}
    assert "1/1" in env.text() and "@viewer" in env.text()
    assert "1" not in env.buttons()


@pytest.mark.req("R-II.6")
async def test_back_to_small_complete_first_page_does_not_reload() -> None:
    moment = datetime(2026, 11, 21, 11, 54, tzinfo=UTC)
    cursor = f"{moment.isoformat()}|{uuid4()}"
    rows = [
        ActivityRow(
            UserActivity(id=uuid4(), created_at=moment, telegram_bot_id=1, username=f"viewer_{i}")
        )
        for i in range(3)
    ]
    repo = AsyncMock(decode_cursor=ActivityQueryRepository.decode_cursor)
    repo.search.side_effect = [
        Page(rows, cursor, None, True, 13),
        Page(rows[:1], None, cursor, False, 13),
        Page(rows, None, None, False, len(rows)),
    ]
    env = Env(VIEWER, activity_repository=repo, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    await env.press("›")
    assert "2/2" in env.text()
    await env.client.click(env.messages.last_message(), Forged(env._data("prev")))
    assert repo.search.await_count == 3
    initial, _, back = repo.search.await_args_list
    assert back.args == (*initial.args[:2], ActivityQueryRepository.decode_cursor(cursor))
    assert back.kwargs == {"scope": initial.kwargs["scope"], "backward": True}
    assert "1/1" in env.text() and "1" not in env.buttons()
    assert all(f"@viewer_{i}" in env.text() for i in range(3))


@pytest.mark.req("R-II.6")
async def test_scoped_picker_rechecks_forged_id_and_bot_shortcut() -> None:
    shop = uuid4()
    other = uuid4()
    expected_scope = ActivityScope(
        frozenset({shop, other}), master_telegram_bot_id=777, actor_telegram_id=ACTOR
    )
    bot = FilterOption("555", "Shop Bot", shop)
    customer = FilterOption("222", "@visitor", shop)
    staff = FilterOption(str(uuid4()), "@staff", None)
    shop_option = FilterOption(str(shop), "Shop A", shop)
    other_bot = FilterOption("556", "Other Bot", other)
    repo = AsyncMock()
    repo.search.return_value = Page([], None, None, False, 0)
    options = AsyncMock()

    def page(kind: str, scope: Any, tenant: Any, offset: int) -> tuple[list[FilterOption], bool]:
        assert scope == expected_scope
        if kind == "visitor":
            assert tenant == shop
        return {"bot": [bot, other_bot], "visitor": [customer], "staff": [staff]}[kind], False

    def get(kind: str, scope: Any, tenant: Any, value: str) -> FilterOption | None:
        assert scope == expected_scope
        if kind == "visitor":
            assert tenant == shop
        return {
            ("bot", "555"): bot,
            ("bot", "556"): other_bot,
            ("visitor", "222"): customer,
            ("staff", staff.key): staff,
            ("shop", shop_option.key): shop_option,
        }.get((kind, value))

    options.page.side_effect = page
    options.get.side_effect = get
    env = Env(
        replace(VIEWER, tenants=frozenset({shop, other})),
        activity_repository=repo,
        filter_options=options,
        master_telegram_bot_id=777,
    )
    await env.start()
    await env.press("Логи")
    assert "0/0" in env.text()
    await env.press("🔍 Фильтры")
    await env.press("🤖 Боты")
    await env.press("🤖 Бот магазина")
    await env.forge("pick:555", "pick:555", "pick:666")
    assert options.get.await_args.args[-1] == "666"
    await env.press("Shop Bot")
    await env.press("Назад")
    await env.press("👥 Пользователи")
    await env.press("Посетители выбранного магазина")
    await env.press("@visitor")
    await env.press("👤 Сотрудник")
    await env.press("@staff")
    await env.press("🆔 Telegram ID")
    await env.send("333")
    await env.press("@ Username")
    await env.send("@snapshot")
    await env.press("Назад")
    await env.press("✓ 🤖 Боты")
    await env.press("🤖 Бот магазина")
    await env.press("Other Bot")
    assert "Магазин посетителя: Shop A" in env.text()
    assert "пересечение пусто" in env.text()
    await env.press("Назад")
    await env.press("✅ Применить")
    applied = repo.search.await_args.args[0]
    assert (applied.bot_id, applied.telegram_user_id, applied.visitor) == (556, 333, (shop, 222))
    assert applied.user_id is not None and str(applied.user_id) == staff.key
    assert applied.username == "snapshot" and applied.tenant_ids == frozenset({other})
    assert "пересечение пусто" in env.text()
    assert repo.search.await_args.kwargs["scope"] == expected_scope
    await env.press("🔍 Фильтры")
    await env.press("🧹 Очистить")
    await env.press("🤖 Боты")
    await env.press("Master Bot")
    await env.press("Назад")
    await env.press("✅ Применить")
    assert repo.search.await_args.args[0].bot_id == 777
    assert repo.search.await_args.kwargs["scope"] == expected_scope


@pytest.mark.req("R-II.6")
@pytest.mark.parametrize("button", ["Сначала старые", "📤 Экспорт TXT"])
async def test_open_logs_dialog_rechecks_revoked_permission(button: str) -> None:
    repo = AsyncMock()
    repo.search.return_value = Page([], None, None, False, 0)
    exporter = AsyncMock()
    env = Env(VIEWER, activity_repository=repo, export_service=exporter)
    await env.start()
    await env.press("Логи")
    repo.search.assert_awaited_once()
    assert button in env.buttons()

    env.snapshot = replace(VIEWER, role_permissions={})
    repo.reset_mock()
    with pytest.raises(PermissionError, match=r"logs\.view"):
        await env.press(button)
    repo.search.assert_not_awaited()
    exporter.export_txt.assert_not_awaited()


@pytest.mark.req("R-II.6")
async def test_period_presets_custom_and_visible_input() -> None:
    repo = AsyncMock()
    repo.search.return_value = Page([], None, None, False, 0)
    env = Env(SUPER, activity_repository=repo)
    await env.start()
    await env.press("Логи")
    for label, days in [("7 д", 7), ("30 д", 30), ("24 ч", 1)]:
        await env.press("🔍 Фильтры")
        await env.press("✓ 📅 Период")
        await env.press(label)
        await env.press("Назад")
        assert "✓ 📅 Период" in env.buttons()
        await env.press("✅ Применить")
        applied = repo.search.await_args.args[0]
        assert applied.end_at - applied.start_at == timedelta(days=days)
        assert f"Период: {label}" in env.text()
    await env.press("🔍 Фильтры")
    await env.press("👥 Пользователи")
    await env.press("@ Username")
    assert "Текущее: —" in env.text() and "Пример: @example" in env.text()
    await env.send("@Example_User")
    await env.press("@ Username")
    assert "Текущее: example_user" in env.text()
    await env.press("❌ Отмена")
    await env.press("Назад")
    await env.press("✓ 📅 Период")
    await env.press("30 д")
    await env.press("Начало")
    displayed = datetime.fromisoformat(env.text().split("Текущее: ")[1].splitlines()[0])
    assert abs(displayed - (datetime.now(UTC) - timedelta(days=30))) < timedelta(minutes=1)
    assert "Пример:" in env.text()
    await env.press("❌ Отмена")
    assert "Период: 30 д" in env.text()
    await env.press("Конец")
    before_end = datetime.fromisoformat(env.text().split("Текущее: ")[1].splitlines()[0])
    await env.send((before_end - timedelta(days=1)).isoformat())
    await env.press("Начало")
    kept = datetime.fromisoformat(env.text().split("Текущее: ")[1].splitlines()[0])
    assert abs(kept - (before_end - timedelta(days=30))) < timedelta(seconds=1)
    await env.send("2026-01-01 03:00+03:00")
    await env.press("Конец")
    assert "Текущее:" in env.text() and "Пример:" in env.text()
    await env.send("2026-01-02 00:00Z")
    await env.press("Назад")
    assert "✓ 📅 Период" in env.buttons()
    await env.press("✅ Применить")
    applied = repo.search.await_args.args[0]
    assert applied.start_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert applied.end_at == datetime(2026, 1, 2, tzinfo=UTC)
    assert applied.username == "example_user"
    await env.press("🔍 Фильтры")
    await env.press("✓ 📅 Период")
    await env.press("🧹 Очистить")
    assert "Период: 24 ч" in env.text()
    await env.press("Назад")
    assert "✓ 📅 Период" in env.buttons() and "✓ 👥 Пользователи" in env.buttons()
    await env.press("🧹 Очистить")
    assert "✓ 📅 Период" in env.buttons() and "👥 Пользователи" in env.buttons()
    await env.press("✅ Применить")
    cleared = repo.search.await_args.args[0]
    assert cleared.end_at - cleared.start_at == timedelta(hours=24)
    assert "Период: 24 ч" in env.text()


@pytest.mark.req("R-II.17", "R-II.6")
@pytest.mark.parametrize(
    ("staff_zone", "effective_zone", "displayed_time", "start_hour"),
    [
        ("Europe/Berlin", "Europe/Berlin", "01.02 00:30:00", 23),
        (None, "Asia/Tokyo", "01.02 08:30:00", 15),
    ],
    ids=["staff-overrides-default", "non-utc-default"],
)
async def test_local_range_display_and_applied_export(
    tmp_path: Path,
    staff_zone: str | None,
    effective_zone: str,
    displayed_time: str,
    start_hour: int,
) -> None:
    actor, event_user = _user(ACTOR), _user(ACTOR + 1)
    actor.timezone, event_user.timezone = staff_zone, "America/New_York"
    created_at = datetime(2026, 1, 31, 23, 30, tzinfo=UTC)
    activity = UserActivity(
        id=uuid4(),
        created_at=created_at,
        telegram_bot_id=1,
        telegram_user_id=event_user.telegram_user_id,
        username="visitor",
        action_type="click",
    )
    repo = AsyncMock()
    repo.search.return_value = Page([ActivityRow(activity)], None, None, False, 1)
    exporter = AsyncMock()
    exported = tmp_path / "logs.txt"
    exported.write_text("log", encoding="utf-8")
    exporter.export_txt.return_value = exported
    env = Env(
        SUPER,
        users=[actor, event_user],
        default_timezone="Asia/Tokyo",
        activity_repository=repo,
        export_service=exporter,
        master_telegram_bot_id=1,
    )
    await env.start()
    if staff_zone is None:
        await env.press("Пропустить")
    await env.press("Логи")
    zone_label = f"Часовой пояс: {effective_zone}"
    assert zone_label in env.text()
    assert f"{displayed_time} | Master | @visitor | click" in env.text()
    assert activity.created_at is created_at

    await env.press("🔍 Фильтры")
    await env.press("✓ 📅 Период")
    await env.press("Начало")
    assert zone_label in env.text()
    await env.send("2026-02-01 00:00")
    await env.press("Конец")
    await env.send("2026-02-01 10:00")
    await env.press("Начало")
    offset = "+01:00" if staff_zone else "+09:00"
    assert f"Текущее: 2026-02-01 00:00:00{offset}" in env.text()
    await env.press("❌ Отмена")
    await env.press("Назад")
    repo.search.assert_awaited_once()
    await env.press("✅ Применить")
    applied, order = repo.search.await_args.args[:2]
    expected_start = datetime(2026, 1, 31, start_hour, tzinfo=UTC)
    assert (applied.start_at, applied.end_at) == (
        expected_start,
        expected_start + timedelta(hours=10),
    )
    assert applied.start_at.tzinfo is UTC and applied.end_at.tzinfo is UTC
    assert "Период: 01.02.2026 00:00 – 01.02.2026 10:00" in env.text()
    scope = repo.search.await_args.kwargs["scope"]

    # A valid but cancelled draft must not leak into the list or TXT export.
    await env.press("🔍 Фильтры")
    await env.press("✓ 📅 Период")
    await env.press("Конец")
    await env.send("2026-02-01 11:00")
    await env.press("Назад")
    await env.press("❌ Отмена")
    assert repo.search.await_args.args[:2] == (applied, order)
    with patch.object(env.client.bot, "send_document", new=AsyncMock()) as send:
        await env.press("📤 Экспорт TXT")
    send.assert_awaited_once()
    exporter.export_txt.assert_awaited_once_with(
        ACTOR, applied, order, scope=scope, timezone=effective_zone
    )


@pytest.mark.req("R-II.17", "R-II.6")
@pytest.mark.parametrize(
    ("invalid_local", "hint"),
    [
        ("2026-10-25 02:30", "Укажите числовое смещение UTC"),
        ("2026-03-29 02:30", "Выберите корректное время"),
    ],
    ids=["fold", "gap"],
)
async def test_invalid_dst_input_preserves_draft_and_accepts_explicit_instants(
    invalid_local: str, hint: str
) -> None:
    replies: list[str] = []

    class ReplyBot(FakeBot):
        async def __call__(
            self, method: TelegramMethod[Any], request_timeout: int | None = None
        ) -> Any:
            if isinstance(method, SendMessage):
                replies.append(method.text)
                return
            return await super().__call__(method, request_timeout)

    staff = _user(ACTOR)
    staff.timezone = "Europe/Berlin"
    repo = AsyncMock()
    repo.search.return_value = Page([], None, None, False, 0)
    env = Env(SUPER, users=[staff], activity_repository=repo)
    env.client.bot = ReplyBot()  # type: ignore[no-untyped-call]
    await env.start()
    await env.press("Логи")
    await env.press("🔍 Фильтры")
    await env.press("✓ 📅 Период")
    await env.press("Начало")
    await env.send("2026-10-25 02:30+02:00")
    await env.press("Конец")
    await env.send("2026-10-25 01:30Z")
    draft_summary = "25.10.2026 02:30 – 25.10.2026 02:30"
    assert draft_summary in env.text()

    await env.press("Начало")
    await env.client.send(invalid_local)
    assert len(replies) == 1 and "Europe/Berlin" in replies[0] and hint in replies[0]
    # The editor must stay open; cancelling the input must reveal the same draft.
    await env.press("❌ Отмена")
    assert draft_summary in env.text()
    repo.search.assert_awaited_once()
    await env.press("Назад")
    await env.press("✅ Применить")
    applied = repo.search.await_args.args[0]
    assert applied.start_at == datetime(2026, 10, 25, 0, 30, tzinfo=UTC)
    assert applied.end_at == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)


@pytest.mark.req("R-II.17", "R-II.6")
@pytest.mark.parametrize(
    ("zone", "start_iso"),
    [("Asia/Tokyo", "9999-12-31T16:00:00Z"), ("Etc/GMT+5", "0001-01-01T00:00:00Z")],
    ids=["upper-overflow", "lower-overflow"],
)
async def test_extreme_utc_start_bound_is_applied_and_displayed(zone: str, start_iso: str) -> None:
    start = datetime.fromisoformat(start_iso)
    end = start + timedelta(hours=6)
    utc_label = start_iso.replace("T", " ").removesuffix("Z") + "+00:00 UTC"
    staff = _user(ACTOR)
    staff.timezone = zone
    event = UserActivity(
        id=uuid4(), created_at=start, telegram_bot_id=1, username="visitor", action_type="click"
    )
    repo = AsyncMock()
    repo.search.side_effect = [
        Page([], None, None, False, 0),
        Page([ActivityRow(event)], None, None, False, 1),
    ]
    env = Env(SUPER, users=[staff], activity_repository=repo, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    await env.press("🔍 Фильтры")
    await env.press("✓ 📅 Период")
    await env.press("Начало")
    await env.send(start_iso)
    await env.press("Конец")
    await env.send(end.isoformat())
    await env.press("Начало")
    assert f"Текущее: {utc_label}" in env.text()
    await env.press("❌ Отмена")
    await env.press("Назад")
    await env.press("✅ Применить")

    assert repo.search.await_count == 2
    applied = repo.search.await_args.args[0]
    assert (applied.start_at, applied.end_at) == (start, end)
    assert applied.start_at.tzinfo is UTC and applied.end_at.tzinfo is UTC
    assert f"Часовой пояс: {zone}" in env.text()
    assert f"Период: {start.strftime('%d.%m.%Y %H:%M')} UTC – " in env.text()
    assert f"{utc_label} | Master | @visitor | click" in env.text()


@pytest.mark.parametrize("revoked", [False, True])
async def test_logs_back_exits_to_main_menu_without_reading_logs(revoked: bool) -> None:
    repo = AsyncMock(spec=ActivityQueryRepository)
    repo.search.return_value = Page([], None, None, False, 0)
    env = Env(VIEWER, activity_repository=repo)
    await env.start()
    await env.press("Логи")
    env.assert_html_heading("<b>Логи активности</b>")
    assert "🏠 В меню" not in env.buttons()
    if revoked:
        env.snapshot = replace(VIEWER, role_permissions={})
    assert env.buttons().count("⬅️ Назад") == 1
    await env.press("Назад")
    env.assert_html_heading("<b>Панель управления платформой</b>")
    assert ("Логи" in env.buttons()) is not revoked
    repo.search.assert_awaited_once()


def _assert_log_editor_navigation(env: Env, expected: str) -> None:
    navigation = {"⬅️ Назад", "❌ Отмена", "🔍 К фильтрам"}
    assert [button for button in env.buttons() if button in navigation] == [expected]
    # menu-button wave: every editor window carries «В меню» as its own bottom row
    assert "🏠 В меню" in env.buttons()


async def test_log_filter_editor_headings_and_back_actions() -> None:
    repo = AsyncMock(spec=ActivityQueryRepository)
    repo.search.return_value = Page([], None, None, False, 0)
    options = AsyncMock()
    options.page.return_value = ([], False)
    env = Env(SUPER, activity_repository=repo, filter_options=options)
    await env.start()
    await env.press("Логи")
    await env.press("🔍 Фильтры")
    env.assert_html_heading("<b>Фильтры логов</b>")
    _assert_log_editor_navigation(env, "❌ Отмена")
    await env.press("👥 Пользователи")
    env.assert_html_heading("<b>Пользователи</b>")
    _assert_log_editor_navigation(env, "⬅️ Назад")
    await env.press("🆔 Telegram ID")
    env.assert_html_heading("<b>Введите Telegram ID</b>")
    _assert_log_editor_navigation(env, "❌ Отмена")
    assert "Пример: 123456789" in env.text()
    await env.press("❌ Отмена")
    env.assert_html_heading("<b>Пользователи</b>")
    _assert_log_editor_navigation(env, "⬅️ Назад")
    await env.press("Назад")
    env.assert_html_heading("<b>Фильтры логов</b>")
    _assert_log_editor_navigation(env, "❌ Отмена")
    await env.press("🤖 Боты")
    await env.press("🤖 Бот магазина")
    env.assert_html_heading("<b>Бот магазина</b> · 1")
    _assert_log_editor_navigation(env, "⬅️ Назад")
    await env.press("Назад")
    env.assert_html_heading("<b>Боты</b>")
    _assert_log_editor_navigation(env, "⬅️ Назад")
    await env.press("Назад")
    env.assert_html_heading("<b>Фильтры логов</b>")
    _assert_log_editor_navigation(env, "❌ Отмена")
    repo.search.assert_awaited_once()
    await env.press("❌ Отмена")
    env.assert_html_heading("<b>Логи активности</b>")
    # LogsSG.list — category b root: «Назад» present, «В меню» absent (menu-button wave).
    assert "⬅️ Назад" in env.buttons()
    assert "🏠 В меню" not in env.buttons()
    assert not ({"❌ Отмена", "🔍 К фильтрам"} & set(env.buttons()))


# --- round 3: first/last page jumps (reverse-keyset last) --------------------------------


def _paged_repository(total: int) -> tuple[AsyncMock, list[Any]]:
    """In-memory keyset fake mirroring ActivityQueryRepository.search semantics."""
    moment = datetime(2026, 11, 21, 11, 54, tzinfo=UTC)
    rows = [
        ActivityRow(
            UserActivity(
                id=uuid4(),
                created_at=moment - timedelta(minutes=i),
                telegram_bot_id=1,
                username=f"v_{i:02d}",
                action_type="command",
            )
        )
        for i in range(total)
    ]
    calls: list[Any] = []

    def marker(row: ActivityRow) -> str:
        return f"{row.activity.created_at.isoformat()}|{row.activity.id}"

    async def search(
        f: Any,
        order: str,
        cursor: Any = None,
        limit: int = 12,
        *,
        scope: Any,
        backward: bool = False,
    ) -> Page:
        calls.append((f, order, cursor, scope, backward, limit))
        ordered = rows if order == "newest" else rows[::-1]
        start = 0
        if cursor is not None:
            ts, ident = cursor
            idx = next(
                i
                for i, row in enumerate(ordered)
                if (row.activity.created_at, row.activity.id) == (ts, ident)
            )
            start = max(0, idx - limit) if backward else idx + 1
        items = ordered[start : start + limit]
        more = start + limit < len(ordered)
        next_cursor = (
            marker(items[-1]) if items and (more or (backward and cursor is not None)) else None
        )
        previous_cursor = (
            marker(items[0]) if items and (start > 0 if backward else cursor is not None) else None
        )
        return Page(items, next_cursor, previous_cursor, next_cursor is not None, total)

    repo = AsyncMock(search=search, decode_cursor=ActivityQueryRepository.decode_cursor)
    return repo, calls


@pytest.mark.req("R-II.6")
@pytest.mark.parametrize("order", ["newest", "oldest"])
@pytest.mark.parametrize("total", [30, 25], ids=["partial-6", "partial-1"])
async def test_last_reverse_keyset_and_first_reset(order: str, total: int) -> None:
    repo, calls = _paged_repository(total)
    env = Env(SUPER, activity_repository=repo, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    if order == "oldest":
        await env.press("Сначала старые")
    pages = (total + 11) // 12
    assert f"1/{pages}" in env.text()
    assert "1" not in env.buttons() and "›" in env.buttons()  # first page: no first
    await env.press("›")
    assert f"2/{pages}" in env.text()
    await env.press("3")
    assert f"{pages}/{pages}" in env.text()
    jumped = calls[-1]
    opposite = "oldest" if order == "newest" else "newest"
    assert jumped[1] == opposite and jumped[2] is None and jumped[4] is False
    tail = total % 12
    assert jumped[5] == tail  # reverse keyset reads only the remainder (no offset)
    if order == "newest":
        expected = [f"@v_{i:02d}" for i in range(total - tail, total)]
        absent = f"@v_{total - tail - 1:02d}"
    else:
        expected = [f"@v_{i:02d}" for i in range(tail - 1, -1, -1)]
        absent = f"@v_{tail:02d}"
    assert all(name in env.text() for name in expected)
    assert absent not in env.text()
    assert "›" not in env.buttons() and "1" in env.buttons()  # last page: no last
    await env.press("‹")  # keyset-backward from the last page over its first row
    assert f"{pages - 1}/{pages}" in env.text()
    back = calls[-1]
    assert back[1] == order and back[4] is True and back[2] is not None
    await env.press("1")
    assert f"1/{pages}" in env.text()
    assert calls[-1][2] is None and calls[-1][1] == order and calls[-1][5] == 12
    assert "1" not in env.buttons() and "›" in env.buttons()


@pytest.mark.req("R-II.6")
async def test_last_full_page_when_total_is_multiple_of_page_size() -> None:
    repo, calls = _paged_repository(24)
    env = Env(SUPER, activity_repository=repo, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    await env.press("2")
    assert "2/2" in env.text()
    assert calls[-1][1] == "oldest" and calls[-1][5] == 12  # remainder 0 -> full page
    assert env.text().count(" | command") == 12
    assert "@v_23" in env.text() and "@v_11" not in env.text()
    assert "›" not in env.buttons() and "1" in env.buttons()


@pytest.mark.req("R-II.6")
async def test_first_last_keep_applied_filters_and_order() -> None:
    repo, calls = _paged_repository(30)
    env = Env(SUPER, activity_repository=repo, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    await env.press("🔍 Фильтры")
    await env.press("👥 Пользователи")
    await env.press("🆔 Telegram ID")
    await env.send("456")
    await env.press("Назад")
    await env.press("✅ Применить")
    applied = calls[-1][0]
    assert applied.telegram_user_id == 456
    await env.press("›")
    await env.press("3")
    assert "3/3" in env.text()
    assert calls[-1][0] == applied and calls[-1][1] == "oldest" and calls[-1][5] == 6
    await env.press("Сначала старые")
    assert calls[-1][0] == applied and calls[-1][2] is None
    await env.press("3")
    assert "3/3" in env.text()
    assert calls[-1][0] == applied and calls[-1][1] == "newest" and calls[-1][5] == 6
    await env.press("1")
    assert "1/3" in env.text()
    assert calls[-1][0] == applied and calls[-1][1] == "oldest" and calls[-1][5] == 12


@pytest.mark.req("R-II.6")
@pytest.mark.parametrize("total", [0, 5])
async def test_first_last_hidden_on_empty_and_single_page(total: int) -> None:
    repo, _calls = _paged_repository(total)
    env = Env(SUPER, activity_repository=repo, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    assert "1" not in env.buttons() and "›" not in env.buttons()
    assert ("0/0" if total == 0 else "1/1") in env.text()
    assert not {"1", "›"} & set(env.buttons())


@pytest.mark.req("R-II.6")
@pytest.mark.parametrize("change", ["shrunk", "grown"])
async def test_last_jump_stale_window_recovers_via_back(change: str) -> None:
    moment = datetime(2026, 11, 21, 11, 54, tzinfo=UTC)
    rows = [
        ActivityRow(
            UserActivity(id=uuid4(), created_at=moment, telegram_bot_id=1, username=f"v_{i}")
        )
        for i in range(12)
    ]
    tail_rows = [
        ActivityRow(
            UserActivity(id=uuid4(), created_at=moment, telegram_bot_id=1, username=f"t_{i}")
        )
        for i in range(6)
    ]
    cursor = f"{moment.isoformat()}|{uuid4()}"
    if change == "shrunk":
        jump_page = Page([], None, None, False, 10)  # empty window, pages collapsed to 1
        recovered = Page(rows[:10], None, None, False, 10)
        final = "1/1"
    else:
        jump_page = Page(tail_rows, None, None, False, 31)  # 6 rows, fresh remainder 7
        recovered = Page(rows, cursor, None, True, 31)
        final = "1/3"
    repo = AsyncMock(decode_cursor=ActivityQueryRepository.decode_cursor)
    repo.search.side_effect = [
        Page(rows, cursor, None, True, 30),
        Page(rows, None, cursor, False, 30),
        jump_page,
        recovered,
    ]
    env = Env(SUPER, activity_repository=repo, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    await env.press("›")
    assert "2/3" in env.text()
    await env.press("3")
    jump = repo.search.await_args_list[-1]
    assert jump.args[1] == "oldest" and jump.args[2] is None and jump.args[3] == 6
    assert "Список изменился" in env.text()
    assert "1" in env.buttons() and "›" not in env.buttons()
    await env.press("‹")  # stale recovery resets to the first page
    reset = repo.search.await_args_list[-1]
    assert reset.args[2] is None and "offset" not in reset.kwargs
    assert final in env.text()


@pytest.mark.req("R-II.6")
async def test_last_jump_growth_by_full_page_is_stale() -> None:
    """25 -> 37 between click and render: remainder stays 1, but pages 3 -> 4 is stale."""
    moment = datetime(2026, 11, 21, 11, 54, tzinfo=UTC)
    rows = [
        ActivityRow(
            UserActivity(id=uuid4(), created_at=moment, telegram_bot_id=1, username=f"v_{i}")
        )
        for i in range(12)
    ]
    tail_one = [
        ActivityRow(UserActivity(id=uuid4(), created_at=moment, telegram_bot_id=1, username="t_0"))
    ]
    cursor = f"{moment.isoformat()}|{uuid4()}"
    repo = AsyncMock(decode_cursor=ActivityQueryRepository.decode_cursor)
    repo.search.side_effect = [
        Page(rows, cursor, None, True, 25),
        Page(rows, None, cursor, False, 25),
        Page(tail_one, None, None, False, 37),  # +12 rows: remainder still 1, pages 3 -> 4
        Page(rows, cursor, None, True, 37),
    ]
    env = Env(SUPER, activity_repository=repo, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    await env.press("›")
    assert "2/3" in env.text()
    await env.press("3")
    jump = repo.search.await_args_list[-1]
    assert jump.args[3] == 1  # cached remainder of total=25
    assert "Список изменился" in env.text() and "3/4" in env.text()
    assert "1" in env.buttons() and "›" not in env.buttons()
    await env.press("‹")  # stale recovery resets to the first page
    reset = repo.search.await_args_list[-1]
    assert reset.args[2] is None
    assert "1/4" in env.text()


@pytest.mark.req("R-II.6")
async def test_last_page_survives_choices_pagination_offset() -> None:
    """choices pagination writes dialog_data['offset']; the list last-jump must ignore it."""
    shop = uuid4()
    option_rows = [FilterOption(str(1000 + i), f"Bot {i:02d}", shop) for i in range(15)]
    options = AsyncMock()

    def page(kind: str, scope: Any, tenant: Any, offset: int) -> tuple[list[FilterOption], bool]:
        return option_rows[offset : offset + 10], offset + 10 < len(option_rows)

    options.page.side_effect = page
    options.get.return_value = None
    repo, calls = _paged_repository(30)
    env = Env(SUPER, activity_repository=repo, filter_options=options, master_telegram_bot_id=1)
    await env.start()
    await env.press("Логи")
    await env.press("3")
    assert "3/3" in env.text()
    await env.press("🔍 Фильтры")
    await env.press("🤖 Боты")
    await env.press("🤖 Бот магазина")
    await env.press("→")  # choices offset becomes 10 in the same dialog_data
    assert "Bot 10" in env.buttons()
    await env.press("Назад")
    await env.press("Назад")
    await env.press("❌ Отмена")
    assert "3/3" in env.text()  # still the last page, no offset collision
    assert "@v_29" in env.text() and "@v_23" not in env.text()
    assert calls[-1][1] == "oldest" and calls[-1][5] == 6
    await env.client.click(env.messages.last_message(), Forged(env._data("prev")))
    assert "2/3" in env.text()


def test_result_filter_buttons_are_translated_msgids() -> None:
    """The result filter buttons are «Каптча» / «Техработы» / «Успех» (icons kept)."""
    buttons = _buttons()
    assert buttons["result_captcha"] == "⚠ Каптча"
    assert buttons["result_maintenance"] == "⚠ Техработы"
    assert buttons["result_success"] == "✅ Успех"
    assert not any(
        label.endswith((" captcha", " maintenance", " success")) for label in buttons.values()
    )
