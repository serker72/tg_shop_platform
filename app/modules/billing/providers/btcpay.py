"""BTCPay Greenfield adapter (httpx.AsyncClient, no webhooks - polling only).

Verified against the official Greenfield swagger: POST /api/v1/stores/{storeId}/
invoices -> {id, checkoutLink, status}; GET .../invoices/{id} -> {status,
additionalStatus, amount, paidAmount, currency}. additionalStatus values:
None/PaidLate/PaidPartial/Marked/Invalid/PaidOver. Auth: ``token <API_KEY>``.
Every parse step is guarded (D6): broken JSON / missing keys are transient
ProviderUnavailableError, never an unhandled exception. Secrets never logged.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Final

import httpx
import structlog

from app.modules.billing.providers.base import (
    InvoiceData,
    InvoiceInfo,
    ProviderRejectedError,
    ProviderUnavailableError,
    sanitize_provider_code,
)

_log = structlog.get_logger(__name__)

#: BTCPay invoice status -> normalized payment status (spec task-09).
STATUS_MAP: Final[dict[str, str]] = {
    "New": "PENDING",
    "Processing": "PENDING",
    "Settled": "PAID",
    "Expired": "EXPIRED",
    "Invalid": "FAILED",
}
INVOICE_EXPIRATION_MINUTES: Final = 60
_TIMEOUT: Final = httpx.Timeout(10.0)


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


#: review TP-2: BTCPay answers 4xx with ``code="generic-error"`` for most refusals -
#: the real cause is only in ``message`` (which may echo request data and is never
#: stored or logged). Known phrases are mapped to stable error classes instead.
_REJECTED_MESSAGE_CLASSES: Final[tuple[tuple[str, str], ...]] = (
    ("below the dust threshold", "dust_threshold"),
    ("full node not available", "node_unavailable"),
)
_MESSAGE_SCAN_LIMIT: Final = 512


def _rejected_code(response: httpx.Response) -> str | None:
    """F21: sanitized error class of a 4xx JSON body; anything else -> ``None``.

    A known ``message`` phrase wins (case-insensitive, first 512 chars only) and
    yields ``dust_threshold`` / ``node_unavailable``; otherwise the sanitized
    machine-readable ``code`` is kept. The body, ``message`` and ``metadata`` are
    never logged (secrets hygiene) and never leave this function.
    """
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    message = data.get("message")
    if isinstance(message, str):
        lowered = message[:_MESSAGE_SCAN_LIMIT].lower()
        for phrase, error_class in _REJECTED_MESSAGE_CLASSES:
            if phrase in lowered:
                return error_class
    return sanitize_provider_code(data.get("code"))


class BTCPayProvider:
    """One tenant's BTCPay store; the caller may share one client per poll pass."""

    def __init__(
        self,
        *,
        url: str,
        store_id: str,
        api_key: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base = url.rstrip("/")
        self._store_id = store_id
        self._api_key = api_key
        self._client = client
        self._owns_client = client is None

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        client = self._client or httpx.AsyncClient(timeout=_TIMEOUT)
        try:
            response = await client.request(
                method,
                f"{self._base}{path}",
                headers={"Authorization": f"token {self._api_key}"},
                **kwargs,
            )
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("BTCPay timeout") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError("BTCPay transport error") from exc
        finally:
            if self._owns_client:
                await client.aclose()
        if response.status_code == 429 or response.status_code >= 500:
            raise ProviderUnavailableError(f"BTCPay HTTP {response.status_code}")
        if response.status_code >= 400:
            # Body may echo request data; never log it (secrets hygiene).
            # F21: only the sanitized error class (known message phrase or the
            # machine-readable ``code``) is kept - never the body itself.
            raise ProviderRejectedError(
                f"BTCPay HTTP {response.status_code}",
                status_code=response.status_code,
                code=_rejected_code(response),
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderUnavailableError("BTCPay broken JSON") from exc
        if not isinstance(data, dict):
            raise ProviderUnavailableError("BTCPay unexpected payload")
        return data

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        data = await self._request(
            "POST",
            f"/api/v1/stores/{self._store_id}/invoices",
            json={
                "amount": str(amount),
                "currency": currency,
                "metadata": {"paymentId": payment_id},
                "checkout": {"expirationMinutes": INVOICE_EXPIRATION_MINUTES},
            },
        )
        try:
            return InvoiceData(external_id=str(data["id"]), checkout_url=str(data["checkoutLink"]))
        except (KeyError, TypeError) as exc:
            raise ProviderUnavailableError("BTCPay invoice response missing keys") from exc

    async def get_invoice(self, external_id: str) -> InvoiceInfo:
        data = await self._request("GET", f"/api/v1/stores/{self._store_id}/invoices/{external_id}")
        raw_status = str(data.get("status", ""))
        normalized = STATUS_MAP.get(raw_status)
        if normalized is None:
            _log.warning("btcpay_unknown_status", status=raw_status)
            normalized = "PENDING"
        additional = data.get("additionalStatus")
        return InvoiceInfo(
            status=normalized,
            amount=_decimal(data.get("amount")),
            currency=str(data["currency"]) if data.get("currency") is not None else None,
            additional_status=str(additional) if additional is not None else None,
            paid_amount=_decimal(data.get("paidAmount")),
            raw=data,
        )
