"""Unit: the mailing list of a userbot session renders «Частота: {f}±{i} мин» via gettext."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.modules.userbot.presentation.tg_master import userbot


async def test_mailings_getter_renders_frequency_through_the_msgid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """«Частота: … мин» is a translated label (no bare f-string «status · f±i мин»)."""
    session_id = uuid4()
    row = SimpleNamespace(
        id=uuid4(),
        session_id=session_id,
        status="ACTIVE",
        frequency_minutes=10,
        interval_minutes=3,
    )
    other = SimpleNamespace(
        id=uuid4(), session_id=uuid4(), status="PAUSED", frequency_minutes=1, interval_minutes=0
    )
    repository = SimpleNamespace(list_mailings=AsyncMock(return_value=[row, other]))
    monkeypatch.setattr(userbot, "UserbotRepository", lambda session: repository)
    monkeypatch.setattr(userbot, "resolve", AsyncMock(return_value=object()))
    monkeypatch.setattr(userbot, "_allowed", lambda manager: True)
    monkeypatch.setattr(userbot, "compose", lambda manager, text: text)
    manager = SimpleNamespace(
        dialog_data={"tenant_id": str(uuid4()), "session_id": str(session_id)},
    )

    data = await userbot.mailings_getter(manager)

    assert data["text"] == "Рассылки сессии:" and data["can_edit"] is True
    assert [item[0] for item in data["items"]] == [row.id.hex]
    label = data["items"][0][1]
    assert "Частота: 10±3 мин" in label
    assert "· 10±3 мин" not in label
    repository.list_mailings.assert_awaited_once()
