"""Migrations 006-008 and the startup schema guard against a pre-release
database: the shape production had before this release (after 001-005 and
the previous app's create_all), with rows in it.

Each test gets its own throwaway database on the TEST_DB_DSN server.
"""

import threading
import time
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from app import schema
from app.config import settings

pytestmark = pytest.mark.db

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = REPO_ROOT / "migrations"

# shopify_sync as it stood before this release (checked against a replay of
# the real history: create_all at 2572b66, migrations 001-005, then main's
# create_all + unique index).
PRE_RELEASE_DDL = """
CREATE EXTENSION IF NOT EXISTS vector;
CREATE SCHEMA shopify_sync;
CREATE TABLE shopify_sync.shopify_stores (
    id SERIAL PRIMARY KEY,
    merchant_id VARCHAR(255) NOT NULL UNIQUE,
    shop_domain VARCHAR(255) NOT NULL UNIQUE,
    access_token TEXT,
    scope VARCHAR(500),
    is_active INTEGER,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ
);
CREATE TABLE shopify_sync.products (
    id SERIAL PRIMARY KEY,
    shopify_product_id BIGINT NOT NULL,
    store_id INTEGER NOT NULL REFERENCES shopify_sync.shopify_stores(id),
    title VARCHAR(500), vendor VARCHAR(255), product_type VARCHAR(255),
    handle VARCHAR(255), status VARCHAR(50),
    shopify_created_at TIMESTAMPTZ, shopify_updated_at TIMESTAMPTZ, published_at TIMESTAMPTZ,
    raw_data JSONB,
    synced_at TIMESTAMPTZ DEFAULT now(), created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ,
    is_deleted INTEGER DEFAULT 0, deleted_at TIMESTAMPTZ,
    merchant_id VARCHAR(255) NOT NULL,
    embedding vector(768)
);
CREATE UNIQUE INDEX ix_shopify_sync_products_shopify_product_id ON shopify_sync.products (shopify_product_id);
CREATE UNIQUE INDEX uq_products_shopify_product_id ON shopify_sync.products (shopify_product_id);
CREATE TABLE shopify_sync.webhooks (
    id SERIAL PRIMARY KEY,
    store_id INTEGER NOT NULL REFERENCES shopify_sync.shopify_stores(id) ON DELETE CASCADE,
    merchant_id VARCHAR(255) NOT NULL,
    shopify_webhook_id BIGINT NOT NULL UNIQUE,
    topic VARCHAR(100) NOT NULL, address VARCHAR(500) NOT NULL, format VARCHAR(20) DEFAULT 'json',
    is_active INTEGER DEFAULT 1, last_verified_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ
);
CREATE TABLE shopify_sync.orders (
    id SERIAL PRIMARY KEY,
    shopify_order_id BIGINT NOT NULL UNIQUE,
    order_name VARCHAR(50),
    store_id INTEGER NOT NULL REFERENCES shopify_sync.shopify_stores(id) ON DELETE CASCADE,
    merchant_id VARCHAR(255) NOT NULL, shop_domain VARCHAR(255) NOT NULL,
    shopify_created_at TIMESTAMPTZ NOT NULL, shopify_updated_at TIMESTAMPTZ,
    chekout_ai_session VARCHAR(255), chekout_ai_agent VARCHAR(255), chekout_ai_source VARCHAR(100),
    line_items JSONB, discount_codes JSONB, total_price NUMERIC(12,2), currency VARCHAR(10),
    financial_status VARCHAR(50), source_name VARCHAR(100), cart_token VARCHAR(255),
    note_attributes_raw JSONB, last_event_type VARCHAR(20) NOT NULL,
    ingested_at TIMESTAMPTZ NOT NULL DEFAULT now(), created_at TIMESTAMPTZ DEFAULT now(), updated_at TIMESTAMPTZ
);
"""

NEW_STORE_COLUMNS = {"refresh_token", "access_token_expires_at", "refresh_token_expires_at",
                     "token_source", "needs_reauth"}


@pytest.fixture
def prerelease_engine():
    admin_url = make_url(settings.DB_DSN)
    name = f"itest_mig_{uuid.uuid4().hex[:10]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    eng = create_engine(admin_url.set(database=name))
    try:
        _exec_script(eng, PRE_RELEASE_DDL)
        legacy_token = Fernet(settings.ENCRYPTION_KEY.encode()).encrypt(b"shpat_legacy").decode()
        with eng.begin() as c:
            c.execute(text(
                "INSERT INTO shopify_sync.shopify_stores (merchant_id, shop_domain, access_token, scope, is_active) "
                "VALUES ('legacy', 'legacy.myshopify.com', :t, 'read_products', 1)"), {"t": legacy_token})
            c.execute(text(
                "INSERT INTO shopify_sync.products (shopify_product_id, store_id, merchant_id, title, status, raw_data) "
                "SELECT 9001, id, merchant_id, 'Widget', 'active', '{\"id\": 9001}' FROM shopify_sync.shopify_stores"))
            c.execute(text(
                "INSERT INTO shopify_sync.orders (shopify_order_id, store_id, merchant_id, shop_domain, "
                "shopify_created_at, last_event_type, total_price) "
                "SELECT 7001, id, merchant_id, shop_domain, now(), 'create', 50 FROM shopify_sync.shopify_stores"))
        yield eng
    finally:
        eng.dispose()
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def _exec_script(eng, sql: str) -> None:
    raw = eng.raw_connection()
    try:
        with raw.cursor() as cur:
            cur.execute(sql)
        raw.commit()
    finally:
        raw.close()


def _migration(n: str) -> str:
    (path,) = MIGRATIONS.glob(f"{n}_*.sql")
    return path.read_text()


def _rollback_sql(n: str) -> str:
    body = _migration(n).split("-- Rollback:", 1)[1]
    return "\n".join(line.lstrip("-").strip() for line in body.splitlines())


def _columns(eng, table: str) -> set[str]:
    with eng.connect() as c:
        return set(c.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'shopify_sync' AND table_name = :t"), {"t": table}).scalars())


def _assert_rows_survived(eng):
    with eng.connect() as c:
        store = c.execute(text("SELECT * FROM shopify_sync.shopify_stores WHERE merchant_id = 'legacy'")).mappings().one()
        assert Fernet(settings.ENCRYPTION_KEY.encode()).decrypt(store["access_token"].encode()) == b"shpat_legacy"
        assert c.execute(text("SELECT count(*) FROM shopify_sync.products WHERE merchant_id = 'legacy'")).scalar() == 1
        assert c.execute(text("SELECT count(*) FROM shopify_sync.orders")).scalar() == 1
    return store


def test_migrations_006_to_008_apply_twice_keep_rows_and_default_correctly(prerelease_engine):
    eng = prerelease_engine
    for _ in range(2):
        for n in ("006", "007", "008"):
            _exec_script(eng, _migration(n))

    assert NEW_STORE_COLUMNS <= _columns(eng, "shopify_stores")
    assert "embedding_text_hash" in _columns(eng, "products")
    from app.models import WebhookDelivery
    assert _columns(eng, "webhook_deliveries") == {c.name for c in WebhookDelivery.__table__.columns}

    store = _assert_rows_survived(eng)
    assert store["needs_reauth"] == 0
    assert store["refresh_token"] is None and store["access_token_expires_at"] is None
    assert store["token_source"] is None  # legacy: a migrate_to_expiring_tokens candidate
    with eng.connect() as c:
        assert c.execute(text("SELECT embedding_text_hash FROM shopify_sync.products")).scalar() is None

    # The migrated schema is what the app expects: the guard has nothing to do.
    assert schema.ensure_schema(eng) == []


def test_documented_rollbacks_undo_008_to_006_and_reapply(prerelease_engine):
    eng = prerelease_engine
    for n in ("006", "007", "008"):
        _exec_script(eng, _migration(n))
    for n in ("008", "007", "006"):
        _exec_script(eng, _rollback_sql(n))

    assert not (NEW_STORE_COLUMNS & _columns(eng, "shopify_stores"))
    assert "embedding_text_hash" not in _columns(eng, "products")
    assert _columns(eng, "webhook_deliveries") == set()
    _assert_rows_survived(eng)

    for n in ("006", "007", "008"):
        _exec_script(eng, _migration(n))
    assert _assert_rows_survived(eng)["needs_reauth"] == 0


def test_startup_guard_brings_an_unmigrated_database_up_to_date(prerelease_engine):
    eng = prerelease_engine
    applied = schema.ensure_schema(eng)

    assert set(applied) == {f"{t}.{c}" for t, c, _ in schema.REQUIRED_COLUMNS}
    assert NEW_STORE_COLUMNS <= _columns(eng, "shopify_stores")
    assert _columns(eng, "webhook_deliveries"), "create_all creates the dedupe table"
    assert _assert_rows_survived(eng)["needs_reauth"] == 0
    assert schema.ensure_schema(eng) == [], "second start is a no-op"


def test_startup_guard_takes_no_lock_when_schema_is_current(prerelease_engine):
    """A no-op ALTER ... ADD COLUMN IF NOT EXISTS still queues for ACCESS
    EXCLUSIVE: behind an open transaction on shopify_stores (e.g. a token
    refresh holding FOR UPDATE while it calls Shopify) it blocks startup and
    every later read of the table."""
    eng = prerelease_engine
    schema.ensure_schema(eng)

    holder = eng.connect()
    holder.execute(text("SELECT id FROM shopify_sync.shopify_stores FOR UPDATE"))
    holder.execute(text("SELECT id FROM shopify_sync.products LIMIT 1"))
    try:
        done = threading.Event()
        result = {}

        def start():
            result["applied"] = schema.ensure_schema(eng)
            done.set()

        started = time.monotonic()
        threading.Thread(target=start, daemon=True).start()
        assert done.wait(3), "startup blocked behind an open transaction"
        assert result["applied"] == []
        assert time.monotonic() - started < 3

        # And a reader on another connection is not queued behind any DDL.
        with eng.connect() as reader:
            reader.execute(text("SET statement_timeout = '1s'"))
            assert reader.execute(text("SELECT count(*) FROM shopify_sync.shopify_stores")).scalar() == 1
    finally:
        holder.rollback()
        holder.close()


def test_startup_guard_gives_up_instead_of_hanging_when_ddl_lock_is_busy(prerelease_engine, monkeypatch):
    eng = prerelease_engine
    monkeypatch.setattr(schema, "DDL_LOCK_TIMEOUT", "200ms")
    holder = eng.connect()
    holder.execute(text("SELECT id FROM shopify_sync.shopify_stores FOR UPDATE"))
    try:
        started = time.monotonic()
        applied = schema.ensure_schema(eng)
        assert time.monotonic() - started < 3
        assert not any(a.startswith("shopify_stores.") for a in applied)
    finally:
        holder.rollback()
        holder.close()
    assert {f"shopify_stores.{c}" for c in NEW_STORE_COLUMNS} <= set(schema.ensure_schema(eng))
