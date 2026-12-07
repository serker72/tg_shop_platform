"""Pure helpers of the userbot domain: phone masking, interval validation, jitter.

No I/O and no secrets in outputs: :func:`mask_phone` keeps only the country/area
prefix (3 digits) and the last 2 digits; the full number never reaches the DB.
"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Final

from app.shared_kernel.domain.exceptions import ValidationError

__all__ = [
    "MAX_FREQUENCY_MINUTES",
    "compute_next_run",
    "mask_phone",
    "validate_intervals",
]

#: Upper bound of the schedule period (30 days), keeps intervals sane.
MAX_FREQUENCY_MINUTES: Final = 30 * 24 * 60

INVALID_FREQUENCY: Final = "invalid_frequency"
INVALID_INTERVAL: Final = "invalid_interval"


def mask_phone(phone: str) -> str:
    """``+CCC*****NN``: 3 leading and 2 trailing digits only; never raises."""
    digits = "".join(ch for ch in str(phone) if ch.isascii() and ch.isdigit())
    if len(digits) < 5:
        return "***"
    return f"+{digits[:3]}{'*' * (len(digits) - 5)}{digits[-2:]}"


def validate_intervals(frequency_minutes: int, interval_minutes: int) -> None:
    """``1 <= frequency <= 30 days`` and ``0 <= interval < frequency`` (jitter keeps
    the next run strictly in the future)."""
    if not 1 <= frequency_minutes <= MAX_FREQUENCY_MINUTES:
        raise ValidationError("Invalid frequency_minutes", code=INVALID_FREQUENCY)
    if not 0 <= interval_minutes < frequency_minutes:
        raise ValidationError("Invalid interval_minutes", code=INVALID_INTERVAL)


def _secure_randint(low: int, high: int) -> int:
    return low + secrets.randbelow(high - low + 1)


def compute_next_run(
    now: datetime,
    frequency_minutes: int,
    interval_minutes: int,
    randint: Callable[[int, int], int] | None = None,
) -> datetime:
    """Next fire time: ``now + frequency +/- interval`` minutes (>= 1 minute).

    ``randint`` is injectable for deterministic tests; production uses ``secrets``.
    """
    validate_intervals(frequency_minutes, interval_minutes)
    jitter = 0
    if interval_minutes:
        draw = randint if randint is not None else _secure_randint
        jitter = draw(-interval_minutes, interval_minutes)
    return now + timedelta(minutes=max(1, frequency_minutes + jitter))
