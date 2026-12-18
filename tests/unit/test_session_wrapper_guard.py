"""F15 (TP-5 / TP-W1) — static guard: ``*.begin()`` only around code that never commits.

Project rule (``docs/ops/topup-operations.md``, «Сессии в handler'ах»): a handler opens
``session_factory()`` *without* ``begin()`` when the service commits itself;
``session_factory.begin()`` is allowed only when the code inside the block never calls
``commit()``/``rollback()`` itself (reads, an upsert through a repository committing on
exit, direct ``execute()``). A ``*Service(...)`` construction inside such a block is the
F15 defect shape: the service's second ``commit()`` raises ``InvalidRequestError``
(``Can't operate on closed transaction inside context manager``).

The detector is shape-based (TP-W1):

* ``with`` / ``async with`` with any number of context items — every item is checked on
  its own (``with a, session_factory.begin() as s:`` is a site);
* ``.begin()`` on a name from :data:`FACTORY_NAMES` (``session_factory``, ``session``,
  ``maker``, ``sf``) or on an attribute carrying such a name (``self._session_factory``,
  ``x.sf``);
* ``*Service(`` as a plain name, as an attribute (``mod.TopupService(...)``) or through an
  aliased import (``from x import TopupService as TS`` → ``TS(...)``).

1. Every detected site must be listed in :data:`ALLOWED` as ``<path>::<function> -> number
   of sites`` (by function, not by line); a new site outside the allowlist fails the guard
   (precedent: ``assert_timestamp_mappers_eager`` and the window-matrix guard).
2. No ``*Service(`` call is allowed inside such a block.
"""

import ast
from collections import Counter
from collections.abc import Iterator, Mapping
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "app"

#: Names a session factory goes by: matched exactly, or as a ``_``-prefixed suffix of an
#: attribute (``self._session_factory``).
FACTORY_NAMES = frozenset({"session_factory", "session", "maker", "sf"})

#: ``(file, function) -> number of begin() sites``; every listed block never commits by
#: itself (reads, an upsert through a repository committing on exit, direct ``execute()``).
ALLOWED: dict[str, int] = {
    "app/entrypoints/cli/setup.py::run": 1,
    "app/modules/bot_manager/service.py::count_enabled_for_tenant": 1,
    "app/modules/logging/buffer.py::_write_db_chunk": 1,
    "app/modules/logging/export.py::_record_audit": 1,
    "app/modules/orders/tasks.py::_increment_attempt": 1,
    "app/modules/orders/tasks.py::deliver_order": 1,
    "app/modules/storefront/presentation/tg_client/catalog.py::_issue_token": 1,
    "app/modules/storefront/presentation/tg_client/catalog.py::topup_txid_prompt": 1,
    "app/modules/storefront/presentation/tg_client/catalog.py::topup_input_prompt": 1,
    "app/modules/storefront/presentation/tg_client/catalog.py::_do_topup": 1,
    "app/modules/storefront/presentation/tg_client/catalog.py::buy_confirm": 1,
    "app/modules/storefront/presentation/tg_client/catalog.py::topup_check": 1,
    "app/modules/storefront/presentation/tg_client/router.py::flow": 1,
    "app/modules/storefront/presentation/tg_client/router.py::choose_language": 1,
    "app/modules/storefront/presentation/tg_client/router.py::choose_timezone": 1,
    "app/modules/storefront/presentation/tg_client/router.py::choose_profile_language": 1,
}


def _carries_factory_name(name: str) -> bool:
    """``session_factory`` / ``session`` / ``maker`` / ``sf``, also as ``self._session_factory``."""
    return any(name == n or name.endswith("_" + n) for n in FACTORY_NAMES)


def _is_begin_call(expr: ast.AST) -> bool:
    """``<factory>.begin()`` on a known Name or on an attribute carrying a known name."""
    if not (isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute)):
        return False
    if expr.func.attr != "begin":
        return False
    base = expr.func.value
    if isinstance(base, ast.Name):
        return base.id in FACTORY_NAMES
    return isinstance(base, ast.Attribute) and _carries_factory_name(base.attr)


def _import_aliases(tree: ast.AST) -> dict[str, str]:
    """``from x import TopupService as TS`` → ``{"TS": "TopupService"}`` (any nesting level)."""
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name.endswith("Service"):
                    aliases[alias.asname or alias.name] = alias.name.rpartition(".")[2]
    return aliases


def _service_name(call: ast.Call, aliases: Mapping[str, str]) -> str | None:
    """``TopupService(...)`` / ``mod.TopupService(...)`` / aliased ``TS(...)`` → its name."""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id if func.id.endswith("Service") else aliases.get(func.id)
    if isinstance(func, ast.Attribute) and func.attr.endswith("Service"):
        return func.attr
    return None


def _services_inside(node: ast.With | ast.AsyncWith, aliases: Mapping[str, str]) -> list[str]:
    """``*Service`` names constructed in the block body (nested blocks included)."""
    names: set[str] = set()
    for statement in node.body:
        for call in ast.walk(statement):
            name = _service_name(call, aliases) if isinstance(call, ast.Call) else None
            if name is not None:
                names.add(name)
    return sorted(names)


def _owner_name(node: ast.AST, parents: Mapping[ast.AST, ast.AST]) -> str:
    owner: ast.AST = node
    while owner in parents and not isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
        owner = parents[owner]
    if isinstance(owner, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return owner.name
    return "<module>"


def scan(tree: ast.AST) -> list[tuple[str, int, list[str]]]:
    """``(function or ``<module>``, line of the ``begin()`` item, ``*Service`` names inside)."""
    aliases = _import_aliases(tree)
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    sites: list[tuple[str, int, list[str]]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.With, ast.AsyncWith)):
            continue
        begins = [item.context_expr for item in node.items if _is_begin_call(item.context_expr)]
        if not begins:
            continue
        owner = _owner_name(node, parents)
        services = _services_inside(node, aliases)
        sites.extend((owner, begin.lineno, services) for begin in begins)
    return sites


def _sites() -> Iterator[tuple[str, str, int, list[str]]]:
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rel = path.relative_to(APP.parent).as_posix()
        for function, lineno, services in scan(tree):
            yield rel, function, lineno, services


def test_begin_sites_match_the_allowlist() -> None:
    """A new ``*.begin()`` site must be reviewed and added here on purpose."""
    counter = Counter(f"{rel}::{function}" for rel, function, _lineno, _services in _sites())
    assert dict(counter) == ALLOWED, {
        "not in allowlist": dict(counter - Counter(ALLOWED)),
        "missing from code": dict(Counter(ALLOWED) - counter),
    }


def test_no_service_construction_inside_begin_blocks() -> None:
    """``*Service(`` inside a ``begin()`` block is the F15 defect shape."""
    offenders = [
        (rel, function, lineno, services)
        for rel, function, lineno, services in _sites()
        if services
    ]
    assert not offenders, offenders


def test_detector_matches_every_defect_shape() -> None:
    """Self-check: all TP-W1 shapes are detected; non-factory ``begin()`` blocks are not."""
    source = """
from app.modules.billing.topup import TopupService as TS
import app.modules.orders.service as orders_mod

async def handler(session_factory, sf, session, a, mod):
    async with session_factory.begin() as s:
        service = TopupService(s)
    async with session_factory() as s:
        other = PurchaseService(s)
    async with engine.begin() as conn:
        third = AdjustmentService(conn)
    with self._session_factory.begin() as s:
        fourth = BillingService(s)
    async with session.begin() as s:
        fifth = TS(s)
    async with sf.begin() as s:
        sixth = orders_mod.OrderService(s)
    async with a, session_factory.begin() as s:
        seventh = CatalogService(s)
    with suppress(Exception), maker.begin() as s:
        pass
    async with a, engine.connect() as conn:
        eighth = NotificationService(conn)
    async with bot.session.begin() as s:
        ninth = MailingsService(s)
"""
    lines = source.splitlines()
    sites = scan(ast.parse(source))
    assert [
        (function, lines[lineno - 1].strip(), services) for function, lineno, services in sites
    ] == [
        ("handler", "async with session_factory.begin() as s:", ["TopupService"]),
        ("handler", "with self._session_factory.begin() as s:", ["BillingService"]),
        ("handler", "async with session.begin() as s:", ["TopupService"]),
        ("handler", "async with sf.begin() as s:", ["OrderService"]),
        ("handler", "async with a, session_factory.begin() as s:", ["CatalogService"]),
        ("handler", "with suppress(Exception), maker.begin() as s:", []),
        ("handler", "async with bot.session.begin() as s:", ["MailingsService"]),
    ]
