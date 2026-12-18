"""CryptoBot Crypto Pay adapter (httpx.AsyncClient, no webhooks - polling only).

Verified against the official Crypto Pay API v1.5.1 (task-01 research):
base ``https://pay.crypt.bot/api/%method%`` (testnet ``testnet-pay.crypt.bot``),
auth header ``Crypto-Pay-API-Token``, envelope ``{"ok": true, "result": ...}``.
Fiat invoices: ``currency_type=fiat`` + ``fiat=<store currency>`` +
``accepted_assets`` - the API converts crypto to fiat itself; the paid crypto
details (paid_asset/paid_amount/paid_fiat_rate) stay in ``raw`` only, the
contract verification uses the fiat ``amount``/``fiat`` fields (D3).
Every parse step is guarded (D6): broken JSON / missing keys are transient
ProviderUnavailableError, never an unhandled exception. Secrets never logged.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Final
from urllib.parse import urlparse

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

#: Production base URL; a tenant may point ``settings.url`` to the testnet.
DEFAULT_BASE_URL: Final = "https://pay.crypt.bot/api"
TESTNET_BASE_URL: Final = "https://testnet-pay.crypt.bot/api"
#: fix-1 TP3: only the official Crypto Pay hosts over https are accepted.
ALLOWED_HOSTS: Final = frozenset({"pay.crypt.bot", "testnet-pay.crypt.bot"})
#: Crypto assets accepted for a fiat invoice (conversion is done by the API).
ACCEPTED_ASSETS: Final = "USDT,TON,BTC,ETH,LTC,BNB,TRX,USDC"
#: 45 minutes per the task-01 spec (API allows up to 31 days).
INVOICE_EXPIRES_SECONDS: Final = 2700
#: Crypto Pay invoice status -> normalized payment status (task-01a).
STATUS_MAP: Final[dict[str, str]] = {
    "active": "PENDING",
    "paid": "PAID",
    "expired": "EXPIRED",
}
_TIMEOUT: Final = httpx.Timeout(10.0)


def is_allowed_url(url: str) -> bool:
    """https + official-host allowlist (SSRF hardening, fix-1 TP3)."""
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "") in ALLOWED_HOSTS


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def _rejected_code(response: httpx.Response) -> str | None:
    """F21: sanitized ``error.name`` of a 4xx JSON envelope, else ``None``.

    Crypto Pay reports ``{"ok": false, "error": {"code": <int>, "name": "<SYMBOL>>"}}``:
    ``name`` is the symbolic code (``code`` is the numeric one); anything unparsable
    or missing -> ``None``. The body is never logged.
    """
    try:
        data = response.json()
    except ValueError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    return sanitize_provider_code(error.get("name") if isinstance(error, dict) else None)


class CryptoBotProvider:
    """One tenant's CryptoBot app; the caller may share one client per poll pass."""

    def __init__(
        self,
        *,
        url: str | None = None,
        api_key: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        # Defense in depth: the settings service validates too (fix-1 TP3).
        if url and not is_allowed_url(url):
            raise ProviderRejectedError(
                "CryptoBot URL must be https on pay.crypt.bot or testnet-pay.crypt.bot"
            )
        self._base = (url or DEFAULT_BASE_URL).rstrip("/")
        self._api_key = api_key
        self._client = client
        self._owns_client = client is None

    async def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        client = self._client or httpx.AsyncClient(timeout=_TIMEOUT)
        try:
            response = await client.request(
                "GET",
                f"{self._base}/{method}",
                headers={"Crypto-Pay-API-Token": self._api_key},
                params={key: str(value) for key, value in params.items()},
            )
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("CryptoBot timeout") from exc
        except httpx.InvalidURL as exc:
            # InvalidURL is NOT an HTTPError (httpx 0.29): a bad URL is a
            # permanent rejection, the payment must not hang PENDING (fix-1 TP4).
            raise ProviderRejectedError("CryptoBot invalid URL") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError("CryptoBot transport error") from exc
        finally:
            if self._owns_client:
                await client.aclose()
        if response.status_code == 429 or response.status_code >= 500:
            raise ProviderUnavailableError(f"CryptoBot HTTP {response.status_code}")
        if response.status_code >= 400:
            # Body may echo request data; never log it (secrets hygiene).
            # F21: only the sanitized symbolic code (``error.name``) is kept.
            raise ProviderRejectedError(
                f"CryptoBot HTTP {response.status_code}",
                status_code=response.status_code,
                code=_rejected_code(response),
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderUnavailableError("CryptoBot broken JSON") from exc
        if not isinstance(data, dict):
            raise ProviderUnavailableError("CryptoBot unexpected payload")
        if data.get("ok") is True:
            result = data.get("result")
            if isinstance(result, dict):
                return result
            raise ProviderUnavailableError("CryptoBot unexpected payload")
        # ok:false envelope: API error codes mirror HTTP semantics (401 bad
        # token -> permanent; 5xx/429 -> transient). A malformed envelope
        # (no error / non-numeric code / no ok at all) is transient (D6, fix-1 TP5).
        if data.get("ok") is False:
            error = data.get("error")
            raw_code = error.get("code") if isinstance(error, dict) else None
            try:
                code = int(str(raw_code))
            except (TypeError, ValueError) as exc:
                raise ProviderUnavailableError("CryptoBot malformed error envelope") from exc
            if code == 429 or code >= 500:
                raise ProviderUnavailableError(f"CryptoBot API {code}")
            # F21: ``error.name`` is the API's symbolic code (``error.code`` is the
            # numeric one already in the message); HTTP was 200 -> no status_code.
            name = error.get("name") if isinstance(error, dict) else None
            raise ProviderRejectedError(f"CryptoBot API {code}", code=sanitize_provider_code(name))
        raise ProviderUnavailableError("CryptoBot unexpected payload")

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        result = await self._request(
            "createInvoice",
            {
                "currency_type": "fiat",
                "fiat": currency,
                "amount": str(amount),
                "accepted_assets": ACCEPTED_ASSETS,
                "expires_in": INVOICE_EXPIRES_SECONDS,
                "payload": payment_id,
            },
        )
        try:
            return InvoiceData(
                external_id=str(result["invoice_id"]),
                checkout_url=str(result["bot_invoice_url"]),
            )
        except (KeyError, TypeError) as exc:
            raise ProviderUnavailableError("CryptoBot invoice response missing keys") from exc

    async def get_invoice(self, external_id: str) -> InvoiceInfo:
        result = await self._request("getInvoices", {"invoice_ids": external_id})
        items = result.get("items")
        if not isinstance(items, list):
            raise ProviderUnavailableError("CryptoBot unexpected payload")
        invoice = next(
            (
                item
                for item in items
                if isinstance(item, dict) and str(item.get("invoice_id")) == str(external_id)
            ),
            None,
        )
        if invoice is None:
            # The API has no 404 for getInvoices: an unknown id is a permanent
            # rejection (the rejected-streak policy fails a zombie row, D7).
            raise ProviderRejectedError("CryptoBot invoice not found")
        raw_status = str(invoice.get("status", ""))
        normalized = STATUS_MAP.get(raw_status)
        if normalized is None:
            _log.warning("cryptobot_unknown_status", status=raw_status)
            normalized = "PENDING"
        fiat = invoice.get("fiat")
        return InvoiceInfo(
            status=normalized,
            amount=_decimal(invoice.get("amount")),
            currency=str(fiat) if fiat is not None else None,
            # Crypto Pay has no additionalStatus: the EXPIRED+paid late-credit
            # policy (B1-A, exact match only) lives in TopupService.confirm_paid.
            additional_status=None,
            # paid_amount is the CRYPTO amount: it must never be compared to
            # the fiat total; paid_asset/paid_amount/paid_fiat_rate stay in raw.
            paid_amount=None,
            raw=invoice,
        )
