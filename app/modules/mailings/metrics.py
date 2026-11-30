"""Prometheus counters of the mailings consumer (R3-a), exported by ``bot_worker``."""

from __future__ import annotations

from typing import Final

from prometheus_client import Counter
from prometheus_client.registry import CollectorRegistry

__all__ = ["MAILING_RESULTS", "SEND_ERROR_REASONS", "MailingsMetrics"]

MAILING_RESULTS: Final = ("COMPLETED", "FAILED")
SEND_ERROR_REASONS: Final = (
    "blocked",
    "forbidden_other",
    "bad_request",
    "retry_after_exhausted",
    "invalid_token",
    "transient",
)


class MailingsMetrics:
    """``mailings_total{result}`` and ``mailing_send_errors_total{reason}``.

    Every known label value is pre-initialised to 0 so alerts see a stable series.
    """

    def __init__(self, registry: CollectorRegistry) -> None:
        self.mailings_total = Counter(
            "mailings_total",
            "Mailings by terminal result",
            ["result"],
            registry=registry,
        )
        self.send_errors_total = Counter(
            "mailing_send_errors_total",
            "Mailing delivery send errors by reason",
            ["reason"],
            registry=registry,
        )
        for result in MAILING_RESULTS:
            self.mailings_total.labels(result=result)
        for reason in SEND_ERROR_REASONS:
            self.send_errors_total.labels(reason=reason)

    def finished(self, result: str) -> None:
        self.mailings_total.labels(result=result).inc()

    def send_error(self, reason: str) -> None:
        self.send_errors_total.labels(reason=reason).inc()
