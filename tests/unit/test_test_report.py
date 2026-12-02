"""Milestone parameterization of ops/scripts/test_report.py (task-18 P1).

The script is run as a subprocess with an empty reports dir: suites are absent, so the
exit code must be 1 (report is written anyway) - the same aggregation behavior as before.
Only the header / default output file name depend on MILESTONE.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from tests.traceability import PROMTOOL_REQS

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops" / "scripts" / "test_report.py"


def _run(tmp_path: Path, *extra: str, env: dict[str, str] | None = None) -> tuple[int, str]:
    out = tmp_path / "report.md"
    proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            sys.executable,
            str(SCRIPT),
            "--reports",
            str(tmp_path / "reports"),
            "--output",
            str(out),
            *extra,
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=env,
    )
    assert out.is_file(), proc.stdout[-2000:] + proc.stderr[-2000:]
    return proc.returncode, out.read_text("utf-8")


def test_default_is_milestone_i(tmp_path: Path) -> None:
    rc, text = _run(tmp_path, env={k: v for k, v in os.environ.items() if k != "MILESTONE"})
    assert rc == 1  # suites absent -> report written, exit non-zero
    assert text.startswith("# Веха I — отчёт о проверке автотестами")
    assert "milestone-I-tests.md" in text
    assert "❌ не выполнялся" in text


def test_milestone_argument(tmp_path: Path) -> None:
    rc, text = _run(tmp_path, "--milestone", "II")
    assert rc == 1
    assert text.startswith("# Веха II — отчёт о проверке автотестами")
    assert "milestone-II-tests.md" in text
    assert "суженная рамка вехи II" in text


def test_milestone_env_variable(tmp_path: Path) -> None:
    rc, text = _run(tmp_path, env={**os.environ, "MILESTONE": "II"})
    assert rc == 1
    assert text.startswith("# Веха II — отчёт о проверке автотестами")


def test_argument_overrides_env(tmp_path: Path) -> None:
    rc, text = _run(tmp_path, "--milestone", "I", env={**os.environ, "MILESTONE": "II"})
    assert rc == 1
    assert text.startswith("# Веха I — отчёт о проверке автотестами")


def test_promtool_attributed_to_all_promtool_reqs(tmp_path: Path) -> None:
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "promtool.rc").write_text("0\n", "utf-8")
    (reports / "promtool.txt").write_text("SUCCESS: 25 rules found\n", "utf-8")
    rc, text = _run(tmp_path)
    assert rc == 1  # suites absent, promtool alone does not make the report OK
    nodeid = "promtool test rules ops/observability/prometheus/tests/rules_test.yml"
    assert text.count(nodeid) == len(PROMTOOL_REQS)
