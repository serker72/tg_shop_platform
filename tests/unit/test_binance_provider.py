"""Unit tests of the Binance adapter (task-01b): signature, params, statuses.

httpx.MockTransport only - real Binance calls are forbidden in autotests
(testnet.binance.vision does not support /sapi/* at all).
"""

from __future__ import annotations

import hashlib
import hmac
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx
import pytest

from app.modules.billing.models import Payment, PlatformPaymentSettings, TenantPaymentSettings
from app.modules.billing.providers.base import (
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.modules.billing.providers.binance import (
    DEPOSIT_STATUS_MAP,
    RECV_WINDOW_MS,
    BinanceProvider,
    sign_query,
)
from app.modules.billing.topup import build_provider

pytestmark = pytest.mark.req("R-III.2", "S-III.2")


def _provider(handler: Any) -> BinanceProvider:
    return BinanceProvider(
        api_key="pub-key",
        api_secret="secret-sign",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _record(status: int = 1) -> dict[str, Any]:
    return {
        "txId": "tx1",
        "coin": "BTC",
        "amount": "0.00100000",
        "address": "ACC-ADDR",
        "status": status,
    }


async def test_signed_request_signature_and_params() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["key"] = request.headers["X-MBX-APIKEY"]
        return httpx.Response(200, json=[_record()])

    await _provider(handler).find_deposit("tx1")
    parsed = urlparse(seen["url"])
    params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert parsed.path == "/sapi/v1/capital/deposit/hisrec"
    assert params["txId"] == "tx1"
    assert params["recvWindow"] == str(RECV_WINDOW_MS) == "5000"
    assert params["timestamp"].isdigit()
    assert seen["key"] == "pub-key"
    query = parsed.query.rsplit("&signature=", 1)[0]
    expected = hmac.new(b"secret-sign", query.encode(), hashlib.sha256).hexdigest()
    assert params["signature"] == expected


async def test_ticker_is_public_and_params() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"symbol": "BTCUSDT", "price": "100000.00"})

    price = await _provider(handler).get_price("BTC")
    assert price == Decimal("100000.00")
    assert "/api/v3/ticker/price" in seen["url"]
    assert "symbol=BTCUSDT" in seen["url"]
    assert "signature" not in seen["url"] and "timestamp" not in seen["url"]


async def test_deposit_address_params_and_memo() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"address": "ACC-ADDR", "tag": "MEMO1"})

    data = await _provider(handler).get_deposit_address("XLM", "XLM")
    assert data["address"] == "ACC-ADDR" and data["tag"] == "MEMO1"
    assert "/sapi/v1/capital/deposit/address" in seen["url"]
    assert "coin=XLM" in seen["url"] and "network=XLM" in seen["url"]


@pytest.mark.parametrize(
    ("status", "normalized"),
    [(0, "PENDING"), (1, "PAID"), (2, "FAILED"), (6, "PAID"), (7, "FAILED"), (8, "FAILED")],
)
async def test_hisrec_status_mapping(status: int, normalized: str) -> None:
    assert DEPOSIT_STATUS_MAP[status] == normalized

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[_record(status)])

    info = await _provider(handler).get_invoice("tx1")
    assert info.status == normalized
    assert info.raw["txId"] == "tx1"
    # fiat verification is impossible for a crypto deposit - raw carries it
    assert info.amount is None and info.currency is None


async def test_unknown_hisrec_status_is_pending() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[_record(99)])

    assert (await _provider(handler).get_invoice("tx1")).status == "PENDING"


async def test_hisrec_not_found_is_permanent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[])

    with pytest.raises(ProviderRejectedError):
        await _provider(handler).get_invoice("tx1")


@pytest.mark.parametrize("code", [418, 429, 500, 503])
async def test_418_429_5xx_are_transient(code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, text="secret-sign")

    with pytest.raises(ProviderUnavailableError) as exc:
        await _provider(handler).find_deposit("tx1")
    assert "secret-sign" not in str(exc.value)


@pytest.mark.parametrize("code", [400, 401, 403])
async def test_4xx_is_permanent(code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, text="secret-sign")

    with pytest.raises(ProviderRejectedError) as exc:
        await _provider(handler).find_deposit("tx1")
    assert "secret-sign" not in str(exc.value)


async def test_timeout_and_broken_json_are_transient() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("boom", request=request)

    with pytest.raises(ProviderUnavailableError):
        await _provider(timeout).find_deposit("tx1")

    def broken(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    with pytest.raises(ProviderUnavailableError):
        await _provider(broken).find_deposit("tx1")


async def test_invalid_url_is_permanent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.InvalidURL("bad url")

    with pytest.raises(ProviderRejectedError):
        await _provider(handler).find_deposit("tx1")


def test_sign_query_known_vector() -> None:
    # fix-1 TP10: a FIXED hex vector (precomputed), not a cyclic recomputation.
    params = {"symbol": "BTCUSDT", "timestamp": 1700000000000, "recvWindow": 5000}
    assert sign_query(params, "secret") == (
        "898122a528961a351a3a8321656401f94a9273b6b8a3eee071845e9c573a755e"
    )


def test_build_provider_binance_requires_platform() -> None:
    """fix-1 TP4: keys-not-configured is TRANSIENT (no rejected-streak)."""
    settings = TenantPaymentSettings(tenant_id=uuid4(), provider="binance")
    with pytest.raises(ProviderUnavailableError):
        build_provider(settings)
    platform = cast(Any, SimpleNamespace(is_enabled=True, api_key="k", api_secret="s"))
    assert isinstance(build_provider(settings, platform=platform), BinanceProvider)
    disabled = cast(Any, SimpleNamespace(is_enabled=False, api_key="k", api_secret="s"))
    with pytest.raises(ProviderUnavailableError):
        build_provider(settings, platform=disabled)


def test_binance_schema_shape() -> None:
    table = cast(Any, Payment.__table__)
    assert table.columns["crypto_amount"].nullable
    assert table.columns["crypto_amount"].type.precision == 36
    assert table.columns["crypto_amount"].type.scale == 18
    assert table.columns["coin"].nullable and table.columns["network"].nullable
    indexes = {idx.name: idx for idx in table.indexes}
    claim = indexes["uq_payments_binance_txid"]
    assert claim.unique and [c.name for c in claim.columns] == ["provider", "external_id"]
    tail = indexes["uq_payments_binance_pending_tail"]
    assert tail.unique and [c.name for c in tail.columns] == ["coin", "crypto_amount"]
    platform_table = cast(Any, PlatformPaymentSettings.__table__)
    # no FK -> no FK-index requirement; every column of the singleton is local
    assert not any(col.foreign_keys for col in platform_table.columns)
    assert any(
        len(con.columns) == 1 and "provider" in con.columns
        for con in platform_table.constraints
        if hasattr(con, "columns") and con.__class__.__name__ == "UniqueConstraint"
    )
