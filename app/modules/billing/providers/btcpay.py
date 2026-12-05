"""BTCPay Greenfield adapter (httpx.AsyncClient, no webhooks - polling only).

Verified against the official Greenfield swagger (Invoices_CreateInvoice /
Invoices_GetInvoice): POST /api/v1/stores/{storeId}/invoices with
``{amount, currency, metadata, checkout.expirationMinutes}`` -> ``{id,
checkoutLink, status}``; GET .../invoices/{id} -> status New/Processing/
Settled/Expired/Invalid. Auth header: ``Authorization: token <API_KEY>``.
Secrets never appear in logs or error messages.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Final

import httpx
import structlog

from app.modules.billing.providers.base import (
    InvoiceData,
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


class BTCPayProvider:
    """One tenant's BTCPay store; the caller owns the client lifecycle."""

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
        data: dict[str, Any] = response.json()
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
        return InvoiceData(external_id=str(data["id"]), checkout_url=str(data["checkoutLink"]))

    async def get_status(self, external_id: str) -> str:
        data = await self._request("GET", f"/api/v1/stores/{self._store_id}/invoices/{external_id}")
        raw = str(data.get("status", ""))
        normalized = STATUS_MAP.get(raw)
        if normalized is None:
            _log.warning("btcpay_unknown_status", status=raw)
            return "PENDING"
        return normalized
