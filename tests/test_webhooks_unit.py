"""DB-free tests for the Shopify delivery endpoints.

The session is a MagicMock, so these cover the ack path (HMAC, unknown
merchant, error policy) without Postgres. Behaviour that needs real rows
(dedupe, upserts, embeddings) lives in tests/integration.
"""

import base64
import hashlib
import hmac
import json
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.database import get_db
from app.routers import webhooks

SECRET = b"test-shopify-secret"

DELIVERY_ROUTES = [
    ("products/create", {"id": 1, "title": "x"}),
    ("products/update", {"id": 1, "title": "x"}),
    ("products/delete", {"id": 1}),
    ("orders/create", {"id": 2}),
    ("orders/updated", {"id": 2}),
    ("orders/cancelled", {"id": 2}),
]


def sign(body: bytes) -> str:
    return base64.b64encode(hmac.new(SECRET, body, hashlib.sha256).digest()).decode()


def headers(body: bytes, topic: str, *, hmac_value=None, webhook_id=None):
    return {
        "X-Shopify-Hmac-SHA256": hmac_value if hmac_value is not None else sign(body),
        "X-Shopify-Shop-Domain": "unknown-shop.myshopify.com",
        "X-Shopify-Topic": topic,
        "X-Shopify-Webhook-Id": webhook_id or str(uuid.uuid4()),
        "Content-Type": "application/json",
    }


@pytest.fixture
def db():
    session = MagicMock(name="Session")
    # Any `db.query(...).filter(...).first()` finds nothing: unknown merchant.
    session.query.return_value.filter.return_value.first.return_value = None
    return session


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(webhooks.router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app, raise_server_exceptions=False)


def post(client, topic, payload, **kw):
    body = json.dumps(payload).encode()
    return client.post(f"/api/webhooks/{topic}", content=body, headers=headers(body, topic, **kw))


@pytest.mark.parametrize("topic, payload", DELIVERY_ROUTES + [("app/uninstalled", {"id": 9})])
def test_bad_hmac_is_401(client, topic, payload):
    """Guard: the only auth failure Shopify should ever see is 401."""
    assert post(client, topic, payload, hmac_value="not-a-signature").status_code == 401


@pytest.mark.parametrize("topic, payload", DELIVERY_ROUTES)
def test_unknown_merchant_is_acknowledged_200(client, topic, payload):
    """Was 404 (orders) / 404->500 via broad except (products) — the
    pattern that got subscriptions removed."""
    res = post(client, topic, payload)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "ignored"


@pytest.mark.parametrize("topic", ["products/update", "orders/create"])
def test_malformed_json_with_valid_hmac_is_acknowledged(client, topic):
    body = b"{not json"
    res = client.post(f"/api/webhooks/{topic}", content=body, headers=headers(body, topic))
    assert res.status_code == 200


@pytest.mark.parametrize("topic, payload", DELIVERY_ROUTES)
def test_db_unreachable_is_503_for_retry(client, db, topic, payload):
    """Transient infra failure is the one case where we want Shopify to retry."""
    db.query.side_effect = OperationalError("SELECT 1", {}, Exception("connection refused"))
    res = post(client, topic, payload)
    assert res.status_code == 503, res.text


def test_order_processing_error_is_logged_and_acked(client, db, monkeypatch):
    """A data-level failure will fail identically on every retry: ack it."""
    store = MagicMock(id=1, merchant_id="m1", shop_domain="unknown-shop.myshopify.com")
    db.query.return_value.filter.return_value.first.return_value = store

    def boom(*a, **k):
        raise ValueError("unparseable order")

    monkeypatch.setattr(webhooks, "upsert_order", boom)
    monkeypatch.setattr(webhooks, "claim_delivery", lambda *a, **k: True, raising=False)
    res = post(client, "orders/create", {"id": 2})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "error_logged"


def test_app_uninstalled_route_exists_and_acks_unknown_shop(client):
    res = post(client, "app/uninstalled", {"id": 9, "domain": "unknown-shop.myshopify.com"})
    assert res.status_code == 200, res.text


def test_shop_redact_filters_products_by_string_merchant_id(client, db):
    """products.merchant_id is the VARCHAR tenant id. Filtering it with the
    integer store PK raised `character varying = integer` in Postgres, which
    aborted the redaction before orders/token were erased (fixed in 2e7c541)."""
    from app.models import Product

    store = MagicMock(id=42, merchant_id="tenant-abc", shop_domain="unknown-shop.myshopify.com")
    product_query = MagicMock(name="product_query")
    seen = {}

    def query(model, *rest):
        if model is Product:
            def capture(*criteria):
                seen["criteria"] = criteria
                return product_query
            product_query.filter.side_effect = capture
            return product_query
        q = MagicMock()
        q.filter.return_value.first.return_value = store
        q.filter.return_value.delete.return_value = 0
        return q

    db.query.side_effect = query
    for route, extra in (("shop/redact", {}), ("compliance", {"topic": "shop/redact"})):
        seen.clear()
        body = json.dumps({"shop_id": 1, "shop_domain": "unknown-shop.myshopify.com"}).encode()
        h = headers(body, extra.get("topic", route))
        res = client.post(f"/api/webhooks/{route}", content=body, headers=h)
        assert res.status_code == 200
        (criterion,) = seen["criteria"]
        assert criterion.left.name == "merchant_id"
        assert criterion.right.value == "tenant-abc", route


def test_every_delivery_route_bypasses_api_key_auth():
    """Shopify can't send our X-API-Key. A delivery route missing from the
    middleware's exempt lists in app/main.py is rejected on every delivery.
    (app.main runs DDL at import, so read its lists from source.)"""
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parent.parent / "app" / "main.py").read_text()
    lists = [
        {e.value for e in node.elts if isinstance(e, ast.Constant)}
        for node in ast.walk(ast.parse(src))
        if isinstance(node, ast.List | ast.Set)
        and any(isinstance(e, ast.Constant) and str(e.value).startswith("/api/webhooks/") for e in node.elts)
    ]
    assert len(lists) == 2, "expected the OpenAPI public_paths and the middleware webhook_paths"
    delivery_routes = {
        r.path for r in webhooks.router.routes
        if any(d.call is webhooks.verify_shopify_webhook for d in r.dependant.dependencies)
    }
    assert "/api/webhooks/app/uninstalled" in delivery_routes
    for exempt in lists:
        assert delivery_routes <= exempt, delivery_routes - exempt


def _found_store(db):
    store = MagicMock(id=1, merchant_id="m1", shop_domain="unknown-shop.myshopify.com", is_active=1, needs_reauth=0)
    db.query.return_value.filter.return_value.first.return_value = store
    return store


def test_delivery_in_flight_elsewhere_gets_503_not_duplicate(client, db, monkeypatch):
    """Acking an in-flight duplicate would lose the event if the first attempt
    then fails; 503 makes Shopify come back after the claim resolves."""
    from app.services.webhook_deliveries import Claim

    _found_store(db)
    monkeypatch.setattr(webhooks, "claim_delivery", lambda *a, **k: Claim.IN_FLIGHT)
    assert post(client, "orders/create", {"id": 2}).status_code == 503


def test_already_processed_delivery_is_acked_as_duplicate(client, db, monkeypatch):
    from app.services.webhook_deliveries import Claim

    _found_store(db)
    monkeypatch.setattr(webhooks, "claim_delivery", lambda *a, **k: Claim.DONE)
    called = []
    monkeypatch.setattr(webhooks, "upsert_order", lambda *a, **k: called.append(1))
    res = post(client, "orders/create", {"id": 2})
    assert res.status_code == 200 and res.json()["status"] == "duplicate"
    assert called == []


def test_dedupe_gate_schema_error_is_503_not_silently_acked(client, db, monkeypatch):
    """e.g. code deployed before migration 006: nothing was processed, so a
    retry can succeed — don't ack and drop the event."""
    from sqlalchemy.exc import ProgrammingError

    _found_store(db)

    def missing_table(*a, **k):
        raise ProgrammingError("INSERT", {}, Exception('relation "webhook_deliveries" does not exist'))

    monkeypatch.setattr(webhooks, "claim_delivery", missing_table)
    for topic, payload in (("orders/create", {"id": 2}), ("products/update", {"id": 1})):
        assert post(client, topic, payload).status_code == 503, topic


def test_late_uninstall_does_not_undo_a_reinstall(client, db, monkeypatch):
    from datetime import UTC, datetime

    from app.services.webhook_deliveries import Claim

    store = _found_store(db)
    store.updated_at = datetime(2026, 12, 16, 12, 5, tzinfo=UTC)  # reinstalled at 12:05
    store.access_token = "fresh"
    monkeypatch.setattr(webhooks, "claim_delivery", lambda *a, **k: Claim.CLAIMED)
    body = json.dumps({"id": 9}).encode()
    h = headers(body, "app/uninstalled")
    h["X-Shopify-Triggered-At"] = "2026-12-16T12:00:00.000Z"  # uninstalled at 12:00
    res = client.post("/api/webhooks/app/uninstalled", content=body, headers=h)
    assert res.status_code == 200 and res.json()["reason"] == "reinstalled_since"
    assert store.is_active == 1 and store.access_token == "fresh"
