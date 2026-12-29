"""Fix-wave III, task 4 (stage A - tests only, RED by design): moderation log events and
mailing media in the ``tenant.logs`` consumer.

User decision: (a) switching the shop-level moderation flag and (b) switching the global
moderation are logged - ONE event per affected shop; the media of a mailing is attached to the
``mailing_started`` log (the final report carries no media).
"""

from __future__ import annotations

import ast
import asyncio
import inspect
from contextlib import suppress
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from aiogram.types import BufferedInputFile

from app.entrypoints.bot_worker import tenant_logs as consumer
from app.modules.iam.admin_service import TenantAdminService
from app.modules.mailings.service import MailingService
from app.modules.system.service import SystemSettingsService
from app.modules.system.service import _NoChange as _SystemNoChange
from app.shared_kernel.domain.storage import StorageObjectNotFoundError
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
)
from tests.unit.test_tenant_log_consumer import _channel, _envelope, _message, _register
from tests.unit.test_tenant_log_wiring import FakeSession, Recorder

TENANT = UUID("11111111-1111-1111-1111-111111111111")

pytestmark = pytest.mark.req("R-III.7")

ACTOR = 4242


class _LogSpy:
    """Module ``_log`` substitute (``capture_logs`` is unreliable in the full unit session)."""

    def __init__(self) -> None:
        self.events: list[tuple[str, str | None]] = []

    def _record(self, level: str, event: str | None, *_: Any, **__: Any) -> None:
        self.events.append((level, event))

    def debug(self, event: str | None = None, *a: Any, **kw: Any) -> None:
        self._record("debug", event, *a, **kw)

    def info(self, event: str | None = None, *a: Any, **kw: Any) -> None:
        self._record("info", event, *a, **kw)

    def warning(self, event: str | None = None, *a: Any, **kw: Any) -> None:
        self._record("warning", event, *a, **kw)

    def error(self, event: str | None = None, *a: Any, **kw: Any) -> None:
        self._record("error", event, *a, **kw)

    def has(self, level: str, event: str) -> bool:
        return (level, event) in self.events


# --- (1) shop-level moderation flag ----------------------------------------------------------


def _admin(rec: Recorder, *, current: bool, name: str = "Shop") -> tuple[TenantAdminService, Any]:
    """``TenantAdminService`` with the REAL ``_audit`` -> tenant log hook, scripted session."""
    service = TenantAdminService.__new__(TenantAdminService)
    tenant = SimpleNamespace(
        id=uuid4(), name=name, requires_moderation=current, is_active=True, is_deleted=False
    )
    service._session = FakeSession(execute=("owner", ACTOR))  # type: ignore[assignment]
    service._repo = SimpleNamespace()  # type: ignore[assignment]
    service._permissions = SimpleNamespace(require=AsyncMock())  # type: ignore[assignment]
    service._audit_logger = SimpleNamespace(record=AsyncMock())
    service._tenant_log = rec  # type: ignore[assignment]
    service._noop = False
    service._ensure_clean_session = lambda: None  # type: ignore[method-assign]
    service._authorize = AsyncMock()  # type: ignore[method-assign]
    service._live_tenant = AsyncMock(return_value=tenant)  # type: ignore[method-assign]
    service._invalidate = AsyncMock()  # type: ignore[method-assign]
    return service, tenant


@pytest.mark.parametrize("enabled", [True, False])
async def test_shop_moderation_flag_change_publishes_one_ops_event(enabled: bool) -> None:
    """A shop flag switch -> ONE ``settings_change`` (stream ``ops``) for the target shop only:
    author (``@username`` / Telegram id), the shop name and the on/off state."""
    rec = Recorder()
    service, tenant = _admin(rec, current=not enabled, name="Шляпа")
    await service.set_requires_moderation(ACTOR, tenant.id, enabled)
    assert tenant.requires_moderation is enabled
    assert len(rec.calls) == 1
    call = rec.last
    assert call["tenant_id"] == tenant.id
    assert call["stream"] is LogStream.OPS
    assert call["event_type"] is TenantLogEventType.SETTINGS_CHANGE
    assert call["idempotency_key"].startswith("settings_change:")
    payload = call["payload"]
    assert payload["changes"] == {"requires_moderation": {"before": not enabled, "after": enabled}}
    assert payload["actor_display"] == f"@owner <code>{ACTOR}</code>"
    assert payload["shop_name"] == "Шляпа"


async def test_shop_moderation_flag_without_username_logs_telegram_id() -> None:
    rec = Recorder()
    service, tenant = _admin(rec, current=False)
    service._session = FakeSession(execute=(None, ACTOR))  # type: ignore[assignment]
    await service.set_requires_moderation(ACTOR, tenant.id, True)
    assert rec.last["payload"]["actor_display"] == f"<code>{ACTOR}</code>"


async def test_shop_moderation_flag_noop_publishes_nothing() -> None:
    rec = Recorder()
    service, tenant = _admin(rec, current=True)
    with suppress(Exception):
        await service.set_requires_moderation(ACTOR, tenant.id, True)
    assert rec.calls == []


async def test_shop_moderation_flag_event_targets_only_the_changed_shop() -> None:
    rec = Recorder()
    service, tenant = _admin(rec, current=False)
    other = uuid4()
    await service.set_requires_moderation(ACTOR, tenant.id, True)
    assert [call["tenant_id"] for call in rec.calls] == [tenant.id]
    assert other not in [call["tenant_id"] for call in rec.calls]


async def test_shop_moderation_flag_without_publisher_keeps_the_audit() -> None:
    service, tenant = _admin(Recorder(), current=False)
    service._tenant_log = None
    await service.set_requires_moderation(ACTOR, tenant.id, True)
    assert tenant.requires_moderation is True


# --- (2) global moderation switch ------------------------------------------------------------


class _FakePerm:
    def __init__(self) -> None:
        self.require = AsyncMock()

    async def get_snapshot(self, actor: int) -> Any:
        return SimpleNamespace(is_superuser=True)


def _system(
    rec: Recorder, tenants: list[Any], *, failing: Exception | None = None
) -> tuple[SystemSettingsService, Any]:
    session = _TenantsSession(tenants)
    service = SystemSettingsService(session, _FakePerm())  # type: ignore[arg-type]
    service._tenant_log = _FailingRecorder(failing) if failing is not None else rec  # type: ignore[assignment]
    if failing is not None:
        service._tenant_log = _FailingRecorder(failing)  # type: ignore[assignment]
    else:
        service._tenant_log = rec  # type: ignore[assignment]
    service._change = AsyncMock(  # type: ignore[method-assign]
        return_value=SimpleNamespace(global_requires_moderation=True)
    )
    service._publish = AsyncMock()  # type: ignore[method-assign]
    return service, service._change


class _FailingRecorder(Recorder):
    """Recorder whose ``publish`` raises (a broken outbox)."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error

    async def publish(self, session: Any, **kwargs: Any) -> bool:
        raise self.error


class _Result:
    """Rows of one scripted ``execute`` (``one_or_none`` for the actor lookup, iterable)."""

    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None

    def __iter__(self) -> Any:
        return iter(self._rows)


class _TenantsSession(FakeSession):
    """``execute`` answers the tenants query with ``(id, name)`` rows and the actor query
    with one ``(username, telegram_id)`` row; counts the log rollbacks."""

    def __init__(self, tenants: list[Any]) -> None:
        super().__init__()
        self._tenants = [(t.id, getattr(t, "name", "Shop")) for t in tenants]
        self.rollbacks = 0

    async def execute(self, stmt: Any) -> Any:
        self.statements.append(stmt)
        rows = self._tenants if "tenants.name" in str(stmt) else [("owner", ACTOR)]
        return _Result(rows)

    async def rollback(self) -> None:
        self.rollbacks += 1


@pytest.mark.parametrize("enabled", [True, False])
async def test_global_moderation_switch_publishes_one_event_per_active_shop(
    enabled: bool,
) -> None:
    """The global switch -> ONE ``settings_change`` per ACTIVE shop (with a channel and
    without one - the channel gate is the publisher's job), author = who switched it."""
    rec = Recorder()
    first, second = SimpleNamespace(id=uuid4(), name="A"), SimpleNamespace(id=uuid4(), name="B")
    service, change = _system(rec, [first, second])
    change.return_value = SimpleNamespace(global_requires_moderation=enabled)
    await service.set_global_requires_moderation(ACTOR, enabled)
    assert sorted(call["tenant_id"] for call in rec.calls) == sorted([first.id, second.id])
    for call in rec.calls:
        assert call["stream"] is LogStream.OPS
        assert call["event_type"] is TenantLogEventType.SETTINGS_CHANGE
        assert call["idempotency_key"].startswith("settings_change:")
        assert call["payload"]["changes"]["global_requires_moderation"]["after"] is enabled
        assert "before" in call["payload"]["changes"]["global_requires_moderation"]
        expected = (f"@owner <code>{ACTOR}</code>", f"<code>{ACTOR}</code>")
        assert call["payload"]["actor_display"] in expected
    assert len({call["idempotency_key"] for call in rec.calls}) == 2


async def test_global_moderation_switch_noop_publishes_nothing() -> None:
    rec = Recorder()
    service, change = _system(rec, [SimpleNamespace(id=uuid4())])
    change.side_effect = _SystemNoChange
    with suppress(Exception):
        await service.set_global_requires_moderation(ACTOR, True)
    assert rec.calls == []


async def test_global_moderation_switch_without_publisher_changes_nothing() -> None:
    service, change = _system(Recorder(), [])
    service._tenant_log = None
    await service.set_global_requires_moderation(ACTOR, True)
    change.assert_awaited_once()


# --- (3) mailing start: media keys in the payload ---------------------------------------------

_MEDIA_CASES = [
    ("photo", "mailings/t/1/photo.jpg"),
    ("video", "mailings/t/1/clip.mp4"),
    ("animation", "mailings/t/1/cat.gif"),
    ("document", "mailings/t/1/manual.pdf"),
]


def _mailing(rec: Recorder, *, media_type: str, media_ref: str | None) -> tuple[Any, Any]:
    mailing = SimpleNamespace(
        id=uuid4(),
        tenant_id=uuid4(),
        text="Акция!\nВторая строка",
        media_type=media_type,
        media_ref=media_ref,
        total_recipients=5,
    )
    storage = AsyncMock()
    service = MailingService(
        cast(Any, FakeSession(scalar="manager")),
        permissions=SimpleNamespace(require=AsyncMock()),
        publisher=cast(Any, SimpleNamespace()),
        storage=storage,
        tenant_log=cast(Any, rec),
    )
    return service, mailing


@pytest.mark.parametrize(("media_type", "media_ref"), _MEDIA_CASES)
async def test_mailing_started_payload_carries_the_media_key_and_type(
    media_type: str, media_ref: str
) -> None:
    """A mailing with media: the ``mailing_started`` payload carries the storage key and the
    EXPLICIT media type; the bytes are NOT read at the start (they are read at delivery)."""
    rec = Recorder()
    service, mailing = _mailing(rec, media_type=media_type, media_ref=media_ref)
    await service._publish_started(ACTOR, mailing)
    payload = rec.last["payload"]
    assert rec.last["event_type"] is TenantLogEventType.MAILING_STARTED
    assert payload["media_ref"] == media_ref
    assert payload["media_type"] == media_type
    assert payload["audience_count"] == 5
    cast_storage = service.storage
    cast_storage.get.assert_not_awaited()


async def test_mailing_started_without_media_has_no_media_keys_and_reads_nothing() -> None:
    rec = Recorder()
    service, mailing = _mailing(rec, media_type="text", media_ref=None)
    await service._publish_started(ACTOR, mailing)
    payload = rec.last["payload"]
    assert "media_ref" not in payload and "media_type" not in payload
    assert payload["title"] == "Акция!"
    cast_storage = service.storage
    cast_storage.get.assert_not_awaited()


async def test_launch_passes_the_media_keys_of_the_started_mailing() -> None:
    """``launch`` publishes the media keys of the launched mailing inside the launch txn."""
    rec = Recorder()
    media_ref = "mailings/t/1/banner.png"
    service, mailing = _mailing(rec, media_type="photo", media_ref=media_ref)
    mailing.status = "DRAFT"
    mailing.buttons_snapshot = []
    session = FakeSession(
        scalars=[SimpleNamespace(id=mailing.tenant_id, is_active=True, is_deleted=False)],
        scalar="manager",
    )
    service.session = session
    command = AsyncMock()
    service.publisher = SimpleNamespace(supports_transactional=True, publish_transactional=command)
    service.repo = SimpleNamespace(
        get=AsyncMock(return_value=mailing),
        buttons_by_ids=AsyncMock(return_value=[]),
        freeze_recipients=AsyncMock(return_value=3),
    )
    await service.launch(ACTOR, mailing.id)
    assert rec.last["payload"]["media_ref"] == media_ref
    assert rec.last["payload"]["media_type"] == "photo"


# --- (4) consumer: mailing media ---------------------------------------------------------------


def _mailing_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    return _envelope(TenantLogEventType.MAILING_STARTED, LogStream.OPS, payload)


_STARTED: dict[str, Any] = {
    "mailing_id": "m-1",
    "title": "Акция",
    "audience_count": 2,
    "media_ref": "mailings/t/1/banner.png",
    "media_type": "photo",
}


def _started(**overrides: Any) -> dict[str, Any]:
    return {**_STARTED, **overrides}


def _media_storage() -> Any:
    storage = AsyncMock()

    async def get(key: str) -> bytes:
        return b"img:" + key.encode()

    storage.get.side_effect = get
    return storage


@pytest.mark.parametrize(
    ("media_type", "key", "method"),
    [
        ("photo", "mailings/t/1/banner.png", "send_photo"),
        ("video", "mailings/t/1/clip.mp4", "send_video"),
        ("animation", "mailings/t/1/cat.gif", "send_animation"),
        ("document", "mailings/t/1/manual.pdf", "send_document"),
    ],
)
async def test_consumer_attaches_the_mailing_media_by_its_explicit_type(
    monkeypatch: pytest.MonkeyPatch, media_type: str, key: str, method: str
) -> None:
    """``mailing_started`` with ``media_ref``: the file is read from the storage and sent
    with the rendered text as caption through the method of ``media_type``."""
    storage = _media_storage()
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT] = _channel()
    await h.handle(_mailing_envelope(_started(media_type=media_type, media_ref=key)), _message())
    storage.get.assert_awaited_once_with(key)
    send = getattr(h.bot, method)
    send.assert_awaited_once()
    args, kwargs = send.await_args
    assert args[0] == -1001 and kwargs["message_thread_id"] == 7
    assert isinstance(args[1], BufferedInputFile)
    assert str(kwargs["caption"]).startswith("📨")
    h.bot.send_message.assert_not_awaited()
    for other in (
        "send_photo",
        "send_video",
        "send_animation",
        "send_document",
        "send_media_group",
    ):
        if other != method:
            getattr(h.bot, other).assert_not_awaited()


async def test_consumer_long_caption_is_sent_as_text_then_media_without_caption(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _media_storage()
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT] = _channel()
    await h.handle(_mailing_envelope(_started(title="я" * 1100, media_type="photo")), _message())
    h.bot.send_message.assert_awaited_once()
    text = h.bot.send_message.await_args.args[1]
    assert text.startswith("📨") and "я" * 100 in text
    h.bot.send_photo.assert_awaited_once()
    assert h.bot.send_photo.await_args.kwargs["caption"] is None


async def test_consumer_missing_media_file_warns_and_sends_the_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = AsyncMock()
    storage.get.side_effect = StorageObjectNotFoundError(_STARTED["media_ref"])
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT] = _channel()
    spy = _LogSpy()
    monkeypatch.setattr(consumer, "_log", spy)
    await h.handle(_mailing_envelope(_started()), _message())
    assert spy.has("warning", "tenant_log_media_missing")
    h.bot.send_message.assert_awaited_once()
    assert h.bot.send_message.await_args.args[1].startswith("📨")
    h.bot.send_photo.assert_not_awaited()


async def test_consumer_started_without_media_keys_sends_text_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An OLD ``mailing_started`` payload (no media keys) works as before: text only."""
    storage = AsyncMock()
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT] = _channel()
    await h.handle(
        _mailing_envelope({"mailing_id": "m-1", "title": "Акция", "audience_count": 2}),
        _message(),
    )
    storage.get.assert_not_awaited()
    h.bot.send_message.assert_awaited_once()
    assert "Акция" in h.bot.send_message.await_args.args[1]


async def test_consumer_mailing_media_is_loaded_inside_the_stream_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mailing media bytes are read from the storage only AFTER the stream lock."""
    storage = _media_storage()
    loads: list[str] = []
    snapshots: list[list[str]] = []

    async def get(key: str) -> bytes:
        loads.append(key)
        await asyncio.sleep(0.02)
        return b"img:" + key.encode()

    storage.get.side_effect = get
    h = _register(monkeypatch, storage=storage)
    h.channels[TENANT] = _channel()

    async def send_photo(chat_id: int, file: Any, **kwargs: Any) -> None:
        await asyncio.sleep(0.05)  # the second delivery waits for the lock meanwhile
        snapshots.append(list(loads))

    h.bot.send_photo.side_effect = send_photo
    first, second = _started(media_ref="first/1.png"), _started(media_ref="second/1.png")
    await asyncio.gather(
        h.handle(_mailing_envelope(first), _message()),
        h.handle(_mailing_envelope(second), _message()),
    )
    assert snapshots == [["first/1.png"], ["first/1.png", "second/1.png"]]


# --- (5) guards ----------------------------------------------------------------------------------


def test_moderation_audit_call_sites_pass_a_literal_log_action() -> None:
    """Every ``self._audit(... "settings_change" ...)`` of ``TenantAdminService`` passes a
    CONSTANT ``log_action`` (no silent unmapped source)."""
    tree = ast.parse(inspect.getsource(TenantAdminService))
    sites = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "_audit"
        and len(node.args) > 1
        and isinstance(node.args[1], ast.Constant)
        and node.args[1].value == "settings_change"
    ]
    assert len(sites) == 1  # the shop moderation flag
    for node in sites:
        verb = next((kw.value for kw in node.keywords if kw.arg == "log_action"), None)
        assert isinstance(verb, ast.Constant) and isinstance(verb.value, str), ast.dump(node)[:300]


def test_consumer_label_maps_know_the_moderation_fields() -> None:
    identity: Any = lambda text: text  # noqa: E731 - the gettext stub
    labels = {**consumer._detail_labels(identity), **consumer._settings_labels(identity)}
    for field in ("requires_moderation", "global_requires_moderation"):
        assert labels.get(field) and labels[field] != field, field
