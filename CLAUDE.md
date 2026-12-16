# shopify-sync — working rules

Invariants here are enforced by checks that fail the build, not by prose.
Run `make verify` before calling anything done (ruff → invariants via the lint
ratchet → unit tests → DB tests when `TEST_DB_DSN` is set; `make verify-db` for
DB tests alone, against a throwaway Postgres+pgvector only). Existing debt
lives in `lint-baseline.json`; counts may only go down (`make baseline` after
paying debt off). Never hand-edit the baseline upward.

| Rule | Enforcer | Error text |
|---|---|---|
| No sync DB/blocking service calls in `async def` routers | `scripts/lint_invariants.py` ASYNC-SYNC-DB | Make the handler a plain `def`, or wrap the call: `await asyncio.to_thread(fn, ...)` |
| Shopify API version only in `app/config.py` | `lint_invariants.py` API-VERSION-LITERAL | Use settings.SHOPIFY_API_VERSION |
| toml `api_version`s equal the config default | `tests/test_config_invariants.py` | `<toml>: [...] != config default ...` |
| Shopify deliveries ack 2xx (only 401 bad HMAC / 503 transient infra) | `lint_invariants.py` WEBHOOK-NON-2XX | Log and return 200 (reconciliation is the backstop) |
| Read store tokens only via `get_store_access_token(db, store)` | `lint_invariants.py` TOKEN-VIA-GETTER | Call app.services.shopify_tokens.get_store_access_token(db, store) instead |
| Token refresh is ahead of expiry, under a row lock, never inline in webhooks (`allow_refresh=False`) | `tests/test_expiring_tokens.py`, `tests/integration/test_token_refresh_db.py` | `no inline refresh` / `refreshed twice` |
| Code grant asks for expiring tokens (`expiring=1`) | `tests/test_expiring_tokens.py::test_code_grant_requests_expiring_token` | `assert seen["body"]["expiring"] == "1"` |
| No `time.sleep` in `async def` | ruff ASYNC251 (+ TID251 bans `time.sleep` generally) | `Async functions should not call time.sleep` |
| No `requests` (blocking, no default timeout) | ruff TID251 banned-api | Use httpx (async, with explicit timeouts) |
| No new lint debt per (file, rule) | `scripts/lint_ratchet.py` | `NEW DEBT <file> <rule>: N -> M` |

Rule rationale and the incident behind each lives in the checker's docstring.
Adding a rule: add a checker + registry entry + valid/invalid cases in
`tests/test_lint_invariants.py`, then `make baseline`.
