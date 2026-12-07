"""Binance adapter (httpx.AsyncClient, polling only - task-01b).

Verified against the official binance-spot-api-docs / binance-api-postman
(research/payment-api-inputs.md): signed SAPI requests carry ``timestamp`` (ms)
+ ``recvWindow`` and an HMAC-SHA256 signature of the query string; the API key
goes into the ``X-MBX-APIKEY`` header. One PLATFORM account serves every tenant
(deposit attribution = unique crypto-amount tail + global txid claim, decision
3a). Egress is the host IP (VPS whitelist, decision 5a) - no proxy code.
429/418/5xx/timeouts/broken JSON are transient ProviderUnavailableError; other
4xx are permanent ProviderRejectedError. Secrets never enter logs or messages.
Real SAPI autotests are impossible (testnet.binance.vision has no /sapi/*) -
MockTransport/monkeypatch only.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any, Final
from urllib.parse import urlencode

import httpx
import structlog

from app.modules.billing.providers.base import (
    InvoiceData,
    InvoiceInfo,
    ProviderRejectedError,
    ProviderUnavailableError,
)

_log = structlog.get_logger(__name__)

BASE_URL: Final = "https://api.binance.com"
RECV_WINDOW_MS: Final = 5000
#: Supported coins (decision 7a) and the deposit network offered per coin.
#: One deterministic network per coin keeps the client UX simple; the network
#: is always shown on the requisites screen.
COIN_NETWORKS: Final[dict[str, str]] = {
    "BTC": "BTC",
    "ETH": "ETH",
    "TRX": "TRX",
    "USDT": "TRX",
    "ZEC": "ZEC",
    "XLM": "XLM",
    "ADA": "ADA",
}
SUPPORTED_COINS: Final = tuple(COIN_NETWORKS)
#: On-chain decimals of the FIXED network offered per coin (task-01b fix-1).
#: Sources: BTC 8 (satoshi, Bitcoin core); ETH/ERC20 18 (wei, EIP-20 default);
#: TRX 6 (sun, TRON protocol); USDT/TRC20 6 (Tether TRC20 contract decimals=6 -
#: a 1e-8 tail would NOT survive network rounding); ZEC 8 (zatoshi, Zcash);
#: XLM 7 (stroops, Stellar); ADA 6 (lovelace, Cardano). Cross-check on a live
#: account via config/getall networkList if a network ever changes.
NETWORK_DECIMALS: Final[dict[str, int]] = {
    "BTC": 8,
    "ETH": 18,
    "TRX": 6,
    "USDT": 6,
    "ZEC": 8,
    "XLM": 7,
    "ADA": 6,
}


#: Coins whose withdrawal target REQUIRES an addressTag/memo (exchange
#: deposits lose funds without it). Cross-check config/getall memoRegex on a
#: live account before extending the network map.
MEMO_REQUIRED_COINS: Final[frozenset[str]] = frozenset({"XLM"})


def network_tail_step(coin: str) -> Decimal:
    """Tail step = the minimal on-chain unit of the coin's fixed network."""
    return Decimal(1).scaleb(-NETWORK_DECIMALS[coin])


#: hisrec status -> normalized payment status (spec task-01b: 1/6 credit,
#: 0 waits, 2 rejected / 7 wrong deposit / 8 waiting user confirm -> refusal).
DEPOSIT_STATUS_MAP: Final[dict[int, str]] = {
    0: "PENDING",
    1: "PAID",
    2: "FAILED",
    6: "PAID",
    7: "FAILED",
    8: "FAILED",
}
_TIMEOUT: Final = httpx.Timeout(10.0)


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return result if result.is_finite() else None


def sign_query(params: dict[str, Any], api_secret: str) -> str:
    """HMAC-SHA256 of the urlencoded query (query+body rule; GET has no body)."""
    query = urlencode(params)
    return hmac.new(api_secret.encode(), query.encode(), hashlib.sha256).hexdigest()


class BinanceProvider:
    """The platform Binance account; the caller may share one client per pass."""

    def __init__(
        self,
        *,
        api_key: str,
        api_secret: str,
        client: httpx.AsyncClient | None = None,
        base_url: str = BASE_URL,
    ) -> None:
        self._base = base_url.rstrip("/")
        self._api_key = api_key
        self._api_secret = api_secret
        self._client = client
        self._owns_client = client is None

    async def _request(
        self, path: str, params: dict[str, Any], *, signed: bool, method: str = "GET"
    ) -> Any:
        query_params = dict(params)
        if signed:
            query_params["timestamp"] = int(time.time() * 1000)
            query_params["recvWindow"] = RECV_WINDOW_MS
            query = urlencode(query_params)
            signature = sign_query(query_params, self._api_secret)
            url = f"{self._base}{path}?{query}&signature={signature}"
        else:
            url = f"{self._base}{path}?{urlencode(query_params)}"
        client = self._client or httpx.AsyncClient(timeout=_TIMEOUT)
        try:
            response = await client.request(method, url, headers={"X-MBX-APIKEY": self._api_key})
        except httpx.TimeoutException as exc:
            raise ProviderUnavailableError("Binance timeout") from exc
        except httpx.InvalidURL as exc:
            raise ProviderRejectedError("Binance invalid URL") from exc
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError("Binance transport error") from exc
        finally:
            if self._owns_client:
                await client.aclose()
        if response.status_code in (418, 429) or response.status_code >= 500:
            # 418 = IP ban after 429 backoff violations: transient, next poll.
            raise ProviderUnavailableError(f"Binance HTTP {response.status_code}")
        if response.status_code >= 400:
            # Body may echo the signed query; never log it (secrets hygiene).
            raise ProviderRejectedError(f"Binance HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderUnavailableError("Binance broken JSON") from exc
        if not isinstance(data, (dict, list)):
            raise ProviderUnavailableError("Binance unexpected payload")
        return data

    async def get_price(self, coin: str) -> Decimal:
        """Spot ticker <coin>USDT (public, weight 2). Spec formula: the quote is
        the USDT pair; see the task-01b report for the fiat-rate open question."""
        data = await self._request("/api/v3/ticker/price", {"symbol": f"{coin}USDT"}, signed=False)
        price = _decimal(data.get("price")) if isinstance(data, dict) else None
        if price is None or price <= 0:
            raise ProviderUnavailableError("Binance ticker response invalid")
        return price

    async def get_deposit_address(self, coin: str, network: str) -> dict[str, Any]:
        """Account deposit address (+tag/memo for XLM) - shared by all tenants."""
        data = await self._request(
            "/sapi/v1/capital/deposit/address",
            {"coin": coin, "network": network},
            signed=True,
        )
        if not isinstance(data, dict) or not data.get("address"):
            raise ProviderUnavailableError("Binance deposit address response invalid")
        return data

    async def find_deposit(self, txid: str) -> dict[str, Any] | None:
        """hisrec filtered by txId (the filter EXISTS per official docs)."""
        data = await self._request("/sapi/v1/capital/deposit/hisrec", {"txId": txid}, signed=True)
        if not isinstance(data, list):
            raise ProviderUnavailableError("Binance hisrec response invalid")
        for record in data:
            if isinstance(record, dict) and str(record.get("txId")) == txid:
                return record
        return None

    async def create_invoice(
        self, amount: Decimal, currency: str, *, payment_id: str
    ) -> InvoiceData:
        raise ProviderRejectedError("Binance top-up does not create invoices")

    async def get_invoice(self, external_id: str) -> InvoiceInfo:
        """Polling contract: external_id is the claimed txid; fiat verification
        is impossible here (crypto deposit) - confirm_binance_deposit checks
        coin + exact crypto_amount + address instead; raw carries the record."""
        record = await self.find_deposit(external_id)
        if record is None:
            raise ProviderRejectedError("Binance deposit not found")
        try:
            normalized = DEPOSIT_STATUS_MAP[int(record.get("status"))]  # type: ignore[arg-type]
        except (KeyError, TypeError, ValueError):
            _log.warning("binance_unknown_deposit_status", status=record.get("status"))
            normalized = "PENDING"
        return InvoiceInfo(status=normalized, amount=None, currency=None, raw=record)


#: withdraw/history statuses (official postman Wallet collection).
WITHDRAW_STATUS_MAP: Final[dict[int, str]] = {
    0: "EMAIL_SENT",
    2: "AWAITING_APPROVAL",
    3: "REJECTED",
    4: "PROCESSING",
    6: "COMPLETED",
}


class BinanceManagementMixin:
    """Owner-only management endpoints (task-01c). Contracts verified against
    the official binance-api-postman collections (Wallet / Simple Earn /
    Convert): withdraw apply+history, flexible redeem, convert quote->accept.
    Secrets never enter logs or error texts."""

    async def _request(
        self, path: str, params: dict[str, Any], *, signed: bool, method: str = "GET"
    ) -> Any:  # pragma: no cover - provided by BinanceProvider in the MRO
        raise NotImplementedError

    async def withdraw_apply(
        self,
        *,
        coin: str,
        network: str,
        address: str,
        amount: Decimal,
        withdraw_order_id: str,
        address_tag: str | None = None,
    ) -> dict[str, Any]:
        decimals = NETWORK_DECIMALS.get(coin)
        if decimals is not None:
            try:
                amount = amount.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN)
            except InvalidOperation as exc:
                raise ProviderRejectedError("Binance amount precision invalid") from exc
        params: dict[str, Any] = {
            "coin": coin,
            "network": network,
            "address": address,
            # plain notation, no trailing zeros: "1E+2"/"0.50000000" -> "100"/"0.5"
            "amount": format(amount.normalize(), "f"),
            "withdrawOrderId": withdraw_order_id,
            "walletType": 0,
        }
        if address_tag:
            params["addressTag"] = address_tag
        data = await self._request(
            "/sapi/v1/capital/withdraw/apply", params, signed=True, method="POST"
        )
        if not isinstance(data, dict) or not data.get("id"):
            raise ProviderUnavailableError("Binance withdraw response invalid")
        return data

    async def withdraw_history(self, withdraw_order_id: str) -> list[dict[str, Any]]:
        data = await self._request(
            "/sapi/v1/capital/withdraw/history",
            {"withdrawOrderId": withdraw_order_id},
            signed=True,
        )
        if not isinstance(data, list):
            raise ProviderUnavailableError("Binance withdraw history invalid")
        return [r for r in data if isinstance(r, dict)]

    async def withdraw_min(self, coin: str, network: str) -> Decimal:
        """config/getall -> networkList withdrawMin (mocked in autotests)."""
        data = await self._request("/sapi/v1/capital/config/getall", {}, signed=True)
        if not isinstance(data, list):
            raise ProviderUnavailableError("Binance config response invalid")
        for entry in data:
            if not isinstance(entry, dict) or entry.get("coin") != coin:
                continue
            for net in entry.get("networkList", []):
                if isinstance(net, dict) and net.get("network") == network:
                    value = _decimal(net.get("withdrawMin"))
                    if value is not None:
                        return value
        raise ProviderRejectedError("Binance coin/network not found in config")

    async def earn_positions(self, asset: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"current": 1, "size": 100}
        if asset:
            params["asset"] = asset
        data = await self._request("/sapi/v1/simple-earn/flexible/position", params, signed=True)
        rows = data.get("rows") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise ProviderUnavailableError("Binance earn positions invalid")
        return [r for r in rows if isinstance(r, dict)]

    async def redeem_flexible(
        self, product_id: str, *, amount: Decimal | None = None, redeem_all: bool = False
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "productId": product_id,
            "redeemAll": str(redeem_all).lower(),
            "destAccount": "SPOT",
        }
        if not redeem_all:
            if amount is None:
                raise ProviderRejectedError("amount is mandatory when redeemAll=false")
            params["amount"] = str(amount)
        data = await self._request(
            "/sapi/v1/simple-earn/flexible/redeem", params, signed=True, method="POST"
        )
        if not isinstance(data, dict) or not data.get("redeemId"):
            raise ProviderUnavailableError("Binance redeem response invalid")
        return data

    async def convert_quote(
        self, from_asset: str, to_asset: str, from_amount: Decimal
    ) -> dict[str, Any]:
        data = await self._request(
            "/sapi/v1/convert/getQuote",
            {
                "fromAsset": from_asset,
                "toAsset": to_asset,
                "fromAmount": str(from_amount),
                "walletType": "SPOT",
                "validTime": "30s",
            },
            signed=True,
            method="POST",
        )
        if not isinstance(data, dict) or not data.get("quoteId"):
            raise ProviderUnavailableError("Binance convert quote invalid")
        return data

    async def convert_accept(self, quote_id: str) -> dict[str, Any]:
        data = await self._request(
            "/sapi/v1/convert/acceptQuote", {"quoteId": quote_id}, signed=True, method="POST"
        )
        if not isinstance(data, dict) or not data.get("orderId"):
            raise ProviderUnavailableError("Binance convert accept invalid")
        return data

    async def spot_balances(self) -> list[dict[str, Any]]:
        """Readonly spot overview (GET /api/v3/account, signed)."""
        data = await self._request("/api/v3/account", {}, signed=True)
        balances = data.get("balances") if isinstance(data, dict) else None
        if not isinstance(balances, list):
            raise ProviderUnavailableError("Binance account response invalid")
        out = []
        for row in balances:
            if not isinstance(row, dict):
                continue
            free = _decimal(row.get("free"))
            if free is not None and free > 0:
                out.append({"asset": str(row.get("asset")), "free": str(free)})
        return out


class BinanceManagementProvider(BinanceProvider, BinanceManagementMixin):
    """BinanceProvider + Owner management endpoints (task-01c)."""
