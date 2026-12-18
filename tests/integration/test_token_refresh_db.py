"""Token refresh against real Postgres: row lock, persistence, rejection.

Concurrency is the reason the refresh runs under SELECT ... FOR UPDATE:
refresh tokens rotate, so two instances refreshing at once would each
spend the same refresh token.
"""

import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app.database import SessionLocal
from app.models import ShopifyStore
from app.services import shopify_tokens as t

from .conftest import new_domain

pytestmark = pytest.mark.db


def _resp(n):
    return {"access_token": f"shpat_{n}", "expires_in": 3600,
            "refresh_token": f"shprt_{n}", "refresh_token_expires_in": 7776000}


@pytest.fixture
def stale_store(ctx):
    db = SessionLocal()
    domain = new_domain("tok")
    s = ShopifyStore(merchant_id=f"itest-{domain[:20]}", shop_domain=domain, is_active=1, needs_reauth=0)
    s.access_token = "shpat_old"
    s.refresh_token = "shprt_old"
    s.access_token_expires_at = datetime.now(UTC) + timedelta(minutes=2)
    s.token_source = "oauth"
    db.add(s)
    db.commit()
    db.refresh(s)
    ctx.store_ids.add(s.id)
    ctx.merchant_ids.add(s.merchant_id)
    ctx.domains.add(domain)
    yield s.id
    db.close()


def _load(store_id):
    with SessionLocal() as db:
        return db.get(ShopifyStore, store_id)


def test_concurrent_refreshes_spend_the_refresh_token_once(stale_store):
    calls = []

    def slow_post(shop, payload):
        calls.append(payload["refresh_token"])
        time.sleep(0.3)  # noqa: TID251 - sync test thread: hold the row lock so the others must wait
        return _resp(len(calls))

    results = []

    def worker():
        with SessionLocal() as db:
            store = db.get(ShopifyStore, stale_store)
            results.append(t.get_store_access_token(db, store, http_post=slow_post))

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()

    assert calls == ["shprt_old"]
    assert results == ["shpat_1"] * 4
    row = _load(stale_store)
    assert row.access_token == "shpat_1" and row.refresh_token == "shprt_1"
    assert row.access_token_expires_at > datetime.now(UTC) + timedelta(minutes=55)


def test_rejected_refresh_marks_needs_reauth(stale_store):
    def reject(shop, payload):
        raise t.RefreshRejected("HTTP 401 invalid_request")

    with SessionLocal() as db, pytest.raises(t.TokenNeedsReauth):
        t.get_store_access_token(db, db.get(ShopifyStore, stale_store), http_post=reject)
    row = _load(stale_store)
    assert row.needs_reauth == 1 and row.access_token == "shpat_old"


def test_transient_failure_returns_still_valid_token_and_changes_nothing(stale_store):
    def down(shop, payload):
        raise httpx.ConnectTimeout("slow")

    with SessionLocal() as db:
        assert t.get_store_access_token(db, db.get(ShopifyStore, stale_store), http_post=down) == "shpat_old"
    row = _load(stale_store)
    assert row.needs_reauth == 0 and row.refresh_token == "shprt_old"


def test_transient_failure_on_expired_token_raises_unavailable(stale_store):
    with SessionLocal() as db:
        db.get(ShopifyStore, stale_store).access_token_expires_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()

    def down(shop, payload):
        raise httpx.ConnectTimeout("slow")

    with SessionLocal() as db, pytest.raises(t.TokenRefreshUnavailable):
        t.get_store_access_token(db, db.get(ShopifyStore, stale_store), http_post=down)


def test_forced_refresh_skips_when_another_worker_already_rotated(stale_store):
    with SessionLocal() as db:
        row = db.get(ShopifyStore, stale_store)
        t.apply_token_response(row, _resp("other"), datetime.now(UTC))
        db.commit()

    def must_not_call(shop, payload):
        raise AssertionError("refreshed twice")

    # The caller saw a 401 with the old token; the row already holds a newer one.
    out = t._refresh_locked(stale_store, force=True, stale_token="shpat_old",
                            session_factory=SessionLocal, http_post=must_not_call)
    assert out == "shpat_other"


def test_refresh_leaves_callers_session_uncommitted(stale_store):
    with SessionLocal() as db:
        store = db.get(ShopifyStore, stale_store)
        store.scope = "pending-caller-change"  # caller's own uncommitted work
        t.get_store_access_token(db, store, http_post=lambda s, p: _resp("x"))
        db.rollback()
    assert _load(stale_store).scope != "pending-caller-change"


@pytest.fixture
def row_lock_held(monkeypatch):
    """Hold the store row's FOR UPDATE lock in another connection, as a worker
    whose refresh call to Shopify is still in flight would."""
    from sqlalchemy import text

    from app.database import engine

    monkeypatch.setattr(t, "LOCK_TIMEOUT", "200ms")
    conns = []

    def hold(store_id):
        conn = engine.connect()
        conns.append(conn)
        conn.execute(text("SELECT id FROM shopify_sync.shopify_stores WHERE id = :i FOR UPDATE"), {"i": store_id})

    yield hold
    for c in conns:
        c.rollback()
        c.close()


def test_lock_wait_timeout_returns_still_valid_token(stale_store, row_lock_held):
    row_lock_held(stale_store)
    store = _load(stale_store)
    called = []
    tok = t.get_store_access_token(None, store, http_post=lambda *a: called.append(a))
    assert tok == "shpat_old" and called == []


def test_lock_wait_timeout_on_expired_token_is_refresh_unavailable(stale_store, row_lock_held):
    with SessionLocal() as db:
        db.get(ShopifyStore, stale_store).access_token_expires_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
    row_lock_held(stale_store)
    with pytest.raises(t.TokenRefreshUnavailable):
        t.get_store_access_token(None, _load(stale_store), http_post=lambda *a: pytest.fail("no refresh"))


@pytest.mark.anyio
async def test_async_lock_wait_timeout_on_expired_token_is_refresh_unavailable(stale_store, row_lock_held):
    with SessionLocal() as db:
        db.get(ShopifyStore, stale_store).access_token_expires_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
    row_lock_held(stale_store)
    with pytest.raises(t.TokenRefreshUnavailable):
        await t.aget_store_access_token(None, _load(stale_store))
