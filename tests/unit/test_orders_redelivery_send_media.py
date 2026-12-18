"""F28 A+B+C (task-06): per-file classification of ``orders.tasks._send_media`` (no DB).

Fake bot + fake storage only. ``StorageObjectNotFoundError`` is transient and is a
real delivery attempt (burned even without a send); ``TelegramBadRequest`` and any
other ``StorageError`` are permanent; ``StorageUnavailableError`` aborts the whole
order before any attempt; a sent file is counted.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from structlog.testing import capture_logs

from app.modules.orders.tasks import _send_media
from app.shared_kernel.domain.storage import (
    StorageConflictError,
    StorageObjectNotFoundError,
    StorageUnavailableError,
)

KEYS = ["catalog/items/a.jpg", "catalog/items/b.jpg"]
_ITEMS = [
    SimpleNamespace(
        media={"files": [{"key": key, "kind": "photo"} for key in KEYS]}, description=None
    )
]


def _storage() -> AsyncMock:
    storage = AsyncMock()
    storage.get.return_value = b"image-bytes"
    return storage


async def _run(
    storage: AsyncMock, bot: AsyncMock | None = None
) -> tuple[AsyncMock, Any, list[int]]:
    """Run ``_send_media`` over the two files.

    The attempt callback is idempotent like ``deliver_order._first_attempt``:
    ``burns == [1]`` once the pass has burned its single attempt.
    """
    bot = bot or AsyncMock()
    bot.send_photo.return_value = SimpleNamespace(photo=[SimpleNamespace(file_id="F")])
    burns: list[int] = []

    async def _burn() -> None:
        if not burns:
            burns.append(1)

    result = await _send_media(
        bot, 91002, _ITEMS, storage, on_first_attempt=_burn, deadline=time.monotonic() + 60
    )
    return bot, result, burns


async def test_missing_object_is_transient_and_burns_one_attempt() -> None:
    """F28 B: a missing object is transient, not permanent - and counts as an attempt."""
    storage = _storage()
    storage.get.side_effect = StorageObjectNotFoundError("gone")
    bot, result, burns = await _run(storage)
    assert (result.transient, result.permanent, result.sent) == (True, [], 0)
    assert burns == [1]  # burned once per pass, even with two missing files
    bot.send_photo.assert_not_awaited()


async def test_missing_object_keeps_the_other_files_going() -> None:
    storage = _storage()
    storage.get.side_effect = [b"image-bytes", StorageObjectNotFoundError("gone")]
    bot, result, burns = await _run(storage)
    assert (result.transient, result.permanent, result.sent) == (True, [], 1)
    assert bot.send_photo.await_count == 1
    assert burns == [1]  # one burn per pass, not per file


async def test_storage_unavailable_aborts_the_order_before_any_attempt() -> None:
    storage = _storage()
    storage.get.side_effect = StorageUnavailableError("down")
    bot, result, burns = await _run(storage)
    assert (result.transient, result.permanent, result.sent) == (True, [], 0)
    assert burns == []
    bot.send_photo.assert_not_awaited()


async def test_other_storage_error_is_permanent_without_an_attempt() -> None:
    storage = _storage()
    storage.get.side_effect = StorageConflictError("changed")
    bot, result, burns = await _run(storage)
    assert (result.transient, result.permanent, result.sent) == (False, KEYS, 0)
    assert burns == []
    bot.send_photo.assert_not_awaited()


async def test_telegram_bad_request_is_permanent_after_a_send_attempt() -> None:
    bot = AsyncMock()
    bot.send_photo.side_effect = TelegramBadRequest(Mock(), "bad file")
    bot, result, burns = await _run(_storage(), bot)
    assert (result.transient, result.permanent, result.sent) == (False, KEYS, 0)
    assert bot.send_photo.await_count == 2
    assert burns == [1]  # the send was really tried


async def test_telegram_network_error_is_transient() -> None:
    bot = AsyncMock()
    bot.send_photo.side_effect = [
        TelegramNetworkError(Mock(), "down"),
        SimpleNamespace(photo=[SimpleNamespace(file_id="F")]),
    ]
    bot, result, _burns = await _run(_storage(), bot)
    assert (result.transient, result.permanent, result.sent) == (True, [], 1)
    assert bot.send_photo.await_count == 2


async def test_full_success_counts_every_sent_file() -> None:
    bot, result, burns = await _run(_storage())
    assert (result.transient, result.permanent, result.sent) == (False, [], 2)
    assert burns == [1]
    assert bot.send_photo.await_count == 2


async def test_mixed_transient_and_permanent_in_one_pass() -> None:
    """Review TP-3: transient takes precedence (the pass never delivers the order); the
    permanent file keeps its per-file warning, the transient one its transient warning."""
    bot = AsyncMock()
    bot.send_photo.side_effect = [
        TelegramBadRequest(Mock(), "bad file"),
        TelegramNetworkError(Mock(), "down"),
    ]
    with capture_logs() as logs:
        bot, result, burns = await _run(_storage(), bot)
    assert result.transient is True  # precedence: deliver_order must not mark it delivered
    assert result.permanent == [KEYS[0]]
    assert result.sent == 0
    assert burns == [1]
    events = [
        (entry["event"], entry["key"])
        for entry in logs
        if str(entry["event"]).startswith("order_redelivery_file_")
    ]
    assert events == [
        ("order_redelivery_file_permanent", KEYS[0]),
        ("order_redelivery_file_transient", KEYS[1]),
    ]
