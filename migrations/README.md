# Database Migrations

This directory contains SQL migration scripts for database schema changes.

## Migration Order (For Existing Databases)

Run migrations in chronological order:

1. `001_add_webhooks_table.sql` (2025-12-08) - Adds webhooks tracking table
2. `001_add_soft_delete_fields.sql` (2025-12-08) - Adds soft delete to products
3. `002_rename_merchants_to_shopify_stores.sql` (2026-01-13) - Renames merchants → shopify_stores
4. `003_rename_to_store_id_and_denormalize_merchant_id.sql` (2026-01-13) - **BREAKING**: Multi-tenant optimization
5. `004_add_vector_embeddings.sql` (2026-01-13) - Adds pgvector for semantic product search
6. `005_add_orders_table.sql` - Adds agent-attributed orders table
7. `006_add_webhook_deliveries.sql` (2026-12-16) - Webhook delivery dedupe table (X-Shopify-Webhook-Id)
8. `007_add_product_embedding_text_hash.sql` (2026-12-16) - Hash of embedded text (skip re-embedding on price-only updates)
9. `008_add_expiring_token_columns.sql` (2026-12-16) - Expiring offline token columns on `shopify_stores`

## Fresh Installation

For **new databases**, skip migrations and use ORM:

```bash
python init_db.py
```

This creates all tables with the latest schema.

## How to Run Migrations

```bash
# Connect to PostgreSQL
psql -h your-host -U your-user -d your-database

# Run migrations in order
\i migrations/001_add_webhooks_table.sql
\i migrations/001_add_soft_delete_fields.sql
\i migrations/002_rename_merchants_to_shopify_stores.sql
\i migrations/003_rename_to_store_id_and_denormalize_merchant_id.sql
\i migrations/004_add_vector_embeddings.sql
\i migrations/005_add_orders_table.sql
\i migrations/006_add_webhook_deliveries.sql
\i migrations/007_add_product_embedding_text_hash.sql
\i migrations/008_add_expiring_token_columns.sql
```

Or using environment variables:

```bash
# Load from .env
export DB_HOST="your-host"
export DB_USER="your-user"
export DB_NAME="your-database"

# Run migration
psql -h $DB_HOST -U $DB_USER -d $DB_NAME -f migrations/003_rename_to_store_id_and_denormalize_merchant_id.sql
```

## Migration Files

### 001_add_webhooks_table.sql (2025-12-08)
Adds `shopify_sync.webhooks` table for tracking webhook subscriptions with Shopify.

### 001_add_soft_delete_fields.sql (2025-12-08)
Adds `is_deleted` and `deleted_at` columns to products table for soft delete functionality.

### 002_rename_merchants_to_shopify_stores.sql (2026-01-13)
**Breaking Change:** Renames `shopify_sync.merchants` → `shopify_sync.shopify_stores` for clarity.
- Updates all indexes and foreign keys
- No backward compatibility

### 003_rename_to_store_id_and_denormalize_merchant_id.sql (2026-01-13)
**Breaking Change:** Implements industry-standard multi-tenant pattern.

**Changes:**
- `products.merchant_id` (INT FK) → `products.store_id` (INT FK)
- Adds `products.merchant_id` (VARCHAR) - denormalized tenant ID
- `webhooks.merchant_id` (INT FK) → `webhooks.store_id` (INT FK)
- Adds `webhooks.merchant_id` (VARCHAR) - denormalized tenant ID
- Creates triggers to auto-populate denormalized fields

**Benefits:**
- ✅ Eliminates JOINs for tenant queries (massive performance gain)
- ✅ Follows industry patterns (Shopify, Stripe, AWS)
- ✅ Clear semantics: `store_id` = FK, `merchant_id` = tenant ID

**Query Before:**
```sql
SELECT * FROM shopify_sync.products p
JOIN shopify_sync.shopify_stores s ON p.merchant_id = s.id
WHERE s.merchant_id = 'by-kind';
```

**Query After:**
```sql
SELECT * FROM shopify_sync.products
WHERE merchant_id = 'by-kind';  -- No JOIN!
```

## Rollback

**Migration 001 (Webhooks):**
```sql
DROP TABLE IF EXISTS shopify_sync.webhooks CASCADE;
```

**Migration 001 (Soft Delete):**
```sql
DROP INDEX IF EXISTS shopify_sync.idx_products_is_deleted;
ALTER TABLE shopify_sync.products DROP COLUMN IF EXISTS deleted_at;
ALTER TABLE shopify_sync.products DROP COLUMN IF EXISTS is_deleted;
```

**Migration 002 (Rename Table):**
```sql
ALTER TABLE shopify_sync.shopify_stores RENAME TO merchants;
-- Update all code references back to "merchants"
```

**Migration 003 (Store ID):**
Migration 003 is a breaking change with no automatic rollback. Requires manual intervention and code updates.

### 004_add_vector_embeddings.sql (2026-01-13)
Adds vector embedding support for semantic product search using pgvector and Vertex AI.

**Changes:**
- Installs pgvector extension
- Adds `products.embedding` column (vector(768))
- Creates HNSW index for fast cosine similarity search
- Adds helper function for semantic search

**Benefits:**
- ✅ Reduces LLM token usage by 90-95% (300 products → 10-20 relevant)
- ✅ Semantic search (understands meaning, not just keywords)
- ✅ Scales to millions of products
- ✅ Sub-millisecond query performance with HNSW index

**Post-Migration Steps:**
1. Install dependencies: `pip install pgvector google-cloud-aiplatform`
2. Set environment variables: `GCP_PROJECT_ID`, `GOOGLE_APPLICATION_CREDENTIALS`
3. Run backfill script: `python scripts/backfill_embeddings.py`
4. Replace `database_products_loader` with `semantic_product_search` in Langflow

**Example Query:**
```sql
-- Find products similar to "red summer dress"
SELECT * FROM shopify_sync.search_products_semantic(
    'merchant-id',
    (SELECT embedding FROM shopify_sync.products WHERE title ILIKE '%red dress%' LIMIT 1),
    20,  -- max results
    0.5  -- similarity threshold
);
```

### 006_add_webhook_deliveries.sql (2026-12-16)
Adds `shopify_sync.webhook_deliveries`, the dedupe gate for Shopify webhooks.
Shopify delivers at-least-once and retries with the same `X-Shopify-Webhook-Id`;
one atomic `INSERT ... ON CONFLICT (webhook_id) DO UPDATE ... WHERE <stale
in-flight claim> RETURNING id` is the check; a delivery is processed only if a
row came back, and `processed_at` closes the claim. The daily scheduler deletes
rows older than 7 days. Idempotent. Note `Base.metadata.create_all` at app
startup also creates the table if it is missing.

**Rollback:** `DROP TABLE IF EXISTS shopify_sync.webhook_deliveries;`

### 007_add_product_embedding_text_hash.sql (2026-12-16)
Adds nullable `products.embedding_text_hash` (sha256 of the embedded text).
Lets webhooks skip Vertex on price-only updates and retry an embedding that
timed out. Also ensured at app startup (`app/schema.py`).

**Rollback:** `ALTER TABLE shopify_sync.products DROP COLUMN IF EXISTS embedding_text_hash;`

### 008_add_expiring_token_columns.sql (2026-12-16)
Adds `refresh_token` (encrypted), `access_token_expires_at`,
`refresh_token_expires_at`, `token_source` and `needs_reauth INTEGER NOT NULL
DEFAULT 0` to `shopify_stores` for Shopify's expiring offline tokens. Existing
rows keep their legacy token with NULL expiry (candidates for
`scripts/migrate_to_expiring_tokens.py`). Idempotent; also ensured at app
startup (`app/schema.py`).

**Rollback:** see the end of the file. Only safe before
`migrate_to_expiring_tokens.py --apply` has run: after that the refresh tokens
it drops are the only way to keep API access.

## Startup schema guard
`app/schema.py` (`ensure_schema`, called from `app/main.py`) runs
`create_all()` and adds the 007/008 columns and the products unique index if
they are missing. It checks the catalog first and only runs DDL for what is
missing, under `lock_timeout = 5s`: a no-op `ALTER TABLE ... ADD COLUMN IF NOT
EXISTS` still queues for an ACCESS EXCLUSIVE lock and would block every query
on the table behind any open transaction. Running the migrations before the
deploy is still the intended order. Tests: `tests/integration/test_migrations_db.py`.
