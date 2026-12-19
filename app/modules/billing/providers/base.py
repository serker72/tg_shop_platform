"""PaymentProvider contract (task-01/09 + fix-wave): invoices without webhooks."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final, Protocol

__all__ = [
    "InvoiceData",
    "InvoiceInfo",
    "PROVIDER_CODE_MAX_LEN",
    "PaymentProvider",
    "ProviderError",
    "ProviderRejectedError",
    "ProviderUnavailableError",
    "compute_fee",
    "provider_error_text",
    "sanitize_provider_code",
]

#: F21: longest provider error ``code`` kept on :class:`ProviderRejectedError`.
PROVIDER_CODE_MAX_LEN: Final = 64
_PROVIDER_CODE_INVALID_RE: Final = re.compile(r"[^A-Za-z0-9_.-]+")


def sanitize_provider_code(raw: Any) -> str | None:
    """F21: secret-free provider error ``code`` for observability, or ``None``.

    Every run of characters outside ``[A-Za-z0-9_.-]`` is replaced with ONE ``_``
    (review TP-1: dropping them would collide ``"a b"`` with ``"ab"`` and mangle
    phrase-like codes - ``"Amount below the dust threshold"`` becomes
    ``"Amount_below_the_dust_threshold"``), at most :data:`PROVIDER_CODE_MAX_LEN`
    characters. A non-string or a result without a single letter/digit is ``None``.
    Callers pass ONLY the machine-readable ``code`` field of a refusal - the
    response body, ``message`` and ``metadata`` may echo request data (secrets)
    and are never read for it.
    """
    if not isinstance(raw, str):
        return None
    code = _PROVIDER_CODE_INVALID_RE.sub("_", raw)[:PROVIDER_CODE_MAX_LEN]
    if not any(char.isalnum() for char in code):
        return None
    return code


class ProviderError(Exception):
    """Base provider failure (no secrets in messages)."""


class ProviderUnavailableError(ProviderError):
    """Transient: timeouts / 5xx / 429 / broken payload - retry on the next poll."""


class ProviderRejectedError(ProviderError):
    """Permanent: 4xx - bad credentials/request; a streak fails the payment (D7).

    F21 observability contract (task-06 -> task-03):
    ``status_code`` is the HTTP status of the refusal (``None`` when the provider
    signalled it inside a 200 envelope or before any HTTP call); ``code`` is the
    sanitized provider error code (:func:`sanitize_provider_code`, ``None`` when
    unknown). The response body, message and metadata are NEVER stored here.
    ``str(exc)`` is the sanitized ``message`` only - it does not change with
    ``code``; use :func:`provider_error_text` for the stored ``raw_payload.error``.
    """

    def __init__(
        self, message: str, *, status_code: int | None = None, code: str | None = None
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code


def provider_error_text(exc: ProviderError) -> str:
    """F21: sanitized text stored in ``payments.raw_payload.error``.

    ``str(exc)`` plus the provider ``code`` when the refusal carries one, e.g.
    ``"BTCPay HTTP 400 generic-error"`` / ``"CryptoBot API 422 REQUEST_ERROR"``;
    without a code (or for any other :class:`ProviderError`) - as before.
    """
    text = str(exc)
    code = getattr(exc, "code", None)
    return f"{text} {code}" if isinstance(code, str) and code else text


@dataclass(frozen=True, slots=True)
class InvoiceData:
    external_id: str
    checkout_url: str


@dataclass(frozen=True, slots=True)
class InvoiceInfo:
    """Normalized invoice snapshot used to verify a payment before crediting (D3).

    ``status`` is normalized (PENDING/PAID/EXPIRED/FAILED); ``amount`` /
    ``paid_amount`` / ``currency`` come from the provider response; ``raw`` is
    the secret-free response snapshot stored in ``payments.raw_payload``.
    """

    status: str
    amount: Decimal | None = None
    currency: str | None = None
    additional_status: str | None = None
    paid_amount: Decimal | None = None
    raw: dict[str, Any] = field(default_factory=dict)


class PaymentProvider(Protocol):
    """Create an invoice and read its verified snapshot (polling only)."""

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData: ...

    async def get_invoice(self, external_id: str) -> InvoiceInfo: ...


def compute_fee(amount: Decimal, fee_percent: Decimal) -> Decimal:
    """fee = amount * fee_percent / 100, quantized to 0.01 with ROUND_HALF_UP.

    The fee is added ON TOP of the requested top-up: the invoice total is
    ``amount + fee`` while the ledger credits exactly the requested ``amount``.
    """
    return (amount * fee_percent / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
