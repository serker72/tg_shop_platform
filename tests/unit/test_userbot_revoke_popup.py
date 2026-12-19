"""BF2 fix-wave B6: the revoke warnings that need the operator's attention are modal alerts."""

from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, call
from uuid import uuid4

import pytest
from aiogram.types import CallbackQuery

from app.core.i18n import gettext
from app.modules.userbot.presentation.tg_master import userbot
from app.modules.userbot.repository import UserbotRepository
from app.shared_kernel.domain.exceptions import DomainError

REVOKED = gettext("Сессия отозвана, прокси в карантине.")
ALIVE = gettext(
    "Telegram-сеанс не завершён автоматически — завершите вручную "
    "в приложении (Настройки → Устройства)."
)


async def test_revoke_warns_with_an_alert(monkeypatch: pytest.MonkeyPatch) -> None:
    """The proxy goes to quarantine after a revoke: an alert, not a toast."""
    event = CallbackQuery.model_construct(id="cb-1", chat_instance="c")
    answer = AsyncMock(return_value=True)
    object.__setattr__(event, "answer", answer)  # a real CallbackQuery with a recorded answer()
    manager: Any = SimpleNamespace(
        dialog_data={"session_id": str(uuid4())},
        start_data={"tenant_id": uuid4().hex},
        event=event,
        middleware_data={},
        switch_to=AsyncMock(),
    )
    monkeypatch.setattr(userbot, "_allowed", lambda m: True)
    monkeypatch.setattr(userbot, "_session_busy", AsyncMock(return_value=False))
    monkeypatch.setattr(userbot, "_commit", AsyncMock())
    monkeypatch.setattr(userbot, "resolve", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(UserbotRepository, "get_session", AsyncMock(return_value=None))
    monkeypatch.setattr(
        userbot,
        "_service",
        AsyncMock(
            return_value=SimpleNamespace(
                get_platform_credentials=AsyncMock(return_value=None),  # no logout attempt
                revoke_session=AsyncMock(),
            )
        ),
    )
    await userbot.on_revoke(event, cast(Any, None), manager)
    assert answer.await_args == call(REVOKED, show_alert=True)
    assert manager.dialog_data["notice"] == REVOKED
    manager.switch_to.assert_awaited_once()


class _BusyLease:
    """``_ui_lease`` whose acquisition fails: the Telegram session stays alive."""

    def __enter__(self) -> Any:
        raise DomainError("busy", code="userbot_session_busy")

    def __exit__(self, *args: Any) -> Literal[False]:
        return False


async def test_revoke_logout_failure_alerts_with_the_alive_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """W1: the critical «session alive» warning wins the single popup of the click; the notice
    keeps both lines (the revoke + the warning)."""
    event = CallbackQuery.model_construct(id="cb-2", chat_instance="c")
    answer = AsyncMock(return_value=True)
    object.__setattr__(event, "answer", answer)
    manager: Any = SimpleNamespace(
        dialog_data={"session_id": str(uuid4())},
        start_data={"tenant_id": uuid4().hex},
        event=event,
        middleware_data={},
        switch_to=AsyncMock(),
    )
    client = SimpleNamespace(connect=AsyncMock(), log_out=AsyncMock(), disconnect=AsyncMock())
    monkeypatch.setattr(userbot, "auth_factory", lambda *a: client)
    monkeypatch.setattr(userbot, "_ui_lease", lambda m, sid: _BusyLease())
    monkeypatch.setattr(
        userbot,
        "ProxyRepository",
        lambda session: SimpleNamespace(
            get=AsyncMock(return_value=SimpleNamespace(url="socks5://h:1080"))
        ),
    )
    monkeypatch.setattr(userbot, "_allowed", lambda m: True)
    monkeypatch.setattr(userbot, "_session_busy", AsyncMock(return_value=False))
    monkeypatch.setattr(userbot, "_commit", AsyncMock())
    monkeypatch.setattr(userbot, "resolve", AsyncMock(return_value=SimpleNamespace()))
    monkeypatch.setattr(
        UserbotRepository,
        "get_session",
        AsyncMock(return_value=SimpleNamespace(encrypted_session="enc", proxy_id=uuid4())),
    )
    monkeypatch.setattr(
        userbot,
        "_service",
        AsyncMock(
            return_value=SimpleNamespace(
                get_platform_credentials=AsyncMock(return_value=(1, "hash")),
                revoke_session=AsyncMock(),
            )
        ),
    )
    await userbot.on_revoke(event, cast(Any, None), manager)
    assert answer.await_args == call(ALIVE, show_alert=True)  # exactly one popup: the warning
    assert manager.dialog_data["notice"] == f"{REVOKED}\n{ALIVE}"
    client.log_out.assert_not_awaited()
    manager.switch_to.assert_awaited_once()
