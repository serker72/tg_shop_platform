"""Unit tests of the CryptoBot adapter and the generalized factory (task-01a).

httpx.MockTransport only - real Crypto Pay calls are forbidden in autotests.
D6: broken JSON / missing keys are transient ProviderUnavailableError.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.modules.billing.models import TenantPaymentSettings
from app.modules.billing.providers.base import (
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.modules.billing.providers.btcpay import BTCPayProvider
from app.modules.billing.providers.cryptobot import (
    ACCEPTED_ASSETS,
    DEFAULT_BASE_URL,
    INVOICE_EXPIRES_SECONDS,
    STATUS_MAP,
    TESTNET_BASE_URL,
    CryptoBotProvider,
    is_allowed_url,
)
from app.modules.billing.topup import build_provider

pytestmark = pytest.mark.req("R-III.2", "S-III.2")


def _provider(handler: Any, *, url: str | None = None) -> CryptoBotProvider:
    return CryptoBotProvider(
        url=url,
        api_key="secret-token",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


def _invoice(status: str = "active", **extra: Any) -> dict[str, Any]:
    return {
        "invoice_id": 111,
        "status": status,
        "fiat": "RUB",
        "amount": "101.00",
        "bot_invoice_url": "https://t.me/CryptoBot?start=IV1",
        **extra,
    }


async def test_create_invoice_request_and_response() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["token"] = request.headers["Crypto-Pay-API-Token"]
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"ok": True, "result": _invoice()})

    invoice = await _provider(handler).create_invoice(Decimal("101.00"), "RUB", payment_id="p1")
    assert invoice.external_id == "111"
    assert invoice.checkout_url == "https://t.me/CryptoBot?start=IV1"
    assert seen["url"].startswith(f"{DEFAULT_BASE_URL}/createInvoice")
    assert seen["token"] == "secret-token"
    assert seen["params"]["currency_type"] == "fiat"
    assert seen["params"]["fiat"] == "RUB"
    assert seen["params"]["amount"] == "101.00"
    assert seen["params"]["accepted_assets"] == ACCEPTED_ASSETS
    assert seen["params"]["expires_in"] == str(INVOICE_EXPIRES_SECONDS) == "2700"
    assert seen["params"]["payload"] == "p1"


async def test_custom_url_testnet_and_trailing_slash() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        return httpx.Response(200, json={"ok": True, "result": _invoice()})

    await _provider(handler, url="https://testnet-pay.crypt.bot/api/").create_invoice(
        Decimal("1"), "RUB", payment_id="p"
    )
    assert seen["url"].startswith("https://testnet-pay.crypt.bot/api/createInvoice")


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [("active", "PENDING"), ("paid", "PAID"), ("expired", "EXPIRED")],
)
async def test_status_mapping(raw: str, normalized: str) -> None:
    assert STATUS_MAP[raw] == normalized
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "items": [
                        _invoice(
                            raw,
                            paid_asset="USDT",
                            paid_amount="1.05",
                            paid_fiat_rate="96.19",
                        )
                    ]
                },
            },
        )

    info = await _provider(handler).get_invoice("111")
    assert seen["params"]["invoice_ids"] == "111"
    assert info.status == normalized
    assert info.amount == Decimal("101.00")
    assert info.currency == "RUB"
    assert info.additional_status is None
    # crypto paid_amount must NOT leak into the fiat verification field
    assert info.paid_amount is None
    assert info.raw["paid_asset"] == "USDT"
    assert info.raw["paid_amount"] == "1.05"
    assert info.raw["paid_fiat_rate"] == "96.19"


async def test_unknown_status_is_pending() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"items": [_invoice("weird")]}})

    assert (await _provider(handler).get_invoice("111")).status == "PENDING"


async def test_missing_invoice_is_permanent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": {"items": []}})

    with pytest.raises(ProviderRejectedError):
        await _provider(handler).get_invoice("111")


async def test_broken_json_is_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    with pytest.raises(ProviderUnavailableError):
        await _provider(handler).get_invoice("111")
    with pytest.raises(ProviderUnavailableError):
        await _provider(handler).create_invoice(Decimal("1"), "RUB", payment_id="p")


@pytest.mark.parametrize(
    "payload", [{"bot_invoice_url": "x"}, {"invoice_id": 1}, {}, {"items": "no"}]
)
async def test_missing_keys_is_transient(payload: dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True, "result": payload})

    with pytest.raises(ProviderUnavailableError):
        await _provider(handler).create_invoice(Decimal("1"), "RUB", payment_id="p")
    with pytest.raises(ProviderUnavailableError):
        await _provider(handler).get_invoice("111")


async def test_timeout_is_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("boom", request=request)

    with pytest.raises(ProviderUnavailableError):
        await _provider(handler).get_invoice("111")


@pytest.mark.parametrize("code", [500, 503, 429])
async def test_5xx_and_429_are_transient(code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, text="secret-token")

    with pytest.raises(ProviderUnavailableError) as exc:
        await _provider(handler).get_invoice("111")
    assert "secret-token" not in str(exc.value)


@pytest.mark.parametrize("code", [400, 401, 403, 404])
async def test_4xx_is_permanent(code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(code, text="secret-token")

    with pytest.raises(ProviderRejectedError) as exc:
        await _provider(handler).get_invoice("111")
    assert "secret-token" not in str(exc.value)


@pytest.mark.parametrize(
    ("code", "error_cls"),
    [
        (401, ProviderRejectedError),
        (400, ProviderRejectedError),
        (500, ProviderUnavailableError),
        (429, ProviderUnavailableError),
    ],
)
async def test_api_error_envelope(code: int, error_cls: type[Exception]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"ok": False, "error": {"code": code, "name": "secret-token"}}
        )

    with pytest.raises(error_cls) as exc:
        await _provider(handler).get_invoice("111")
    assert "secret-token" not in str(exc.value)


def test_build_provider_branches_by_provider() -> None:
    tenant_id = uuid4()
    btcpay = build_provider(
        TenantPaymentSettings(
            tenant_id=tenant_id,
            provider="btcpay",
            url="https://btcpay.example",
            store_id="s",
            api_key="k",
        )
    )
    assert isinstance(btcpay, BTCPayProvider)
    cryptobot = build_provider(
        TenantPaymentSettings(tenant_id=tenant_id, provider="cryptobot", api_key="k")
    )
    assert isinstance(cryptobot, CryptoBotProvider)
    # fix-1 TP4 (task-01b): binance without platform keys is TRANSIENT now
    with pytest.raises(ProviderUnavailableError):
        build_provider(TenantPaymentSettings(tenant_id=tenant_id, provider="binance", api_key="k"))


def test_callback_contract_fits_64_bytes() -> None:
    # task-01a callback contract: provider-extended topup callbacks (<=64 bytes).
    assert len(f"sf:topupamt:cryptobot:{100000}".encode()) <= 64
    assert len(f"sf:topupchk:cryptobot:{uuid4().hex}".encode()) == 54
    assert len(b"sf:topupinput:cryptobot") <= 64
    assert len(b"sf:topupgw:cryptobot") <= 64


async def test_invalid_url_is_permanent() -> None:
    """fix-1 TP4: httpx.InvalidURL is not an HTTPError - permanent rejection."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.InvalidURL("bad url")

    with pytest.raises(ProviderRejectedError):
        await _provider(handler).get_invoice("111")
    with pytest.raises(ProviderRejectedError):
        await _provider(handler).create_invoice(Decimal("1"), "RUB", payment_id="p")


@pytest.mark.parametrize("payload", [{"ok": False}, {"ok": False, "error": {"code": "abc"}}, {}])
async def test_malformed_envelope_is_transient(payload: dict[str, Any]) -> None:
    """fix-1 TP5: ok:false without error / non-numeric code / no ok -> transient."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    with pytest.raises(ProviderUnavailableError):
        await _provider(handler).get_invoice("111")


@pytest.mark.parametrize(
    "url",
    [
        "http://pay.crypt.bot/api",
        "https://evil.example/api",
        "https://pay.crypt.bot.evil.io/api",
        "https://user@pay.crypt.bot.evil.io/api",
    ],
)
def test_provider_url_allowlist_rejects(url: str) -> None:
    """fix-1 TP3: defense in depth inside the adapter constructor."""
    with pytest.raises(ProviderRejectedError):
        CryptoBotProvider(url=url, api_key="k")


def test_provider_url_allowlist_accepts() -> None:
    assert is_allowed_url("https://pay.crypt.bot/api")
    assert is_allowed_url(TESTNET_BASE_URL)
    assert not is_allowed_url("http://pay.crypt.bot/api")
    assert not is_allowed_url("https://evil.example/api")
    CryptoBotProvider(url=TESTNET_BASE_URL, api_key="k")
    CryptoBotProvider(api_key="k")  # default production URL


@pytest.mark.parametrize(("http_status", "expected_status"), [(400, 400), (200, None)])
async def test_rejection_carries_status_and_symbolic_code(
    http_status: int, expected_status: int | None
) -> None:
    """F21 (R23): ``error.name`` is the symbolic code, ``error.code`` stays in the message."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            http_status, json={"ok": False, "error": {"code": 422, "name": "REQUEST_ERROR"}}
        )

    with pytest.raises(ProviderRejectedError) as exc:
        await _provider(handler).get_invoice("111")
    assert exc.value.status_code == expected_status
    assert exc.value.code == "REQUEST_ERROR"
    assert "REQUEST_ERROR" not in str(exc.value)  # str(exc) is unchanged by the code


async def test_4xx_without_json_has_no_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="secret-token")

    with pytest.raises(ProviderRejectedError) as exc:
        await _provider(handler).get_invoice("111")
    assert exc.value.status_code == 401
    assert exc.value.code is None
