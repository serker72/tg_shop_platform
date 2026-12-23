"""Unified bottom navigation row of the Master Bot creation wizards.

Every wizard window ends with ``[Назад][В список (when)][В меню]`` (no icons):

* «Назад» is supplied by the caller - a :func:`wizard_back` ``SwitchTo`` to the previous
  step or a :func:`wizard_back_button` ``Button`` with a dynamic handler (overrides
  via_scope/edit, proxies capacity-skip, mailings/buttons step maps). On the FIRST step
  it equals «В список»: back to the list with the draft cleaned.
* «В список» switches to the wizard's list state after a per-wizard ``cleanup``.
* «В меню» runs the same ``cleanup`` and opens MainMenu with ``RESET_STACK``.

``shared_kernel`` never imports ``app.modules``/``app.entrypoints``: ``menu.py`` registers
the MainMenu opener (:func:`register_menu_opener`, pattern of ``register_error_texts``)
and the per-chat reset cleanups (:func:`register_reset_cleanup`) run before ``/start``
resets the stack (``RESET_STACK`` skips ``Dialog.on_close``).

The getter of every wizard window must supply :func:`nav_wizard_texts` (merge it into the
dialog-level getter). ``when`` is render-only: the handlers re-validate server-side.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import structlog
from aiogram.types import CallbackQuery
from aiogram_dialog import DialogManager
from aiogram_dialog.widgets.kbd import Button, Row, SwitchTo
from aiogram_dialog.widgets.text import Format

from app.core.i18n import gettext as _

__all__ = [
    "bot_of",
    "list_handler",
    "menu_button",
    "confirm_nav_row",
    "confirm_row",
    "nav_menu_row",
    "nav_texts_getter",
    "nav_wizard_texts",
    "register_menu_opener",
    "register_reset_cleanup",
    "run_reset_cleanups",
    "wizard_back",
    "wizard_back_button",
    "wizard_nav_row",
]

#: Per-wizard draft/preview cleanup (idempotent), run by «В список»/«В меню»/reset.
Cleanup = Callable[[DialogManager], Awaitable[None]]
MenuOpener = Callable[[DialogManager], Awaitable[None]]

_menu_opener: MenuOpener | None = None
_reset_cleanups: list[Cleanup] = []
_log = structlog.get_logger(__name__)


def register_menu_opener(opener: MenuOpener) -> None:
    """menu.py registers the MainMenu target (avoids a shared_kernel -> entrypoints cycle)."""
    global _menu_opener
    _menu_opener = opener


def register_reset_cleanup(cleanup: Cleanup) -> None:
    """Add a per-chat cleanup run before /start resets the stack (idempotent)."""
    if cleanup not in _reset_cleanups:
        _reset_cleanups.append(cleanup)


async def run_reset_cleanups(manager: DialogManager) -> None:
    for cleanup in _reset_cleanups:
        try:
            await cleanup(manager)
        except Exception:  # noqa: BLE001 - a failing cleanup must not block RESET_STACK
            _log.warning("wizard_reset_cleanup_failed", exc_info=True)


def bot_of(manager: Any) -> Any | None:
    """Current Bot for a DialogManager across harnesses.

    On the real aiogram-dialog ``DialogManager`` the bot is ALWAYS available as
    ``manager.middleware_data["bot"]``: ``ManagerImpl.middleware_data`` returns the aiogram
    handler ``data`` and ``Dispatcher.feed_update`` puts ``"bot"`` into every update. The
    ``getattr(manager, "bot", None)`` fallback exists ONLY for test fakes (e.g.
    ``SimpleNamespace(bot=AsyncMock(), middleware_data={...})`` without ``"bot"``) - never rely
    on it in production code. ``middleware_data`` itself is read defensively, so fakes without
    the attribute do not raise. Returns ``None`` when neither source has a bot.
    """
    data = getattr(manager, "middleware_data", None) or {}
    return data.get("bot") or getattr(manager, "bot", None)


def nav_wizard_texts() -> dict[str, str]:
    """Merge into the getter of every wizard window (dialog-level getter is enough)."""
    return {
        "wiz_back": _("⬅️ Назад"),
        "wiz_list": _("📋 В список"),
        "wiz_menu": _("🏠 В меню"),
        "btn_no": _("❌ Нет"),
        "btn_yes": _("✅ Да"),
    }


async def nav_texts_getter(dialog_manager: DialogManager, **kwargs: Any) -> dict[str, str]:
    """Dialog-level getter: supplies the nav texts to every window of a non-wizard dialog."""
    return nav_wizard_texts()


def menu_button() -> Button:
    """«В меню» for non-wizard windows: no per-window cleanup — ``open_main_menu`` runs
    the reset registry (items/mailings/userbot previews, timers, login) before RESET_STACK."""
    return Button(Format("{wiz_menu}"), id="wiz_menu", on_click=_menu_handler(None))


def nav_menu_row(back: Any = None) -> Row:
    """Bottom row ``[Назад][В меню]`` of non-wizard windows (no «В список»).
    ``back`` is the existing «Назад» widget of the window; last widget of the Window.
    ``back=None`` (windows without «Назад») renders a single ``[В меню]`` row.
    """
    buttons: list[Any] = [] if back is None else [back]
    buttons.append(menu_button())
    return Row(*buttons)


def confirm_nav_row(no_state: Any, widget_id: str) -> Row:
    """Bottom row ``[Нет][В меню]`` under a «Да» button of its own (legacy confirm windows):
    «Нет» returns to ``no_state`` and changes nothing. Last widget of the Window."""
    return nav_menu_row(SwitchTo(Format("{btn_no}"), id=widget_id, state=no_state))


def confirm_row(
    yes_widget: Button,
    no_state: Any,
    widget_id: str = "no",
    *,
    no_widget: Button | None = None,
) -> Row:
    """The single confirm row ``[Да][Нет][В меню]`` of a confirm window.

    ``yes_widget`` is the window's ready «Да» ``Button`` (its own id and handler are kept);
    «Нет» is a ``SwitchTo`` with ``widget_id`` (the former id of the «Нет» button) to
    ``no_state`` and changes nothing. ``no_widget`` replaces the ``SwitchTo`` when «Нет»
    needs its own handler (e.g. a draft cleanup). Last widget of the Window.
    """
    no = (
        no_widget
        if no_widget is not None
        else SwitchTo(Format("{btn_no}"), id=widget_id, state=no_state)
    )
    return Row(yes_widget, no, menu_button())


def wizard_back(state: Any, *, id: str = "wiz_back") -> SwitchTo:
    """«Назад» to a fixed previous step."""
    return SwitchTo(Format("{wiz_back}"), id=id, state=state)


def wizard_back_button(on_click: Any, *, id: str = "wiz_back") -> Button:
    """«Назад» with a dynamic handler (first-step list+cleanup, edit/skip semantics)."""
    return Button(Format("{wiz_back}"), id=id, on_click=on_click)


def list_handler(list_state: Any, cleanup: Cleanup | None = None) -> Any:
    """«В список» (and the first-step «Назад»): cleanup, then switch to the list."""

    async def handler(callback: CallbackQuery, widget: Button, manager: DialogManager) -> None:
        if cleanup is not None:
            try:
                await cleanup(manager)
            except Exception:  # noqa: BLE001 - navigation must proceed even if cleanup fails
                _log.warning("wizard_list_cleanup_failed", exc_info=True)
        await manager.switch_to(list_state)

    return handler


def _menu_handler(cleanup: Cleanup | None) -> Any:
    async def handler(callback: CallbackQuery, widget: Button, manager: DialogManager) -> None:
        if cleanup is not None:
            try:
                await cleanup(manager)
            except Exception:  # noqa: BLE001 - navigation must proceed even if cleanup fails
                _log.warning("wizard_menu_cleanup_failed", exc_info=True)
        opener = _menu_opener
        if opener is None:  # not registered (e.g. a unit test without menu.py)
            _log.error("wizard_menu_opener_not_registered")
            await callback.answer()
            return
        await opener(manager)

    return handler


def wizard_nav_row(
    back: Any,
    *,
    list_state: Any,
    cleanup: Cleanup | None = None,
    show_list: bool = True,
) -> Row:
    """The unified row; ``back`` is a ready «Назад» widget. Last widget of the Window.

    ``show_list=False`` on the first step (its «Назад» already goes to the list).
    """
    buttons: list[Any] = [back]
    if show_list:
        buttons.append(
            Button(Format("{wiz_list}"), id="wiz_list", on_click=list_handler(list_state, cleanup))
        )
    buttons.append(Button(Format("{wiz_menu}"), id="wiz_menu", on_click=_menu_handler(cleanup)))
    return Row(*buttons)
