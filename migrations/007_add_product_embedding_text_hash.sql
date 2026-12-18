-- 007_add_product_embedding_text_hash.sql (2026-12-16)
--
-- sha256 of the text a product's embedding was generated from. The
-- products/update webhook compares it with the new payload's text so a
-- price-only change does not call Vertex, and writes '' when an embedding
-- attempt timed out so the next delivery retries instead of leaving a vector
-- that describes old text. NULL = unknown (legacy rows, bulk sync).
--
-- Idempotent. app/schema.py also adds this column at startup if it is missing,
-- because create_all() never adds columns to an existing table.

ALTER TABLE shopify_sync.products
    ADD COLUMN IF NOT EXISTS embedding_text_hash VARCHAR(64);

-- Rollback:
--   ALTER TABLE shopify_sync.products DROP COLUMN IF EXISTS embedding_text_hash;
