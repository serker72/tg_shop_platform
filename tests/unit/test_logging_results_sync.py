"""BF2 fix-wave B8: the «Результат» filter offers exactly the ``result`` values the code writes
into the click log (``user_activity.result``)."""

import ast
from pathlib import Path

from app.modules.logging.results import RESULT_VALUES

APP = Path(__file__).resolve().parents[2] / "app"


def _is_audit_call(node: ast.Call) -> bool:
    """``...audit...(..., result="success")``: an audit record (``self._audit.record``,
    ``audit_event(...)``), not a click-log row."""
    func = node.func
    name = getattr(func, "attr", None) or getattr(func, "id", "") or ""
    owner = getattr(getattr(func, "value", None), "id", "") or ""
    return "audit" in (name + owner).lower() or "audit" in (getattr(func, "id", "") or "").lower()


def _click_log_result_literals() -> dict[str, str]:
    """``result`` string literals of the code: ``*_RESULT = "..."`` constants and literal
    ``result="..."`` keyword arguments (audit records are not click-log results)."""
    produced: dict[str, str] = {}
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                value = node.value
                if (
                    isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                    and any(isinstance(t, ast.Name) and t.id.endswith("_RESULT") for t in targets)
                ):
                    produced[value.value] = f"{path.relative_to(APP)}:{node.lineno}"
            elif isinstance(node, ast.Call) and not _is_audit_call(node):
                for keyword in node.keywords:
                    if (
                        keyword.arg == "result"
                        and isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, str)
                    ):
                        produced[keyword.value.value] = f"{path.relative_to(APP)}:{node.lineno}"
    return produced


def test_click_log_result_literals_match_the_filter_values() -> None:
    produced = _click_log_result_literals()
    missing = set(RESULT_VALUES) - set(produced)
    extra = set(produced) - set(RESULT_VALUES)
    assert not missing, f"filter values nobody writes: {sorted(missing)}"
    assert not extra, f"written results missing from RESULT_VALUES: {extra}"
