"""PaymentProvider contract (task-01/09 + fix-wave): invoices without webhooks."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Protocol

__all__ = [
    "InvoiceData",
    "InvoiceInfo",
    "PaymentProvider",
    "ProviderError",
    "ProviderRejectedError",
    "ProviderUnavailableError",
    "compute_fee",
]


class ProviderError(Exception):
    """Base provider failure (no secrets in messages)."""


class ProviderUnavailableError(ProviderError):
    """Transient: timeouts / 5xx / 429 / broken payload - retry on the next poll."""


class ProviderRejectedError(ProviderError):
    """Permanent: 4xx - bad credentials/request; a streak fails the payment (D7)."""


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
