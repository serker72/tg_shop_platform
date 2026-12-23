"""Unit tests of task-10: catalog button validation, delivery keyboard, redelivery scan."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from aiogram.types import Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy.dialects import postgresql
from structlog.testing import capture_logs

from app.entrypoints.bot_worker import mailings as worker
from app.modules.mailings import service as svc
from app.modules.orders import tasks as orders_tasks
from app.modules.storefront.presentation.tg_client.catalog import (
    _is_mailing_entry_screen,
)
from app.shared_kernel.domain.exceptions import ValidationError

pytestmark = pytest.mark.req("R-III.1")


class _FakeScopedRepo:
    """Emulates the scoped live read of BaseRepository.list_by_ids (tenant + tombstone)."""

    rows: list[Any] = []

    def __init__(self, session: Any) -> None:
        self._session = session

    async def list_by_ids(self, scope: Any, ids: Any) -> list[Any]:
        return [
            row
            for row in type(self).rows
            if row.tenant_id == scope.tenant_id and row.id in ids and not row.is_deleted
        ]


@pytest.fixture
def fake_repo(monkeypatch: pytest.MonkeyPatch) -> type[_FakeScopedRepo]:
    repo_cls = type("BoundFakeRepo", (_FakeScopedRepo,), {"rows": []})
    for button_type in ("category", "subcategory", "product"):
        monkeypatch.setitem(svc._CATALOG_REPOSITORIES, button_type, repo_cls)
    return repo_cls


def _row(tenant_id: Any, **kw: Any) -> SimpleNamespace:
    return SimpleNamespace(
        id=kw.get("id", uuid4()),
        tenant_id=tenant_id,
        is_active=kw.get("is_active", True),
        is_deleted=kw.get("is_deleted", False),
        name_i18n={"ru": "Товар"},
    )


async def test_validate_catalog_target_accepts_live_own_row(
    fake_repo: type[_FakeScopedRepo],
) -> None:
    tenant_id = uuid4()
    row = _row(tenant_id)
    fake_repo.rows = [row]
    value = await svc.validate_button_target(AsyncMock(), tenant_id, "product", str(row.id))
    assert value == str(row.id)


async def test_validate_catalog_target_rejects_foreign_tenant(
    fake_repo: type[_FakeScopedRepo],
) -> None:
    row = _row(uuid4())
    fake_repo.rows = [row]
    with pytest.raises(ValidationError) as exc:
        await svc.validate_button_target(AsyncMock(), uuid4(), "category", str(row.id))
    assert exc.value.code == "invalid_button_target"


async def test_validate_catalog_target_rejects_deleted_and_inactive(
    fake_repo: type[_FakeScopedRepo],
) -> None:
    tenant_id = uuid4()
    deleted = _row(tenant_id, is_deleted=True)
    inactive = _row(tenant_id, is_active=False)
    fake_repo.rows = [deleted, inactive]
    for row in (deleted, inactive):
        with pytest.raises(ValidationError) as exc:
            await svc.validate_button_target(AsyncMock(), tenant_id, "subcategory", str(row.id))
        assert exc.value.code == "invalid_button_target"


async def test_validate_catalog_target_rejects_non_uuid(
    fake_repo: type[_FakeScopedRepo],
) -> None:
    with pytest.raises(ValidationError) as exc:
        await svc.validate_button_target(AsyncMock(), uuid4(), "product", "42")
    assert exc.value.code == "invalid_button_target"


async def test_validate_link_and_contest_unchanged() -> None:
    session, tenant_id = AsyncMock(), uuid4()
    assert (
        await svc.validate_button_target(session, tenant_id, "link", "https://x.example")
        == "https://x.example"
    )
    with pytest.raises(ValidationError) as exc:
        await svc.validate_button_target(session, tenant_id, "link", "ftp://x")
    assert exc.value.code == "invalid_button_url"
    # contest stays a IV stub: any non-empty value passes.
    assert await svc.validate_button_target(session, tenant_id, "contest", "soon") == "soon"


async def test_keyboard_builds_catalog_callbacks_within_64_bytes() -> None:
    pid, cid, sid = uuid4(), uuid4(), uuid4()
    snapshot = [
        {"label": "L", "button_type": "link", "target_value": "https://x"},
        {"label": "C", "button_type": "category", "target_value": str(cid)},
        {"label": "S", "button_type": "subcategory", "target_value": str(sid)},
        {"label": "P", "button_type": "product", "target_value": str(pid)},
    ]

    async def exists(_t: str, _v: str) -> bool:
        return True

    keyboard, skipped = await worker.mailing_keyboard(snapshot, target_exists=exists)
    assert skipped == 0
    assert keyboard is not None
    datas = [
        button.callback_data
        for row in keyboard.inline_keyboard
        for button in row
        if button.callback_data
    ]
    # F19 R29: mailing-only prefixes with the ``:0`` page marker (sf:c:/sf:sub: would
    # edit the mailing in place); 40 / 40 / 38 bytes.
    assert datas == [f"sf:mc:{cid.hex}:0", f"sf:ms:{sid.hex}:0", f"sf:mp:{pid.hex}"]
    assert [len(data.encode()) for data in datas] == [40, 40, 38]
    assert all(not data.startswith(("sf:c:", "sf:sub:")) for data in datas)
    assert all(len(data.encode()) <= 64 for data in datas)
    assert keyboard.inline_keyboard[0][0].url == "https://x"


async def test_keyboard_skips_invalid_targets_with_warning() -> None:
    snapshot = [
        {"label": "bad", "button_type": "product", "target_value": str(uuid4())},
        {"label": "notuuid", "button_type": "category", "target_value": "42"},
        {"label": "contest", "button_type": "contest", "target_value": "x"},
        {"label": "ok", "button_type": "link", "target_value": "https://x"},
    ]

    async def exists(_t: str, _v: str) -> bool:
        return False

    with capture_logs() as logs:
        keyboard, skipped = await worker.mailing_keyboard(snapshot, target_exists=exists)
    assert skipped == 2  # contest is a silent stub, not an invalid target
    assert keyboard is not None
    assert len(keyboard.inline_keyboard) == 1
    warnings = [entry for entry in logs if entry["event"] == "mailing_button_skipped"]
    assert len(warnings) == 2


async def test_keyboard_without_resolver_skips_catalog_buttons() -> None:
    keyboard, skipped = await worker.mailing_keyboard(
        [{"label": "P", "button_type": "product", "target_value": str(uuid4())}]
    )
    assert keyboard is None
    assert skipped == 1


def test_redelivery_scan_filters_grace_cap_and_limit() -> None:
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=UTC)
    dialect = postgresql.dialect()  # type: ignore[no-untyped-call]
    sql = str(
        orders_tasks.redelivery_scan_stmt(now).compile(
            dialect=dialect, compile_kwargs={"literal_binds": True}
        )
    )
    assert "orders.status = 'PAID'" in sql
    assert "orders.delivered_at IS NULL" in sql
    assert f"orders.delivery_attempts < {orders_tasks.REDELIVERY_MAX_ATTEMPTS}" in sql
    # grace window: now - 300 seconds
    assert "2026-12-19 11:55:00" in sql
    assert "ORDER BY orders.created_at ASC" in sql
    assert f"LIMIT {orders_tasks.REDELIVERY_BATCH_LIMIT}" in sql
    assert orders_tasks.REDELIVERY_MAX_ATTEMPTS == 10
    assert orders_tasks.REDELIVERY_GRACE_SECONDS == 300
    # W5 п.16б: the constant stays the fallback default of the env knob.
    assert orders_tasks.REDELIVERY_BATCH_LIMIT == 6


def test_redelivery_batch_limit_env_knob(monkeypatch: pytest.MonkeyPatch) -> None:
    """W5 п.16б: ORDERS_REDELIVERY_BATCH_LIMIT (default 6, 1..50 = scan window)."""
    from app.core.config import Settings

    monkeypatch.delenv("ORDERS_REDELIVERY_BATCH_LIMIT", raising=False)
    assert Settings(_env_file=None).orders.redelivery_batch_limit == 6
    monkeypatch.setenv("ORDERS_REDELIVERY_BATCH_LIMIT", "3")
    assert Settings(_env_file=None).orders.redelivery_batch_limit == 3
    monkeypatch.setenv("ORDERS_REDELIVERY_BATCH_LIMIT", "51")
    with pytest.raises(ValueError):
        Settings(_env_file=None)
    monkeypatch.setenv("ORDERS_REDELIVERY_BATCH_LIMIT", "0")
    with pytest.raises(ValueError):
        Settings(_env_file=None)
    # W5-fix B8: the knob's upper bound is tied to the scan window constant
    from app.core.config import OrdersSettings

    field = OrdersSettings.model_fields["redelivery_batch_limit"]
    le = next(meta.le for meta in field.metadata if hasattr(meta, "le"))
    assert le == orders_tasks.REDELIVERY_SCAN_WINDOW


def test_redelivery_budget_constants() -> None:
    """fix-2: bounded sleep + hard pass budget stay under the every(300) TTL (600 s)."""
    assert orders_tasks.REDELIVERY_RETRY_AFTER_MAX_SECONDS == 30
    assert orders_tasks.REDELIVERY_PASS_BUDGET_SECONDS <= 600
    assert orders_tasks.REDELIVERY_SCAN_WINDOW >= orders_tasks.REDELIVERY_BATCH_LIMIT
    assert orders_tasks.REDELIVERY_SKIP_MARKER_TTL_SECONDS == 1800


async def test_send_media_deadline_aborts_multifile_order_as_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fix-2: the real limiter is the deadline inside the file loop (not batch*3*threshold).

    The first file crosses the deadline; the order aborts as transient before the
    second file's storage.get, and the attempt is burned exactly once.
    """
    clock = {"now": 1000.0}
    monkeypatch.setattr("app.modules.orders.tasks.time.monotonic", lambda: clock["now"])
    burns: list[int] = []

    async def on_first_send() -> None:
        burns.append(1)

    storage = AsyncMock()
    storage.get.return_value = b"x"
    bot = AsyncMock()

    async def _send(*_a: Any, **_k: Any) -> Any:
        clock["now"] = 2000.0  # the first send crosses the deadline
        return SimpleNamespace(photo=[SimpleNamespace(file_id="F")])

    bot.send_photo.side_effect = _send
    items = [
        SimpleNamespace(
            media={"files": [{"key": f"k{i}", "kind": "photo"} for i in range(5)]},
            description=None,
        )
    ]
    result = await orders_tasks._send_media(
        bot, 1, items, storage, on_first_attempt=on_first_send, deadline=1500.0
    )
    assert result.transient is True
    assert result.permanent == []
    assert result.sent == 1  # the first file went out before the deadline
    assert burns == [1]  # exactly one increment, never repeated
    assert bot.send_photo.await_count == 1
    assert storage.get.await_count == 1  # aborted before the second file's get


async def test_send_media_past_deadline_aborts_before_any_send() -> None:
    burns: list[int] = []

    async def on_first_send() -> None:
        burns.append(1)

    storage = AsyncMock()
    bot = AsyncMock()
    items = [SimpleNamespace(media={"files": [{"key": "k", "kind": "photo"}]}, description=None)]
    result = await orders_tasks._send_media(
        bot, 1, items, storage, on_first_attempt=on_first_send, deadline=time.monotonic() - 1
    )
    assert result.transient is True
    assert result.sent == 0
    assert burns == []
    storage.get.assert_not_awaited()


def test_truncate_caption_counts_utf16_units_and_keeps_surrogate_pairs() -> None:
    assert orders_tasks.truncate_caption("a" * 1024) == "a" * 1024
    # 1023 BMP units + one astral char (2 units) = 1025 -> cut, the pair is never split
    assert orders_tasks.truncate_caption("a" * 1023 + "😀") == "a" * 1023 + "…"
    result = orders_tasks.truncate_caption("😀" * 600)
    assert len(result.encode("utf-16-le")) // 2 <= 1024
    assert result.endswith("…")
    assert orders_tasks.truncate_caption("b" * 2000) == "b" * 1023 + "…"


async def test_keyboard_all_targets_invalid_returns_none() -> None:
    async def exists(_t: str, _v: str) -> bool:
        return False

    snapshot = [
        {"label": "P", "button_type": "product", "target_value": str(uuid4())},
        {"label": "C", "button_type": "category", "target_value": str(uuid4())},
    ]
    keyboard, skipped = await worker.mailing_keyboard(snapshot, target_exists=exists)
    assert keyboard is None
    assert skipped == 2


async def test_keyboard_never_delivers_launch_tombstones() -> None:
    """F19 R28: a template deleted before launch stays in the snapshot as a tombstone."""
    tombstone = {
        "id": str(uuid4()),
        "label": "gone",
        "button_type": "product",
        "target_value": str(uuid4()),
        "dropped": True,
    }
    live = {"label": "ok", "button_type": "link", "target_value": "https://x"}

    async def exists(_t: str, _v: str) -> bool:
        raise AssertionError("a tombstone must not be revalidated")

    with capture_logs() as logs:
        keyboard, skipped = await worker.mailing_keyboard([tombstone, live], target_exists=exists)
    assert skipped == 0  # neither delivered nor counted as invalid
    assert keyboard is not None
    assert len(keyboard.inline_keyboard) == 1
    assert not [entry for entry in logs if entry["event"] == "mailing_button_skipped"]


def test_report_text_lists_dropped_then_invalid_buttons() -> None:
    """F19 R28: the creator report gets the «Пропущено удалённых кнопок» line (launch,
    before the delivery-time «невалидных» line); both only when the counter is non-zero."""
    import gettext as gettext_module

    mailing = cast(
        Any,
        SimpleNamespace(
            status="COMPLETED", sent_count=3, blocked_count=0, failed_count=1, total_recipients=4
        ),
    )
    translation = gettext_module.NullTranslations()
    text = worker._report_text(translation, mailing, skipped_buttons=2, dropped_buttons=1)
    assert text == (
        "Рассылка завершена (COMPLETED): отправлено 3, заблокировано 0, ошибок 1 из 4. "
        "Пропущено удалённых кнопок: 1. Пропущено невалидных кнопок: 2."
    )
    assert "Пропущено" not in worker._report_text(translation, mailing)


def test_obsolete_stub_texts_are_gone() -> None:
    """F19 R27: no «доступно позже» / «заглушка» promises in the app sources."""
    app_dir = Path(__file__).resolve().parents[2] / "app"
    offenders = [
        f"{path.relative_to(app_dir)}: {needle}"
        for path in sorted(app_dir.rglob("*.py"))
        for needle in ("доступно позже", "заглушка, доступно в следующих версиях")
        if needle in path.read_text(encoding="utf-8")
    ]
    assert not offenders


def test_button_row_label_has_no_stub_suffix() -> None:
    from app.modules.mailings.presentation.tg_master.buttons import _row_label

    assert _row_label("Акции", "category") == "Акции · 🏷 Категория"
    assert _row_label("Сайт", "link") == "Сайт · 🔗 Ссылка"


async def test_count_invalid_buttons_skips_tombstones(fake_repo: type[_FakeScopedRepo]) -> None:
    """TP-5: a tombstone is not revalidated; only live catalog buttons with an unavailable
    target count (the Master Bot card line)."""
    tenant_id = uuid4()
    fake_repo.rows = []  # nothing live in the catalog
    service = svc.MailingService(
        AsyncMock(), permissions=AsyncMock(), publisher=AsyncMock(), storage=AsyncMock()
    )
    mailing = SimpleNamespace(
        tenant_id=tenant_id,
        buttons_snapshot=[
            {
                "id": str(uuid4()),
                "label": "gone",
                "button_type": "product",
                "target_value": str(uuid4()),
                "dropped": True,
            },
            {
                "id": str(uuid4()),
                "label": "p",
                "button_type": "product",
                "target_value": str(uuid4()),
            },
            {"id": str(uuid4()), "label": "c", "button_type": "category", "target_value": "42"},
            {"id": str(uuid4()), "label": "l", "button_type": "link", "target_value": "https://x"},
        ],
    )
    assert await service.count_invalid_buttons(cast(Any, mailing)) == 2


def _one_button_screen(data: str, text: str) -> Message:
    return Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=1, type="private"),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=text, callback_data=data)]]
        ),
    )


def test_mailing_entry_screen_detection_pin() -> None:
    """TP-4: mailing buttons (``:0`` marker) are NEVER entry screens - even a single button
    labelled «Назад» in the last row; rendered screens (pages >= 1 / ``sf:mb``) are, with
    no text check at all."""
    hex32 = uuid4().hex
    assert not _is_mailing_entry_screen(_one_button_screen(f"sf:mc:{hex32}:0", "Назад"))
    assert not _is_mailing_entry_screen(_one_button_screen(f"sf:ms:{hex32}:0", "Назад"))
    assert not _is_mailing_entry_screen(_one_button_screen("sf:mp:" + hex32, "Назад"))
    assert not _is_mailing_entry_screen(_one_button_screen(f"sf:mc:{hex32}:x", "Назад"))
    assert not _is_mailing_entry_screen(_one_button_screen("sf:c:" + hex32 + ":1", "Назад"))
    assert _is_mailing_entry_screen(_one_button_screen(f"sf:mc:{hex32}:1", "Назад"))
    assert _is_mailing_entry_screen(_one_button_screen(f"sf:ms:{hex32}:12", "Whatever"))
    assert _is_mailing_entry_screen(_one_button_screen("sf:mb", "Whatever"))
    two_rows = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=1, type="private"),
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="A", callback_data="sf:mb")],
                [
                    InlineKeyboardButton(text="B", callback_data="sf:x"),
                    InlineKeyboardButton(text="C", callback_data="sf:mb"),
                ],
            ]
        ),
    )
    assert not _is_mailing_entry_screen(two_rows)  # the back row must be a single button
