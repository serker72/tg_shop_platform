"""PaymentProvider contract (task-01/09): invoices without webhooks (polling only)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

__all__ = [
    "InvoiceData",
    "PaymentProvider",
    "ProviderError",
    "ProviderRejectedError",
    "ProviderUnavailableError",
    "compute_fee",
]


class ProviderError(Exception):
    """Base provider failure (no secrets in messages)."""


class ProviderUnavailableError(ProviderError):
    """Transient: timeouts / 5xx / 429 - retry on the next poll."""


class ProviderRejectedError(ProviderError):
    """Permanent: 4xx - bad credentials/request, do not retry blindly."""


@dataclass(frozen=True, slots=True)
class InvoiceData:
    external_id: str
    checkout_url: str


class PaymentProvider(Protocol):
    """Create an invoice and read its normalized status.

    Normalized statuses: ``PENDING`` (New/Processing), ``PAID`` (Settled),
    ``EXPIRED``, ``FAILED`` (Invalid).
    """

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData: ...

    async def get_status(self, external_id: str) -> str: ...


def compute_fee(amount: Decimal, fee_percent: Decimal) -> Decimal:
    """fee = amount * fee_percent / 100, quantized to 0.01 with ROUND_HALF_UP.

    The fee is added ON TOP of the requested top-up: the invoice total is
    ``amount + fee`` while the ledger credits exactly the requested ``amount``.
    """
    return (amount * fee_percent / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
