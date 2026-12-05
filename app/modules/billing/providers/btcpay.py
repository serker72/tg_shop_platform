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
            raise ProviderRejectedError(f"BTCPay HTTP {response.status_code}")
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
