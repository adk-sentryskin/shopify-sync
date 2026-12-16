"""DB integration tests for the Shopify webhook handlers.

Each test is written to fail against the pre-fix code (224a8e6) and pass once
the webhook contract is implemented. They observe only HTTP responses, DB
state, and the two documented seams (fetch_product, get_embedding_service).
"""

import asyncio
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.database import SessionLocal, engine
from app.models import Order, Product, ShopifyStore, Webhook

from .conftest import (
    as_floats,
    build_app,
    deliveries_table_exists,
    load_order,
    load_product,
    new_id,
    order_payload,
    post_webhook,
    product_payload,
    seed_product,
    signed_delivery,
    vec,
)

pytestmark = pytest.mark.db

REPO_ROOT = Path(__file__).resolve().parents[2]

T0 = "2026-12-01T10:00:00-05:00"
T1 = "2026-12-02T10:00:00-05:00"
T2 = "2026-12-03T10:00:00-05:00"
T3 = "2026-12-04T10:00:00-05:00"

OLD_VEC = 0.25
NEW_VEC = 0.75


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _variant_prices(p: Product) -> list[str]:
    return [v["price"] for v in p.raw_data["variants"]]


# --------------------------------------------------------------------------
# products/create|update: upsert the freshly fetched product
# --------------------------------------------------------------------------

@pytest.mark.db
@pytest.mark.parametrize("topic", ["products/create", "products/update"])
def test_fetched_price_lands_in_raw_data(client, store, ctx, fake_fetch, topic):
    pid = ctx.product_id()
    if topic == "products/update":
        seed_product(store, product_payload(pid, updated_at=T0, price="10.00"), vec(OLD_VEC))
    delivered = product_payload(pid, updated_at=T1, price="10.00")
    fake_fetch.result = product_payload(pid, updated_at=T1, price="25.00")

    r = post_webhook(client, f"/api/webhooks/{topic}", delivered, store.shop_domain, topic)

    assert r.status_code == 200, r.text
    assert len(fake_fetch.calls) == 1, "handler must fetch the current product from Shopify"
    assert fake_fetch.calls[0]["product_id"] in (pid, str(pid))
    p = load_product(pid)
    assert p is not None
    assert _variant_prices(p) == ["25.00", "25.00"]


@pytest.mark.db
def test_price_only_change_skips_embedding_and_keeps_vector(client, store, ctx, fake_fetch, fake_embedder):
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T0, price="10.00"), vec(OLD_VEC))
    changed = product_payload(pid, updated_at=T1, price="25.00")
    fake_fetch.result = changed

    r = post_webhook(client, "/api/webhooks/products/update", changed, store.shop_domain, "products/update")

    assert r.status_code == 200, r.text
    p = load_product(pid)
    assert _variant_prices(p) == ["25.00", "25.00"]
    assert fake_embedder.calls == 0, "price-only change must not regenerate the embedding"
    assert as_floats(p.embedding) == vec(OLD_VEC)


@pytest.mark.db
def test_text_change_regenerates_embedding_once(client, store, ctx, fake_fetch, fake_embedder, prepare_text):
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T0, title="Old Title"), vec(OLD_VEC))
    # Delivered body is stale (old title); Shopify's current state has the new title.
    delivered = product_payload(pid, updated_at=T1, title="Old Title")
    fetched = product_payload(pid, updated_at=T1, title="New Title")
    fake_fetch.result = fetched

    r = post_webhook(client, "/api/webhooks/products/update", delivered, store.shop_domain, "products/update")

    assert r.status_code == 200, r.text
    p = load_product(pid)
    assert p.title == "New Title"
    assert fake_embedder.texts == [prepare_text(fetched)], "embed the fetched product text exactly once"
    assert as_floats(p.embedding) == vec(NEW_VEC)


@pytest.mark.db
def test_duplicate_webhook_id_processed_once(client, store, ctx, fake_fetch):
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T0, price="10.00"), vec(OLD_VEC))
    webhook_id = f"itest-{uuid.uuid4()}"

    fake_fetch.result = product_payload(pid, updated_at=T1, price="21.00")
    r1 = post_webhook(client, "/api/webhooks/products/update",
                      product_payload(pid, updated_at=T1, price="11.00"),
                      store.shop_domain, "products/update", webhook_id=webhook_id)

    fake_fetch.result = product_payload(pid, updated_at=T2, price="22.00")
    r2 = post_webhook(client, "/api/webhooks/products/update",
                      product_payload(pid, updated_at=T2, price="12.00"),
                      store.shop_domain, "products/update", webhook_id=webhook_id)

    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    assert len(fake_fetch.calls) == 1, "redelivery with the same X-Shopify-Webhook-Id must not be processed"
    assert _variant_prices(load_product(pid)) == ["21.00", "21.00"]

    with engine.connect() as conn:
        n = conn.execute(
            text("SELECT count(*) FROM shopify_sync.webhook_deliveries WHERE webhook_id = :w"),
            {"w": webhook_id},
        ).scalar()
    assert n == 1


@pytest.mark.db
def test_fetch_timeout_older_delivery_leaves_row_untouched(client, store, ctx, fake_fetch):
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T2, price="30.00"), vec(OLD_VEC))
    fake_fetch.exc = httpx.ConnectTimeout("itest: shopify unreachable")

    r = post_webhook(client, "/api/webhooks/products/update",
                     product_payload(pid, updated_at=T1, price="5.00"),
                     store.shop_domain, "products/update")

    assert r.status_code == 200, r.text
    assert len(fake_fetch.calls) == 1
    p = load_product(pid)
    assert _variant_prices(p) == ["30.00", "30.00"]
    assert p.shopify_updated_at == _ts(T2)


@pytest.mark.db
def test_fetch_timeout_newer_delivery_is_applied(client, store, ctx, fake_fetch):
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T1, price="30.00"), vec(OLD_VEC))
    fake_fetch.exc = httpx.ConnectTimeout("itest: shopify unreachable")

    r = post_webhook(client, "/api/webhooks/products/update",
                     product_payload(pid, updated_at=T2, price="35.00"),
                     store.shop_domain, "products/update")

    assert r.status_code == 200, r.text
    assert len(fake_fetch.calls) == 1, "fallback to the delivered payload only after a fetch attempt"
    p = load_product(pid)
    assert _variant_prices(p) == ["35.00", "35.00"]
    assert p.shopify_updated_at == _ts(T2)


@pytest.mark.db
def test_fetched_payload_older_than_stored_never_overwrites(client, store, ctx, fake_fetch):
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T3, price="40.00"), vec(OLD_VEC))
    fake_fetch.result = product_payload(pid, updated_at=T1, price="1.00")

    r = post_webhook(client, "/api/webhooks/products/update",
                     product_payload(pid, updated_at=T1, price="1.00"),
                     store.shop_domain, "products/update")

    assert r.status_code == 200, r.text
    p = load_product(pid)
    assert _variant_prices(p) == ["40.00", "40.00"]
    assert p.shopify_updated_at == _ts(T3)


@pytest.mark.db
def test_fetch_404_skips_and_leaves_row_untouched(client, store, ctx, fake_fetch):
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T1, price="30.00"), vec(OLD_VEC))
    fake_fetch.result = None  # gone in Shopify

    r = post_webhook(client, "/api/webhooks/products/update",
                     product_payload(pid, updated_at=T2, price="35.00"),
                     store.shop_domain, "products/update")

    assert r.status_code == 200, r.text
    assert len(fake_fetch.calls) == 1
    p = load_product(pid)
    assert _variant_prices(p) == ["30.00", "30.00"]
    assert p.shopify_updated_at == _ts(T1)


@pytest.mark.db
def test_fetch_failure_for_unstored_product_uses_delivered_payload(client, store, ctx, fake_fetch):
    pid = ctx.product_id()
    fake_fetch.exc = httpx.ReadTimeout("itest: shopify slow")

    r = post_webhook(client, "/api/webhooks/products/create",
                     product_payload(pid, updated_at=T1, price="12.00"),
                     store.shop_domain, "products/create")

    assert r.status_code == 200, r.text
    assert len(fake_fetch.calls) == 1, "fallback to the delivered payload only after a fetch attempt"
    p = load_product(pid)
    assert p is not None
    assert p.merchant_id == store.merchant_id
    assert _variant_prices(p) == ["12.00", "12.00"]


# --------------------------------------------------------------------------
# Slow embedder: bounded latency, event loop stays responsive
# --------------------------------------------------------------------------

@pytest.mark.db
@pytest.mark.anyio
async def test_slow_embedder_does_not_block_and_keeps_old_vector(store, ctx, fake_fetch, fake_embedder):
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T0, title="Old Title"), vec(OLD_VEC))
    fetched = product_payload(pid, updated_at=T1, title="New Title")
    fake_fetch.result = fetched

    release = threading.Event()
    ctx.events.append(release)  # set on teardown so the worker thread exits
    fake_embedder.block = release
    fake_embedder.block_seconds = 8.0

    body, headers = signed_delivery(fetched, store.shop_domain, "products/update")
    app = build_app()

    gaps: list[float] = []
    stop = asyncio.Event()

    async def ticker():
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    tick_task = asyncio.create_task(ticker())
    try:
        async with httpx.AsyncClient(app=app, base_url="http://t", timeout=30) as ac:
            t0 = time.monotonic()
            r = await ac.post("/api/webhooks/products/update", content=body, headers=headers)
            elapsed = time.monotonic() - t0
    finally:
        stop.set()
        await tick_task

    assert r.status_code == 200, r.text
    assert elapsed < 4.5, f"handler took {elapsed:.2f}s with a blocked embedder"
    assert gaps and max(gaps) < 0.5, f"event loop stalled for {max(gaps):.2f}s"
    p = load_product(pid)
    assert as_floats(p.embedding) == vec(OLD_VEC), "old vector must survive an embedding timeout"
    assert p.title == "New Title"


# --------------------------------------------------------------------------
# Unknown / inactive merchant: ack 200, write nothing
# --------------------------------------------------------------------------

_ROUTES = [
    ("/api/webhooks/products/update", "products/update"),
    ("/api/webhooks/products/delete", "products/delete"),
    ("/api/webhooks/orders/create", "orders/create"),
]


@pytest.mark.db
@pytest.mark.parametrize("merchant_state", ["unknown", "inactive"])
@pytest.mark.parametrize("path,topic", _ROUTES, ids=[t for _, t in _ROUTES])
def test_unknown_or_inactive_merchant_acks_200_and_writes_nothing(
    client, ctx, fake_fetch, path, topic, merchant_state
):
    if merchant_state == "unknown":
        shop_domain = ctx.domain("unknown-")
        store_id = None
    else:
        inactive = ctx.create_store(is_active=0)
        shop_domain, store_id = inactive.shop_domain, inactive.id

    pid, oid = ctx.product_id(), ctx.order_id()
    fake_fetch.result = product_payload(pid, updated_at=T1)
    payload = order_payload(oid, updated_at=T1) if topic.startswith("orders/") \
        else product_payload(pid, updated_at=T1)

    r = post_webhook(client, path, payload, shop_domain, topic)

    assert r.status_code == 200, r.text
    assert load_product(pid) is None
    assert load_order(oid) is None
    if store_id is not None:
        db = SessionLocal()
        try:
            assert db.query(Product).filter(Product.store_id == store_id).count() == 0
            assert db.query(Order).filter(Order.store_id == store_id).count() == 0
        finally:
            db.close()
    else:
        with engine.connect() as conn:
            if deliveries_table_exists(conn):
                n = conn.execute(
                    text("SELECT count(*) FROM shopify_sync.webhook_deliveries WHERE shop_domain = :d"),
                    {"d": shop_domain},
                ).scalar()
                assert n == 0, "deliveries for an unknown merchant must not be recorded"


# --------------------------------------------------------------------------
# Orders: race-safe and out-of-order-safe upsert
# --------------------------------------------------------------------------

class _BlindQuery:
    """A query that sees no rows — simulates losing the check-then-insert race."""

    def __getattr__(self, name):
        return lambda *a, **k: self

    def first(self):
        return None

    def one_or_none(self):
        return None

    def scalar(self):
        return None

    def all(self):
        return []

    def count(self):
        return 0

    def __iter__(self):
        return iter(())


@pytest.mark.db
def test_upsert_order_survives_lost_insert_race(store, ctx):
    from app.services.order_persistence import upsert_order

    oid = ctx.order_id()
    seed_db = SessionLocal()
    try:
        seed_store = seed_db.get(ShopifyStore, store.id)
        assert upsert_order(seed_db, seed_store, order_payload(oid, updated_at=T1, financial_status="pending"),
                            event_type="create") is not None
    finally:
        seed_db.close()

    racer = SessionLocal()
    try:
        racer_store = racer.get(ShopifyStore, store.id)
        racer.query = lambda *a, **k: _BlindQuery()  # existence check sees nothing
        try:
            upsert_order(racer, racer_store, order_payload(oid, updated_at=T2, financial_status="paid"),
                         event_type="update")
        except IntegrityError as e:
            pytest.fail(f"lost race raised IntegrityError instead of upserting: {e.orig}")
    finally:
        racer.rollback()
        racer.close()

    o = load_order(oid)
    assert o.financial_status == "paid"
    assert o.shopify_updated_at == _ts(T2)


@pytest.mark.db
def test_orders_out_of_order_create_does_not_clobber_update(client, store, ctx):
    oid = ctx.order_id()

    r1 = post_webhook(client, "/api/webhooks/orders/updated",
                      order_payload(oid, updated_at=T2, financial_status="refunded", total_price="0.00"),
                      store.shop_domain, "orders/updated")
    r2 = post_webhook(client, "/api/webhooks/orders/create",
                      order_payload(oid, updated_at=T1, financial_status="pending", total_price="50.00"),
                      store.shop_domain, "orders/create")

    assert r1.status_code == 200, r1.text
    assert r2.status_code == 200, r2.text
    o = load_order(oid)
    assert o is not None
    assert o.financial_status == "refunded"
    assert o.shopify_updated_at == _ts(T2)

    # Regression guard: non-attributed orders are never stored.
    other = ctx.order_id()
    r3 = post_webhook(client, "/api/webhooks/orders/create",
                      order_payload(other, updated_at=T1, attributed=False),
                      store.shop_domain, "orders/create")
    assert r3.status_code == 200, r3.text
    assert load_order(other) is None


# --------------------------------------------------------------------------
# app/uninstalled and shop/redact
# --------------------------------------------------------------------------

def _seed_webhook_rows(store: ShopifyStore, n: int = 2) -> None:
    db = SessionLocal()
    try:
        for topic in ["products/update", "orders/create"][:n]:
            db.add(Webhook(store_id=store.id, merchant_id=store.merchant_id, shopify_webhook_id=new_id(),
                           topic=topic, address=f"https://app.test/api/webhooks/{topic}", is_active=1))
        db.commit()
    finally:
        db.close()


def _load_store(store_id: int) -> ShopifyStore:
    db = SessionLocal()
    try:
        s = db.get(ShopifyStore, store_id)
        db.expunge(s)
        return s
    finally:
        db.close()


@pytest.mark.db
def test_app_uninstalled_deactivates_store_and_keeps_products(client, store, ctx):
    pid = ctx.product_id()
    seed_product(store, product_payload(pid, updated_at=T1), vec(OLD_VEC))
    _seed_webhook_rows(store)

    r = post_webhook(client, "/api/webhooks/app/uninstalled",
                     {"id": 1, "domain": store.shop_domain, "myshopify_domain": store.shop_domain},
                     store.shop_domain, "app/uninstalled")

    assert r.status_code == 200, r.text
    s = _load_store(store.id)
    assert s.is_active == 0
    assert s._access_token is None
    db = SessionLocal()
    try:
        flags = [w.is_active for w in db.query(Webhook).filter(Webhook.store_id == store.id)]
    finally:
        db.close()
    assert flags and all(f == 0 for f in flags)
    p = load_product(pid)
    assert p.is_deleted == 0
    assert p.status == "active"


@pytest.mark.db
@pytest.mark.parametrize("path", ["/api/webhooks/shop/redact", "/api/webhooks/compliance"])
def test_shop_redact_erases_store_data(client, store, ctx, path):
    from app.services.order_persistence import upsert_order

    pids = [ctx.product_id(), ctx.product_id()]
    for pid in pids:
        seed_product(store, product_payload(pid, updated_at=T1), vec(OLD_VEC))
    oid = ctx.order_id()
    db = SessionLocal()
    try:
        assert upsert_order(db, db.get(ShopifyStore, store.id), order_payload(oid, updated_at=T1),
                            event_type="create") is not None
    finally:
        db.close()

    r = post_webhook(client, path, {"shop_id": 1, "shop_domain": store.shop_domain},
                     store.shop_domain, "shop/redact")

    assert r.status_code == 200, r.text
    for pid in pids:
        p = load_product(pid)
        assert (p.is_deleted, p.status) == (1, "redacted")
    assert load_order(oid) is None
    s = _load_store(store.id)
    assert s.is_active == 0
    assert s._access_token is None


# --------------------------------------------------------------------------
# webhook_deliveries: prune + migration
# --------------------------------------------------------------------------

@pytest.mark.db
def test_prune_webhook_deliveries_removes_only_expired(ctx):
    from app.models import WebhookDelivery
    from app.services.webhook_deliveries import prune_webhook_deliveries

    shop = ctx.domain()
    now = datetime.now(UTC)
    old_id, fresh_id = f"itest-old-{uuid.uuid4()}", f"itest-fresh-{uuid.uuid4()}"
    db = SessionLocal()
    try:
        db.add(WebhookDelivery(webhook_id=old_id, topic="products/update", shop_domain=shop,
                               received_at=now - timedelta(days=10)))
        db.add(WebhookDelivery(webhook_id=fresh_id, topic="products/update", shop_domain=shop,
                               received_at=now - timedelta(days=1)))
        db.commit()

        deleted = prune_webhook_deliveries(db, retention_days=7)
        db.commit()
    finally:
        db.close()

    assert deleted >= 1
    with engine.connect() as conn:
        remaining = set(conn.execute(
            text("SELECT webhook_id FROM shopify_sync.webhook_deliveries WHERE shop_domain = :s"),
            {"s": shop},
        ).scalars())
    assert remaining == {fresh_id}


@pytest.mark.db
def test_migration_006_creates_webhook_deliveries_idempotently():
    migration = REPO_ROOT / "migrations" / "006_add_webhook_deliveries.sql"
    assert migration.is_file(), f"missing {migration.relative_to(REPO_ROOT)}"
    from app.models import WebhookDelivery

    sql = migration.read_text()
    try:
        with engine.begin() as conn:
            conn.execute(text("DROP TABLE IF EXISTS shopify_sync.webhook_deliveries CASCADE"))
        for _ in range(2):  # idempotent: applying twice must succeed
            raw = engine.raw_connection()
            try:
                with raw.cursor() as cur:
                    cur.execute(sql)
                raw.commit()
            finally:
                raw.close()

        with engine.connect() as conn:
            cols = set(conn.execute(text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = 'shopify_sync' AND table_name = 'webhook_deliveries'"
            )).scalars())
            unique_on_webhook_id = conn.execute(text("""
                SELECT count(*) FROM pg_index i
                JOIN pg_class t ON t.oid = i.indrelid
                JOIN pg_namespace n ON n.oid = t.relnamespace
                JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = ANY(i.indkey)
                WHERE n.nspname = 'shopify_sync' AND t.relname = 'webhook_deliveries'
                  AND i.indisunique AND i.indnatts = 1 AND a.attname = 'webhook_id'
            """)).scalar()

        assert {"webhook_id", "topic", "shop_domain", "received_at"} <= cols
        assert unique_on_webhook_id >= 1, "webhook_id must be unique"
        assert cols == {c.name for c in WebhookDelivery.__table__.columns}, \
            "migration columns must match app.models.WebhookDelivery"
    finally:
        WebhookDelivery.__table__.create(engine, checkfirst=True)
