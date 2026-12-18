"""BF2 P2 — project rule «every outcome of a button press = notice + popup» (static guard).

1. Notice writes (``set_notice`` / ``add_notice`` / a ``NOTICE_KEY`` assignment) live in
   ``common.py`` and in the functions a callback cannot reach: text inputs (the first parameter
   is ``message`` / ``value``), getters and their helpers. A function whose first parameter is
   ``callback`` / ``event``, or one of the shared helpers that button handlers call, must use
   ``notice_and_alert`` / ``add_notice_and_alert`` / ``mutate`` (the popup goes with the notice).
2. ``callback.answer(text)`` is an outcome too: a modal alert (``show_alert=True``). The rare
   information-only toasts are allow-listed in :data:`INFO_TOASTS` (file, function).
3. F6/BF3 (owner's decision (a)): a REFUSAL on a TEXT input (the ``on_success`` / ``on_type``
   / ``on_text`` / ``on_error`` handlers of ``TextInput`` / ``MessageInput`` and the local
   functions they call) goes through ``notice_and_alert`` / ``add_notice_and_alert`` - the
   notice in the window plus ONE reply to the user's message (a modal alert exists for the
   callback buttons only). A bare ``set_notice`` / ``add_notice`` there is flagged; the
   exceptions are allow-listed in :data:`TEXT_INPUT_NOTICE_ALLOW` (file, function -> reason).
"""

import ast
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

APP = Path(__file__).resolve().parents[2] / "app"
COMMON = APP / "shared_kernel/presentation/tg_master/common.py"
SCOPED: tuple[Path, ...] = (
    *sorted(APP.glob("modules/*/presentation/tg_master/**/*.py")),
    *(
        p
        for p in sorted((APP / "shared_kernel/presentation/tg_master").rglob("*.py"))
        if p != COMMON
    ),
    *sorted((APP / "entrypoints/master_bot").rglob("*.py")),
)
NOTICE_WRITES = {"set_notice", "add_notice"}
#: ``common.NOTICE_KEY`` (kept in sync by ``test_notice_key_value_is_current``).
NOTICE_KEY_VALUE = "notice"
#: Helpers without a ``callback`` parameter that button handlers call (they must pop up too).
BUTTON_HELPERS = {
    "tenants.py": {"_with_tenant"},
    "staff.py": {"_target_or_back", "_revoke_role"},
    "roles.py": {"_role_or_back"},
    "proxies.py": {"_apply_edit"},
    "buttons.py": {"_apply_target"},
    "userbot.py": {"_mailing_action"},
}
#: ``callback.answer(text)`` that is information, not an outcome of the click (a toast is right).
INFO_TOASTS: set[tuple[str, str]] = {("menu.py", "_section_soon")}
#: Handlers that write the notice with ``set_notice`` and send THE popup themselves later
#: (``answer_alert``), so that a more important warning can win the single popup of the click
#: (mini-fix W1). The guard requires an ``answer_alert`` call inside the function.
NOTICE_THEN_ALERT: set[tuple[str, str]] = {("userbot.py", "on_revoke")}
#: Keywords of ``TextInput`` / ``MessageInput`` whose handlers answer the user's MESSAGE.
TEXT_INPUT_KEYS: frozenset[str] = frozenset({"on_success", "on_type", "on_text", "on_error"})
#: (file, function) -> reason: a notice write that stays without its popup in a text input path.
TEXT_INPUT_NOTICE_ALLOW: dict[tuple[str, str], str] = {}

Function = ast.FunctionDef | ast.AsyncFunctionDef


def _first_param(function: Function) -> str | None:
    args = function.args
    if args.posonlyargs:
        return args.posonlyargs[0].arg
    return args.args[0].arg if args.args else None


def _functions(tree: ast.AST) -> Iterator[Function]:
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _enclosing(functions: list[Function], line: int) -> Function | None:
    best: Function | None = None
    for function in functions:
        end = function.end_lineno or function.lineno
        if function.lineno <= line <= end:
            if best is None or function.lineno > best.lineno:
                best = function
    return best


def _button_scope(function: Function | None, path: Path) -> bool:
    if function is None:  # module level: a notice outside any function cannot answer a callback
        return False
    return _first_param(function) in {"callback", "event"} or function.name in BUTTON_HELPERS.get(
        path.name, set()
    )


def _is_notice_write(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in NOTICE_WRITES
    )


def _is_notice_key_assignment(node: ast.AST) -> bool:
    targets: list[ast.AST] = []
    if isinstance(node, ast.Assign):
        targets = list(node.targets)
    elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
        targets = [node.target]
    # The real pattern is ``manager.dialog_data[NOTICE_KEY] = ...``: the KEY is the subscript
    # slice (the container is ``manager.dialog_data``, not ``NOTICE_KEY``). W3: the key also
    # comes as a string literal (``["notice"]``) or as an attribute (``common.NOTICE_KEY``).
    return any(
        isinstance(target, ast.Subscript) and _is_notice_key(target.slice) for target in targets
    )


def _is_notice_key(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "NOTICE_KEY"
    if isinstance(node, ast.Attribute):
        return node.attr == "NOTICE_KEY"
    if isinstance(node, ast.Constant):
        return node.value == NOTICE_KEY_VALUE
    return False


def _is_callback_answer(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "answer"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in {"callback", "event"}
    )


def _has_text(node: ast.Call) -> bool:
    return bool(node.args) or any(keyword.arg == "text" for keyword in node.keywords)


def _is_modal_alert(node: ast.Call) -> bool:
    return any(
        keyword.arg == "show_alert"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is True
        for keyword in node.keywords
    )


def _sources() -> list[tuple[Path, str, ast.Module, list[Function]]]:
    sources = []
    for path in SCOPED:
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)
        sources.append((path, source, tree, list(_functions(tree))))
    return sources


def _notice_then_alert(path: Path, function: Function | None, name: str) -> bool:
    """``set_notice`` is allowed in an allow-listed handler that sends the popup itself later
    (``answer_alert``); ``add_notice`` there would still be a write without its popup."""
    if (
        function is None
        or (path.name, function.name) not in NOTICE_THEN_ALERT
        or name != "set_notice"
    ):
        return False
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "answer_alert"
        for node in ast.walk(function)
    )


def test_scoped_files_exist() -> None:
    assert len(SCOPED) > 20
    assert COMMON.exists()


def test_button_helpers_list_is_current() -> None:
    """A renamed helper would silently leave the guard: every listed name must exist."""
    missing = []
    for path, _source, _tree, functions in _sources():
        names = {function.name for function in functions}
        for helper in BUTTON_HELPERS.get(path.name, set()):
            if helper not in names:
                missing.append(f"{path.name}:{helper}")
    assert not missing, missing


def test_notice_writes_stay_outside_button_paths() -> None:
    offenders = []
    for path, _source, tree, functions in _sources():
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id not in NOTICE_WRITES:
                    continue
                function = _enclosing(functions, node.lineno)
                if _button_scope(function, path) and not _notice_then_alert(
                    path, function, node.func.id
                ):
                    offenders.append(
                        f"{path.name}:{node.lineno} {node.func.id}(...) in a button path"
                    )
            elif _is_notice_key_assignment(node):
                offenders.append(f"{path.name}:{getattr(node, 'lineno', 0)} NOTICE_KEY assignment")
    assert not offenders, "\n".join(offenders)


def test_callback_answers_with_text_are_modal_alerts() -> None:
    offenders = []
    for path, _source, tree, functions in _sources():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not _is_callback_answer(node):
                continue
            if not _has_text(node):
                continue  # ``callback.answer()`` only stops the loading spinner
            function = _enclosing(functions, node.lineno)
            if function is not None and (path.name, function.name) in INFO_TOASTS:
                continue
            if not _is_modal_alert(node):
                offenders.append(f"{path.name}:{node.lineno} callback.answer(text) without alert")
    assert not offenders, "\n".join(offenders)


def test_shared_helpers_answer_the_callback_of_the_manager() -> None:
    """The helpers must take the event from ``manager.event`` (a handler-level manager stub has
    none): nothing in the dialogs reads ``middleware_data["callback_query"]``."""
    users = []
    for path, source, _tree, _rest in _sources():
        if path == COMMON:
            continue
        if re.search(r"[\"']callback_query[\"']", source):
            users.append(path.name)
    assert not users, users


def _load(path: Path) -> Any:
    return ast.parse(path.read_text(encoding="utf-8"))


def test_notice_key_assignment_detector() -> None:
    """B1: the real pattern is ``manager.dialog_data[NOTICE_KEY] = ...`` (and ``+=``)."""

    def flagged(source: str) -> list[int]:
        return [
            lineno
            for node in ast.walk(ast.parse(source))
            if _is_notice_key_assignment(node)
            for lineno in [getattr(node, "lineno", 0)]
        ]

    assert flagged("manager.dialog_data[NOTICE_KEY] = 'x'") == [1]
    assert flagged("manager.dialog_data[NOTICE_KEY] += 'x'") == [1]
    assert flagged("manager.dialog_data[NOTICE_KEY]: str = 'x'") == [1]
    assert flagged("d[NOTICE_KEY] = f'{a}\\n{b}'") == [1]
    assert flagged("manager.dialog_data['other'] = 'x'") == []
    assert flagged("manager.dialog_data['notice'] = 'x'") == [1]  # W3: the literal key
    assert flagged("d['notice'] += 'x'") == [1]
    assert flagged("manager.dialog_data[common.NOTICE_KEY] = 'x'") == [1]  # W3: an attribute
    assert flagged("manager.dialog_data[other.NOTICE_KEY] = 'x'") == [1]
    assert flagged("manager.dialog_data[NOTICE_KEY_VALUE] = 'x'") == []  # not the constant

    assert flagged("NOTICE_KEY = 'x'\nd[OTHER] = 1\nmanager.dialog_data[key] = 'x'") == []


def test_info_toasts_list_is_current() -> None:
    """B10: every allow-listed (file, function) must exist, otherwise the list is stale."""
    names: dict[str, set[str]] = {}
    for path, _source, tree, _rest in _sources():
        names.setdefault(path.name, set()).update(f.name for f in _functions(tree))
    missing = [
        f"{fname}:{function}"
        for fname, function in INFO_TOASTS
        if function not in names.get(fname, set())
    ]
    assert not missing, missing


def test_notice_key_value_is_current() -> None:
    from app.shared_kernel.presentation.tg_master.common import NOTICE_KEY

    assert NOTICE_KEY == NOTICE_KEY_VALUE


# --- F6/BF3: text inputs -------------------------------------------------------------------


def _local_closure(functions: dict[str, Function], name: str, seen: set[str]) -> None:
    if name in seen or name not in functions:
        return
    seen.add(name)
    for node in ast.walk(functions[name]):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            _local_closure(functions, node.func.id, seen)


def _text_input_scope(tree: ast.AST, functions: dict[str, Function]) -> set[str]:
    """Handlers of the text inputs and the local functions they (transitively) call."""
    handlers = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
            continue
        if node.func.id not in {"TextInput", "MessageInput"}:
            continue
        if (
            node.func.id == "MessageInput" and node.args
        ):  # the positional ``MessageInput(handler, …)``
            first = node.args[0]
            if isinstance(first, ast.Name):
                handlers.add(first.id)
            elif isinstance(first, ast.Attribute):
                handlers.add(first.attr)
        for keyword in node.keywords:
            if keyword.arg in TEXT_INPUT_KEYS and isinstance(keyword.value, ast.Name):
                handlers.add(keyword.value.id)
    scope: set[str] = set()
    for handler in handlers:
        _local_closure(functions, handler, scope)
    return scope


def test_text_input_paths_pop_up_their_notices() -> None:
    """A ``set_notice`` / ``add_notice`` in a text input path is silent for the user (the notice
    renders above the title only): the helpers ``notice_and_alert`` / ``add_notice_and_alert``
    answer the message too."""
    offenders = []
    for path, _source, tree, functions in _sources():
        by_name = {function.name: function for function in functions}
        for name in sorted(_text_input_scope(tree, by_name)):
            for node in ast.walk(by_name[name]):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in NOTICE_WRITES
                    and (path.name, name) not in TEXT_INPUT_NOTICE_ALLOW
                ):
                    offenders.append(
                        f"{path.name}:{node.lineno} {node.func.id}(...) in text input path {name}"
                    )
    assert not offenders, "\n".join(offenders)


def test_text_input_allow_list_is_current() -> None:
    """Every allow-listed (file, function) exists and still writes a bare notice."""
    stale = []
    for path, _source, _tree, functions in _sources():
        by_name = {function.name: function for function in functions}
        for (fname, function), _reason in TEXT_INPUT_NOTICE_ALLOW.items():
            if fname != path.name:
                continue
            writes = (
                [
                    node
                    for node in ast.walk(by_name[function])
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id in NOTICE_WRITES
                ]
                if function in by_name
                else []
            )
            if not writes:
                stale.append(f"{fname}:{function}")
    assert not stale, stale


def test_text_input_scope_detector() -> None:
    source = (
        "async def on_x(message, widget, manager, value):\n"
        "    set_notice(manager, 'x')\n"
        "    await helper(manager)\n"
        "def _sync(manager):\n"
        "    set_notice(manager, 'y')\n"
        "async def helper(manager):\n"
        "    return _sync(manager)\n"
        "async def getter(manager, **kwargs):\n"
        "    return {}\n"
        "def build():\n"
        "    return [TextInput(id='a', on_success=on_x, on_error=on_e), getter]\n"
        "def build_media():\n"
        "    return MessageInput(on_media, content_types=['photo'])\n"
        "async def on_media(message, widget, manager):\n"
        "    return None\n"
    )
    tree = ast.parse(source)
    by_name = {f.name: f for f in _functions(tree)}
    assert _text_input_scope(tree, by_name) == {"on_x", "helper", "_sync", "on_media"}
