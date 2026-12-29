"""Unit-test fixtures shared by the Master Bot dialog tests."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from aiogram_dialog.api.entities import stack

from app.shared_kernel.presentation.aiogram_dialog_ids import install_unique_intent_ids


@pytest.fixture(autouse=True)
def unique_dialog_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """Collision-free aiogram-dialog stack/intent ids.

    ``stack.new_int_id`` is ``time() % 1e8 + randint(0, 99) * 1e8``: two dialogs started
    within one second share an id with probability 1/100 (and pytest-randomly reseeds
    ``random`` per test), so a child dialog's ``done`` removed the parent's context ->
    ``UnknownIntent`` in forged-callback tests. The production generator from
    shared_kernel keeps ids unique: it is installed before every test and the previous
    ``new_int_id`` is restored afterwards. Tests of the installer itself
    (``test_aiogram_dialog_ids.py::restore_stack``) put the library original back
    explicitly, since inside a test this fixture has already replaced it.
    """
    monkeypatch.setattr(stack, "new_int_id", stack.new_int_id)
    assert install_unique_intent_ids()


@pytest.fixture(autouse=True)
def _clear_mailing_preview_ids() -> None:
    """The mailings per-chat preview registry is process-global: isolate it per test so a
    preview left by one test is not deleted by the next test's /start reset hook."""
    from app.modules.mailings.presentation.tg_master import mailings

    mailings._PREVIEW_IDS.clear()


@pytest.fixture(autouse=True)
def _clear_catalog_items_registries() -> Iterator[None]:
    """The catalog ``items`` module keeps several process-global registries (album
    buffers, closed groups, unsupported-part verdicts, per-chat previews). They survive
    a test (the same ``chat_id`` is used everywhere), so a preview/album left by one
    test leaked into the next one's /start reset or preview path and made the
    ``test_dialog_items`` card tests order/load dependent. Isolate them per test."""
    from app.modules.catalog.presentation.tg_master import items as ui

    ui._ALBUMS.clear()
    ui._ALBUM_CLOSED.clear()
    ui._ALBUM_FLUSHING.clear()
    for verdict in ui._ALBUM_UNSUPPORTED.values():
        if not verdict.done():
            verdict.cancel()
    ui._ALBUM_UNSUPPORTED.clear()
    ui._PREVIEWS.clear()
    yield
    # and again after the test: nothing it left behind may leak into the next one
    ui._ALBUMS.clear()
    ui._ALBUM_CLOSED.clear()
    ui._ALBUM_FLUSHING.clear()
    for verdict in ui._ALBUM_UNSUPPORTED.values():
        if not verdict.done():
            verdict.cancel()
    ui._ALBUM_UNSUPPORTED.clear()
    ui._PREVIEWS.clear()
