-- 008_add_expiring_token_columns.sql (2026-12-16)
--
-- Shopify requires expiring offline Admin API tokens (public apps delisted
-- Jan 1 2027; non-expiring tokens get 403 from Apr 1 2027). An expiring
-- token lasts 60 minutes and comes with a rotating refresh token (90 days).
-- The single read path, app/services/shopify_tokens.py, refreshes ahead of
-- expiry under a row lock so concurrent Cloud Run instances refresh once.
--
--   refresh_token             encrypted like access_token
--   access_token_expires_at   NULL = legacy non-expiring token
--   refresh_token_expires_at
--   token_source              'oauth' | 'custom_app' | NULL (pre-008 row)
--   needs_reauth              1 when Shopify rejected the refresh token;
--                             the merchant must reconnect
--
-- Idempotent: safe to re-run. Matches app.models.ShopifyStore. The app also
-- adds missing columns at startup (app/schema.py), so a deploy can't outrun it.

ALTER TABLE shopify_sync.shopify_stores ADD COLUMN IF NOT EXISTS refresh_token TEXT;
ALTER TABLE shopify_sync.shopify_stores ADD COLUMN IF NOT EXISTS access_token_expires_at TIMESTAMPTZ;
ALTER TABLE shopify_sync.shopify_stores ADD COLUMN IF NOT EXISTS refresh_token_expires_at TIMESTAMPTZ;
ALTER TABLE shopify_sync.shopify_stores ADD COLUMN IF NOT EXISTS token_source VARCHAR(20);
ALTER TABLE shopify_sync.shopify_stores ADD COLUMN IF NOT EXISTS needs_reauth INTEGER NOT NULL DEFAULT 0;

-- Rollback:
--   ALTER TABLE shopify_sync.shopify_stores
--     DROP COLUMN IF EXISTS refresh_token,
--     DROP COLUMN IF EXISTS access_token_expires_at,
--     DROP COLUMN IF EXISTS refresh_token_expires_at,
--     DROP COLUMN IF EXISTS token_source,
--     DROP COLUMN IF EXISTS needs_reauth;
