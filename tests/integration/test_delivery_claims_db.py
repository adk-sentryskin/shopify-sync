"""DB tests for the delivery-claim lifecycle and the follow-ups from review:
stale-claim recovery, stale-embedding retry, deleted-product guard, and the
uninstall-after-reinstall guard."""

import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.database import SessionLocal, engine
from app.models import Product, ShopifyStore

from .conftest import as_floats, load_product, post_webhook, product_payload, seed_product, signed_delivery, vec

pytestmark = pytest.mark.db

T0 = "2026-12-01T10:00:00-05:00"
T1 = "2026-12-02T10:00:00-05:00"
T2 = "2026-12-03T10:00:00-05:00"


def _deliveries(webhook_id):
    with engine.connect() as c:
        return c.execute(
            text("SELECT claimed_at, processed_at FROM shopify_sync.webhook_deliveries WHERE webhook_id = :w"),
            {"w": webhook_id},
        ).all()


def test_claim_lifecycle(store, ctx):
    from app.services.webhook_deliveries import CLAIM_TTL_SECONDS, Claim, claim_delivery, mark_delivered

    wid = f"itest-{uuid.uuid4()}"
    domain = store.shop_domain
    db = SessionLocal()
    try:
        assert claim_delivery(db, wid, "products/update", domain) is Claim.CLAIMED
        assert claim_delivery(db, wid, "products/update", domain) is Claim.IN_FLIGHT
        # The owner died without closing or releasing: after the TTL a retry re-claims.
        with engine.begin() as c:
            c.execute(text("UPDATE shopify_sync.webhook_deliveries SET claimed_at = now() - make_interval(secs => :s) "
                           "WHERE webhook_id = :w"), {"s": CLAIM_TTL_SECONDS + 5, "w": wid})
        assert claim_delivery(db, wid, "products/update", domain) is Claim.CLAIMED
        mark_delivered(db, wid)
        assert claim_delivery(db, wid, "products/update", domain) is Claim.DONE
    finally:
        db.close()


def test_processed_delivery_is_closed_and_retry_is_duplicate(client, store, ctx, fake_fetch):
    pid = ctx.product_id()
    fake_fetch.result = product_payload(pid, updated_at=T1, price="12.00")
    wid = f"itest-{uuid.uuid4()}"
    payload = product_payload(pid, updated_at=T1)
    r1 = post_webhook(client, "/api/webhooks/products/update", payload, store.shop_domain, "products/update", wid)
    assert r1.status_code == 200 and r1.json()["status"] == "processed"
    [(claimed_at, processed_at)] = _deliveries(wid)
    assert processed_at is not None
    r2 = post_webhook(client, "/api/webhooks/products/update", payload, store.shop_domain, "products/update", wid)
    assert r2.status_code == 200 and r2.json()["status"] == "duplicate"
    assert len(fake_fetch.calls) == 1


def test_retry_after_lost_release_is_processed(client, store, ctx, fake_fetch):
    """A 503 whose claim release failed (DB down) left an unclosed claim; once
    it is older than the TTL, Shopify's retry must be processed, not deduped."""
    from app.services.webhook_deliveries import CLAIM_TTL_SECONDS

    pid = ctx.product_id()
    wid = f"itest-{uuid.uuid4()}"
    with engine.begin() as c:
        c.execute(text("INSERT INTO shopify_sync.webhook_deliveries (webhook_id, topic, shop_domain, received_at, claimed_at) "
                       "VALUES (:w, 'products/update', :d, now(), now() - make_interval(secs => :s))"),
                  {"w": wid, "d": store.shop_domain, "s": CLAIM_TTL_SECONDS + 5})
    fake_fetch.result = product_payload(pid, updated_at=T1, price="31.00")
    r = post_webhook(client, "/api/webhooks/products/update", product_payload(pid, updated_at=T1),
                     store.shop_domain, "products/update", wid)
    assert r.status_code == 200 and r.json()["status"] == "processed"
    assert load_product(pid).raw_data["variants"][0]["price"] == "31.00"


def test_embedding_timeout_is_retried_on_next_delivery(client, store, ctx, fake_fetch, fake_embedder, monkeypatch):
    """Text changed but Vertex timed out: raw_data has the new text while the
    vector is old. The next delivery — even a price-only one — must retry."""
    import threading

    from app.services import product_webhooks as pw

    monkeypatch.setattr(pw, "EMBED_TIMEOUT_SECONDS", 0.3)
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T0, title="Old Title"), vec(0.25))

    release = threading.Event()
    ctx.events.append(release)
    fake_embedder.block, fake_embedder.block_seconds = release, 5.0
    fake_fetch.result = product_payload(pid, updated_at=T1, title="New Title")
    r1 = post_webhook(client, "/api/webhooks/products/update", fake_fetch.result, store.shop_domain, "products/update")
    assert r1.json()["embedding"] == "kept_stored_stale"
    p = load_product(pid)
    assert p.title == "New Title" and as_floats(p.embedding) == vec(0.25) and p.embedding_text_hash == ""
    release.set()

    fake_embedder.block = None
    fake_fetch.result = product_payload(pid, updated_at=T2, title="New Title", price="99.00")  # price-only change
    r2 = post_webhook(client, "/api/webhooks/products/update", fake_fetch.result, store.shop_domain, "products/update")
    assert r2.json()["embedding"] == "regenerated"
    p = load_product(pid)
    assert as_floats(p.embedding) == vec(0.75) and len(p.embedding_text_hash) == 64

    # Now the hash matches: the next price-only change must not call Vertex.
    calls = fake_embedder.calls
    fake_fetch.result = product_payload(pid, updated_at="2026-12-04T10:00:00-05:00", title="New Title", price="5.00")
    r3 = post_webhook(client, "/api/webhooks/products/update", fake_fetch.result, store.shop_domain, "products/update")
    assert r3.json()["embedding"] == "unchanged_text" and fake_embedder.calls == calls


def test_late_update_does_not_resurrect_deleted_product(client, store, ctx, fake_fetch):
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T0), None)
    r = post_webhook(client, "/api/webhooks/products/delete", {"id": pid}, store.shop_domain, "products/delete")
    assert r.status_code == 200
    fake_fetch.exc = TimeoutError()
    r = post_webhook(client, "/api/webhooks/products/update", product_payload(pid, updated_at=T2, price="1.00"),
                     store.shop_domain, "products/update")
    assert r.status_code == 200 and r.json()["reason"] == "deleted_locally"
    p = load_product(pid)
    assert (p.is_deleted, p.status) == (1, "deleted")
    assert fake_fetch.calls == []


def test_delayed_uninstall_after_reinstall_is_ignored(client, store, ctx):
    triggered = datetime.now(UTC) - timedelta(minutes=10)
    time.sleep(0.01)  # noqa: TID251 — ordering in a sync test
    db = SessionLocal()
    try:
        s = db.get(ShopifyStore, store.id)
        s.access_token = "shpat_reinstalled"  # OAuth reinstall bumps updated_at
        db.commit()
    finally:
        db.close()
    body, headers = signed_delivery({"id": 1}, store.shop_domain, "app/uninstalled")
    headers["X-Shopify-Triggered-At"] = triggered.isoformat()
    r = client.post("/api/webhooks/app/uninstalled", content=body, headers=headers)
    assert r.status_code == 200 and r.json()["reason"] == "reinstalled_since"
    db = SessionLocal()
    try:
        s = db.get(ShopifyStore, store.id)
        assert s.is_active == 1 and s.access_token == "shpat_reinstalled"
    finally:
        db.close()

    # A genuine (newer) uninstall still deactivates.
    body, headers = signed_delivery({"id": 1}, store.shop_domain, "app/uninstalled")
    headers["X-Shopify-Triggered-At"] = (datetime.now(UTC) + timedelta(seconds=5)).isoformat()
    assert client.post("/api/webhooks/app/uninstalled", content=body, headers=headers).status_code == 200
    db = SessionLocal()
    try:
        s = db.get(ShopifyStore, store.id)
        assert s.is_active == 0 and s._access_token is None
        assert db.query(Product).filter(Product.store_id == store.id).count() == 0  # products untouched (none seeded)
    finally:
        db.close()
