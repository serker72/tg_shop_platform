"""W5 п.14: shared-kernel UTF-16 text limits (truncate_caption / utf16_len).

The reference surrogate-pair cases of orders/tasks.py now live in
``app.shared_kernel.presentation.telegram_text``; the storefront card budget and
the mailing text validation count UTF-16 code units, not Python characters.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.shared_kernel.domain.exceptions import ValidationError
from app.shared_kernel.presentation.telegram_text import (
    CAPTION_MAX_CHARS,
    TEXT_MAX_CHARS,
    truncate_caption,
    utf16_len,
)

pytestmark = pytest.mark.req("R-III.1")


def test_shared_truncate_caption_keeps_surrogate_pairs() -> None:
    assert CAPTION_MAX_CHARS == 1024
    assert TEXT_MAX_CHARS == 4096
    assert truncate_caption("a" * 1024) == "a" * 1024
    # 1023 BMP units + one astral char (2 units) = 1025 -> cut, pair never split
    assert truncate_caption("a" * 1023 + "😀") == "a" * 1023 + "…"
    result = truncate_caption("😀" * 600)
    assert utf16_len(result) <= 1024
    assert result.endswith("…")


def test_orders_tasks_reexports_shared_implementation() -> None:
    from app.modules.orders import tasks as orders_tasks

    assert orders_tasks.truncate_caption is truncate_caption
    assert orders_tasks.CAPTION_MAX_CHARS == CAPTION_MAX_CHARS


def test_mailing_validate_text_counts_utf16_units() -> None:
    from app.modules.mailings.service import _validate_text

    _validate_text("a" * 1024, "photo")  # exactly the caption limit
    _validate_text("a" * 1023 + "😀", "text")  # 1025 units, text limit is 4096
    with pytest.raises(ValidationError) as exc:
        _validate_text("a" * 1023 + "😀", "photo")  # 1025 units > 1024
    assert exc.value.code == "invalid_mailing_text"


def test_card_text_budget_counts_utf16_units() -> None:
    from app.modules.storefront.presentation.tg_client.catalog import _card_text

    card = SimpleNamespace(
        name="N",
        price=Decimal("10.00"),
        currency="RUB",
        is_unlimited=True,
        available=1,
        description="😀" * 600,  # 1200 UTF-16 units, 600 Python chars
    )
    text = _card_text(cast(Any, card), limit=64)
    assert utf16_len(text) <= 64
    assert "…" in text
