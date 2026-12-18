"""W6 п.11: structure/literals of the app-event Loki ruler rules (no Loki needed).

Parses the YAML rule files, checks groups/rules structure, mandatory severity and
annotations, and that every event literal used in expr is a REAL structlog event
name found in the application source (the list below is the source of truth).
Thresholds/windows match the approved W6 spec. PROMTOOL_REQS is untouched (Loki
rules are not fed to promtool).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

pytestmark = pytest.mark.req("R8")

ROOT = Path(__file__).resolve().parents[2]
RULES = ROOT / "ops/observability/loki/rules"

#: event literal -> application source file that logs it (proves the name is real).
EVENT_SOURCES: dict[str, str] = {
    "binance_op_error": "app/modules/billing/binance_ops.py",
    "binance_op_unreconciled": "app/modules/billing/binance_ops.py",
    "invoice_poll_rejected_failed": "app/modules/billing/tasks.py",
    "invoice_poll_payment_failed": "app/modules/billing/tasks.py",
    "userbot_report_failed": "app/modules/userbot/worker.py",
    "userbot_send_code_failed": "app/modules/userbot/presentation/tg_master/userbot.py",
    "userbot_sign_in_failed": "app/modules/userbot/presentation/tg_master/userbot.py",
    "userbot_2fa_failed": "app/modules/userbot/presentation/tg_master/userbot.py",
}

NEW_FILES = ("binance-ops.yml", "userbot.yml", "invoice-poll.yml")

#: alert -> stream selector service (W6-fix F3: asserted for ALL six new alerts).
ALERT_SERVICE: dict[str, str] = {
    "BinanceOpError": "master_bot",
    "BinanceOpUnreconciled": "master_bot",
    "InvoicePollRejectedFailed": "bot_worker",
    "UserbotReportFailed": "bot_worker",
    "InvoicePollPaymentFailed": "bot_worker",
    "UserbotLoginFailures": "master_bot",
}

#: alert -> (severity, window, threshold suffix, required event literals)
EXPECTED: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "BinanceOpError": ("critical", "[15m]", "> 0", ("binance_op_error",)),
    "BinanceOpUnreconciled": ("critical", "[15m]", "> 0", ("binance_op_unreconciled",)),
    "InvoicePollRejectedFailed": ("critical", "[15m]", "> 0", ("invoice_poll_rejected_failed",)),
    "UserbotReportFailed": ("critical", "[15m]", "> 0", ("userbot_report_failed",)),
    "InvoicePollPaymentFailed": ("warning", "[15m]", "> 3", ("invoice_poll_payment_failed",)),
    "UserbotLoginFailures": (
        "warning",
        "[15m]",
        "> 5",
        ("userbot_send_code_failed", "userbot_sign_in_failed", "userbot_2fa_failed"),
    ),
}


def _rules(name: str) -> list[dict[str, Any]]:
    data = yaml.safe_load((RULES / name).read_text(encoding="utf-8"))
    groups = data["groups"]
    assert isinstance(groups, list) and groups
    rules: list[dict[str, Any]] = []
    for group in groups:
        assert group["name"]
        rules.extend(group["rules"])
    return rules


def _all_new_rules() -> dict[str, dict[str, Any]]:
    return {rule["alert"]: rule for name in NEW_FILES for rule in _rules(name)}


def test_structure_severity_annotations() -> None:
    for name in NEW_FILES:
        for rule in _rules(name):
            assert rule["alert"] and rule["expr"]
            assert rule["labels"]["severity"] in {"critical", "warning"}
            annotations = rule["annotations"]
            assert annotations["summary"] and annotations["description"]
            assert "docs/ops/observability.md" in annotations["description"]


def test_event_literals_are_real_structlog_names() -> None:
    # W6-fix F3: match the structured-log CALL (any level), not a bare substring
    # (a comment mentioning the event must not pass).
    for event, rel in EVENT_SOURCES.items():
        source = (ROOT / rel).read_text(encoding="utf-8")
        assert re.search(rf'_log\.\w+\(\s*"{re.escape(event)}"', source), event
    rules = _all_new_rules()
    for alert, (_sev, _win, _thr, events) in EXPECTED.items():
        expr = rules[alert]["expr"]
        for event in events:
            assert event in expr, (alert, event)


def test_thresholds_windows_and_selectors() -> None:
    rules = _all_new_rules()
    assert set(rules) == set(EXPECTED)
    for alert, (severity, window, threshold, _events) in EXPECTED.items():
        expr = " ".join(rules[alert]["expr"].split())
        assert rules[alert]["labels"]["severity"] == severity
        assert window in expr
        assert expr.endswith(threshold), expr
    # service selectors asserted for ALL six new alerts (W6-fix F3)
    for alert, service in ALERT_SERVICE.items():
        expr = " ".join(rules[alert]["expr"].split())
        assert f'{{service="{service}"}}' in expr, alert
    # flood waits are deliberately NOT counted by the login-failures alert
    assert "userbot_send_code_flood" not in rules["UserbotLoginFailures"]["expr"]
    # provider_rejected is not alerted separately (streak escalation covers it)
    assert "invoice_poll_provider_rejected" not in {a for a in rules}


def test_existing_loki_rules_present() -> None:
    existing = {
        rule["alert"]
        for name in ("docker-events.yml", "orders-redelivery.yml")
        for rule in _rules(name)
    }
    assert {
        "ContainerOomKilled",
        "ContainerExit137",
        "ContainerRestartLoop",
        "OrderRedeliveryAttemptsExhausted",
        "OrderRedeliveryPermanentFilesFailed",
    } <= existing


def test_permanent_files_failed_rule_structure() -> None:
    """task-06 (F28 C, review TP-3): mirrors the exhausted rule - warning, 15m, >0."""
    rules = {rule["alert"]: rule for rule in _rules("orders-redelivery.yml")}
    assert set(rules) == {"OrderRedeliveryAttemptsExhausted", "OrderRedeliveryPermanentFilesFailed"}
    rule = rules["OrderRedeliveryPermanentFilesFailed"]
    expr = " ".join(rule["expr"].split())
    assert rule["labels"]["severity"] == "warning"
    assert "[15m]" in expr and expr.endswith("> 0")
    assert '{service="bot_worker"}' in expr
    assert "order_redelivery_permanent_files_failed" in expr
    annotations = rule["annotations"]
    assert annotations["summary"]
    assert "docs/ops/orders-redelivery.md" in annotations["description"]
    # the event literal is a REAL structlog call (any level)
    source = (ROOT / "app/modules/orders/tasks.py").read_text(encoding="utf-8")
    assert re.search(r'_log\.\w+\(\s*"order_redelivery_permanent_files_failed"', source)
