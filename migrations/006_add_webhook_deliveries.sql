-- 006_add_webhook_deliveries.sql (2026-12-16)
--
-- Dedupe gate for Shopify webhook deliveries (at-least-once, retried with the
-- same X-Shopify-Webhook-Id). The handler claims a delivery with one atomic
--   INSERT ... ON CONFLICT (webhook_id) DO UPDATE SET claimed_at = now()
--     WHERE processed_at IS NULL AND claimed_at < now() - 60s  RETURNING id
-- and processes it only when a row came back; processed_at closes the claim.
-- A stale in-flight claim (attempt died) can be re-claimed by a retry. Rows
-- older than 7 days are deleted by the daily scheduler job (Shopify retries
-- for 4 hours).
--
-- Idempotent: safe to re-run. Matches app.models.WebhookDelivery.

CREATE TABLE IF NOT EXISTS shopify_sync.webhook_deliveries (
    id          BIGSERIAL PRIMARY KEY,
    webhook_id  VARCHAR(255) NOT NULL,
    topic       VARCHAR(100) NOT NULL,
    shop_domain VARCHAR(255) NOT NULL,
    received_at TIMESTAMPTZ  NOT NULL DEFAULT now(),
    claimed_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    processed_at TIMESTAMPTZ,
    CONSTRAINT uq_webhook_deliveries_webhook_id UNIQUE (webhook_id)
);

CREATE INDEX IF NOT EXISTS idx_webhook_deliveries_received_at
    ON shopify_sync.webhook_deliveries (received_at);

-- Rollback:
--   DROP TABLE IF EXISTS shopify_sync.webhook_deliveries;
