"""Unit tests of the Binance management endpoints (task-01c, mocks only).

Contracts verified against the official binance-api-postman collections:
Wallet (withdraw apply/history/config), Simple Earn (flexible redeem/position),
Convert (getQuote/acceptQuote). Real SAPI calls are forbidden in autotests.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

import httpx
import pytest

from app.modules.billing.binance_ops import _history_status
from app.modules.billing.providers.base import ProviderRejectedError, ProviderUnavailableError
from app.modules.billing.providers.binance import (
    WITHDRAW_STATUS_MAP,
    BinanceManagementProvider,
)

pytestmark = pytest.mark.req("R-III.2", "S-III.2")


def _provider(handler: Any) -> BinanceManagementProvider:
    return BinanceManagementProvider(
        api_key="K",
        api_secret="S",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def test_withdraw_apply_params_and_post() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"id": "w1"})

    result = await _provider(handler).withdraw_apply(
        coin="BTC",
        network="BTC",
        address="ADDR",
        amount=Decimal("0.5"),
        withdraw_order_id="op-1",
        address_tag="TAG",
    )
    assert result == {"id": "w1"}
    assert seen["method"] == "POST"
    assert seen["path"] == "/sapi/v1/capital/withdraw/apply"
    assert seen["params"]["coin"] == "BTC"
    assert seen["params"]["network"] == "BTC"
    assert seen["params"]["address"] == "ADDR"
    assert seen["params"]["amount"] == "0.5"
    assert seen["params"]["withdrawOrderId"] == "op-1"
    assert seen["params"]["addressTag"] == "TAG"
    assert seen["params"]["walletType"] == "0"
    assert "signature" in seen["params"] and "timestamp" in seen["params"]


async def test_withdraw_history_filter_and_status_map() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json=[{"id": "w1", "status": 6}])

    records = await _provider(handler).withdraw_history("op-1")
    assert seen["params"]["withdrawOrderId"] == "op-1"
    assert records[0]["status"] == 6
    assert WITHDRAW_STATUS_MAP == {
        0: "EMAIL_SENT",
        2: "AWAITING_APPROVAL",
        3: "REJECTED",
        4: "PROCESSING",
        6: "COMPLETED",
    }


async def test_withdraw_min_from_config_getall() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/sapi/v1/capital/config/getall"
        return httpx.Response(
            200,
            json=[
                {
                    "coin": "BTC",
                    "networkList": [
                        {"network": "BTC", "withdrawMin": "0.001"},
                        {"network": "BEP20", "withdrawMin": "0.0001"},
                    ],
                },
            ],
        )

    assert await _provider(handler).withdraw_min("BTC", "BTC") == Decimal("0.001")
    with pytest.raises(ProviderRejectedError):
        await _provider(handler).withdraw_min("ETH", "ERC20")


async def test_redeem_flexible_params() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"redeemId": "r1"})

    await _provider(handler).redeem_flexible("p1", redeem_all=True)
    assert seen["method"] == "POST"
    assert seen["path"] == "/sapi/v1/simple-earn/flexible/redeem"
    assert seen["params"]["productId"] == "p1"
    assert seen["params"]["redeemAll"] == "true"
    assert seen["params"]["destAccount"] == "SPOT"
    assert "amount" not in seen["params"]
    await _provider(handler).redeem_flexible("p1", amount=Decimal("2.5"))
    assert seen["params"]["redeemAll"] == "false"
    assert seen["params"]["amount"] == "2.5"
    with pytest.raises(ProviderRejectedError):
        await _provider(handler).redeem_flexible("p1")


async def test_convert_quote_and_accept_params() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {"path": request.url.path, "params": dict(request.url.params), "method": request.method}
        )
        if request.url.path.endswith("getQuote"):
            return httpx.Response(200, json={"quoteId": "q1", "ratio": "100000"})
        return httpx.Response(200, json={"orderId": "o1", "orderStatus": "SUCCESS"})

    provider = _provider(handler)
    quote = await provider.convert_quote("BTC", "USDT", Decimal("0.01"))
    assert quote["quoteId"] == "q1"
    assert seen[0]["method"] == "POST"
    assert seen[0]["params"]["fromAsset"] == "BTC"
    assert seen[0]["params"]["toAsset"] == "USDT"
    assert seen[0]["params"]["fromAmount"] == "0.01"
    assert seen[0]["params"]["walletType"] == "SPOT"
    assert seen[0]["params"]["validTime"] == "30s"
    result = await provider.convert_accept("q1")
    assert result["orderId"] == "o1"
    assert seen[1]["path"] == "/sapi/v1/convert/acceptQuote"
    assert seen[1]["params"]["quoteId"] == "q1"


async def test_earn_positions_and_spot_balances() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "simple-earn" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "rows": [
                        {"productId": "p1", "asset": "USDT", "totalAmount": "5"},
                    ],
                    "total": 1,
                },
            )
        return httpx.Response(
            200,
            json={
                "balances": [
                    {"asset": "BTC", "free": "0.5", "locked": "0"},
                    {"asset": "ETH", "free": "0", "locked": "0"},
                ]
            },
        )

    provider = _provider(handler)
    positions = await provider.earn_positions()
    assert positions[0]["productId"] == "p1"
    balances = await provider.spot_balances()
    assert balances == [{"asset": "BTC", "free": "0.5"}]


async def test_withdraw_apply_quantizes_and_plain_notation() -> None:
    """B11: network-decimals quantize (ROUND_DOWN) + no scientific notation."""
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"id": "w1"})

    provider = _provider(handler)
    await provider.withdraw_apply(
        coin="BTC",
        network="BTC",
        address="A",
        amount=Decimal("1e2"),
        withdraw_order_id="op-1",
    )
    assert seen["params"]["amount"] == "100"
    await provider.withdraw_apply(
        coin="BTC",
        network="BTC",
        address="A",
        amount=Decimal("0.123456789"),
        withdraw_order_id="op-2",
    )
    assert seen["params"]["amount"] == "0.12345678"


async def test_secret_not_in_error_texts() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text="S")

    with pytest.raises(ProviderRejectedError) as exc:
        await _provider(handler).withdraw_apply(
            coin="BTC",
            network="BTC",
            address="A",
            amount=Decimal("1"),
            withdraw_order_id="op",
        )
    assert "S" not in str(exc.value).replace("Binance HTTP 400", "")


async def test_withdraw_apply_invalid_response() -> None:
    """B7: apply response without a usable id -> transient error, never success."""
    payloads: list[Any] = [{}, {"id": ""}, []]
    for payload in payloads:

        def handler(request: httpx.Request, _p: Any = payload) -> httpx.Response:
            return httpx.Response(200, json=_p)

        with pytest.raises(ProviderUnavailableError):
            await _provider(handler).withdraw_apply(
                coin="BTC",
                network="BTC",
                address="A",
                amount=Decimal("1"),
                withdraw_order_id="op",
            )


async def test_redeem_invalid_response() -> None:
    """B7: redeem response without redeemId -> transient error."""
    payloads: list[Any] = [{}, {"redeemId": None}]
    for payload in payloads:

        def handler(request: httpx.Request, _p: Any = payload) -> httpx.Response:
            return httpx.Response(200, json=_p)

        with pytest.raises(ProviderUnavailableError):
            await _provider(handler).redeem_flexible("p1", redeem_all=True)


async def test_convert_invalid_response() -> None:
    """B7: getQuote without quoteId / acceptQuote without orderId -> transient error."""

    def no_quote(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ratio": "100000"})

    with pytest.raises(ProviderUnavailableError):
        await _provider(no_quote).convert_quote("BTC", "USDT", Decimal("0.01"))

    def no_order(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"orderStatus": "SUCCESS"})

    with pytest.raises(ProviderUnavailableError):
        await _provider(no_order).convert_accept("q1")


async def test_withdraw_history_invalid_payload_and_garbage_rows() -> None:
    """B7: non-list history -> transient error; non-dict rows filtered, no crash."""

    def not_list(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={})

    with pytest.raises(ProviderUnavailableError):
        await _provider(not_list).withdraw_history("op-1")

    def mixed(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["x", 3, None, {"id": "w1", "status": "abc"}])

    records = await _provider(mixed).withdraw_history("op-1")
    assert records == [{"id": "w1", "status": "abc"}]


def test_history_status_garbage_is_unknown() -> None:
    """B7: _history_status never raises on non-numeric / missing / garbage status."""
    assert _history_status({}) == "UNKNOWN"
    assert _history_status({"status": None}) == "UNKNOWN"
    assert _history_status({"status": "abc"}) == "UNKNOWN"
    assert _history_status({"status": []}) == "UNKNOWN"
    assert _history_status({"status": 99}) == "UNKNOWN"
    assert _history_status({"status": "6"}) == "COMPLETED"
    assert _history_status({"status": 3}) == "REJECTED"
