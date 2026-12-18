"""Fixtures for webhook DB integration tests.

Runs only when TEST_DB_DSN points at a throwaway Postgres+pgvector (see
tests/conftest.py, which pins settings and blocks non-DB sockets).

Tests depend only on the documented seams (app.services.shopify_oauth.fetch_product,
app.services.product_sync.get_embedding_service), HTTP, and DB state.
"""

import base64
import hashlib
import hmac
import importlib
import json
import random
import re
import sys
import threading
import types
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

import app.services.product_sync as product_sync
import app.services.shopify_oauth as shopify_oauth
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.models import Order, Product, ShopifyStore, Webhook
from app.routers import webhooks as webhooks_router

WEBHOOK_SECRET = b"test-shopify-secret"
EMBED_DIM = 768


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------

@pytest.fixture(scope="session", autouse=True)
def _schema():
    with engine.begin() as conn:
        conn.execute(text("CREATE SCHEMA IF NOT EXISTS shopify_sync"))
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(engine)
    yield


def deliveries_table_exists(conn) -> bool:
    return conn.execute(
        text("SELECT to_regclass('shopify_sync.webhook_deliveries') IS NOT NULL")
    ).scalar()


# --------------------------------------------------------------------------
# Per-test context: store + cleanup bookkeeping
# --------------------------------------------------------------------------

def new_id() -> int:
    return random.randint(10**11, 10**12 - 1)


def new_domain(tag: str = "") -> str:
    return f"itest-{tag}{uuid.uuid4().hex[:12]}.myshopify.com"


class ITestCtx:
    def __init__(self):
        self.domains: set[str] = set()
        self.product_ids: set[int] = set()
        self.order_ids: set[int] = set()
        self.store_ids: set[int] = set()
        self.merchant_ids: set[str] = set()
        self.events: list[threading.Event] = []

    def product_id(self) -> int:
        pid = new_id()
        self.product_ids.add(pid)
        return pid

    def order_id(self) -> int:
        oid = new_id()
        self.order_ids.add(oid)
        return oid

    def domain(self, tag: str = "") -> str:
        d = new_domain(tag)
        self.domains.add(d)
        return d

    def create_store(self, is_active: int = 1) -> ShopifyStore:
        db = SessionLocal()
        try:
            store = ShopifyStore(
                merchant_id=f"__itest_{uuid.uuid4().hex[:12]}",
                shop_domain=self.domain(),
                is_active=is_active,
            )
            store.access_token = "shpat_test"  # setter encrypts
            db.add(store)
            db.commit()
            db.refresh(store)
            self.store_ids.add(store.id)
            self.merchant_ids.add(store.merchant_id)
            db.expunge(store)
            return store
        finally:
            db.close()

    def cleanup(self):
        for ev in self.events:
            ev.set()
        with engine.begin() as conn:
            if deliveries_table_exists(conn) and self.domains:
                conn.execute(
                    text("DELETE FROM shopify_sync.webhook_deliveries WHERE shop_domain = ANY(:d)"),
                    {"d": list(self.domains)},
                )
            if self.product_ids:
                conn.execute(Product.__table__.delete().where(
                    Product.__table__.c.shopify_product_id.in_(self.product_ids)))
            if self.merchant_ids:
                conn.execute(Product.__table__.delete().where(
                    Product.__table__.c.merchant_id.in_(self.merchant_ids)))
            if self.order_ids:
                conn.execute(Order.__table__.delete().where(
                    Order.__table__.c.shopify_order_id.in_(self.order_ids)))
            if self.store_ids:
                conn.execute(Order.__table__.delete().where(
                    Order.__table__.c.store_id.in_(self.store_ids)))
                conn.execute(Webhook.__table__.delete().where(
                    Webhook.__table__.c.store_id.in_(self.store_ids)))
                conn.execute(ShopifyStore.__table__.delete().where(
                    ShopifyStore.__table__.c.id.in_(self.store_ids)))


@pytest.fixture
def ctx():
    c = ITestCtx()
    try:
        yield c
    finally:
        c.cleanup()


@pytest.fixture
def store(ctx) -> ShopifyStore:
    return ctx.create_store()


# --------------------------------------------------------------------------
# App under test
# --------------------------------------------------------------------------

def build_app() -> FastAPI:
    app = FastAPI()
    app.include_router(webhooks_router.router)
    return app


@pytest.fixture
def webhook_app() -> FastAPI:
    return build_app()


@pytest.fixture
def client(webhook_app):
    with TestClient(webhook_app, raise_server_exceptions=False) as c:
        yield c


def signed_delivery(payload: dict, shop_domain: str, topic: str, webhook_id: str | None = None,
                    secret: bytes = WEBHOOK_SECRET):
    body = json.dumps(payload).encode()
    digest = base64.b64encode(hmac.new(secret, body, hashlib.sha256).digest()).decode()
    headers = {
        "X-Shopify-Hmac-SHA256": digest,
        "X-Shopify-Shop-Domain": shop_domain,
        "X-Shopify-Topic": topic,
        "X-Shopify-Webhook-Id": webhook_id or str(uuid.uuid4()),
        "Content-Type": "application/json",
    }
    return body, headers


def post_webhook(client, path: str, payload: dict, shop_domain: str, topic: str,
                 webhook_id: str | None = None):
    body, headers = signed_delivery(payload, shop_domain, topic, webhook_id)
    return client.post(path, content=body, headers=headers)


# --------------------------------------------------------------------------
# Payload builders / seeding
# --------------------------------------------------------------------------

def product_payload(pid: int, *, updated_at: str, price: str = "10.00", title: str = "Itest Widget",
                    body_html: str = "<p>A sturdy widget.</p>", tags: str = "itest, widget") -> dict:
    """A complete Shopify REST product (every key product_sync treats as 'full')."""
    return {
        "id": pid,
        "title": title,
        "body_html": body_html,
        "vendor": "Itest Vendor",
        "product_type": "Gadget",
        "handle": f"itest-widget-{pid}",
        "status": "active",
        "tags": tags,
        "created_at": "2026-01-01T00:00:00-05:00",
        "updated_at": updated_at,
        "published_at": "2026-01-01T00:00:00-05:00",
        "options": [{"name": "Size", "values": ["S", "M"]}],
        "variants": [
            {"id": pid + 1, "product_id": pid, "title": "S", "option1": "S", "price": price,
             "sku": f"SKU-{pid}-S", "inventory_quantity": 5},
            {"id": pid + 2, "product_id": pid, "title": "M", "option1": "M", "price": price,
             "sku": f"SKU-{pid}-M", "inventory_quantity": 5},
        ],
    }


def _parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def seed_product(store: ShopifyStore, payload: dict, embedding: list[float] | None) -> None:
    db = SessionLocal()
    try:
        db.add(Product(
            shopify_product_id=payload["id"],
            store_id=store.id,
            merchant_id=store.merchant_id,
            title=payload["title"],
            vendor=payload["vendor"],
            product_type=payload["product_type"],
            handle=payload["handle"],
            status=payload["status"],
            shopify_created_at=_parse_ts(payload["created_at"]),
            shopify_updated_at=_parse_ts(payload["updated_at"]),
            published_at=_parse_ts(payload["published_at"]),
            raw_data=payload,
            embedding=embedding,
            is_deleted=0,
        ))
        db.commit()
    finally:
        db.close()


def load_product(pid: int) -> Product | None:
    db = SessionLocal()
    try:
        p = db.query(Product).filter(Product.shopify_product_id == pid).first()
        if p is not None:
            db.expunge(p)
        return p
    finally:
        db.close()


def vec(value: float) -> list[float]:
    return [value] * EMBED_DIM


def as_floats(embedding) -> list[float] | None:
    if embedding is None:
        return None
    return [round(float(x), 4) for x in embedding]


def order_payload(oid: int, *, updated_at: str, financial_status: str = "paid",
                  attributed: bool = True, total_price: str = "50.00") -> dict:
    return {
        "id": oid,
        "name": f"#{oid % 100000}",
        "created_at": "2026-12-01T10:00:00-05:00",
        "updated_at": updated_at,
        "note_attributes": [{"name": "_chekout_ai_session", "value": "s1"}] if attributed else [],
        "line_items": [{"id": 1, "product_id": 1, "variant_id": 2, "quantity": 1, "price": total_price}],
        "discount_codes": [],
        "total_price": total_price,
        "currency": "USD",
        "financial_status": financial_status,
        "source_name": "web",
        "cart_token": "itest-cart",
    }


def load_order(oid: int) -> Order | None:
    db = SessionLocal()
    try:
        o = db.query(Order).filter(Order.shopify_order_id == oid).first()
        if o is not None:
            db.expunge(o)
        return o
    finally:
        db.close()


# --------------------------------------------------------------------------
# Seams: fetch_product and embedding service
# --------------------------------------------------------------------------

class FakeFetch:
    """Stands in for app.services.shopify_oauth.fetch_product."""

    def __init__(self):
        self.calls: list[dict] = []
        self.result = None          # dict | None
        self.exc: BaseException | None = None

    async def __call__(self, shop_domain, access_token, product_id, *, timeout=None):  # noqa: ASYNC109 (contract signature)
        self.calls.append({"shop_domain": shop_domain, "access_token": access_token,
                           "product_id": product_id, "timeout": timeout})
        if self.exc is not None:
            raise self.exc
        return json.loads(json.dumps(self.result)) if self.result is not None else None


@pytest.fixture
def fake_fetch(monkeypatch) -> FakeFetch:
    fake = FakeFetch()
    monkeypatch.setattr(shopify_oauth, "fetch_product", fake, raising=False)
    return fake


def _real_prepare_product_text():
    """EmbeddingService.prepare_product_text, unbound (it never touches self).

    embedding_service imports google.cloud.aiplatform / vertexai at module
    level; if those can't import in this venv, stub them just long enough to
    import the module — prepare_product_text is pure Python.
    """
    try:
        mod = importlib.import_module("app.services.embedding_service")
    except ImportError:
        stub_names = ["google.cloud.aiplatform", "vertexai", "vertexai.language_models"]
        saved = {n: sys.modules.get(n) for n in stub_names}
        aip = types.ModuleType("google.cloud.aiplatform")
        aip.init = lambda **_: None
        vx = types.ModuleType("vertexai")
        lm = types.ModuleType("vertexai.language_models")
        lm.TextEmbeddingModel = object
        lm.TextEmbeddingInput = object
        sys.modules.update({"google.cloud.aiplatform": aip, "vertexai": vx, "vertexai.language_models": lm})
        try:
            sys.modules.pop("app.services.embedding_service", None)
            mod = importlib.import_module("app.services.embedding_service")
        finally:
            for n, m in saved.items():
                if m is None:
                    sys.modules.pop(n, None)
                else:
                    sys.modules[n] = m
    fn = mod.EmbeddingService.prepare_product_text
    return lambda d: fn(None, d)


class FakeEmbedder:
    def __init__(self, value: float = 0.75):
        self._prepare = _real_prepare_product_text()
        self.value = value
        self.texts: list[str] = []
        self.block: threading.Event | None = None
        self.block_seconds = 8.0

    def prepare_product_text(self, product_data: dict) -> str:
        return self._prepare(product_data)

    def generate_embedding(self, text_: str):
        self.texts.append(text_)
        if self.block is not None:
            self.block.wait(self.block_seconds)
        return vec(self.value)

    def generate_embeddings_batch(self, texts):
        return [self.generate_embedding(t) for t in texts]

    @property
    def calls(self) -> int:
        return len(self.texts)


@pytest.fixture
def fake_embedder(monkeypatch, ctx) -> FakeEmbedder:
    fake = FakeEmbedder()
    monkeypatch.setattr(product_sync, "get_embedding_service", lambda: fake)
    monkeypatch.setattr(settings, "ENABLE_EMBEDDINGS", True)
    return fake


@pytest.fixture
def prepare_text():
    return _real_prepare_product_text()


# --------------------------------------------------------------------------
# Real app + Shopify faked at the HTTP layer (test_e2e_app_db.py & co.)
# --------------------------------------------------------------------------

API_HEADERS = {"X-API-Key": "test-api-key"}


class FakeShopify:
    """Admin API + OAuth token endpoint for any *.myshopify.com shop."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.products: dict[int, dict] = {}
        self.valid_tokens: set[str] = set()
        # token endpoint behaviour: list of (status, json) consumed in order
        self.token_responses: list[tuple[int, dict]] = []

    def token_calls(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests if r.url.path == "/admin/oauth/access_token"]

    def admin_calls(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path.startswith("/admin/api/")]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/admin/oauth/access_token" and request.method == "POST":
            status, body = self.token_responses.pop(0)
            if status == 200 and body.get("access_token"):
                self.valid_tokens.add(body["access_token"])
            return httpx.Response(status, json=body)
        if not path.startswith(f"/admin/api/{settings.SHOPIFY_API_VERSION}/"):
            return httpx.Response(404, json={"errors": "wrong api version"})
        if request.headers.get("X-Shopify-Access-Token") not in self.valid_tokens:
            return httpx.Response(401, json={"errors": "[API] Invalid API key or access token"})
        if path.endswith("/products/count.json"):
            return httpx.Response(200, json={"count": len(self.products)})
        m = re.search(r"/products/(\d+)\.json$", path)
        if m:
            p = self.products.get(int(m.group(1)))
            return httpx.Response(200, json={"product": p}) if p else httpx.Response(404, json={})
        return httpx.Response(404, json={})


@pytest.fixture
def shopify(monkeypatch) -> FakeShopify:
    fake = FakeShopify()
    transport = httpx.MockTransport(fake.handler)
    for cls in (httpx.Client, httpx.AsyncClient):
        real_init = cls.__init__

        def init(self, *a, _real=real_init, **kw):
            if kw.get("transport") is None:
                kw["transport"] = transport
            _real(self, *a, **kw)

        monkeypatch.setattr(cls, "__init__", init)
    return fake


@pytest.fixture(scope="session")
def real_app():
    """app.main.app: every router, the API-key middleware, token error handlers."""
    from app.main import app as main_app
    return main_app


@pytest.fixture
def app_client(real_app):
    with TestClient(real_app, raise_server_exceptions=False) as c:
        yield c


def make_token_store(ctx, *, token: str, expires_in: timedelta | None = None,
                     refresh_token: str | None = None) -> ShopifyStore:
    with SessionLocal() as db:
        domain = new_domain("e2e-")
        s = ShopifyStore(merchant_id=f"__itest_{uuid.uuid4().hex[:12]}", shop_domain=domain,
                         is_active=1, needs_reauth=0)
        s.access_token = token
        if expires_in is not None:
            s.access_token_expires_at = datetime.now(UTC) + expires_in
            s.refresh_token = refresh_token
            s.refresh_token_expires_at = datetime.now(UTC) + timedelta(days=80)
            s.token_source = "oauth"
        db.add(s)
        db.commit()
        db.refresh(s)
        ctx.store_ids.add(s.id)
        ctx.merchant_ids.add(s.merchant_id)
        ctx.domains.add(domain)
        db.expunge(s)
        return s


def load_store(store_id) -> ShopifyStore:
    with SessionLocal() as db:
        s = db.get(ShopifyStore, store_id)
        db.expunge(s)
        return s
