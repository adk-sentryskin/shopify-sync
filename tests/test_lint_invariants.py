"""RuleTester-style tests for scripts/lint_invariants.py: every rule gets
snippets that must pass and snippets that must be flagged."""

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import lint_invariants as li  # noqa: E402


def run(rule, src, path="app/routers/x.py"):
    return li.check_source(textwrap.dedent(src), path, [rule], respect_globs=False)


CASES = {
    "ASYNC-SYNC-DB": {
        "valid": [
            # plain def: FastAPI runs it in the threadpool
            "def h(db):\n    db.query(X).first()\n    db.commit()\n",
            # callable passed to to_thread, not called on the loop
            "import asyncio\nasync def h(db, m, p):\n    await asyncio.to_thread(upsert_product, db, m, p)\n",
            "async def h(db):\n    await run_in_threadpool(sync_products, db, [])\n",
            # nested sync def / lambda runs wherever it is dispatched to
            "async def h(db):\n    def work():\n        return db.query(X).all()\n    return await run_in_threadpool(work)\n",
            "import asyncio\nasync def h(db):\n    await asyncio.to_thread(lambda: db.commit())\n",
            # other receivers named query/commit are not sessions
            "async def h(client):\n    await client.get('x')\n    params.get('q')\n",
        ],
        "invalid": [
            ("async def h(db):\n    return db.query(X).first()\n", 1),
            ("async def h(db):\n    db.add(x)\n    db.commit()\n", 2),
            ("async def h(db, m, p):\n    upsert_product(db, m, p)\n", 1),
            ("async def h(svc, t):\n    return svc.generate_embedding(t)\n", 1),
            ("async def outer(db):\n    async def inner():\n        db.commit()\n    await inner()\n", 1),
        ],
    },
    "API-VERSION-LITERAL": {
        "valid": [
            "url = f'https://{shop}/admin/api/{settings.SHOPIFY_API_VERSION}/products.json'\n",
            "created = '2026-01-02T00:00:00-05:00'\n",          # a date, not a version
            "def f():\n    '''Pinned to 2026-10 upstream.'''\n",  # docstrings are prose
            "x = '2026-02'\n",                                   # not a quarterly month
        ],
        "invalid": [
            ("url = 'https://s/admin/api/2025-10/products.json'\n", 1),
            ("url = f'https://{s}/admin/api/2026-07/shop.json'\n", 1),
            ("VERSION = '2024-01'\n", 1),
        ],
    },
    "WEBHOOK-NON-2XX": {
        "valid": [
            # ack unknown merchant with 200
            """
            @router.post('/t')
            async def h(webhook_data: dict = Depends(verify_shopify_webhook)):
                return {'status': 'ignored'}
            """,
            # 503 for transient infra is allowed; 401 is allowed
            """
            @router.post('/t')
            def h(webhook_data: dict = Depends(verify_shopify_webhook)):
                try:
                    work()
                except OperationalError:
                    raise HTTPException(status_code=503, detail='db down')
                raise HTTPException(401)
            """,
            # non-delivery admin endpoints may 404
            """
            @router.post('/register')
            async def h(merchant_id: str = Query(...)):
                raise HTTPException(status_code=404, detail='nope')
            """,
            # broad except that logs and acks
            """
            def h(webhook_data: dict = Depends(verify_shopify_webhook)):
                try:
                    work()
                except Exception:
                    log.exception('x')
                return {'status': 'error_logged'}
            """,
        ],
        "invalid": [
            ("""
            @router.post('/t')
            async def h(webhook_data: dict = Depends(verify_shopify_webhook)):
                raise HTTPException(status_code=404, detail='merchant not found')
            """, 1),
            # broad except converting to 500: two findings (the conversion and the 500)
            ("""
            def h(webhook_data: dict = Depends(verify_shopify_webhook)):
                try:
                    work()
                except Exception as e:
                    raise HTTPException(status_code=500, detail=str(e))
            """, 2),
            # helper reached from a delivery handler is checked too
            ("""
            async def _helper(data):
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)

            async def h(webhook_data: dict = Depends(verify_shopify_webhook)):
                return await _helper(webhook_data)
            """, 1),
            ("""
            def h(webhook_data: dict = Depends(verify_shopify_webhook)):
                return JSONResponse({'e': 1}, status_code=500)
            """, 1),
        ],
    },
    "TOKEN-VIA-GETTER": {
        "valid": [
            "token = get_store_access_token(db, store)\n",
            "store.access_token = None\n",                      # write (clearing) is allowed
            "token = token_data.get('access_token')\n",         # dict key, not attribute
        ],
        "invalid": [
            ("token = store.access_token\n", 1),
            ("if not merchant.access_token:\n    pass\n", 1),
            ("await f(merchant.shop_domain, merchant.access_token)\n", 1),
        ],
    },
}


def _params(kind):
    for rule, cases in CASES.items():
        for i, case in enumerate(cases[kind]):
            yield pytest.param(rule, case, id=f"{rule}-{kind}-{i}")


@pytest.mark.parametrize("rule, src", _params("valid"))
def test_valid_snippets_pass(rule, src):
    assert run(rule, src) == []


@pytest.mark.parametrize("rule, case", _params("invalid"))
def test_invalid_snippets_are_flagged(rule, case):
    src, expected = case
    found = run(rule, src)
    assert len(found) == expected, [v.format_text() for v in found]
    assert all(v.rule == rule for v in found)
    # message is a fix instruction, not just a description
    assert all(li.RULES[rule][3] in v.message for v in found)


def test_every_rule_has_cases_and_a_motivating_docstring():
    assert set(CASES) == set(li.RULES)
    for rule, (checker, *_rest) in li.RULES.items():
        doc = checker.__doc__ or ""
        assert "Invariant" in doc and ("Incident" in doc or "Motivation" in doc), rule


@pytest.mark.parametrize("rule, path, applies", [
    ("API-VERSION-LITERAL", "app/config.py", False),
    ("API-VERSION-LITERAL", "app/services/webhook_manager.py", True),
    ("TOKEN-VIA-GETTER", "app/services/shopify_tokens.py", False),
    ("TOKEN-VIA-GETTER", "app/routers/sync.py", True),
    ("ASYNC-SYNC-DB", "app/routers/webhooks.py", True),
    ("ASYNC-SYNC-DB", "app/services/product_sync.py", False),
    ("WEBHOOK-NON-2XX", "app/routers/oauth.py", False),
])
def test_path_globs(rule, path, applies):
    _cls, include, exclude, _msg = li.RULES[rule]
    assert li._matches(path, include, exclude) is applies


def test_cli_text_and_json_output_and_exit_code():
    script = str(REPO_ROOT / "scripts" / "lint_invariants.py")
    v = li.check_source("token = store.access_token\n", "app/x.py")[0]
    assert v.format_text().startswith("app/x.py:1:9 TOKEN-VIA-GETTER ")

    res = subprocess.run([sys.executable, script, "--format", "json", "app/routers/webhooks.py"],
                         cwd=REPO_ROOT, capture_output=True, text=True)
    data = json.loads(res.stdout)
    assert isinstance(data, list)
    assert res.returncode == (1 if data else 0)
    assert all({"path", "line", "col", "rule", "message"} <= set(d) for d in data)


def test_ruff_enforces_no_blocking_sleep_in_async(tmp_path):
    """NO-BLOCKING-SLEEP is enforced by ruff (ASYNC251 + TID251), not a custom rule."""
    src = tmp_path / "snippet.py"
    src.write_text("import time\n\n\nasync def h():\n    time.sleep(1)\n")
    res = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--config", str(REPO_ROOT / "pyproject.toml"),
         "--output-format", "json", "--exit-zero", str(src)],
        capture_output=True, text=True, check=True,
    )
    codes = {d["code"] for d in json.loads(res.stdout)}
    assert "ASYNC251" in codes
