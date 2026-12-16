"""Shopify webhook delivery bookkeeping: store lookup, dedupe gate, retention.

All functions are synchronous (SQLAlchemy); async callers must run them in a
thread (see the ASYNC-SYNC-DB invariant).

Dedupe gate. A delivery row is *in flight* from claim until mark_delivered()
sets processed_at. The claim is a single atomic statement:

    INSERT ... ON CONFLICT (webhook_id) DO UPDATE SET claimed_at = now()
        WHERE processed_at IS NULL AND claimed_at < now() - CLAIM_TTL
    RETURNING id

so "the insert is the check": exactly one request wins, and a claim whose
owner died or failed (e.g. the DB went away mid-request and the release could
not be written) expires and can be re-claimed by Shopify's next retry instead
of turning every retry into a false "duplicate".
"""

import enum
import logging
from datetime import UTC, datetime, timedelta
from typing import Optional

from sqlalchemy import text
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.orm import Session

from app.models import ShopifyStore, WebhookDelivery

logger = logging.getLogger(__name__)

DELIVERY_RETENTION_DAYS = 7
# Longer than any single attempt can run (5s Shopify window; worst case a 30s
# pool wait), shorter than Shopify's retry spacing after the first few retries.
CLAIM_TTL_SECONDS = 60

# Failures where the database itself is unreachable/saturated, not where the
# data is bad. Processing errors of these types are answered with 503 so that
# Shopify retries; everything else is logged and acknowledged.
TRANSIENT_DB_ERRORS = (OperationalError, InterfaceError, PoolTimeoutError)


class Claim(enum.Enum):
    CLAIMED = "claimed"        # process it
    DONE = "done"              # already processed: ack as duplicate
    IN_FLIGHT = "in_flight"    # another attempt is processing it right now


_CLAIM_SQL = text(
    """
    INSERT INTO shopify_sync.webhook_deliveries (webhook_id, topic, shop_domain, received_at, claimed_at)
    VALUES (:webhook_id, :topic, :shop_domain, now(), now())
    ON CONFLICT (webhook_id) DO UPDATE SET claimed_at = now()
        WHERE webhook_deliveries.processed_at IS NULL
          AND webhook_deliveries.claimed_at < now() - make_interval(secs => :ttl)
    RETURNING id
    """
)


def find_store(db: Session, shop_domain: str, *, active_only: bool = True) -> Optional[ShopifyStore]:
    filters = [ShopifyStore.shop_domain == shop_domain]
    if active_only:
        filters.append(ShopifyStore.is_active == 1)
    return db.query(ShopifyStore).filter(*filters).first()


def claim_delivery(db: Session, webhook_id: str, topic: str, shop_domain: str) -> Claim:
    """Try to take ownership of a delivery. Commits immediately so the claim is
    visible to concurrent requests and the connection returns to the pool."""
    inserted_id = db.execute(
        _CLAIM_SQL,
        {"webhook_id": webhook_id, "topic": topic or "", "shop_domain": shop_domain or "",
         "ttl": CLAIM_TTL_SECONDS},
    ).scalar()
    if inserted_id is not None:
        db.commit()
        return Claim.CLAIMED
    processed_at = db.query(WebhookDelivery.processed_at).filter(
        WebhookDelivery.webhook_id == webhook_id
    ).scalar()
    db.commit()
    return Claim.DONE if processed_at is not None else Claim.IN_FLIGHT


def mark_delivered(db: Session, webhook_id: str) -> None:
    """Close the claim: later retries of this delivery are duplicates.
    Also used when a data-level error is acknowledged (no retry wanted)."""
    db.query(WebhookDelivery).filter(WebhookDelivery.webhook_id == webhook_id).update(
        {"processed_at": datetime.now(UTC)}, synchronize_session=False
    )
    db.commit()


def release_delivery(db: Session, webhook_id: str) -> None:
    """Undo a claim so Shopify's retry is processed (503 path). Best effort: if
    the DB is down this fails too, and the claim TTL makes it re-claimable."""
    try:
        db.rollback()
        db.query(WebhookDelivery).filter(
            WebhookDelivery.webhook_id == webhook_id,
            WebhookDelivery.processed_at.is_(None),
        ).delete(synchronize_session=False)
        db.commit()
    except Exception as e:
        logger.warning(f"[Webhook] Could not release delivery {webhook_id} (claim expires in "
                       f"{CLAIM_TTL_SECONDS}s): {e}")


def prune_webhook_deliveries(db: Session, retention_days: int = DELIVERY_RETENTION_DAYS) -> int:
    cutoff = datetime.now(UTC) - timedelta(days=retention_days)
    deleted = db.query(WebhookDelivery).filter(WebhookDelivery.received_at < cutoff).delete(
        synchronize_session=False
    )
    db.commit()
    logger.info(f"[Webhook Deliveries] Pruned {deleted} rows older than {retention_days} days")
    return deleted
