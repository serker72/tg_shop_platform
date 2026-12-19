"""Owner-only Binance operations service (task-01c, decision 6a).

Withdraw / redeem / convert with a LOCAL idempotency guard: the operation
UUID is INSERTed+COMMITted into binance_operations BEFORE any API call (PK =
withdrawOrderId); a repeated submit hits the PK and never issues a second
call. Every action (success AND error) is audited via SqlAuditLogger into the
append-only partitioned audit_logs (retention detach->archive->verified S3
export before DROP - durable enough for a financial audit trail). Secrets
never enter payloads. Superuser gating lives in the dialog layer; the service
additionally enforces the withdrawal allowlist and network minimums.
"""

from __future__ import annotations

import re
from contextlib import suppress
from datetime import datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any, Final
from uuid import UUID, uuid4

import structlog
from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.billing.models import BinanceOperation, WithdrawAddress
from app.modules.billing.providers.base import ProviderError
from app.modules.billing.providers.binance import (
    COIN_NETWORKS,
    MEMO_REQUIRED_COINS,
    NETWORK_DECIMALS,
    WITHDRAW_STATUS_MAP,
)
from app.modules.logging.audit import SqlAuditLogger
from app.modules.logging.events import AuditEvent
from app.shared_kernel.domain.exceptions import DomainError, ValidationError

_log = structlog.get_logger(__name__)


#: Network / coin aliases typed by the operator (F20 defect 2), resolved BEFORE the
#: ``COIN_NETWORKS`` check; the provider map stays the single source of supported pairs.
NETWORK_ALIASES: Final[dict[str, str]] = {
    "TRC20": "TRX",
    "STELLAR": "XLM",
    "ERC20": "ETH",
    "BEP20": "BSC",
}
COIN_ALIASES: Final[dict[str, str]] = {"STELLAR": "XLM", "TETHER": "USDT"}
#: Address shape per fixed network: a coarse guard against an address of ANOTHER chain
#: (the O.3 dead end: a TRON address stored as XLM), not a checksum validation. The
#: address is never upper-cased (base58 / EVM hex are case-sensitive).
ADDRESS_PATTERNS: Final[dict[str, str]] = {
    "TRX": r"^T[1-9A-HJ-NP-Za-km-z]{33}$",
    "XLM": r"^G[A-Z2-7]{55}$",
    "ETH": r"^0x[0-9a-fA-F]{40}$",
    "BTC": r"^(?:[13][1-9A-HJ-NP-Za-km-z]{25,34}|bc1[a-zA-HJ-NP-Z0-9]{25,62})$",
    "ZEC": r"^(?:t1[1-9A-HJ-NP-Za-km-z]{33}|zs1[a-zA-Z0-9]{20,60}|u1[a-zA-Z0-9]{20,60})$",
    "ADA": r"^(?:addr1[a-z0-9]{20,60}|DdzFF[A-HJ-NP-Za-km-z1-9]{20,60})$",
}


def normalize_allowlist(coin: str, network: str) -> tuple[str, str]:
    """F20 defect 2: canonical ``(coin, network)`` (aliases TRC20 -> TRX, Stellar -> XLM)
    or a ``ValidationError`` with a stable code: ``unsupported_coin`` / ``network_mismatch``
    (the network must be the one offered for the coin in ``COIN_NETWORKS``)."""
    coin = COIN_ALIASES.get(coin.strip().upper(), coin.strip().upper())
    network = NETWORK_ALIASES.get(network.strip().upper(), network.strip().upper())
    if coin not in COIN_NETWORKS:
        raise ValidationError(f"Unsupported coin: {coin}", code="unsupported_coin")
    if network != COIN_NETWORKS[coin]:
        raise ValidationError(
            f"Network {network} is not offered for {coin}", code="network_mismatch"
        )
    return coin, network


def validate_address(network: str, address: str) -> str:
    """F20 defect 2: the address must have the shape of the fixed network
    (``address_format``); the stripped address is returned with its case preserved."""
    address = address.strip()
    pattern = ADDRESS_PATTERNS.get(network)
    if pattern is None or re.match(pattern, address) is None:
        raise ValidationError(f"Address does not match the {network} format", code="address_format")
    return address


def new_operation_id() -> UUID:
    return uuid4()


def _history_status(record: dict[str, Any]) -> str:
    """Safe parse of a withdraw/history status (None/garbage -> UNKNOWN)."""
    raw = record.get("status")
    if raw is None:
        return "UNKNOWN"
    try:
        return WITHDRAW_STATUS_MAP.get(int(raw), "UNKNOWN")
    except (TypeError, ValueError):
        return "UNKNOWN"


#: A RETRYING claim older than this may be re-claimed (worker-crash lease).
RETRY_CLAIM_STALE_SECONDS: Final = 180
_LEASE_INTERVAL = text(f"interval '{RETRY_CLAIM_STALE_SECONDS} seconds'")

#: W3-fix2 I1/I2: maturity of an empty-history marker is FROZEN at the moment
#: of the empty reconciliation (updated_at < now() - this interval THEN); the
#: guard skips repeat history calls only for a mature marker.
RECONCILED_EMPTY_TRUST_SECONDS: Final = 600
_MARKER_TRUST_INTERVAL = text(f"interval '{RECONCILED_EMPTY_TRUST_SECONDS} seconds'")


def _empty_marker_expr() -> Any:
    """jsonb_build_object evaluated by PG against the OLD row: the maturity
    flag reflects the lag window at reconciliation time, not at read time."""
    return func.jsonb_build_object(
        "reconciled_empty",
        True,
        "reconciled_empty_mature",
        BinanceOperation.updated_at < func.now() - _MARKER_TRUST_INTERVAL,
    )


def quantize_amount(coin: str, amount: Decimal) -> Decimal:
    """Network-decimals quantize (ROUND_DOWN) + normalize: the registry/audit
    must store exactly the amount the API receives (plain notation)."""
    decimals = NETWORK_DECIMALS.get(coin)
    if decimals is None:
        return amount
    return amount.quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN).normalize()


def _audit_result_for(status: str) -> str:
    # Semantics: the audit result reflects the withdraw OUTCOME, not the fact
    # that the reconciliation call itself worked: REJECTED/UNKNOWN/ERROR -> error.
    return "error" if status in ("REJECTED", "UNKNOWN", "ERROR") else "success"


class BinanceOpsService:
    def __init__(self, session: AsyncSession, *, audit: SqlAuditLogger | None = None) -> None:
        self._session = session
        self._audit = audit or SqlAuditLogger()

    # ---------- allowlist CRUD (Owner-only at the dialog layer) ----------
    async def list_allowlist(self) -> list[WithdrawAddress]:
        return list(
            (
                await self._session.scalars(select(WithdrawAddress).order_by(WithdrawAddress.coin))
            ).all()
        )

    async def get_allowlist_entry(self, entry_id: UUID) -> WithdrawAddress | None:
        return await self._session.get(WithdrawAddress, entry_id)

    async def get_operation(self, operation_id: UUID) -> BinanceOperation | None:
        return await self._session.get(BinanceOperation, operation_id)

    async def is_reclaimable(self, operation_id: UUID) -> bool:
        """C3-6: a withdraw RETRYING claim whose lease expired (worker crash)
        may be re-claimed from the UI; a fresh claim is still in flight."""
        found = await self._session.scalar(
            select(BinanceOperation.id).where(
                BinanceOperation.id == operation_id,
                BinanceOperation.op_type == "withdraw",
                BinanceOperation.status == "RETRYING",
                BinanceOperation.updated_at < func.now() - _LEASE_INTERVAL,
            )
        )
        return found is not None

    async def add_allowlist(
        self,
        *,
        coin: str,
        network: str,
        address: str,
        address_tag: str | None,
        label: str,
        actor: int,
    ) -> WithdrawAddress:
        if not coin.strip() or not network.strip() or not address.strip():
            raise ValidationError("coin/network/address are required", code="invalid_address")
        coin, network = normalize_allowlist(coin, network)
        address = validate_address(network, address)
        row = WithdrawAddress(
            coin=coin,
            network=network,
            address=address,
            address_tag=(address_tag or "").strip() or None,
            label=label.strip(),
            created_by=str(actor),
        )
        self._session.add(row)
        try:
            await self._session.flush()
        except IntegrityError as exc:
            await self._session.rollback()
            raise DomainError("Address already in allowlist", code="duplicate_address") from exc
        await self._audit.record(
            self._session,
            AuditEvent(
                actor_type="user",
                action="binance_allowlist_add",
                actor_id=actor,
                entity_type="withdraw_address",
                entity_id=row.id,
                payload={"coin": coin, "network": network, "address": address, "label": label},
                result="success",
            ),
        )
        await self._session.commit()
        return row

    async def delete_allowlist(self, entry_id: UUID, *, actor: int) -> bool:
        row = await self._session.get(WithdrawAddress, entry_id)
        if row is None:
            return False
        payload = {"coin": row.coin, "network": row.network, "address": row.address}
        await self._session.delete(row)
        await self._audit.record(
            self._session,
            AuditEvent(
                actor_type="user",
                action="binance_allowlist_delete",
                actor_id=actor,
                entity_type="withdraw_address",
                entity_id=entry_id,
                payload=payload,
                result="success",
            ),
        )
        await self._session.commit()
        return True

    async def _audit_refusal(
        self,
        *,
        action: str,
        actor: int,
        params: dict[str, Any],
        error: str,
        code: str | None = None,
        operation_id: UUID | None = None,
    ) -> None:
        """Audit a refusal that happens BEFORE a registry row exists (own tx).

        An audit failure must never mask the original refusal: it is logged and
        swallowed, the caller re-raises the original error.
        """
        _log.warning(
            "binance_op_refused",
            action=action,
            error=error,
            op_id=str(operation_id) if operation_id else None,
            coin=params.get("coin"),
            actor=actor,
        )
        try:
            await self._audit.record(
                self._session,
                AuditEvent(
                    actor_type="user",
                    action=action,
                    actor_id=actor,
                    entity_type="binance_operation",
                    entity_id=operation_id,
                    payload={**params, "status": "REFUSED", "error": error, "code": code},
                    result="error",
                ),
            )
            await self._session.commit()
        except SQLAlchemyError:
            _log.error("binance_refusal_audit_failed", action=action, op_id=str(operation_id))
            with suppress(SQLAlchemyError):
                await self._session.rollback()

    # ---------- guard registry ----------
    async def _register(
        self, operation_id: UUID, op_type: str, params: dict[str, Any], actor: int
    ) -> BinanceOperation:
        op = BinanceOperation(
            id=operation_id,
            op_type=op_type,
            params=params,
            status="CREATED",
            actor_id=str(actor),
        )
        self._session.add(op)
        try:
            await self._session.flush()
        except IntegrityError as exc:
            # PK collision = repeated submit: NO second API call, ever.
            await self._session.rollback()
            await self._audit_refusal(
                action=f"binance_{op_type}",
                actor=actor,
                params=params,
                error="Operation already submitted",
                code="duplicate_operation",
                operation_id=operation_id,
            )
            raise DomainError("Operation already submitted", code="duplicate_operation") from exc
        await self._session.commit()  # durable guard BEFORE the API call
        return op

    async def _finish(
        self,
        op: BinanceOperation,
        *,
        action: str,
        actor: int,
        status: str,
        result: dict[str, Any],
        external_id: str | None,
        audit_result: str,
        expect_status: str | None = None,
        expect_updated_at: datetime | None = None,
    ) -> None:
        row = await self._session.get(BinanceOperation, op.id)
        if row is None:
            row = op
        if expect_status is not None:
            # C3-2 fencing: the final write lands ONLY if the row still holds
            # our claim status AND our claim generation (updated_at captured
            # at claim time); a revived stale worker must not overwrite the
            # state a newer claim wrote. The audit still records the attempt.
            fence = [
                BinanceOperation.id == op.id,
                BinanceOperation.status == expect_status,
            ]
            if expect_updated_at is not None:
                fence.append(BinanceOperation.updated_at == expect_updated_at)
            fenced: Any = await self._session.execute(
                update(BinanceOperation)
                .where(*fence)
                .values(
                    status=status,
                    result=result,
                    external_id=external_id,
                    updated_at=func.now(),
                )
            )
            if fenced.rowcount == 0:
                _log.warning(
                    "binance_op_fence_noop",
                    action=action,
                    order_id=str(op.id),
                    expected=expect_status,
                    attempted=status,
                )
            await self._session.refresh(row)
        else:
            row.status = status
            row.result = result
            row.external_id = external_id
        if audit_result == "error":
            _log.warning(
                "binance_op_error",
                action=action,
                order_id=str(row.id),
                status=status,
                coin=(row.params or {}).get("coin"),
            )
        payload = {**row.params, "status": status, "order_id": str(row.id)}
        if external_id:
            payload["external_id"] = external_id
        await self._audit.record(
            self._session,
            AuditEvent(
                actor_type="user",
                action=action,
                actor_id=actor,
                entity_type="binance_operation",
                entity_id=row.id,
                payload=payload,
                result=audit_result,
            ),
        )
        await self._session.commit()

    # ---------- withdraw ----------
    async def withdraw(
        self,
        *,
        operation_id: UUID,
        coin: str,
        network: str,
        address: str,
        amount: Decimal,
        actor: int,
        provider: Any,
    ) -> BinanceOperation:
        params: dict[str, Any] = {
            "coin": coin,
            "network": network,
            "address": address,
            "amount": str(amount),
        }
        existing = await self._session.get(BinanceOperation, operation_id)
        if existing is not None:
            return await self._retry_withdraw(
                existing, params=params, actor=actor, provider=provider
            )
        try:
            allowed = await self._session.scalar(
                select(WithdrawAddress).where(
                    WithdrawAddress.coin == coin,
                    WithdrawAddress.network == network,
                    WithdrawAddress.address == address,
                )
            )
            if allowed is None:
                raise DomainError("Address is not in the allowlist", code="address_not_allowed")
            if coin in MEMO_REQUIRED_COINS and not allowed.address_tag:
                raise ValidationError(
                    "addressTag/memo is required for this coin", code="memo_required"
                )
            if not amount.is_finite() or amount <= 0:
                raise ValidationError("Invalid amount", code="invalid_amount")
            try:
                amount = quantize_amount(coin, amount)
            except InvalidOperation as exc:
                raise ValidationError("Invalid amount", code="invalid_amount") from exc
            params["amount"] = format(amount, "f")
            minimum = await provider.withdraw_min(coin, network)
            if amount < minimum:
                raise ValidationError("Amount below network minimum", code="below_minimum")
            # Server-side guard (cross-worker / RESET_STACK safe): a NEW id for
            # the same target is allowed only after every ERROR/RETRYING withdraw
            # of that target is reconciled against Binance history.
            pending = (
                await self._session.scalars(
                    select(BinanceOperation).where(
                        BinanceOperation.op_type == "withdraw",
                        BinanceOperation.status.in_(("CREATED", "ERROR", "RETRYING")),
                        # C3-7: target filter in SQL (expression partial index
                        # ix_binance_operations_withdraw_guard), not in Python.
                        BinanceOperation.params["coin"].astext == coin,
                        BinanceOperation.params["network"].astext == network,
                        BinanceOperation.params["address"].astext == address,
                    )
                )
            ).all()
            lease_cutoff = func.now() - _LEASE_INTERVAL
            for prev in pending:
                p = prev.params or {}
                # C3-7/I1/I2: skip repeat history calls ONLY for a marker
                # whose maturity was frozen TRUE at the empty reconciliation;
                # an immature (or legacy flag-less) marker is re-reconciled.
                if (
                    prev.status == "ERROR"
                    and p.get("reconciled_empty")
                    and p.get("reconciled_empty_mature") is True
                ):
                    continue
                # C3-1: a fresh in-flight attempt (CREATED before/during apply,
                # or another worker's active RETRYING claim) blocks a NEW id
                # unconditionally: empty history is NOT proof of non-delivery
                # while the apply may still be running (different withdrawOrderId
                # would mean a second real payout).
                if prev.status in ("CREATED", "RETRYING"):
                    fresh = await self._session.scalar(
                        select(BinanceOperation.id).where(
                            BinanceOperation.id == prev.id,
                            BinanceOperation.updated_at >= lease_cutoff,
                        )
                    )
                    if fresh is not None:
                        raise DomainError(
                            "A withdraw of this target is in flight", code="in_progress"
                        )
                try:
                    records = await provider.withdraw_history(str(prev.id))
                except ProviderError as exc:
                    # W6 п.11: structured event for the Loki alert (raise unchanged).
                    _log.warning(
                        "binance_op_unreconciled",
                        order_id=str(prev.id),
                        coin=coin,
                        network=network,
                        address=address,
                    )
                    raise DomainError(
                        "Previous withdraw is not reconciled (history unavailable)",
                        code="unreconciled",
                    ) from exc
                if records:
                    prev_status = _history_status(records[0])
                    await self._finish(
                        prev,
                        action="binance_withdraw",
                        actor=actor,
                        status=prev_status,
                        result=records[0],
                        external_id=str(records[0].get("id") or "") or None,
                        audit_result=_audit_result_for(prev_status),
                    )
                    raise DomainError(
                        "Previous withdraw found on Binance; new submit blocked",
                        code="reconciled",
                    )
                # Empty history is safe only for ERROR / stale CREATED. A stale
                # RETRYING claim is retired to ERROR (fenced) so a later same-id
                # retry re-claims cleanly; the new id may then proceed.
                if prev.status == "RETRYING":
                    retired: Any = await self._session.execute(
                        update(BinanceOperation)
                        .where(
                            BinanceOperation.id == prev.id,
                            BinanceOperation.status == "RETRYING",
                            BinanceOperation.updated_at < lease_cutoff,
                        )
                        .values(
                            status="ERROR",
                            updated_at=func.now(),
                            params=BinanceOperation.params.op("||")(_empty_marker_expr()),
                        )
                    )
                    if retired.rowcount == 0:
                        # S3: a parallel re-claim refreshed the lease during
                        # the history call - the target is in flight again.
                        raise DomainError(
                            "A withdraw of this target is in flight", code="in_progress"
                        )
                    await self._session.commit()
                elif prev.status == "ERROR":
                    # C3-7 cache marker, FENCED (R2): SQL-side jsonb concat,
                    # never a blind ORM read-modify-write. Core UPDATE DOES
                    # apply the column onupdate - pin updated_at explicitly so
                    # the marker never bumps the lease/age of the row (I2).
                    marked: Any = await self._session.execute(
                        update(BinanceOperation)
                        .where(
                            BinanceOperation.id == prev.id,
                            BinanceOperation.status == "ERROR",
                        )
                        .values(
                            params=BinanceOperation.params.op("||")(_empty_marker_expr()),
                            updated_at=BinanceOperation.updated_at,
                        )
                    )
                    if marked.rowcount == 0:
                        raise DomainError(
                            "A withdraw of this target is in flight", code="in_progress"
                        )
                    await self._session.commit()
        except (DomainError, ProviderError) as exc:
            await self._audit_refusal(
                action="binance_withdraw",
                actor=actor,
                params=params,
                error=str(exc),
                code=getattr(exc, "code", None),
                operation_id=operation_id,
            )
            raise
        params["address_tag"] = allowed.address_tag
        op = await self._register(operation_id, "withdraw", params, actor)
        return await self._submit_withdraw(op, params=params, actor=actor, provider=provider)

    async def _submit_withdraw(
        self,
        op: BinanceOperation,
        *,
        params: dict[str, Any],
        actor: int,
        provider: Any,
        expect_status: str | None = None,
        expect_updated_at: datetime | None = None,
    ) -> BinanceOperation:
        try:
            result = await provider.withdraw_apply(
                coin=params["coin"],
                network=params["network"],
                address=params["address"],
                amount=Decimal(params["amount"]),
                withdraw_order_id=str(op.id),
                address_tag=params.get("address_tag"),
            )
        except ProviderError as exc:
            await self._finish(
                op,
                action="binance_withdraw",
                actor=actor,
                status="ERROR",
                result={"error": str(exc)},
                external_id=None,
                audit_result="error",
                expect_status=expect_status,
                expect_updated_at=expect_updated_at,
            )
            raise
        await self._finish(
            op,
            action="binance_withdraw",
            actor=actor,
            status="SUBMITTED",
            result=result,
            external_id=str(result["id"]),
            audit_result="success",
            expect_status=expect_status,
            expect_updated_at=expect_updated_at,
        )
        return op

    async def _retry_withdraw(
        self, existing: BinanceOperation, *, params: dict[str, Any], actor: int, provider: Any
    ) -> BinanceOperation:
        """Retry of an ERROR withdraw reuses the SAME withdrawOrderId.

        Exclusive cross-worker claim: ERROR -> RETRYING (RETRYING is OUTSIDE the
        claim predicate, so a parallel retry gets rowcount=0). A RETRYING claim
        stale beyond RETRY_CLAIM_STALE_SECONDS (worker crash) may be re-claimed.
        Before any re-apply we reconcile via withdraw/history and re-validate
        the stored params against the CURRENT allowlist/memo/minimum.
        """
        op_id = existing.id
        stored = dict(existing.params or {})
        if existing.status not in ("ERROR", "RETRYING"):
            await self._audit_refusal(
                action="binance_withdraw",
                actor=actor,
                params=stored or params,
                error="Operation already submitted",
                code="duplicate_operation",
                operation_id=op_id,
            )
            raise DomainError("Operation already submitted", code="duplicate_operation")
        claimed: Any = await self._session.execute(
            update(BinanceOperation)
            .where(
                BinanceOperation.id == op_id,
                or_(
                    BinanceOperation.status == "ERROR",
                    and_(
                        BinanceOperation.status == "RETRYING",
                        BinanceOperation.updated_at < func.now() - _LEASE_INTERVAL,
                    ),
                ),
            )
            # Core UPDATE applies the column onupdate - set updated_at
            # explicitly. C3-7: a re-claim may re-apply -> drop BOTH marker
            # keys (empty flag + frozen maturity).
            .values(
                status="RETRYING",
                updated_at=func.now(),
                params=BinanceOperation.params.op("-")(text("'reconciled_empty'")).op("-")(
                    text("'reconciled_empty_mature'")
                ),
            )
            # R1: capture OUR claim generation - every fenced terminal write
            # below must match this exact updated_at, not just the status.
            .returning(BinanceOperation.updated_at)
        )
        claim_ts = claimed.scalar_one_or_none()
        await self._session.commit()
        if claim_ts is None:
            await self._audit_refusal(
                action="binance_withdraw",
                actor=actor,
                params=stored or params,
                error="Operation already submitted",
                code="duplicate_operation",
                operation_id=op_id,
            )
            raise DomainError("Operation already submitted", code="duplicate_operation")
        row = await self._session.get(BinanceOperation, op_id)
        if row is None:
            raise DomainError("Operation not found", code="not_found")
        try:
            records = await provider.withdraw_history(str(op_id))
        except ProviderError as exc:
            await self._finish(
                row,
                action="binance_withdraw",
                actor=actor,
                status="ERROR",
                result={"error": str(exc)},
                external_id=None,
                audit_result="error",
                expect_status="RETRYING",
                expect_updated_at=claim_ts,
            )
            raise
        if records:
            status = _history_status(records[0])
            await self._finish(
                row,
                action="binance_withdraw",
                actor=actor,
                status=status,
                result=records[0],
                external_id=str(records[0].get("id") or "") or None,
                audit_result=_audit_result_for(status),
                expect_status="RETRYING",
                expect_updated_at=claim_ts,
            )
            raise DomainError(
                "Operation found on Binance; status refreshed, resubmit blocked",
                code="reconciled",
            )
        # history empty -> re-validate stored params BEFORE the re-apply
        submit_params = stored or params
        try:
            coin = str(submit_params.get("coin", ""))
            network = str(submit_params.get("network", ""))
            address = str(submit_params.get("address", ""))
            allowed = await self._session.scalar(
                select(WithdrawAddress).where(
                    WithdrawAddress.coin == coin,
                    WithdrawAddress.network == network,
                    WithdrawAddress.address == address,
                )
            )
            if allowed is None:
                raise DomainError("Address is not in the allowlist", code="address_not_allowed")
            if coin in MEMO_REQUIRED_COINS and not submit_params.get("address_tag"):
                raise ValidationError(
                    "addressTag/memo is required for this coin", code="memo_required"
                )
            if submit_params.get("address_tag") != allowed.address_tag:
                raise DomainError(
                    "Allowlist addressTag changed since the operation",
                    code="address_tag_changed",
                )
            try:
                amount = Decimal(str(submit_params.get("amount", "0")))
            except InvalidOperation as exc:
                raise ValidationError("Invalid amount", code="invalid_amount") from exc
            minimum = await provider.withdraw_min(coin, network)
            if amount < minimum:
                raise ValidationError("Amount below network minimum", code="below_minimum")
        except (DomainError, ProviderError) as exc:
            # Release the claim FENCED (C3-2): a later retry stays possible,
            # but a stale worker never overwrites a newer claim's state.
            released: Any = await self._session.execute(
                update(BinanceOperation)
                .where(
                    BinanceOperation.id == op_id,
                    BinanceOperation.status == "RETRYING",
                    BinanceOperation.updated_at == claim_ts,
                )
                .values(status="ERROR", result={"error": str(exc)}, updated_at=func.now())
            )
            if released.rowcount == 0:
                _log.warning(
                    "binance_op_fence_noop",
                    action="binance_withdraw",
                    order_id=str(op_id),
                    expected="RETRYING",
                    attempted="ERROR",
                )
            await self._session.commit()
            await self._audit_refusal(
                action="binance_withdraw",
                actor=actor,
                params=submit_params,
                error=str(exc),
                code=getattr(exc, "code", None),
                operation_id=op_id,
            )
            raise
        return await self._submit_withdraw(
            row,
            params=submit_params,
            actor=actor,
            provider=provider,
            expect_status="RETRYING",
            expect_updated_at=claim_ts,
        )

    async def refresh_withdraw_status(
        self, operation_id: UUID, *, actor: int, provider: Any
    ) -> str:
        op = await self._session.get(BinanceOperation, operation_id)
        if op is None or op.op_type != "withdraw":
            raise DomainError("Operation not found", code="not_found")
        records = await provider.withdraw_history(str(operation_id))
        if not records:
            return op.status
        status = _history_status(records[0])
        await self._finish(
            op,
            action="binance_withdraw",
            actor=actor,
            status=status,
            result=records[0],
            external_id=op.external_id,
            audit_result=_audit_result_for(status),
        )
        return status

    # ---------- redeem ----------
    async def redeem(
        self,
        *,
        operation_id: UUID,
        product_id: str,
        asset: str,
        amount: Decimal | None,
        redeem_all: bool,
        actor: int,
        provider: Any,
    ) -> BinanceOperation:
        params = {
            "coin": asset,
            "product_id": product_id,
            "amount": str(amount) if amount is not None else None,
            "redeem_all": redeem_all,
        }
        op = await self._register(operation_id, "redeem", params, actor)
        try:
            result = await provider.redeem_flexible(
                product_id, amount=amount, redeem_all=redeem_all
            )
        except ProviderError as exc:
            await self._finish(
                op,
                action="binance_redeem",
                actor=actor,
                status="ERROR",
                result={"error": str(exc)},
                external_id=None,
                audit_result="error",
            )
            raise
        await self._finish(
            op,
            action="binance_redeem",
            actor=actor,
            status="SUBMITTED",
            result=result,
            external_id=str(result["redeemId"]),
            audit_result="success",
        )
        return op

    # ---------- convert ----------
    async def convert(
        self,
        *,
        operation_id: UUID,
        from_asset: str,
        to_asset: str,
        amount: Decimal,
        actor: int,
        provider: Any,
    ) -> BinanceOperation:
        params = {"coin": from_asset, "to_asset": to_asset, "amount": str(amount)}
        try:
            if to_asset not in ("USDT", "USDC"):
                raise ValidationError("to_asset must be USDT or USDC", code="invalid_asset")
            if not amount.is_finite() or amount <= 0:
                raise ValidationError("Invalid amount", code="invalid_amount")
        except DomainError as exc:
            await self._audit_refusal(
                action="binance_convert",
                actor=actor,
                params=params,
                error=str(exc),
                code=getattr(exc, "code", None),
                operation_id=operation_id,
            )
            raise
        op = await self._register(operation_id, "convert", params, actor)
        try:
            quote = await provider.convert_quote(from_asset, to_asset, amount)
            result = await provider.convert_accept(str(quote["quoteId"]))
        except ProviderError as exc:
            await self._finish(
                op,
                action="binance_convert",
                actor=actor,
                status="ERROR",
                result={"error": str(exc)},
                external_id=None,
                audit_result="error",
            )
            raise
        await self._finish(
            op,
            action="binance_convert",
            actor=actor,
            status="COMPLETED",
            result=result,
            external_id=str(result["orderId"]),
            audit_result="success",
        )
        return op

    # ---------- readonly overview ----------
    async def balances(self, provider: Any) -> dict[str, Any]:
        return {"spot": await provider.spot_balances(), "earn": await provider.earn_positions()}
