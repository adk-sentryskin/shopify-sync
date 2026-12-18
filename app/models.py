from pgvector.sqlalchemy import Vector
from sqlalchemy import BigInteger, Column, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.hybrid import hybrid_property
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func

from app.database import Base
from app.utils.encryption import get_encryption


class ShopifyStore(Base):
    __tablename__ = "shopify_stores"
    __table_args__ = {'schema': 'shopify_sync'}

    id = Column(Integer, primary_key=True, index=True)
    merchant_id = Column(String(255), unique=True, index=True, nullable=False)
    shop_domain = Column(String(255), unique=True, nullable=False)
    _access_token = Column("access_token", Text, nullable=True)  # Stored encrypted
    scope = Column(String(500), nullable=True)
    is_active = Column(Integer, default=1)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Expiring offline tokens (migrations/008). NULL expiry = a legacy
    # non-expiring token (or a merchant's custom-app token, which we can't refresh).
    _refresh_token = Column("refresh_token", Text, nullable=True)  # Stored encrypted
    access_token_expires_at = Column(DateTime(timezone=True), nullable=True)
    refresh_token_expires_at = Column(DateTime(timezone=True), nullable=True)
    token_source = Column(String(20), nullable=True)  # 'oauth' | 'custom_app' | NULL (unknown, pre-008)
    needs_reauth = Column(Integer, nullable=False, default=0, server_default="0")

    @hybrid_property
    def refresh_token(self) -> str:
        """Decrypted refresh token, or None (absent or undecryptable)."""
        if not self._refresh_token:
            return None
        try:
            return get_encryption().decrypt(self._refresh_token)
        except Exception:
            return None

    @refresh_token.setter
    def refresh_token(self, value: str):
        self._refresh_token = get_encryption().encrypt(value) if value else None

    @hybrid_property
    def access_token(self) -> str:
        """
        Get decrypted access token

        Returns:
            Decrypted access token
        """
        if not self._access_token:
            return None
        try:
            encryption = get_encryption()
            return encryption.decrypt(self._access_token)
        except Exception:
            # If decryption fails, return None (token may be corrupted or key changed)
            return None

    @access_token.setter
    def access_token(self, value: str):
        """
        Set access token (automatically encrypts before storing)

        Args:
            value: Plaintext access token
        """
        if not value:
            self._access_token = None
        else:
            encryption = get_encryption()
            self._access_token = encryption.encrypt(value)

    def __repr__(self):
        return f"<ShopifyStore(merchant_id={self.merchant_id}, shop_domain={self.shop_domain})>"


class Product(Base):
    __tablename__ = "products"
    __table_args__ = {'schema': 'shopify_sync'}

    # Primary Keys
    id = Column(Integer, primary_key=True, autoincrement=True)
    shopify_product_id = Column(BigInteger, unique=True, index=True, nullable=False)

    # Foreign Keys
    store_id = Column(Integer, ForeignKey('shopify_sync.shopify_stores.id'), nullable=False)

    # Denormalized Tenant Identifier (for fast multi-tenant queries)
    merchant_id = Column(String(255), nullable=False, index=True)

    # Searchable Fields
    title = Column(String(500))
    vendor = Column(String(255))
    product_type = Column(String(255))
    handle = Column(String(255))
    status = Column(String(50))  # active, draft, archived

    # Timestamps from Shopify
    shopify_created_at = Column(DateTime(timezone=True))
    shopify_updated_at = Column(DateTime(timezone=True))
    published_at = Column(DateTime(timezone=True))

    # Full Shopify data (for flexibility)
    raw_data = Column(JSONB)  # Complete Shopify product JSON

    # Vector Embedding for Semantic Search
    embedding = Column(Vector(768), nullable=True)  # 768-dim embedding from Vertex AI text-embedding-004
    # sha256 of the text `embedding` was generated from (prepare_product_text),
    # written by the webhook path. Lets a webhook skip re-embedding when only
    # price/inventory changed, and retry when an earlier attempt timed out
    # ('' = stale). NULL = unknown (legacy rows / bulk sync): fall back to
    # comparing the text derived from raw_data. migrations/007.
    embedding_text_hash = Column(String(64), nullable=True)

    # Soft Delete Fields
    is_deleted = Column(Integer, default=0)  # 0=active, 1=soft deleted
    deleted_at = Column(DateTime(timezone=True), nullable=True)  # When product was deleted

    # Local timestamps
    synced_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    store = relationship("ShopifyStore", backref="products", foreign_keys=[store_id])

    def __repr__(self):
        return f"<Product(shopify_product_id={self.shopify_product_id}, merchant_id={self.merchant_id}, title={self.title})>"


class Order(Base):
    """
    Agent-attributed Shopify orders.

    Source of truth for the sales-attribution dashboard. PII-free by design
    (no customer name / email / phone / address) per the Protected Customer
    Data Level 1 attestation. A scheduled prune job deletes rows older than
    60 days to match the retention period attested to with Shopify.
    """
    __tablename__ = "orders"
    __table_args__ = {'schema': 'shopify_sync'}

    # Primary key
    id = Column(Integer, primary_key=True, autoincrement=True)

    # Shopify identifier (globally unique across Shopify)
    shopify_order_id = Column(BigInteger, unique=True, index=True, nullable=False)
    order_name = Column(String(50))  # e.g. "#1001"

    # Multi-tenant identifiers (matches the products-table pattern)
    store_id = Column(Integer, ForeignKey('shopify_sync.shopify_stores.id'), nullable=False)
    merchant_id = Column(String(255), nullable=False, index=True)
    shop_domain = Column(String(255), nullable=False)

    # Shopify timestamps
    shopify_created_at = Column(DateTime(timezone=True), nullable=False, index=True)
    shopify_updated_at = Column(DateTime(timezone=True))

    # Agent-attribution keys (extracted from order.note_attributes at ingest).
    # chekout_ai_session is the JOIN key with chatbot conversation data.
    chekout_ai_session = Column(String(255), index=True)
    chekout_ai_agent = Column(String(255))
    chekout_ai_source = Column(String(100))

    # Order body — PII-free
    line_items = Column(JSONB)
    discount_codes = Column(JSONB)
    total_price = Column(Numeric(12, 2))
    currency = Column(String(10))
    financial_status = Column(String(50))
    source_name = Column(String(100))
    cart_token = Column(String(255))

    # Full attribution attrs (kept for forensics / future-key tolerance)
    note_attributes_raw = Column(JSONB)

    # Provenance: which event last upserted this row.
    # 'backfill' | 'create' | 'update' | 'cancel'
    last_event_type = Column(String(20), nullable=False)

    # Local timestamps
    ingested_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationship
    store = relationship("ShopifyStore", backref="orders", foreign_keys=[store_id])

    def __repr__(self):
        return (
            f"<Order(shopify_order_id={self.shopify_order_id}, "
            f"merchant_id={self.merchant_id}, name={self.order_name})>"
        )


class Webhook(Base):
    """
    Tracks webhook subscriptions registered with Shopify

    """
    __tablename__ = "webhooks"
    __table_args__ = {'schema': 'shopify_sync'}

    # Primary Keys
    id = Column(Integer, primary_key=True, autoincrement=True)

    # Foreign Keys
    store_id = Column(Integer, ForeignKey('shopify_sync.shopify_stores.id'), nullable=False)

    # Denormalized Tenant Identifier (for fast multi-tenant queries)
    merchant_id = Column(String(255), nullable=False, index=True)

    shopify_webhook_id = Column(BigInteger, unique=True, index=True, nullable=False)

    # Webhook Details
    topic = Column(String(100), nullable=False, index=True)  # e.g., "products/create"
    address = Column(String(500), nullable=False)  # Full webhook URL
    format = Column(String(20), default="json")  # json or xml

    # Status Tracking
    is_active = Column(Integer, default=1)  # 1=active, 0=deleted/inactive
    last_verified_at = Column(DateTime(timezone=True))  # Last time we verified it exists in Shopify

    # Timestamps
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())

    # Relationships
    store = relationship("ShopifyStore", backref="webhooks", foreign_keys=[store_id])

    def __repr__(self):
        return f"<Webhook(topic={self.topic}, merchant_id={self.merchant_id}, shopify_webhook_id={self.shopify_webhook_id})>"


class WebhookDelivery(Base):
    """
    One row per Shopify webhook delivery we have claimed for processing.

    Shopify delivers at-least-once and retries with the same
    X-Shopify-Webhook-Id, so an atomic INSERT ... ON CONFLICT on webhook_id is
    the dedupe gate: only the request whose claim lands does the work. Rows are
    pruned after 7 days by the scheduler (Shopify's retry window is 4 hours).
    Schema: migrations/006_add_webhook_deliveries.sql.
    """
    __tablename__ = "webhook_deliveries"
    __table_args__ = (
        UniqueConstraint("webhook_id", name="uq_webhook_deliveries_webhook_id"),
        Index("idx_webhook_deliveries_received_at", "received_at"),
        {'schema': 'shopify_sync'},
    )

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    webhook_id = Column(String(255), nullable=False)
    topic = Column(String(100), nullable=False)
    shop_domain = Column(String(255), nullable=False)
    received_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    # In flight from claimed_at until processed_at is set; a stale in-flight
    # claim (owner died) can be re-claimed — see app.services.webhook_deliveries.
    claimed_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    processed_at = Column(DateTime(timezone=True), nullable=True)

    def __repr__(self):
        return f"<WebhookDelivery(webhook_id={self.webhook_id}, topic={self.topic})>"
