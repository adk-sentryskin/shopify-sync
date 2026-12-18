"""End-to-end against the real app (app.main: middleware, exception handlers,
every router) and Postgres, with Shopify faked at the HTTP layer.

Unlike test_webhooks_db.py (webhooks router alone, fetch_product stubbed),
Shopify here is an httpx.MockTransport injected into every httpx client the
code builds, so the real URL building, headers, token endpoint calls and
error mapping run. Nothing leaves the machine (tests/conftest.py also blocks
sockets).
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.database import SessionLocal, engine
from app.models import Product, ShopifyStore, WebhookDelivery
from app.services.order_persistence import upsert_order

from .conftest import (
    API_HEADERS,
    load_order,
    load_product,
    load_store,
    make_token_store,
    order_payload,
    product_payload,
    seed_product,
    signed_delivery,
    vec,
)

pytestmark = pytest.mark.db

T1 = "2026-12-01T10:00:00-05:00"
T2 = "2026-12-01T10:05:00-05:00"


def _post(app_client, path, payload, shop, topic, webhook_id=None, secret=b"test-shopify-secret"):
    body, headers = signed_delivery(payload, shop, topic, webhook_id, secret=secret)
    return app_client.post(path, content=body, headers=headers)


def _deliveries(webhook_id) -> list:
    with SessionLocal() as db:
        return db.query(WebhookDelivery).filter(WebhookDelivery.webhook_id == webhook_id).all()


# --------------------------------------------------------------------------
# Webhooks
# --------------------------------------------------------------------------

def test_price_update_fetches_latest_updates_price_without_reembedding(app_client, ctx, shopify, fake_embedder):
    store = make_token_store(ctx, token="shpat_live")
    shopify.valid_tokens.add("shpat_live")
    pid = ctx.product_id()
    # Legacy row: vector present, no embedding_text_hash yet (pre-007 data).
    seed_product(store, product_payload(pid, updated_at=T1, price="10.00"), vec(0.25))
    shopify.products[pid] = product_payload(pid, updated_at=T2, price="12.50")
    stale_delivery = product_payload(pid, updated_at=T2, price="11.00")  # payload lags the API

    wid = str(uuid.uuid4())
    r = _post(app_client, "/api/webhooks/products/update", stale_delivery, store.shop_domain, "products/update", wid)

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "processed" and r.json()["source"] == "fetched"
    p = load_product(pid)
    assert [v["price"] for v in p.raw_data["variants"]] == ["12.50", "12.50"]
    assert fake_embedder.calls == 0, "price-only change must not re-embed"
    assert round(float(p.embedding[0]), 4) == 0.25
    assert p.embedding_text_hash, "hash recorded so the next delivery compares by hash"
    (fetch,) = shopify.admin_calls()
    assert fetch.headers["X-Shopify-Access-Token"] == "shpat_live"

    # Same webhook id again: acknowledged as a duplicate, nothing re-fetched or re-written.
    shopify.products[pid] = product_payload(pid, updated_at=T2, price="99.00")
    r2 = _post(app_client, "/api/webhooks/products/update", stale_delivery, store.shop_domain, "products/update", wid)
    assert r2.status_code == 200 and r2.json()["status"] == "duplicate"
    assert len(shopify.admin_calls()) == 1
    assert load_product(pid).raw_data["variants"][0]["price"] == "12.50"
    assert len(_deliveries(wid)) == 1 and _deliveries(wid)[0].processed_at is not None


def test_unknown_shop_is_acked_and_nothing_is_stored(app_client, ctx, shopify):
    pid, wid = ctx.product_id(), str(uuid.uuid4())
    shop = ctx.domain("nobody-")
    r = _post(app_client, "/api/webhooks/products/update", product_payload(pid, updated_at=T1), shop,
              "products/update", wid)
    assert r.status_code == 200, r.text
    assert r.json()["reason"] == "unknown_or_inactive_shop"
    assert load_product(pid) is None
    assert _deliveries(wid) == []
    assert shopify.requests == []


def test_bad_hmac_is_401_and_nothing_is_stored(app_client, ctx, shopify):
    store = make_token_store(ctx, token="shpat_live")
    pid, wid = ctx.product_id(), str(uuid.uuid4())
    r = _post(app_client, "/api/webhooks/products/update", product_payload(pid, updated_at=T1),
              store.shop_domain, "products/update", wid, secret=b"not-the-secret")
    assert r.status_code == 401
    assert load_product(pid) is None and _deliveries(wid) == []


def test_products_delete_soft_deletes_by_tenant(app_client, ctx, shopify):
    store = make_token_store(ctx, token="shpat_live")
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T1), vec(0.5))
    r = _post(app_client, "/api/webhooks/products/delete", {"id": pid}, store.shop_domain, "products/delete")
    assert r.status_code == 200, r.text
    p = load_product(pid)
    assert (p.is_deleted, p.status) == (1, "deleted") and p.deleted_at is not None


def test_shop_redact_via_compliance_endpoint_erases_shop(app_client, ctx, shopify):
    store = make_token_store(ctx, token="shpat_x", expires_in=timedelta(hours=1), refresh_token="shprt_x")
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T1), vec(0.5))
    oid = ctx.order_id()
    with SessionLocal() as db:
        assert upsert_order(db, db.get(ShopifyStore, store.id), order_payload(oid, updated_at=T1),
                            event_type="create") is not None
    # shop/redact arrives 48h after uninstall, i.e. for an inactive store.
    with engine.begin() as conn:
        conn.execute(text("UPDATE shopify_sync.shopify_stores SET is_active = 0 WHERE id = :i"), {"i": store.id})

    r = _post(app_client, "/api/webhooks/compliance", {"shop_id": 1, "shop_domain": store.shop_domain},
              store.shop_domain, "shop/redact")

    assert r.status_code == 200, r.text
    p = load_product(pid)
    assert (p.is_deleted, p.status) == (1, "redacted")
    assert load_order(oid) is None
    s = load_store(store.id)
    assert s._access_token is None and s._refresh_token is None and s.access_token_expires_at is None


def test_app_uninstalled_deactivates_and_clears_every_credential(app_client, ctx, shopify):
    store = make_token_store(ctx, token="shpat_x", expires_in=timedelta(hours=1), refresh_token="shprt_x")
    r = _post(app_client, "/api/webhooks/app/uninstalled", {"id": 1, "myshopify_domain": store.shop_domain},
              store.shop_domain, "app/uninstalled")
    assert r.status_code == 200, r.text
    s = load_store(store.id)
    assert s.is_active == 0
    assert s._access_token is None and s._refresh_token is None


# --------------------------------------------------------------------------
# Expiring tokens through the API
# --------------------------------------------------------------------------

def test_expired_token_is_refreshed_once_and_rotated_refresh_token_saved_encrypted(app_client, ctx, shopify):
    store = make_token_store(ctx, token="shpat_expired", expires_in=timedelta(minutes=-5), refresh_token="shprt_1")
    shopify.token_responses = [(200, {"access_token": "shpat_new", "expires_in": 3600, "scope": "read_products",
                                      "refresh_token": "shprt_2", "refresh_token_expires_in": 7776000})]

    r = app_client.get("/api/products/count", headers={**API_HEADERS, "X-Merchant-Id": store.merchant_id})

    assert r.status_code == 200, r.text
    (call,) = shopify.token_calls()
    assert call["grant_type"] == "refresh_token" and call["refresh_token"] == "shprt_1"
    assert shopify.admin_calls()[0].headers["X-Shopify-Access-Token"] == "shpat_new"
    s = load_store(store.id)
    assert s.access_token == "shpat_new" and s.refresh_token == "shprt_2"
    assert "shprt_2" not in (s._refresh_token or "") and "shpat_new" not in (s._access_token or ""), \
        "tokens must be stored encrypted"
    assert s.access_token_expires_at > datetime.now(UTC) + timedelta(minutes=55)

    # A second request uses the stored token; no further refresh.
    r2 = app_client.get("/api/products/count", headers={**API_HEADERS, "X-Merchant-Id": store.merchant_id})
    assert r2.status_code == 200 and len(shopify.token_calls()) == 1


# --------------------------------------------------------------------------
# Migration script
# --------------------------------------------------------------------------

def test_migration_script_dry_run_then_apply(ctx, shopify, capsys):
    import scripts.migrate_to_expiring_tokens as mig

    legacy = make_token_store(ctx, token="shpat_legacy_secret")
    custom = make_token_store(ctx, token="shpat_custom")
    with engine.begin() as conn:
        conn.execute(text("UPDATE shopify_sync.shopify_stores SET token_source = 'custom_app' WHERE id = :i"),
                     {"i": custom.id})
    already = make_token_store(ctx, token="shpat_exp", expires_in=timedelta(hours=1), refresh_token="shprt")

    assert mig.main(["--merchant", legacy.merchant_id]) == 0
    out = capsys.readouterr().out
    assert legacy.merchant_id in out and "dry run" in out
    assert shopify.requests == [], "dry run must not call Shopify"
    assert load_store(legacy.id).access_token == "shpat_legacy_secret"

    ids = {legacy.merchant_id, custom.merchant_id, already.merchant_id}
    with SessionLocal() as db:
        chosen = {s.merchant_id for s in mig.candidates(db)} & ids
    assert chosen == {legacy.merchant_id}, "only legacy, non-custom-app tokens are candidates"

    shopify.token_responses = [(200, {"access_token": "shpat_exchanged", "expires_in": 3600,
                                      "refresh_token": "shprt_exchanged",
                                      "refresh_token_expires_in": 7776000, "scope": "read_products"})]
    assert mig.main(["--apply", "--merchant", legacy.merchant_id]) == 0
    out = capsys.readouterr().out
    assert "migrated" in out
    assert "shpat_" not in out and "shprt_" not in out, "never print tokens"
    (call,) = shopify.token_calls()
    assert call["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
    assert call["subject_token"] == "shpat_legacy_secret" and call["expiring"] == "1"
    s = load_store(legacy.id)
    assert s.access_token == "shpat_exchanged" and s.refresh_token == "shprt_exchanged"
    assert s.token_source == "oauth" and s.access_token_expires_at is not None

    # Re-running is a no-op: the store is no longer a candidate.
    assert mig.main(["--apply", "--merchant", legacy.merchant_id]) == 0
    assert len(shopify.token_calls()) == 1


def test_product_row_scoped_to_tenant_after_redact_not_other_shops(app_client, ctx, shopify):
    """shop/redact for one shop must not touch another tenant's products."""
    a, b = make_token_store(ctx, token="shpat_live"), make_token_store(ctx, token="shpat_live")
    pa, pb = ctx.product_id(), ctx.product_id()
    seed_product(a, product_payload(pa, updated_at=T1), None)
    seed_product(b, product_payload(pb, updated_at=T1), None)
    r = _post(app_client, "/api/webhooks/compliance", {"shop_id": 1, "shop_domain": a.shop_domain},
              a.shop_domain, "shop/redact")
    assert r.status_code == 200
    assert load_product(pa).is_deleted == 1
    assert load_product(pb).is_deleted == 0
    with SessionLocal() as db:
        assert db.query(Product).filter(Product.merchant_id == b.merchant_id, Product.is_deleted == 0).count() == 1


def test_uninstall_is_applied_after_a_post_uninstall_refresh_was_rejected(app_client, ctx, shopify):
    """Uninstall at T revokes the tokens. A request after T finds the token in
    its refresh window, Shopify rejects the refresh, and needs_reauth=1 is
    written, which bumps updated_at past T. The (delayed or retried)
    app/uninstalled delivery must still deactivate the store: only a
    reinstall, not a failed refresh, makes a later updated_at meaningful."""
    store = make_token_store(ctx, token="shpat_x", expires_in=timedelta(minutes=5), refresh_token="shprt_x")
    uninstalled_at = datetime.now(UTC) - timedelta(seconds=30)
    shopify.token_responses = [(401, {"error": "invalid_grant"})]
    r = app_client.get("/api/products/count", headers={**API_HEADERS, "X-Merchant-Id": store.merchant_id})
    assert r.status_code == 409
    assert load_store(store.id).updated_at > uninstalled_at

    body, headers = signed_delivery({"id": 1}, store.shop_domain, "app/uninstalled")
    headers["X-Shopify-Triggered-At"] = uninstalled_at.isoformat()
    r = app_client.post("/api/webhooks/app/uninstalled", content=body, headers=headers)

    assert r.status_code == 200, r.text
    assert r.json().get("reason") != "reinstalled_since"
    s = load_store(store.id)
    assert s.is_active == 0 and s._access_token is None and s._refresh_token is None
