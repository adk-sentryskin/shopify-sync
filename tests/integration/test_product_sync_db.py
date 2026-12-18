"""Bulk product sync (sync_products: initial sync, reconciliation, resync)
against Postgres, in combination with the webhook and redaction paths."""

import pytest

from app.database import SessionLocal
from app.models import ShopifyStore
from app.services import product_sync

from .conftest import load_product, post_webhook, product_payload, seed_product, vec

pytestmark = pytest.mark.db

T1 = "2026-12-01T10:00:00-05:00"
T2 = "2026-12-01T10:05:00-05:00"


def _sync(store, payloads):
    with SessionLocal() as db:
        return product_sync.sync_products(db, db.get(ShopifyStore, store.id), payloads)


def test_reinstall_after_shop_redact_revives_the_catalog(client, store, ctx, fake_fetch):
    """shop/redact marks every product is_deleted=1/status 'redacted'. If the
    merchant reinstalls, the initial sync brings the same Shopify ids back;
    they must become visible again, and later webhooks must apply to them."""
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T1), vec(0.5))
    r = post_webhook(client, "/api/webhooks/shop/redact", {"shop_id": 1}, store.shop_domain, "shop/redact")
    assert r.status_code == 200 and load_product(pid).status == "redacted"

    # Reinstall: OAuth reactivates the store, initial sync pulls the catalog.
    with SessionLocal() as db:
        s = db.get(ShopifyStore, store.id)
        s.is_active, s.access_token = 1, "shpat_reinstalled"
        db.commit()
    stats = _sync(store, [product_payload(pid, updated_at=T2, price="15.00")])
    assert stats["synced_count"] == 1

    p = load_product(pid)
    assert (p.is_deleted, p.status, p.deleted_at) == (0, "active", None)

    fake_fetch.result = product_payload(pid, updated_at=T2, price="16.00")
    r = post_webhook(client, "/api/webhooks/products/update", product_payload(pid, updated_at=T2),
                     store.shop_domain, "products/update")
    assert r.json()["status"] == "processed", r.json()
    assert load_product(pid).raw_data["variants"][0]["price"] == "16.00"


def test_bulk_sync_does_not_revive_a_product_deleted_in_shopify(store, ctx):
    """Only redaction is undone by a sync; a products/delete soft delete is not
    (a page fetched before the delete must not bring the product back)."""
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T1), None)
    with SessionLocal() as db:
        db.execute(product_sync.Product.__table__.update()
                   .where(product_sync.Product.__table__.c.shopify_product_id == pid)
                   .values(is_deleted=1, status="deleted"))
        db.commit()
    _sync(store, [product_payload(pid, updated_at=T1)])
    assert load_product(pid).is_deleted == 1


def test_bulk_sync_never_overwrites_a_newer_webhook_write(store, ctx):
    """Reconciliation fetches the whole catalog, then writes it. A webhook
    that landed in between stored a newer state; the older snapshot must
    not overwrite it."""
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T2, price="20.00"), None)

    _sync(store, [product_payload(pid, updated_at=T1, price="10.00")])

    p = load_product(pid)
    assert p.raw_data["variants"][0]["price"] == "20.00"
    assert p.shopify_updated_at.isoformat().startswith("2026-12-01T15:05")
