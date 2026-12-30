"""Top-up flow (task-09 + fix-wave): invoice creation, verified PAID confirmation.

Policies (approved):
- D15: HTTP create_invoice runs OUTSIDE a DB transaction: short tx creates the
  PENDING row with a unique ``pending:<uuid>`` external_id placeholder, then
  HTTP, then a short tx stores the real invoice id. HTTP failure -> FAILED.
- D3: before crediting, the invoice snapshot must match amount+fee and currency.
- D5: EXPIRED -> PAID for BTCPay requires additionalStatus=PaidLate, a
  matching invoice amount/currency and ``paid_amount`` absent or ``>= expected``
  (``PaidPartial`` blocks always). D5A
  (refined, F22): an UNDERPAYMENT (``paid_amount < expected``) or
  ``PaidPartial`` never credits (manual ADJUSTMENT by an admin). An OVERPAYMENT
  (incl. the systematic one from BTCPay rounding the due amount UP to whole
  sats) credits exactly ``amount`` - there is no upper bound; info
  ``topup_overpaid``, or warning ``topup_overpaid_large`` when the excess is
  above 1 % of expected or above 1.00 currency units (the credit is the same).
  B1-A (task-01a fix-1, approved): cryptobot has no
  additionalStatus - EXPIRED + paid credits only on EXACT amount+currency
  match; a mismatch logs ``topup_cryptobot_paid_late_mismatch`` (manual review).
- D11: tenant currency drift blocks the credit (warning ``topup_currency_drift``).
Confirmation is ONE transaction: PAID + paid_at + ledger DEPOSIT
(``payment:<id>``) + balance + outbox billing.events + audit. A top-up never
pays an order and never delivers goods.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Final
from uuid import UUID, uuid4

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing.currency_lock import tenant_currency_stmt
from app.modules.billing.models import (
    Balance,
    Payment,
    PlatformPaymentSettings,
    TenantPaymentSettings,
    ledger_reference,
)
from app.modules.billing.providers.base import (
    InvoiceInfo,
    PaymentProvider,
    ProviderError,
    ProviderRejectedError,
    ProviderUnavailableError,
    compute_fee,
    provider_error_text,
)
from app.modules.billing.providers.binance import (
    COIN_NETWORKS,
    SUPPORTED_COINS,
    BinanceProvider,
    network_tail_step,
)
from app.modules.billing.providers.btcpay import BTCPayProvider
from app.modules.billing.providers.cryptobot import CryptoBotProvider, is_allowed_url
from app.modules.billing.publisher import BillingEventsPublisher
from app.modules.billing.service import BalanceService
from app.modules.catalog.service_storefront import StorefrontService
from app.modules.iam.models import DEFAULT_QUICK_TOPUP_AMOUNTS, TenantSettings
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.events import AuditEvent
from app.modules.logging.ports import AuditLogger
from app.shared_kernel.domain.exceptions import DomainError, ValidationError
from app.shared_kernel.infrastructure.tenant_log_events import (
    LogStream,
    TenantLogEventType,
    TenantLogPublisher,
    log_display,
    tenant_log_idempotency_key,
)

_log = structlog.get_logger(__name__)

TOPUP_MIN_AMOUNT = Decimal("1.00")
TOPUP_MAX_AMOUNT = Decimal("100000.00")
#: invoice expiration (60 min) + 24h grace; shared by polling and dedup (B5).
PENDING_TTL_HOURS: Final = 25
#: Short retry budget when a concurrent creator won uq_payments_btcpay_pending
#: and has not yet committed tx2 (checkout_url).
_CONCURRENT_RETRY_ATTEMPTS: Final = 5
_CONCURRENT_RETRY_DELAY_SECONDS: Final = 0.05
#: WW7: the "waiting for a manual amount" state expires after 5 minutes.
TOPUP_INPUT_TTL_SECONDS = 300
#: task-01b: the quote/requisites live 60 minutes (spec proposal, fixed): the
#: ticker is volatile, a stale rate must not accept deposits indefinitely.
BINANCE_QUOTE_TTL_MINUTES = 60
#: Tail collision retries (UNIQUE among PENDING of the same coin).
BINANCE_TAIL_ATTEMPTS = 100
#: TTL of the "waiting for txid" Redis marker (client input window).
BINANCE_TXID_INPUT_TTL_SECONDS = 600
#: Deposit-address cache TTL (JSONB on the platform row, last-write-wins).
BINANCE_ADDRESS_CACHE_TTL_HOURS = 24
#: Numeric(36,18) holds < 1e18 integer part; overflow -> DomainError, not DataError.
_BINANCE_CRYPTO_LIMIT = Decimal("1e18")


def build_provider(
    settings: TenantPaymentSettings,
    *,
    client: httpx.AsyncClient | None = None,
    platform: PlatformPaymentSettings | None = None,
) -> PaymentProvider:
    """Factory seam: tests monkeypatch this (real provider calls are forbidden)."""
    if settings.provider == "binance":
        if (
            platform is None
            or not platform.is_enabled
            or not platform.api_key
            or not platform.api_secret
        ):
            # fix-1 TP4: a platform outage is TRANSIENT - no rejected-streak,
            # in-flight payments must not fail while keys are off.
            raise ProviderUnavailableError("Binance platform keys not configured")
        return BinanceProvider(
            api_key=platform.api_key, api_secret=platform.api_secret, client=client
        )
    if settings.provider == "btcpay":
        return BTCPayProvider(
            url=settings.url, store_id=settings.store_id, api_key=settings.api_key, client=client
        )
    if settings.provider == "cryptobot":
        return CryptoBotProvider(url=settings.url, api_key=settings.api_key, client=client)
    raise ProviderRejectedError(f"Provider not supported: {settings.provider}")


class PaymentSettingsService:
    """Per-tenant provider settings; secrets are EncryptedString columns."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, tenant_id: UUID, provider: str = "btcpay") -> TenantPaymentSettings | None:
        return await self._session.scalar(
            select(TenantPaymentSettings).where(
                TenantPaymentSettings.tenant_id == tenant_id,
                TenantPaymentSettings.provider == provider,
            )
        )

    async def get_quick_topup_amounts(self, tenant_id: UUID) -> list[int | float]:
        """Current quick top-up presets of the shop (falls back to default triplet)."""
        raw = await self._session.scalar(
            select(TenantSettings.quick_topup_amounts).where(TenantSettings.tenant_id == tenant_id)
        )
        return list(raw) if raw else list(DEFAULT_QUICK_TOPUP_AMOUNTS)

    async def list_enabled(self, tenant_id: UUID) -> Sequence[TenantPaymentSettings]:
        """Enabled gateways of the tenant (client gateway-choice step, task-01a)."""
        return (
            await self._session.scalars(
                select(TenantPaymentSettings)
                .where(
                    TenantPaymentSettings.tenant_id == tenant_id,
                    TenantPaymentSettings.is_enabled.is_(True),
                )
                .order_by(TenantPaymentSettings.provider)
            )
        ).all()

    async def upsert(
        self, tenant_id: UUID, provider: str = "btcpay", **fields: Any
    ) -> TenantPaymentSettings:
        # D14: validate BEFORE mutating the managed entity.
        if "fee_percent" in fields:
            fee = Decimal(str(fields["fee_percent"]))
            if not Decimal("0") <= fee <= Decimal("100"):
                raise ValidationError("Fee must be within 0..100", code="invalid_fee")
            fields["fee_percent"] = fee
        for key in ("url", "store_id", "api_key", "webhook_secret"):
            if key in fields and fields[key] is not None:
                fields[key] = str(fields[key]).strip()
        # fix-1 TP3: cryptobot URL allowlist (btcpay URLs stay unrestricted).
        if provider == "cryptobot" and fields.get("url") and not is_allowed_url(str(fields["url"])):
            raise ValidationError(
                "CryptoBot URL must be https://pay.crypt.bot/api "
                "or https://testnet-pay.crypt.bot/api",
                code="invalid_url",
            )
        row = await self.get(tenant_id, provider)
        if row is None:
            row = TenantPaymentSettings(tenant_id=tenant_id, provider=provider)
            for name, value in fields.items():
                setattr(row, name, value)
            self._session.add(row)
        else:
            for name, value in fields.items():
                setattr(row, name, value)
        try:
            await self._session.commit()
        except IntegrityError:
            # Concurrent insert won the UNIQUE slot: retry as an update.
            await self._session.rollback()
            row = await self.get(tenant_id, provider)
            if row is None:
                raise
            for name, value in fields.items():
                setattr(row, name, value)
            await self._session.commit()
        return row


class TopupService:
    """Invoice creation + idempotent, verified PAID confirmation."""

    def __init__(
        self,
        session: AsyncSession,
        *,
        outbox: Any,
        audit: AuditLogger,
        tenant_log: TenantLogPublisher | None = None,
    ) -> None:
        self._session = session
        self._publisher = BillingEventsPublisher(outbox)
        self._audit = audit
        self._balances = BalanceService(session)
        #: Tenant log source (milestone III, stream ``clients``); ``None`` -> nothing published.
        self._tenant_log = tenant_log

    async def create_topup(
        self, tenant_id: UUID, customer_id: UUID, amount: Decimal, *, provider: str = "btcpay"
    ) -> Payment:
        if (
            not isinstance(amount, Decimal)
            or not amount.is_finite()
            or not TOPUP_MIN_AMOUNT <= amount <= TOPUP_MAX_AMOUNT
        ):
            raise ValidationError("Top-up amount out of range", code="invalid_amount")
        # task-01d: Numeric(12,2) - compare/insert the same rounded value.
        amount = amount.quantize(Decimal("0.01"))
        # D10: server-side storefront gate (tenant active + store open).
        if await StorefrontService(self._session).context(tenant_id) is None:
            raise DomainError("Store is closed", code="store_closed")
        settings = await PaymentSettingsService(self._session).get(tenant_id, provider)
        if settings is None or not settings.is_enabled:
            raise DomainError("Top-up is disabled", code="topup_disabled")
        currency = await self._session.scalar(
            tenant_currency_stmt(tenant_id)  # FOR SHARE: serialized with a currency change
        )
        if currency is None:
            raise DomainError("Store settings not found", code="store_closed")
        # task-01d: an ACTIVE btcpay invoice of the same tenant/customer/amount is
        # reused as is: no second Payment row, no second provider invoice. Only btcpay
        # has the partial UNIQUE index (other providers are untouched).
        if provider == "btcpay":
            active = await self._active_invoice(tenant_id, customer_id, amount, provider)
            if active is not None:
                return active
        fee = compute_fee(amount, settings.fee_percent)
        payment_id = uuid4()
        payment = Payment(
            id=payment_id,
            tenant_id=tenant_id,
            customer_id=customer_id,
            provider=provider,
            external_id=f"pending:{payment_id}",
            amount=amount,
            fee_percent=settings.fee_percent,
            currency=currency,
            status="PENDING",
        )
        self._session.add(payment)
        try:
            await self._session.commit()  # short tx 1: PENDING row, no HTTP inside
        except IntegrityError as exc:
            # task-01d (B5): a concurrent create won the partial UNIQUE
            # ``uq_payments_btcpay_pending``: reuse its active invoice (no HTTP).
            # If the winner has not yet committed tx2 (checkout_url is still NULL),
            # wait briefly with bounded retries instead of returning None/raw error.
            await self._session.rollback()
            if provider == "btcpay":
                for attempt in range(_CONCURRENT_RETRY_ATTEMPTS):
                    active = await self._active_invoice(tenant_id, customer_id, amount, provider)
                    if active is not None:
                        return active
                    if attempt + 1 < _CONCURRENT_RETRY_ATTEMPTS:
                        await asyncio.sleep(_CONCURRENT_RETRY_DELAY_SECONDS)
                raise DomainError(
                    "Active top-up invoice is still being created, please retry",
                    code="topup_in_progress",
                ) from exc
            raise
        try:
            invoice = await build_provider(settings).create_invoice(
                amount + fee, currency, payment_id=str(payment.id)
            )
        except ProviderError as exc:
            payment.status = "FAILED"
            # fix-1 TP8: sanitized provider message (class + HTTP/API code);
            # F21: + the sanitized provider error code, e.g. "BTCPay HTTP 400 generic-error".
            payment.raw_payload = {"error": provider_error_text(exc)}
            await self._session.commit()
            raise
        payment.external_id = invoice.external_id
        payment.checkout_url = invoice.checkout_url
        await self._session.commit()  # short tx 2: real invoice id
        return payment

    async def _active_invoice(
        self, tenant_id: UUID, customer_id: UUID, amount: Decimal, provider: str
    ) -> Payment | None:
        """task-01d: the fresh PENDING invoice of this buyer and amount (if any).

        Only a real, non-expired invoice is reusable:
        - ``pending:<id>`` zombie rows (provider call failed or still in flight,
          no ``checkout_url``) are excluded;
        - rows older than ``PENDING_TTL_HOURS`` are excluded (waiting for poller).

        Fee policy (B5-minor): if ``fee_percent`` changed after the active invoice
        was issued, we intentionally reuse the existing invoice as-is because the
        provider already fixed the payable total for that ``(tenant_id, customer_id, amount)``.
        """
        cutoff = datetime.now(UTC) - timedelta(hours=PENDING_TTL_HOURS)
        return await self._session.scalar(
            select(Payment).where(
                Payment.tenant_id == tenant_id,
                Payment.customer_id == customer_id,
                Payment.amount == amount,
                Payment.provider == provider,
                Payment.status == "PENDING",
                Payment.checkout_url.is_not(None),
                Payment.external_id.notlike("pending:%"),
                Payment.created_at >= cutoff,
            )
        )

    async def get_payment(
        self, tenant_id: UUID, payment_id: UUID, customer_id: UUID | None = None
    ) -> Payment | None:
        stmt = select(Payment).where(Payment.tenant_id == tenant_id, Payment.id == payment_id)
        if customer_id is not None:
            stmt = stmt.where(Payment.customer_id == customer_id)
        return await self._session.scalar(stmt)

    def _expected_total(self, payment: Payment) -> Decimal:
        return payment.amount + compute_fee(payment.amount, payment.fee_percent)

    async def _publish_topup_log(self, payment: Payment, balance: Any) -> None:
        """Append ``topup`` to ``tenant.logs`` INSIDE the PAID transaction (one point for every
        provider: BTCPay / CryptoBot / Binance, PaidLate included). No publisher / no enabled
        channel -> nothing.
        """
        if self._tenant_log is None:
            return
        from app.modules.bot_manager.models import Customer

        row = (
            await self._session.execute(
                select(Customer.username, Customer.telegram_user_id).where(
                    Customer.id == payment.customer_id
                )
            )
        ).one_or_none()
        payload: dict[str, Any] = {
            "payment_id": str(payment.id),
            "provider": str(payment.provider),
            "customer_id": str(payment.customer_id),
            "customer_display": log_display(
                username=row[0] if row is not None else None,
                telegram_id=row[1] if row is not None else None,
            ),
            "amount": str(payment.amount),
            "currency": payment.currency,
            "balance_after": str(balance),
        }
        # Binance deposits are identified by the on-chain transaction id (``external_id``);
        # other providers have no txid -> the field is omitted (fix-plan 1, ``txid``).
        txid = payment.external_id if payment.provider == "binance" else None
        if txid:
            payload["txid"] = str(txid)
        await self._tenant_log.publish(
            self._session,
            tenant_id=payment.tenant_id,
            stream=LogStream.CLIENTS,
            event_type=TenantLogEventType.TOPUP,
            payload=payload,
            idempotency_key=tenant_log_idempotency_key(TenantLogEventType.TOPUP, payment.id),
        )

    async def confirm_paid(self, payment_id: UUID, *, invoice: InvoiceInfo) -> bool:
        """Idempotent credit in ONE transaction; verification per D3/D5/B1-A/D11.

        ``invoice`` is mandatory (WW8): every production caller passes the
        provider snapshot, so the verification can never be bypassed.
        D5A (refined, F22): an underpayment (``paid_amount < expected``) or
        ``PaidPartial`` never credits (warning ``topup_paid_partial``); an
        overpayment - incl. BTCPay's ceil-to-whole-sats one - credits exactly
        ``amount`` (no upper bound) and logs ONE event: info ``topup_overpaid``,
        or warning ``topup_overpaid_large`` when the excess is above 1 % of
        expected or above 1.00 currency units.
        """
        payment = await self._session.scalar(
            select(Payment)
            .where(Payment.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if payment is None:
            return False
        expected = self._expected_total(payment)
        # B1-A (approved, fix-1 TP6): cryptobot has no additionalStatus - a
        # paid invoice over an EXPIRED payment credits only on EXACT match.
        cryptobot_late = (
            payment.provider == "cryptobot"
            and payment.status == "EXPIRED"
            and invoice.status == "PAID"
        )
        # binance_late (approved, 01b fix-1): the EXACT coin/crypto_amount/
        # address verification happened in BinanceTopupService.confirm_deposit
        # BEFORE this call; the fiat invoice is built from the frozen payment.
        binance_late = (
            payment.provider == "binance"
            and payment.status == "EXPIRED"
            and invoice.status == "PAID"
        )
        paid_late = (
            payment.status == "EXPIRED"
            and invoice.status == "PAID"
            and (
                invoice.additional_status == "PaidLate"  # D5A: BTCPay-only signal
                or binance_late
                or (
                    cryptobot_late
                    and invoice.amount == expected
                    and invoice.currency == payment.currency
                )
            )
        )
        if payment.status != "PENDING" and not paid_late:
            if cryptobot_late:
                _log.warning(
                    "topup_cryptobot_paid_late_mismatch",
                    payment_id=str(payment.id),
                    expected_amount=str(expected),
                    invoice_amount=str(invoice.amount),
                    expected_currency=payment.currency,
                    invoice_currency=invoice.currency,
                )
                # fix-2: idempotent skip - re-polling the same snapshot must
                # not re-commit raw_payload: updated_at would drift and the
                # EXPIRED row would never retire from the 25h re-poll window
                # (measured from updated_at). The first mismatch keeps the
                # paid snapshot for manual review.
                if payment.raw_payload != invoice.raw:
                    payment.raw_payload = invoice.raw
                    await self._session.commit()
            return False
        if invoice.amount != expected or invoice.currency != payment.currency:
            _log.warning(
                "topup_invoice_mismatch",
                payment_id=str(payment.id),
                expected_amount=str(expected),
                invoice_amount=str(invoice.amount),
                expected_currency=payment.currency,
                invoice_currency=invoice.currency,
            )
            payment.raw_payload = invoice.raw
            await self._session.commit()
            return False
        # D5A (refined, F22): only an UNDERPAYMENT blocks. ``paid_amount`` is a
        # finite Decimal (``_decimal``) and ``expected`` is a Decimal as well, so
        # the comparison is Decimal-to-Decimal (no quantization). BTCPay rounds
        # the due amount UP to whole sats (101.00 RUB -> 1123 sat = 101.07 RUB):
        # a systematic overpayment credits exactly ``amount`` (event logged below).
        excess: Decimal | None = None
        large = False
        if invoice.paid_amount is not None and invoice.paid_amount > expected:
            excess = invoice.paid_amount - expected
            # F22 fix-wave: an excess above 1 % of expected OR above 1.00 currency
            # units is a WARNING (``topup_overpaid_large``) instead of the info event;
            # the credit is the same (exactly ``amount``) - there is no upper bound.
            large = excess > expected * Decimal("0.01") or excess > Decimal("1.00")
        overpaid = excess is not None
        if invoice.additional_status == "PaidPartial" or (
            invoice.paid_amount is not None and invoice.paid_amount < expected
        ):
            _log.warning(
                "topup_paid_partial",
                payment_id=str(payment.id),
                expected_amount=str(expected),
                paid_amount=str(invoice.paid_amount),
                additional_status=invoice.additional_status,
            )
            payment.raw_payload = invoice.raw
            await self._session.commit()
            return False
        tenant_currency = await self._session.scalar(
            tenant_currency_stmt(payment.tenant_id)  # FOR SHARE
        )
        if tenant_currency is not None and tenant_currency != payment.currency:
            _log.warning(
                "topup_currency_drift",
                payment_id=str(payment.id),
                payment_currency=payment.currency,
                tenant_currency=tenant_currency,
            )
            return False
        try:
            payment.status = "PAID"
            payment.paid_at = func.now()
            payment.raw_payload = invoice.raw
            await self._balances.append(
                tenant_id=payment.tenant_id,
                customer_id=payment.customer_id,
                entry_type="DEPOSIT",
                amount=payment.amount,
                currency=payment.currency,
                reference=ledger_reference("payment", payment.id),
            )
            await self._publisher.publish_transactional(payment.id, self._session)
            balance = await self._session.scalar(
                select(Balance.amount).where(
                    Balance.tenant_id == payment.tenant_id,
                    Balance.customer_id == payment.customer_id,
                )
            )
            # Tenant log event (same PAID transaction, before the commit; ``clients`` stream).
            await self._publish_topup_log(payment, balance)
            await self._audit.record(
                self._session,
                AuditEvent(
                    actor_type="system",
                    action="balance_change",
                    tenant_id=payment.tenant_id,
                    entity_type="payment",
                    entity_id=payment.id,
                    payload={
                        "amount": str(payment.amount),
                        "currency": payment.currency,
                        "balance_after": str(balance),
                        "reference": ledger_reference("payment", payment.id),
                    },
                    result="success",
                ),
            )
            await self._session.commit()
        except BaseException:
            await self._session.rollback()
            raise
        if overpaid and large:
            _log.warning(
                "topup_overpaid_large",
                payment_id=str(payment.id),
                expected_amount=str(expected),
                paid_amount=str(invoice.paid_amount),
                excess_amount=str(excess),
            )
        elif overpaid:
            # F22: credited exactly ``amount`` - the excess is NOT booked.
            _log.info(
                "topup_overpaid",
                payment_id=str(payment.id),
                expected_amount=str(expected),
                paid_amount=str(invoice.paid_amount),
            )
        return True

    async def mark_final(
        self, payment_id: UUID, status: str, *, raw: dict[str, Any] | None = None
    ) -> bool:
        """EXPIRED / FAILED without any credit; only from PENDING (idempotent)."""
        if status not in ("EXPIRED", "FAILED"):
            raise ValidationError("Invalid final status", code="invalid_status")
        payment = await self._session.scalar(
            select(Payment)
            .where(Payment.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if payment is None or payment.status != "PENDING":
            return False
        payment.status = status
        if raw is not None:
            payment.raw_payload = raw
        await self._session.commit()
        return True


class BinancePlatformService:
    """Platform Binance credentials (superuser-only in the presentation layer)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self) -> PlatformPaymentSettings | None:
        return await self._session.scalar(
            select(PlatformPaymentSettings).where(PlatformPaymentSettings.provider == "binance")
        )

    async def set_fiat_rate(
        self, currency: str, rate: Decimal, *, actor: int | None
    ) -> PlatformPaymentSettings:
        """Superuser-set fiat rate (variant A) with an append-only audit record."""
        if currency not in ("RUB", "EUR"):
            raise ValidationError("Unsupported fiat currency", code="invalid_currency")
        if not isinstance(rate, Decimal) or not rate.is_finite() or rate <= 0:
            raise ValidationError("Rate must be a positive finite number", code="invalid_rate")
        # fix-1 TP9: lock the singleton row - concurrent JSONB edits serialize.
        row = await self._session.scalar(
            select(PlatformPaymentSettings)
            .where(PlatformPaymentSettings.provider == "binance")
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            row = await self.upsert()
        rates = dict(row.fiat_rates or {})
        rates[currency] = str(rate)
        row.fiat_rates = rates
        await SqlAuditLogger().record(
            self._session,
            AuditEvent(
                actor_type="user",
                actor_id=actor,
                action="binance_fiat_rates_update",
                entity_type="platform_payment_settings",
                entity_id=row.id,
                payload={"currency": currency, "rate": str(rate)},
                result="success",
            ),
        )
        await self._session.commit()
        return row

    async def upsert(self, **fields: Any) -> PlatformPaymentSettings:
        for key in ("api_key", "api_secret"):
            if key in fields and fields[key] is not None:
                fields[key] = str(fields[key]).strip()
        row = await self.get()
        if row is None:
            row = PlatformPaymentSettings(provider="binance")
            for name, value in fields.items():
                setattr(row, name, value)
            self._session.add(row)
        else:
            for name, value in fields.items():
                setattr(row, name, value)
        try:
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            row = await self.get()
            if row is None:
                raise
            for name, value in fields.items():
                setattr(row, name, value)
            await self._session.commit()
        return row


def binance_fiat_rate(platform: PlatformPaymentSettings | None, currency: str) -> Decimal | None:
    """Variant A (approved): units of the shop currency per 1 USD, set manually
    by the superuser (no external rate API). USD = 1 implicitly. ``None`` means
    the binance gateway is UNAVAILABLE for this currency (missing/<=0/non-finite).
    """
    if currency == "USD":
        return Decimal("1")
    if platform is None:
        return None
    raw = (platform.fiat_rates or {}).get(currency)
    if raw is None:
        return None
    try:
        rate = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not rate.is_finite() or rate <= 0:
        return None
    return rate


def binance_usdt_amount(amount: Decimal, fee: Decimal, rate: Decimal) -> Decimal:
    """fix-2: a positive finite but TINY rate (e.g. 1e-30) overflows the decimal
    context inside quantize - surface a DomainError, never InvalidOperation."""
    try:
        return ((amount + fee) / rate).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise DomainError("Fiat rate is out of range", code="invalid_amount") from exc


class BinanceTopupService:
    """Binance deposit flow (task-01b): quote + unique tail -> requisites ->
    txid claim -> verified credit. Attribution (decision 3a): the crypto amount
    carries a unique tail among PENDING of the coin; the txid is claimed
    GLOBALLY (partial UNIQUE provider+external_id). Credit reuses the atomic
    confirm_paid path (ledger credits exactly the fiat amount).
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        outbox: Any,
        audit: AuditLogger,
        tenant_log: TenantLogPublisher | None = None,
    ) -> None:
        self._session = session
        self._topup = TopupService(session, outbox=outbox, audit=audit, tenant_log=tenant_log)

    async def create_deposit(
        self,
        tenant_id: UUID,
        customer_id: UUID,
        amount: Decimal,
        coin: str,
        *,
        provider: Any,
    ) -> Payment:
        if (
            not isinstance(amount, Decimal)
            or not amount.is_finite()
            or not TOPUP_MIN_AMOUNT <= amount <= TOPUP_MAX_AMOUNT
        ):
            raise ValidationError("Top-up amount out of range", code="invalid_amount")
        if coin not in SUPPORTED_COINS:
            raise ValidationError("Unsupported coin", code="invalid_coin")
        if await StorefrontService(self._session).context(tenant_id) is None:
            raise DomainError("Store is closed", code="store_closed")
        settings = await PaymentSettingsService(self._session).get(tenant_id, "binance")
        if settings is None or not settings.is_enabled:
            raise DomainError("Top-up is disabled", code="topup_disabled")
        platform = await BinancePlatformService(self._session).get()
        if platform is None or not platform.is_enabled:
            raise DomainError("Top-up is disabled", code="topup_disabled")
        currency = await self._session.scalar(
            tenant_currency_stmt(tenant_id)  # FOR SHARE: serialized with a currency change
        )
        if currency is None:
            raise DomainError("Store settings not found", code="store_closed")
        # Variant A: fiat -> USDT at the PLATFORM rate, then USDT -> coin at the
        # ticker. The fiat amount is frozen in the payment: a later rate change
        # never affects the credit (the ledger credits exactly amount_fiat).
        rate = binance_fiat_rate(platform, currency)
        if rate is None:
            raise DomainError("Binance fiat rate is not configured", code="topup_disabled")
        fee = compute_fee(amount, settings.fee_percent)
        # fix-1 TP1: capture ORM scalars BEFORE the retry loop - a rollback on
        # a tail collision expires `settings` (lazy refresh would hit
        # MissingGreenlet outside the async context).
        fee_percent = settings.fee_percent
        network = COIN_NETWORKS[coin]
        step = network_tail_step(coin)
        usdt_amount = binance_usdt_amount(amount, fee, rate)
        # fix-1 TP1: close the read transaction BEFORE any HTTP (the session
        # autobegins on the first query; D15 = no open tx during the HTTP call).
        await self._session.commit()
        price = await provider.get_price(coin)
        # fix-1 TP6: deposit-address cache (JSONB, TTL 24h, last-write-wins).
        cache_key = f"{coin}:{network}"
        cache = dict(platform.address_cache or {})
        entry = cache.get(cache_key)
        address: str | None = None
        memo = ""
        if isinstance(entry, dict) and entry.get("address"):
            try:
                fetched = datetime.fromisoformat(str(entry.get("fetched_at")))
            except (TypeError, ValueError):
                fetched = None
            if (
                fetched is not None
                and fetched.tzinfo is not None
                and datetime.now(UTC) - fetched < timedelta(hours=BINANCE_ADDRESS_CACHE_TTL_HOURS)
            ):
                address = str(entry["address"])
                memo = str(entry.get("memo") or "")
        if address is None:
            address_data = await provider.get_deposit_address(coin, network)
            address = str(address_data["address"])
            memo = str(address_data.get("tag") or address_data.get("memo") or "")
            cache[cache_key] = {
                "address": address,
                "memo": memo,
                "fetched_at": datetime.now(UTC).isoformat(),
            }
            platform.address_cache = cache
            await self._session.commit()
        # fix-1 TP5: XLM without a memo is unattributable - refuse clearly.
        if coin == "XLM" and not memo:
            raise DomainError("XLM deposit memo is missing", code="topup_disabled")
        # fix-1 TP5: guard BEFORE quantize - a huge ratio raises
        # InvalidOperation inside quantize (context precision), not DataError.
        if not price.is_finite() or price <= 0:
            raise DomainError("Invalid coin price", code="invalid_amount")
        raw_crypto = usdt_amount / price
        if raw_crypto >= _BINANCE_CRYPTO_LIMIT:
            raise DomainError("Deposit amount overflows Numeric(36,18)", code="invalid_amount")
        try:
            base = raw_crypto.quantize(step, rounding=ROUND_HALF_UP)
        except InvalidOperation as exc:
            raise DomainError(
                "Deposit amount overflows Numeric(36,18)", code="invalid_amount"
            ) from exc
        if base <= 0:
            raise DomainError("Amount is below the network precision", code="invalid_amount")
        if base >= _BINANCE_CRYPTO_LIMIT:
            raise DomainError("Deposit amount overflows Numeric(36,18)", code="invalid_amount")
        payment_id = uuid4()
        used = set(
            (
                await self._session.scalars(
                    select(Payment.crypto_amount).where(
                        Payment.provider == "binance",
                        Payment.coin == coin,
                        Payment.status == "PENDING",
                    )
                )
            ).all()
        )
        for attempt in range(BINANCE_TAIL_ATTEMPTS):
            candidate = base + step * attempt
            if candidate >= _BINANCE_CRYPTO_LIMIT:
                raise DomainError("Deposit amount overflows Numeric(36,18)", code="invalid_amount")
            if candidate in used:
                continue
            # F2 (BF2 addendum): the commits above (D15: no open transaction during the HTTP
            # calls) released the FOR SHARE lock; take it again before the insert so the deposit
            # and a currency change (guard = money history) serialize. A change in between
            # refuses the deposit: the client repeats it at the new rate.
            locked_currency = await self._session.scalar(tenant_currency_stmt(tenant_id))
            if locked_currency != currency:
                raise DomainError("Currency changed, repeat the top-up", code="price_changed")
            payment = Payment(
                id=payment_id,
                tenant_id=tenant_id,
                customer_id=customer_id,
                provider="binance",
                external_id=f"pending:{payment_id}",
                amount=amount,
                fee_percent=fee_percent,
                currency=currency,
                status="PENDING",
                coin=coin,
                network=network,
                crypto_amount=candidate,
                raw_payload={
                    "address": address,
                    "memo": memo,
                    "network": network,
                    "price": str(price),
                    "fiat_rate": str(rate),
                    "usdt_amount": str(usdt_amount),
                    "quote_ttl_minutes": BINANCE_QUOTE_TTL_MINUTES,
                },
            )
            self._session.add(payment)
            try:
                await self._session.commit()
                return payment
            except IntegrityError:
                # Concurrent tail collision on the partial UNIQUE: retry.
                await self._session.rollback()
        raise DomainError("No free amount tail, try later", code="topup_busy")

    def _verify(self, payment: Payment, record: dict[str, Any]) -> str:
        """coin + EXACT crypto_amount + account address + hisrec status."""
        from app.modules.billing.providers.binance import DEPOSIT_STATUS_MAP

        raw = payment.raw_payload or {}
        try:
            amount = Decimal(str(record.get("amount")))
            raw_status = int(record.get("status"))  # type: ignore[arg-type]
        except (InvalidOperation, KeyError, TypeError, ValueError):
            return "mismatch"
        if (
            str(record.get("coin")) != payment.coin
            or payment.crypto_amount is None
            or amount != payment.crypto_amount
            or str(record.get("address")) != str(raw.get("address"))
        ):
            return "mismatch"
        # An unknown numeric status waits (PENDING), never credits (fix-1 TP7).
        return DEPOSIT_STATUS_MAP.get(raw_status, "PENDING")

    async def submit_txid(
        self, tenant_id: UUID, customer_id: UUID, payment_id: UUID, txid: str, *, provider: Any
    ) -> str:
        """Client txid submission: verify -> GLOBAL claim -> credit/pending."""
        # W3-fix2 I3: canonical lower-case txid BEFORE any comparison/claim -
        # the partial UNIQUE(provider, external_id) then sees one value per tx.
        txid = txid.strip().lower()
        if not txid or len(txid) > 128:
            return "invalid"
        payment = await self._topup.get_payment(tenant_id, payment_id, customer_id)
        if payment is None or payment.provider != "binance":
            return "not_found"
        if payment.status == "PAID":
            # W3-fix F1/S6: the SAME txid already credited (case-insensitive)
            # - show the credited status, not "already used".
            if str(payment.external_id or "").casefold() == txid.casefold():
                _log.info(
                    "binance_submit_already_credited",
                    payment_id=str(payment.id),
                    txid=txid,
                )
                return "already_credited"
            return "already_used"
        if payment.status != "PENDING":
            return "expired"
        # fix-1 TP1: close the read tx - the hisrec HTTP runs outside a tx.
        await self._session.commit()
        record = await provider.find_deposit(txid)
        if record is None:
            return "not_found_tx"
        verdict = self._verify(payment, record)
        if verdict == "mismatch":
            _log.warning(
                "binance_deposit_mismatch",
                payment_id=str(payment.id),
                txid=txid,
                coin=payment.coin,
                expected_crypto_amount=str(payment.crypto_amount),
                record_amount=str(record.get("amount")),
                record_coin=str(record.get("coin")),
                record_address=str(record.get("address")),
                record_status=record.get("status"),
            )
            await self._maybe_invalidate_address(payment, record)
            return "mismatch"
        # fix-1 TP3: claim under a row lock + PENDING re-check (race with the
        # expire branch); the partial UNIQUE blocks a second tenant/payment.
        locked = await self._session.scalar(
            select(Payment)
            .where(Payment.id == payment.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if locked is None or locked.status != "PENDING":
            if locked is not None and locked.status == "PAID":
                # 01b cosmetic: the SAME txid already credited by a parallel
                # winner/polling - show the credited status, not a refusal.
                if str(locked.external_id or "").casefold() == txid.casefold():
                    _log.info(
                        "binance_submit_already_credited",
                        payment_id=str(payment.id),
                        txid=txid,
                    )
                    return "already_credited"
                return "already_used"
            return "expired"
        locked.external_id = txid
        try:
            await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            return "already_used"
        if verdict == "PAID":
            invoice = InvoiceInfo(
                status="PAID",
                amount=self._topup._expected_total(locked),
                currency=locked.currency,
                raw=record,
            )
            confirmed = await self._topup.confirm_paid(locked.id, invoice=invoice)
            if not confirmed:
                # fix-1 TP2: never claim "paid" when confirm_paid refused.
                fresh = await self._topup.get_payment(tenant_id, payment_id, customer_id)
                _log.warning(
                    "binance_credit_deferred",
                    payment_id=str(payment.id),
                    txid=txid,
                    crypto_amount=str(locked.crypto_amount),
                    status=fresh.status if fresh is not None else None,
                )
                if fresh is not None and fresh.status == "PAID":
                    # 01b cosmetic: a parallel winner already credited this
                    # payment - never show "awaiting confirmations".
                    _log.info(
                        "binance_submit_already_credited",
                        payment_id=str(payment.id),
                        txid=txid,
                    )
                    return "already_credited"
                return "expired" if fresh is not None and fresh.status == "EXPIRED" else "pending"
            return "paid"
        if verdict == "FAILED":
            await self._topup.mark_final(locked.id, "FAILED", raw=record)
            return "failed"
        return "pending"

    async def _maybe_invalidate_address(self, payment: Payment, record: dict[str, Any]) -> None:
        """fix-1 TP6: a hisrec address different from the cached one rotates
        the cache entry (last-write-wins); the next creation refetches."""
        raw = payment.raw_payload or {}
        if str(record.get("address")) == str(raw.get("address")):
            return
        platform = await BinancePlatformService(self._session).get()
        if platform is None:
            return
        cache = dict(platform.address_cache or {})
        if cache.pop(f"{payment.coin}:{payment.network}", None) is not None:
            platform.address_cache = cache
            await self._session.commit()

    async def confirm_deposit(self, payment_id: UUID, *, record: dict[str, Any]) -> bool:
        """Polling path for a binance payment with a claimed txid.

        binance_late (approved, fix-1 TP7): an EXPIRED payment credits on the
        EXACT hisrec match (coin + crypto_amount + address + status 1/6) - the
        analogue of cryptobot_late; a mismatch logs a warning and keeps the
        raw snapshot for manual review (idempotent, no updated_at drift).
        """
        payment = await self._session.scalar(select(Payment).where(Payment.id == payment_id))
        if (
            payment is None
            or payment.provider != "binance"
            or payment.status not in ("PENDING", "EXPIRED")
        ):
            return False
        verdict = self._verify(payment, record)
        if verdict != "PAID":
            if verdict == "mismatch":
                _log.warning(
                    "binance_deposit_mismatch",
                    payment_id=str(payment.id),
                    txid=payment.external_id,
                    coin=payment.coin,
                    expected_crypto_amount=str(payment.crypto_amount),
                    record_amount=str(record.get("amount")),
                    record_coin=str(record.get("coin")),
                    record_address=str(record.get("address")),
                    record_status=record.get("status"),
                )
                if payment.status == "EXPIRED" and payment.raw_payload != record:
                    payment.raw_payload = record
                    await self._session.commit()
                await self._maybe_invalidate_address(payment, record)
            return False
        invoice = InvoiceInfo(
            status="PAID",
            amount=self._topup._expected_total(payment),
            currency=payment.currency,
            raw=record,
        )
        return await self._topup.confirm_paid(payment.id, invoice=invoice)
