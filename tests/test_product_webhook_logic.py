"""Pure decision logic behind products/create|update (no DB, no network)."""

import asyncio
import threading
import time
from datetime import UTC, datetime

import httpx
import pytest

from app.config import settings
from app.services import product_webhooks as pw
from app.services import shopify_oauth
from app.services.embedding_service import EmbeddingService

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def product(updated_at="2026-12-01T12:00:00Z", price="10.00", **kw):
    p = {
        "id": 7, "title": "Tee", "vendor": "Acme", "product_type": "Shirt", "handle": "tee",
        "status": "active", "created_at": "2026-01-01T00:00:00Z", "updated_at": updated_at,
        "published_at": "2026-01-01T00:00:00Z", "tags": "a,b", "body_html": "<p>Soft</p>",
        "options": [{"name": "Size", "values": ["S", "M"]}],
        "variants": [{"id": 70, "price": price}],
    }
    p.update(kw)
    return p


# --- payload choice (fetch-latest + out-of-order guard) ---------------------

def test_fetched_payload_wins_over_older_delivery():
    """Out-of-order: an old delivery arriving last is replaced by current state."""
    fetched = product(price="25.00", updated_at="2026-12-01T12:00:09Z")
    delivered = product(price="10.00", updated_at="2026-12-01T12:00:05Z")
    payload, reason = pw.choose_product_payload(fetched, True, delivered, T0)
    assert payload is fetched and reason == "fetched"


def test_delivery_newer_than_lagging_fetch_wins():
    fetched = product(price="10.00", updated_at="2026-12-01T12:00:00Z")
    delivered = product(price="25.00", updated_at="2026-12-01T12:00:09Z")
    payload, reason = pw.choose_product_payload(fetched, True, delivered, T0)
    assert payload is delivered and reason == "delivered_newer_than_fetch"


def test_fetch_failed_newer_delivery_is_used():
    delivered = product(updated_at="2026-12-01T12:00:01Z")
    payload, reason = pw.choose_product_payload(None, False, delivered, T0)
    assert payload is delivered and reason == "delivered_newer"


def test_fetch_failed_stale_delivery_is_skipped():
    payload, reason = pw.choose_product_payload(None, False, product(updated_at="2026-12-01T11:59:59Z"), T0)
    assert payload is None and reason == "stale_delivery"


def test_fetch_failed_same_second_delivery_is_applied():
    """updated_at has 1s resolution: a second edit in the same second must land
    (same >= rule as the SQL guard)."""
    delivered = product(updated_at="2026-12-01T12:00:00Z")
    payload, _ = pw.choose_product_payload(None, False, delivered, T0)
    assert payload is delivered


def test_fetch_failed_unknown_product_uses_delivery():
    delivered = product()
    payload, _ = pw.choose_product_payload(None, False, delivered, None)
    assert payload is delivered


def test_fetch_failed_delivery_without_timestamp_is_skipped():
    delivered = product()
    del delivered["updated_at"]
    payload, reason = pw.choose_product_payload(None, False, delivered, T0)
    assert payload is None


def test_product_gone_in_shopify_is_skipped():
    """404 on fetch: deleted since the event; products/delete owns that."""
    payload, reason = pw.choose_product_payload(None, True, product(), T0)
    assert payload is None and reason == "gone_in_shopify"


# --- embedding skip -----------------------------------------------------------

def prep(d):
    return EmbeddingService.prepare_product_text(None, d)


def test_price_only_change_does_not_need_embedding():
    assert pw.embedding_needed(product(price="10.00"), True, product(price="99.00"), prep) is False


def test_text_change_needs_embedding():
    assert pw.embedding_needed(product(), True, product(title="Tee v2"), prep) is True


def test_stored_hash_is_authoritative():
    h = pw.text_hash(prep(product()))
    assert pw.embedding_needed(None, True, product(price="99.00"), prep, stored_hash=h) is False
    assert pw.embedding_needed(None, True, product(title="New"), prep, stored_hash=h) is True


def test_stale_hash_marker_forces_retry_even_if_text_matches_raw_data():
    """After an embedding timeout raw_data has the new text but the vector is
    old; '' must make the next delivery regenerate."""
    p = product(title="New")
    assert pw.embedding_needed(p, True, p, prep, stored_hash="") is True


def test_missing_vector_or_raw_data_needs_embedding():
    assert pw.embedding_needed(product(), False, product(), prep) is True
    assert pw.embedding_needed(None, True, product(), prep) is True


# --- time budget --------------------------------------------------------------

def test_deadline_caps_steps_to_remaining_budget():
    d = pw.Deadline(1.0)
    assert d.cap(5.0) <= 1.0
    time.sleep(0.2)  # noqa: TID251 — sync test, simulating elapsed time
    assert d.cap(5.0) <= 0.81
    assert d.cap(0.1) == pytest.approx(0.1)


def test_budget_math_fits_shopify_5s_window():
    """Fetch + embedding + DB reserve must leave headroom under Shopify's 5s."""
    assert pw.WEBHOOK_BUDGET_SECONDS <= 4.0
    assert pw.FETCH_TIMEOUT_SECONDS + pw.EMBED_TIMEOUT_SECONDS + pw.DB_RESERVE_SECONDS <= pw.WEBHOOK_BUDGET_SECONDS


@pytest.mark.anyio
async def test_slow_embedder_is_bounded_and_off_loop(monkeypatch):
    """A Vertex call that hangs must neither block the loop nor the response."""
    release = threading.Event()

    class SlowSvc:
        def generate_embedding(self, text):
            release.wait(5)
            return [0.0] * 768

    monkeypatch.setattr(pw, "_embedding_service", lambda: SlowSvc())
    gaps, stop = [], asyncio.Event()

    async def ticker():
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    t = asyncio.create_task(ticker())
    start = time.monotonic()
    vec = await pw.generate_embedding_bounded("text", timeout=0.3)
    elapsed = time.monotonic() - start
    stop.set()
    await t
    release.set()
    assert vec is None
    assert elapsed < 0.6
    assert max(gaps) < 0.2


# --- Admin API fetch ---------------------------------------------------------

@pytest.mark.anyio
async def test_fetch_product_uses_configured_version_and_tight_timeout():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["token"] = request.headers["X-Shopify-Access-Token"]
        seen["timeout"] = request.extensions["timeout"]
        return httpx.Response(200, json={"product": {"id": 7, "title": "Tee"}})

    got = await shopify_oauth.fetch_product(
        "shop.myshopify.com", "shpat_x", 7, timeout=1.5, transport=httpx.MockTransport(handler)
    )
    assert got == {"id": 7, "title": "Tee"}
    assert seen["url"] == f"https://shop.myshopify.com/admin/api/{settings.SHOPIFY_API_VERSION}/products/7.json"
    assert seen["token"] == "shpat_x"
    assert max(v for v in seen["timeout"].values() if v) <= 1.5


@pytest.mark.anyio
async def test_fetch_product_404_is_none_and_errors_raise():
    gone = httpx.MockTransport(lambda r: httpx.Response(404))
    assert await shopify_oauth.fetch_product("s.myshopify.com", "t", 7, timeout=1, transport=gone) is None

    def boom(r):
        raise httpx.ConnectTimeout("slow", request=r)

    with pytest.raises(httpx.TransportError):
        await shopify_oauth.fetch_product("s.myshopify.com", "t", 7, timeout=1, transport=httpx.MockTransport(boom))
