#!/usr/bin/env python3
"""Custom AST invariant checks for this service.

Each rule is an ``ast.NodeVisitor`` whose docstring states the invariant and
the incident that motivated it. The registry at the bottom maps
``RULE-ID -> (Checker, include globs, exclude globs, message)``.

    python scripts/lint_invariants.py                 # text: path:line:col RULE-ID message
    python scripts/lint_invariants.py --format json   # for scripts/lint_ratchet.py
    python scripts/lint_invariants.py app/routers     # restrict to paths

Exit status is 1 when any violation is found (0 with --exit-zero). In
``make verify`` this runs through the ratchet, so pre-existing debt recorded in
lint-baseline.json is tolerated and only *new* violations fail the build.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PATHS = ("app", "scripts")


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    col: int
    rule: str
    message: str

    def format_text(self) -> str:
        return f"{self.path}:{self.line}:{self.col} {self.rule} {self.message}"


class Checker(ast.NodeVisitor):
    """Base class. Subclasses call ``self.report(node, detail)``."""

    rule_id: str = ""
    message: str = ""

    def __init__(self, path: str):
        self.path = path
        self.violations: list[Violation] = []

    def report(self, node: ast.AST, detail: str = "") -> None:
        msg = f"{detail} {self.message}".strip() if detail else self.message
        self.violations.append(
            Violation(self.path, getattr(node, "lineno", 1), getattr(node, "col_offset", 0) + 1, self.rule_id, msg)
        )


def _call_name(call: ast.Call) -> str | None:
    """`foo(...)` -> 'foo', `a.b.foo(...)` -> 'foo'."""
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _walk_same_scope(node: ast.AST):
    """Yield descendants of a function body without entering nested function,
    lambda or class scopes (code there does not run on this frame)."""
    stack = list(ast.iter_child_nodes(node))
    while stack:
        child = stack.pop()
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
            continue
        yield child
        stack.extend(ast.iter_child_nodes(child))


# ---------------------------------------------------------------------------
# ASYNC-SYNC-DB
# ---------------------------------------------------------------------------

class AsyncSyncDbChecker(Checker):
    """An ``async def`` in a router must not call synchronous DB/session work or
    known-blocking service functions directly.

    Invariant: code inside ``async def`` runs on the event loop. A sync
    SQLAlchemy call or a blocking service call there stalls *every* request on
    the instance (Cloud Run containerConcurrency=80).

    Incident (Nov 2026): Shopify removed the products/update and orders/updated
    webhook subscriptions for a store after repeated failures to answer within
    5s. The async products/update handler called the blocking
    ``upsert_product`` -> synchronous Vertex embedding (no timeout) plus sync DB
    work, all on the event loop.

    Fix: make the handler a plain ``def`` (FastAPI runs it in its threadpool),
    or pass the callable to ``await asyncio.to_thread(fn, ...)`` /
    ``await run_in_threadpool(fn, ...)``. Passing the function (not calling it)
    is what this check recognises as safe.
    """

    SESSION_NAMES = frozenset({"db", "session", "db_session"})
    SESSION_METHODS = frozenset({
        "query", "commit", "execute", "flush", "refresh", "add", "add_all",
        "delete", "rollback", "merge", "scalar", "scalars", "get",
    })
    BLOCKING_FUNCTIONS = frozenset({
        "upsert_product", "sync_products", "sync_single_product",
        "generate_embedding", "generate_embeddings_batch",
        "upsert_order", "apply_scope_update", "delete_orders_for_merchant", "prune_orders",
    })

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        for child in _walk_same_scope(node):
            if not isinstance(child, ast.Call):
                continue
            func = child.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr in self.SESSION_METHODS
                and isinstance(func.value, ast.Name)
                and func.value.id in self.SESSION_NAMES
            ):
                self.report(child, f"sync `{func.value.id}.{func.attr}()` inside `async def {node.name}`.")
            elif _call_name(child) in self.BLOCKING_FUNCTIONS:
                self.report(child, f"blocking `{_call_name(child)}()` inside `async def {node.name}`.")
        self.generic_visit(node)  # nested async defs are checked in their own right


# ---------------------------------------------------------------------------
# API-VERSION-LITERAL
# ---------------------------------------------------------------------------

# A quarterly Shopify API version ("2026-10"), but not the year-month prefix of
# a full date ("2026-01-02T...").
API_VERSION_RE = re.compile(r"(?<![\d-])20\d\d-(01|04|07|10)(?![\d-])")


class ApiVersionLiteralChecker(Checker):
    """Shopify API version strings may only be written in ``app/config.py``.

    Invariant: one place decides which Admin API version every call uses, so a
    version bump is a one-line change that cannot miss a call site.

    Incident: 2025-10 was retired by Shopify (Oct 2026) while URLs and comments
    still hard-coded it in places; requests silently "fell forward" to the
    oldest supported version. Docstrings are exempt (they're prose).
    """

    def visit_Module(self, node: ast.Module) -> None:
        self._docstrings = set()
        for scope in ast.walk(node):
            if isinstance(scope, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                body = scope.body
                if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                    self._docstrings.add(id(body[0].value))
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and id(node) not in self._docstrings:
            m = API_VERSION_RE.search(node.value)
            if m:
                self.report(node, f"Shopify API version literal '{m.group(0)}'.")


# ---------------------------------------------------------------------------
# WEBHOOK-NON-2XX
# ---------------------------------------------------------------------------

_STATUS_NAME_RE = re.compile(r"HTTP_(\d{3})_")


def _status_code(call: ast.Call) -> int | None:
    expr = None
    if call.args:
        expr = call.args[0] if _call_name(call) == "HTTPException" else None
    for kw in call.keywords:
        if kw.arg == "status_code":
            expr = kw.value
    if isinstance(expr, ast.Constant) and isinstance(expr.value, int):
        return expr.value
    if isinstance(expr, ast.Attribute):  # status.HTTP_404_NOT_FOUND
        m = _STATUS_NAME_RE.match(expr.attr)
        if m:
            return int(m.group(1))
    return None


def _is_broad_except(handler: ast.ExceptHandler) -> bool:
    t = handler.type
    if t is None:
        return True
    names = t.elts if isinstance(t, ast.Tuple) else [t]
    return any(isinstance(n, ast.Name) and n.id in ("Exception", "BaseException") for n in names)


class WebhookNon2xxChecker(Checker):
    """Shopify delivery handlers must acknowledge with 2xx unless the request is
    unauthenticated (401) or the failure is genuinely transient infra (503).

    Invariant: Shopify needs a 2xx within 5s; non-2xx/timeouts are retried
    (8 times over 4h) and repeated failures get the subscription *removed*.
    "Unknown/inactive merchant" and data-level processing errors will never
    succeed on retry, so answering them with 404/500 only burns retries and
    risks removal. Log, return 200, and let reconciliation repair state.

    Incident (Nov 2026): products/update and orders/updated subscriptions
    removed. Unknown merchant raised 404, which the handler's broad
    ``except Exception`` then converted into a 500.

    Scope: functions in the webhooks router that take
    ``Depends(verify_shopify_webhook)`` plus module functions they call
    (transitively). Flags ``HTTPException``/``Response``/``JSONResponse`` with a
    status other than 401/503 (>= 400), and a broad ``except`` that raises an
    ``HTTPException``. HMAC failure (401) inside the dependency is allowed.
    """

    ALLOWED_ERROR_STATUSES = frozenset({401, 503})
    RESPONSE_CLASSES = frozenset({"HTTPException", "Response", "JSONResponse"})

    def visit_Module(self, node: ast.Module) -> None:
        funcs = {
            n.name: n for n in node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        targets = [name for name, fn in funcs.items() if self._is_delivery_handler(fn)]
        seen = set(targets)
        while targets:  # transitive closure over same-module calls
            fn = funcs[targets.pop()]
            for child in ast.walk(fn):
                if isinstance(child, ast.Call) and isinstance(child.func, ast.Name):
                    callee = child.func.id
                    if callee in funcs and callee not in seen:
                        seen.add(callee)
                        targets.append(callee)
        for name in sorted(seen, key=lambda n: funcs[n].lineno):
            self._check_function(funcs[name])

    @staticmethod
    def _is_delivery_handler(fn: ast.AST) -> bool:
        defaults = list(fn.args.defaults) + [d for d in fn.args.kw_defaults if d is not None]
        for d in defaults:
            if (
                isinstance(d, ast.Call)
                and _call_name(d) == "Depends"
                and d.args
                and isinstance(d.args[0], ast.Name)
                and d.args[0].id == "verify_shopify_webhook"
            ):
                return True
        return False

    def _check_function(self, fn: ast.AST) -> None:
        for child in ast.walk(fn):
            if isinstance(child, ast.Call) and _call_name(child) in self.RESPONSE_CLASSES:
                code = _status_code(child)
                if code is not None and code >= 400 and code not in self.ALLOWED_ERROR_STATUSES:
                    self.report(child, f"`{fn.name}` answers a Shopify delivery with HTTP {code}.")
            elif isinstance(child, ast.ExceptHandler) and _is_broad_except(child):
                for inner in ast.walk(child):
                    if (
                        isinstance(inner, ast.Raise)
                        and isinstance(inner.exc, ast.Call)
                        and _call_name(inner.exc) == "HTTPException"
                    ):
                        self.report(inner, f"`{fn.name}` turns any exception into an HTTP error.")


# ---------------------------------------------------------------------------
# TOKEN-VIA-GETTER
# ---------------------------------------------------------------------------

class TokenViaGetterChecker(Checker):
    """Shopify access tokens are read only through
    ``app.services.shopify_tokens.get_store_access_token(db, store)``.

    Invariant: there is exactly one read path for a store's Admin API token, so
    moving to expiring/refreshable offline tokens means changing one function,
    not hunting down every ``store.access_token`` read.

    Motivation: Shopify's expiring offline tokens (Dec 2026 compliance work).
    Writes (``store.access_token = None`` on uninstall/redact, the OAuth token
    exchange) are not reads and are allowed. Existing reads are ratchet debt to
    be removed in the token phase.
    """

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == "access_token" and isinstance(node.ctx, ast.Load):
            self.report(node, "direct `.access_token` read.")
        self.generic_visit(node)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

RULES: dict[str, tuple[type[Checker], tuple[str, ...], tuple[str, ...], str]] = {
    "ASYNC-SYNC-DB": (
        AsyncSyncDbChecker,
        ("app/routers/*.py",),
        (),
        "Make the handler a plain `def`, or wrap the call: `await asyncio.to_thread(fn, ...)` / "
        "`await run_in_threadpool(fn, ...)`.",
    ),
    "API-VERSION-LITERAL": (
        ApiVersionLiteralChecker,
        ("app/*.py", "scripts/*.py"),
        ("app/config.py",),
        "Use settings.SHOPIFY_API_VERSION; app/config.py is the only place a version may be written.",
    ),
    "WEBHOOK-NON-2XX": (
        WebhookNon2xxChecker,
        ("app/routers/webhooks.py",),
        (),
        "Log and return 200 (reconciliation is the backstop). Only 401 (bad HMAC) and 503 "
        "(transient infra, e.g. DB unreachable) may be non-2xx.",
    ),
    "TOKEN-VIA-GETTER": (
        TokenViaGetterChecker,
        ("app/*.py", "scripts/*.py"),
        ("app/services/shopify_tokens.py",),
        "Call app.services.shopify_tokens.get_store_access_token(db, store) instead.",
    ),
}


def _matches(path: str, include: tuple[str, ...], exclude: tuple[str, ...]) -> bool:
    # fnmatch's `*` also matches `/`, so "app/*.py" covers app/**.
    return any(fnmatch.fnmatch(path, g) for g in include) and not any(fnmatch.fnmatch(path, g) for g in exclude)


def check_source(source: str, path: str, rules: list[str] | None = None, *, respect_globs: bool = True) -> list[Violation]:
    """Run rules over one source string. Tests call this with respect_globs=False."""
    tree = ast.parse(source, filename=path)
    found: list[Violation] = []
    for rule_id, (checker_cls, include, exclude, message) in RULES.items():
        if rules and rule_id not in rules:
            continue
        if respect_globs and not _matches(path, include, exclude):
            continue
        checker = checker_cls(path)
        checker.rule_id, checker.message = rule_id, message
        checker.visit(tree)
        found.extend(checker.violations)
    return sorted(found, key=lambda v: (v.path, v.line, v.col, v.rule))


def iter_python_files(paths: list[str]):
    for p in paths:
        full = (REPO_ROOT / p) if not os.path.isabs(p) else Path(p)
        if full.is_file() and full.suffix == ".py":
            yield full
        elif full.is_dir():
            for f in sorted(full.rglob("*.py")):
                if ".venv" not in f.parts and "__pycache__" not in f.parts:
                    yield f


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", default=list(DEFAULT_PATHS))
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--rule", action="append", help="only run this rule (repeatable)")
    parser.add_argument("--exit-zero", action="store_true", help="always exit 0 (ratchet does the gating)")
    args = parser.parse_args(argv)

    violations: list[Violation] = []
    for f in iter_python_files(args.paths):
        rel = f.resolve().relative_to(REPO_ROOT).as_posix()
        violations.extend(check_source(f.read_text(encoding="utf-8"), rel, args.rule))

    if args.format == "json":
        json.dump([asdict(v) for v in violations], sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        for v in violations:
            print(v.format_text())
        if violations:
            print(f"\n{len(violations)} invariant violation(s).", file=sys.stderr)
    return 0 if (args.exit_zero or not violations) else 1


if __name__ == "__main__":
    sys.exit(main())
