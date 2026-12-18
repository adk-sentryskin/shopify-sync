"""Shopify webhook receivers (+ admin endpoints for subscription management).

Delivery contract (Shopify): answer 2xx within 5 seconds; deliveries are
at-least-once and may arrive out of order; non-2xx/timeouts are retried 8 times
over 4 hours, and a subscription that keeps failing is removed. So every topic
handler here:

- verifies HMAC first (401 on a bad signature — the only auth failure);
- never blocks the event loop (sync DB work runs in the threadpool; handlers
  without network I/O are plain `def`, which FastAPI runs in the threadpool);
- acknowledges unknown/inactive shops, malformed bodies, duplicates and
  data-level processing errors with 200 + a log line — none of those can
  succeed on a retry, and reconciliation is the backstop;
- answers 503 only when the database itself is unreachable, so Shopify's retry
  can deliver the change once it is back (the dedupe claim is released first).

Enforced by WEBHOOK-NON-2XX and ASYNC-SYNC-DB in scripts/lint_invariants.py.
"""

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Callable, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import Order, Product, ShopifyStore, Webhook
from app.services import product_webhooks
from app.services.order_persistence import (
    delete_orders_for_merchant,
    upsert_order,
)
from app.services.scope_reconciliation import (
    apply_scope_update,
    provision_order_access_background,
)
from app.services.shopify_tokens import aget_store_access_token, clear_tokens, has_stored_token
from app.services.webhook_deliveries import (
    TRANSIENT_DB_ERRORS,
    Claim,
    claim_delivery,
    find_store,
    mark_delivered,
    release_delivery,
)
from app.services.webhook_manager import delete_webhook, list_webhooks, register_webhooks, sync_webhooks
from app.utils.webhook_verification import verify_webhook

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/webhooks", tags=["Webhooks"])


async def verify_shopify_webhook(
    request: Request,
    x_shopify_hmac_sha256: Optional[str] = Header(None, alias="X-Shopify-Hmac-SHA256"),
    x_shopify_shop_domain: Optional[str] = Header(None, alias="X-Shopify-Shop-Domain"),
    x_shopify_topic: Optional[str] = Header(None, alias="X-Shopify-Topic"),
    x_shopify_webhook_id: Optional[str] = Header(None, alias="X-Shopify-Webhook-Id"),
    x_shopify_triggered_at: Optional[str] = Header(None, alias="X-Shopify-Triggered-At"),
):
    """
    Dependency to verify Shopify webhook authenticity

    Verifies HMAC signature using X-Shopify-Hmac-SHA256 header.
    Returns 401 Unauthorized if signature is invalid (required by Shopify review).
    """
    # Read raw body for HMAC verification
    body = await request.body()

    # Verify HMAC signature is present
    if not x_shopify_hmac_sha256:
        logger.warning("Webhook request missing X-Shopify-Hmac-SHA256 header")
        raise HTTPException(
            status_code=401,
            detail="Missing webhook signature"
        )

    # Verify HMAC signature
    if not verify_webhook(body, x_shopify_hmac_sha256):
        logger.warning(f"Webhook HMAC verification failed for topic: {x_shopify_topic}")
        raise HTTPException(
            status_code=401,
            detail="Invalid webhook signature"
        )

    # Note: shop_domain may be missing during Shopify automated testing
    # Use a default value if missing, but log the warning
    if not x_shopify_shop_domain:
        logger.warning("Webhook request missing X-Shopify-Shop-Domain header (may be test request)")
        x_shopify_shop_domain = "test.myshopify.com"  # Default for automated tests

    logger.debug(f"Webhook verified successfully: topic={x_shopify_topic}, shop={x_shopify_shop_domain}")

    return {
        # Signed by Shopify, so not attacker-controlled; decode leniently and
        # let JSON parsing decide whether it is usable.
        "body": body.decode("utf-8", errors="replace"),
        "shop_domain": x_shopify_shop_domain,
        "topic": x_shopify_topic,
        "webhook_id": x_shopify_webhook_id,
        "triggered_at": x_shopify_triggered_at,
    }


# ---------------------------------------------------------------------------
# Delivery plumbing
# ---------------------------------------------------------------------------

@dataclass
class Delivery:
    topic: str
    shop_domain: str
    webhook_id: Optional[str]
    payload: Any
    claimed: bool = False


def _ack(status: str, delivery: Optional[Delivery] = None, **extra) -> dict:
    out = {"status": status}
    if delivery is not None:
        out["topic"] = delivery.topic
        out["shop_domain"] = delivery.shop_domain
    out.update(extra)
    return out


def _delivery(webhook_data: dict, topic: str) -> Delivery:
    try:
        payload = json.loads(webhook_data["body"])
    except (json.JSONDecodeError, TypeError):
        payload = None
    return Delivery(
        topic=webhook_data.get("topic") or topic,
        shop_domain=webhook_data["shop_domain"],
        webhook_id=webhook_data.get("webhook_id"),
        payload=payload,
    )


def _gate(db: Session, delivery: Delivery, *, active_only: bool) -> tuple[Optional[ShopifyStore], Optional[dict]]:
    """Sync. Returns (store, None) when the delivery should be processed, or
    (None, ack) when it should just be acknowledged. Raises 503 when another
    attempt of the same delivery is still in flight: acking it as a duplicate
    would lose the event if that attempt then fails."""
    if not isinstance(delivery.payload, dict):
        logger.warning(f"[Webhook {delivery.topic}] {delivery.shop_domain}: body is not a JSON object; acked")
        return None, _ack("ignored", delivery, reason="invalid_json")

    store = find_store(db, delivery.shop_domain, active_only=active_only)
    if store is None:
        # Not an error for Shopify to retry: uninstalled/inactive shop, or a
        # delivery racing an install. Log so state drift is visible.
        logger.warning(f"[Webhook {delivery.topic}] No {'active ' if active_only else ''}store for {delivery.shop_domain}; acked")
        return None, _ack("ignored", delivery, reason="unknown_or_inactive_shop")

    if delivery.webhook_id:
        claim = claim_delivery(db, delivery.webhook_id, delivery.topic, delivery.shop_domain)
        if claim is Claim.DONE:
            logger.info(f"[Webhook {delivery.topic}] Duplicate delivery {delivery.webhook_id}; acked")
            return None, _ack("duplicate", delivery, webhook_id=delivery.webhook_id)
        if claim is Claim.IN_FLIGHT:
            logger.info(f"[Webhook {delivery.topic}] Delivery {delivery.webhook_id} in flight elsewhere; retry later")
            raise HTTPException(status_code=503, detail="Delivery is being processed; retry later")
        delivery.claimed = True
    return store, None


def _gate_failure(delivery: Delivery, exc: Exception) -> HTTPException:
    """Nothing has been processed yet and the DB (or its schema) is the
    problem — e.g. unreachable, or deployed before migration 006 ran. A retry
    can succeed, so ask for one rather than acking and dropping the event."""
    logger.error(f"[Webhook {delivery.topic}] Could not open delivery for {delivery.shop_domain}: {exc}")
    return HTTPException(status_code=503, detail="Temporarily unable to process; please retry")


def _close_delivery(db: Session, delivery: Delivery) -> None:
    """Sync. Mark the claim done so later retries are acked as duplicates."""
    if delivery.claimed and delivery.webhook_id:
        mark_delivered(db, delivery.webhook_id)


def _close_delivery_quietly(db: Session, delivery: Delivery) -> None:
    try:
        _rollback_quietly(db)
        _close_delivery(db, delivery)
    except Exception:
        logger.warning(f"[Webhook {delivery.topic}] Could not close delivery {delivery.webhook_id}", exc_info=True)


def _transient_failure(db: Session, delivery: Delivery, exc: Exception) -> HTTPException:
    """Sync. Log, release the dedupe claim so the retry is processed, and
    build the 503 for Shopify to retry."""
    logger.error(f"[Webhook {delivery.topic}] Database unavailable for {delivery.shop_domain}: {exc}")
    if delivery.claimed and delivery.webhook_id:
        release_delivery(db, delivery.webhook_id)
    return HTTPException(status_code=503, detail="Temporarily unable to process; please retry")


def _rollback_quietly(db: Session) -> None:
    try:
        db.rollback()
    except Exception:
        logger.debug("rollback failed", exc_info=True)


def _handle_sync(
    db: Session,
    webhook_data: dict,
    topic: str,
    work: Callable[[Session, ShopifyStore, dict], dict],
    *,
    active_only: bool = True,
) -> dict:
    """Run a sync topic handler with the shared ack/dedupe/error policy.
    Called from plain `def` handlers, i.e. already in the threadpool."""
    delivery = _delivery(webhook_data, topic)
    try:
        store, ack = _gate(db, delivery, active_only=active_only)
    except SQLAlchemyError as e:
        _rollback_quietly(db)
        raise _gate_failure(delivery, e) from e
    if ack is not None:
        return ack

    try:
        result = work(db, store, delivery.payload)
        _close_delivery(db, delivery)
        return result
    except TRANSIENT_DB_ERRORS as e:
        _rollback_quietly(db)
        raise _transient_failure(db, delivery, e) from e
    except Exception:
        logger.exception(f"[Webhook {delivery.topic}] Processing failed for {delivery.shop_domain}; acked")
        _close_delivery_quietly(db, delivery)  # acked: a retry would fail the same way
        return _ack("error_logged", delivery)


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------

async def _product_change(db: Session, webhook_data: dict, topic: str) -> dict:
    """products/create and products/update: see app.services.product_webhooks."""
    deadline = product_webhooks.Deadline(product_webhooks.WEBHOOK_BUDGET_SECONDS)
    delivery = _delivery(webhook_data, topic)
    try:
        store, ack = await run_in_threadpool(_gate, db, delivery, active_only=True)
    except SQLAlchemyError as e:
        await run_in_threadpool(_rollback_quietly, db)
        raise _gate_failure(delivery, e) from e
    if ack is not None:
        return ack

    try:
        product_id = delivery.payload.get("id")
        if not isinstance(product_id, int):
            logger.warning(f"[Webhook {topic}] {delivery.shop_domain}: payload has no product id; acked")
            await run_in_threadpool(_close_delivery, db, delivery)
            return _ack("ignored", delivery, reason="no_product_id")
        ctx = await run_in_threadpool(product_webhooks.load_product_context, db, store, product_id)
        result = await product_webhooks.apply_product_change(
            db, ctx, delivery.payload, deadline, run_in_threadpool
        )
        await run_in_threadpool(_close_delivery, db, delivery)
        logger.info(f"[Webhook {topic}] {ctx.merchant_id} product {product_id}: {result}")
        return {**_ack(result.pop("status"), delivery), **result}
    except TRANSIENT_DB_ERRORS as e:
        await run_in_threadpool(_rollback_quietly, db)
        raise await run_in_threadpool(_transient_failure, db, delivery, e) from e
    except Exception:
        logger.exception(f"[Webhook {topic}] Processing failed for {delivery.shop_domain}; acked")
        await run_in_threadpool(_close_delivery_quietly, db, delivery)
        return _ack("error_logged", delivery)


@router.post("/products/create")
async def product_create_webhook(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """products/create — a change notification; the current product is fetched."""
    return await _product_change(db, webhook_data, "products/create")


@router.post("/products/update")
async def product_update_webhook(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """products/update — a change notification; the current product is fetched,
    so the newest prices/variants land in raw_data regardless of ordering."""
    return await _product_change(db, webhook_data, "products/update")


def _soft_delete_product(db: Session, store: ShopifyStore, payload: dict) -> dict:
    product_id = payload.get("id")
    product = db.query(Product).filter(
        Product.shopify_product_id == product_id,
        Product.merchant_id == store.merchant_id,
    ).first()
    if product is None:
        return {"status": "success", "message": "Product not stored (never synced or already deleted)",
                "product_id": product_id}
    product.is_deleted = 1
    product.status = "deleted"
    product.deleted_at = datetime.now(UTC)
    db.commit()
    return {"status": "success", "message": "Product soft deleted", "product_id": product_id}


@router.post("/products/delete")
def product_delete_webhook(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """products/delete — soft delete (is_deleted=1)."""
    return _handle_sync(db, webhook_data, "products/delete", _soft_delete_product)


# ---------------------------------------------------------------------------
# Orders
# ---------------------------------------------------------------------------

def _order_event(event_type: str) -> Callable[[Session, ShopifyStore, dict], dict]:
    """Persist the order only if it carries agent attribution (`_chekout_ai_*`);
    non-attributed orders are acknowledged and dropped."""

    def work(db: Session, store: ShopifyStore, order_data: dict) -> dict:
        persisted = upsert_order(db, store, order_data, event_type=event_type)
        if persisted is None:
            logger.info(
                f"[Order {event_type}] {store.merchant_id}: order {order_data.get('id')} not agent-attributed, skipped"
            )
        return {
            "status": "success",
            "attributed": persisted is not None,
            "order_id": order_data.get("id"),
            "event_type": event_type,
        }

    return work


@router.post("/orders/create")
def order_create_webhook(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """orders/create. Subscribed only when the merchant granted read_orders."""
    return _handle_sync(db, webhook_data, "orders/create", _order_event("create"))


@router.post("/orders/updated")
def order_updated_webhook(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """orders/updated (refunds, status changes, etc.)."""
    return _handle_sync(db, webhook_data, "orders/updated", _order_event("update"))


@router.post("/orders/cancelled")
def order_cancelled_webhook(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """orders/cancelled."""
    return _handle_sync(db, webhook_data, "orders/cancelled", _order_event("cancel"))


# ---------------------------------------------------------------------------
# App lifecycle
# ---------------------------------------------------------------------------

@router.post("/app/scopes_update")
def app_scopes_update_webhook(
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """
    Handle Shopify app/scopes_update webhook.

    Fires when a merchant grants or revokes access scopes — notably when they
    enable the optional read_orders scope via the managed-install flow, which
    does NOT hit /oauth/complete. Payload carries the full current scope set,
    so we update merchant.scope directly (no Shopify round-trip) and, the first
    time read_orders appears, provision order access (webhooks + backfill).
    """

    def work(db: Session, store: ShopifyStore, payload: dict) -> dict:
        # `current` is the list of scope handles now granted. Tolerate both an
        # array and a comma-separated string across API versions.
        current = payload.get("current", [])
        if isinstance(current, str):
            current = current.split(",")
        _changed, newly_granted = apply_scope_update(db, store, current)
        if newly_granted:
            logger.info(f"[Scopes Update] read_orders newly granted for {store.merchant_id} — provisioning")
            background_tasks.add_task(provision_order_access_background, store.id)
        return {"status": "success", "merchant_id": store.merchant_id, "read_orders_newly_granted": newly_granted}

    return _handle_sync(db, webhook_data, "app/scopes_update", work)


def _parse_header_time(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _uninstall_work(triggered_at: Optional[datetime]) -> Callable[[Session, ShopifyStore, dict], dict]:
    def work(db: Session, store: ShopifyStore, payload: dict) -> dict:
        # A delayed/retried uninstall must not undo a reinstall that happened
        # after it: OAuth sets a fresh token (bumping updated_at) and is_active.
        # A reinstall always clears needs_reauth; a refresh Shopify rejected
        # after the uninstall sets it (and bumps updated_at too), so that
        # store is not reinstalled and the uninstall must still apply.
        if (triggered_at and store.is_active == 1 and not store.needs_reauth
                and store.updated_at and store.updated_at > triggered_at):
            logger.warning(f"[Uninstalled] {store.merchant_id}: store changed at {store.updated_at.isoformat()}, "
                           f"after this uninstall ({triggered_at.isoformat()}); treating as reinstalled, ignored")
            return {"status": "ignored", "reason": "reinstalled_since", "merchant_id": store.merchant_id}
        return _uninstall_store(db, store, payload)

    return work


def _uninstall_store(db: Session, store: ShopifyStore, payload: dict) -> dict:
    """Shopify revokes the token and deletes our subscriptions on uninstall.
    Mirror that locally; product/order data stays until shop/redact (48h)."""
    store.is_active = 0
    clear_tokens(store)  # revoked by Shopify; never use it again
    webhooks_deactivated = db.query(Webhook).filter(Webhook.store_id == store.id).update(
        {"is_active": 0}, synchronize_session=False
    )
    db.commit()
    logger.info(f"[Uninstalled] {store.merchant_id}: store deactivated, token cleared, "
                f"{webhooks_deactivated} webhook rows deactivated")
    return {"status": "success", "merchant_id": store.merchant_id}


@router.post("/app/uninstalled")
def app_uninstalled_webhook(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """app/uninstalled — mark the store inactive and clear its token."""
    triggered_at = _parse_header_time(webhook_data.get("triggered_at"))
    return _handle_sync(db, webhook_data, "app/uninstalled", _uninstall_work(triggered_at), active_only=False)


# ---------------------------------------------------------------------------
# Compliance (GDPR/CCPA). Must 200 on receipt; 401 on bad HMAC (dependency).
# Stores are looked up regardless of is_active: shop/redact arrives 48h after
# app/uninstalled has already deactivated the store.
# ---------------------------------------------------------------------------

def _customer_data_request(db: Session, store: ShopifyStore, payload: dict) -> dict:
    logger.info(
        f"[GDPR] Customer data request for merchant_id={store.merchant_id}: "
        f"shop_id={payload.get('shop_id')}, customer_id={(payload.get('customer') or {}).get('id')}, "
        f"orders_requested={payload.get('orders_requested', [])}"
    )
    # TODO: export customer data to the store owner within 30 days. We hold no
    # customer PII (Level 1 attestation); attributed orders are the only link.
    return {"status": "success", "message": "Customer data request acknowledged"}


def _customer_redact(db: Session, store: ShopifyStore, payload: dict) -> dict:
    customer_id = (payload.get("customer") or {}).get("id")
    orders_to_redact = payload.get("orders_to_redact") or []
    logger.info(f"[GDPR] Customer redact for merchant_id={store.merchant_id}: "
                f"customer_id={customer_id}, orders={orders_to_redact}")
    deleted = 0
    if orders_to_redact:
        # The only customer-linked rows we hold are agent-attributed orders.
        deleted = db.query(Order).filter(
            Order.shopify_order_id.in_(orders_to_redact),
            Order.store_id == store.id,
        ).delete(synchronize_session=False)
        db.commit()
    logger.info(f"[GDPR] Deleted {deleted} orders for customer redact")
    return {"status": "success", "message": "Customer redact request acknowledged", "customer_id": customer_id}


def _shop_redact(db: Session, store: ShopifyStore, payload: dict) -> dict:
    logger.info(f"[GDPR] Shop redact for merchant_id={store.merchant_id}, shop_id={payload.get('shop_id')}")
    # products.merchant_id is the VARCHAR tenant id — compare with
    # store.merchant_id, never the integer store.id (fixed in 2e7c541).
    products_redacted = db.query(Product).filter(
        Product.merchant_id == store.merchant_id
    ).update({
        "is_deleted": 1,
        "status": "redacted",
        "deleted_at": datetime.now(UTC),
    })
    # Hard-delete attributed orders — the PCD attestation says we erase order
    # data on uninstall.
    orders_deleted = delete_orders_for_merchant(db, store.id)
    db.query(Webhook).filter(Webhook.store_id == store.id).update({"is_active": 0})
    store.is_active = 0
    clear_tokens(store)
    db.commit()
    logger.info(f"[GDPR] Shop redact complete: {products_redacted} products redacted, {orders_deleted} orders deleted")
    return {"status": "success", "message": "Shop redact request processed"}


_COMPLIANCE_HANDLERS = {
    "customers/data_request": _customer_data_request,
    "customers/redact": _customer_redact,
    "shop/redact": _shop_redact,
}


@router.post("/compliance")
def compliance_webhook_router(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """
    Single endpoint for all compliance topics (shopify.app.toml
    compliance_topics), routed on X-Shopify-Topic.
    """
    topic = webhook_data.get("topic")
    handler = _COMPLIANCE_HANDLERS.get(topic or "")
    if handler is None:
        logger.warning(f"[GDPR] Unknown compliance webhook topic: {topic!r}; acked")
        return {"status": "ignored", "reason": "unknown_topic", "topic": topic}
    return _handle_sync(db, webhook_data, topic, handler, active_only=False)


@router.post("/customers/data_request")
def customers_data_request_webhook(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """customers/data_request (GDPR)."""
    return _handle_sync(db, webhook_data, "customers/data_request", _customer_data_request, active_only=False)


@router.post("/customers/redact")
def customers_redact_webhook(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """customers/redact (GDPR)."""
    return _handle_sync(db, webhook_data, "customers/redact", _customer_redact, active_only=False)


@router.post("/shop/redact")
def shop_redact_webhook(
    db: Session = Depends(get_db),
    webhook_data: dict = Depends(verify_shopify_webhook),
):
    """shop/redact (GDPR) — 48h after uninstall: erase this shop's data."""
    return _handle_sync(db, webhook_data, "shop/redact", _shop_redact, active_only=False)


@router.get("/")
async def webhook_info():
    """
    Information about available webhooks
    """
    return {
        "webhooks": [
            {
                "topic": "products/create",
                "endpoint": "/api/webhooks/products/create",
                "description": "Triggered when a product is created"
            },
            {
                "topic": "products/update",
                "endpoint": "/api/webhooks/products/update",
                "description": "Triggered when a product is updated"
            },
            {
                "topic": "products/delete",
                "endpoint": "/api/webhooks/products/delete",
                "description": "Triggered when a product is deleted"
            },
            {
                "topic": "app/uninstalled",
                "endpoint": "/api/webhooks/app/uninstalled",
                "description": "Marks the store inactive and clears its token"
            },
            {
                "topic": "customers/data_request",
                "endpoint": "/api/webhooks/customers/data_request",
                "description": "GDPR: Triggered when a customer requests their data"
            },
            {
                "topic": "customers/redact",
                "endpoint": "/api/webhooks/customers/redact",
                "description": "GDPR: Triggered when customer data should be deleted"
            },
            {
                "topic": "shop/redact",
                "endpoint": "/api/webhooks/shop/redact",
                "description": "GDPR: Triggered 48h after app uninstall to delete shop data"
            }
        ],
        "setup": {
            "automatic": "Product webhooks are automatically registered during OAuth flow",
            "compliance": "GDPR webhooks must be configured in Shopify Partner Dashboard under App Setup",
            "manual_registration": "Use POST /api/webhooks/register?merchant_id=<id> to manually register product webhooks",
            "verification": "All webhooks are automatically verified using HMAC signatures"
        }
    }


@router.post("/register")
async def register_webhooks_endpoint(
    merchant_id: str = Query(..., description="ShopifyStore ID to register webhooks for"),
    db: Session = Depends(get_db)
):
    """
    Manually register/update webhooks for a merchant

    Webhooks are automatically registered during OAuth.
    This endpoint allows manual re-registration if needed (e.g., after webhook deletion or URL changes).

    Query Parameters:
        - merchant_id: Unique merchant identifier

    Returns:
        List of webhook registration results
    """
    merchant = db.query(ShopifyStore).filter(
        ShopifyStore.merchant_id == merchant_id,
        ShopifyStore.is_active == 1
    ).first()

    if not merchant:
        raise HTTPException(
            status_code=404,
            detail="ShopifyStore not found or not active"
        )

    if not has_stored_token(merchant):
        raise HTTPException(
            status_code=400,
            detail="ShopifyStore has no access token. Complete OAuth first."
        )

    # Outside the try: TokenNeedsReauth/TokenRefreshUnavailable must reach the
    # app's handlers (409/503), not the generic 500 below.
    access_token = await aget_store_access_token(db, merchant)
    try:
        results = await register_webhooks(merchant.shop_domain, access_token, db, merchant.id)

        return {
            "status": "success",
            "merchant_id": merchant_id,
            "shop_domain": merchant.shop_domain,
            "webhooks": results
        }
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to register webhooks: {str(e)}"
        )


@router.get("/list")
async def list_webhooks_endpoint(
    merchant_id: str = Query(..., description="ShopifyStore ID to list webhooks for"),
    db: Session = Depends(get_db)
):
    """
    List all registered webhooks for a merchant from Shopify

    Query Parameters:
        - merchant_id: Unique merchant identifier

    Returns:
        List of all webhooks currently registered in Shopify for this merchant
    """
    merchant = db.query(ShopifyStore).filter(
        ShopifyStore.merchant_id == merchant_id,
        ShopifyStore.is_active == 1
    ).first()

    if not merchant:
        raise HTTPException(
            status_code=404,
            detail="ShopifyStore not found or not active"
        )

    if not has_stored_token(merchant):
        raise HTTPException(
            status_code=400,
            detail="ShopifyStore has no access token. Complete OAuth first."
        )

    # Outside the try: TokenNeedsReauth/TokenRefreshUnavailable must reach the
    # app's handlers (409/503), not the generic 500 below.
    access_token = await aget_store_access_token(db, merchant)
    try:
        webhooks = await list_webhooks(merchant.shop_domain, access_token)

        return {
            "status": "success",
            "merchant_id": merchant_id,
            "shop_domain": merchant.shop_domain,
            "webhook_count": len(webhooks),
            "webhooks": webhooks
        }
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to list webhooks: {str(e)}"
        )


@router.delete("/delete/{webhook_id}")
async def delete_webhook_endpoint(
    webhook_id: int,
    merchant_id: str = Query(..., description="ShopifyStore ID that owns the webhook"),
    db: Session = Depends(get_db)
):
    """
    Delete a specific webhook subscription

    Path Parameters:
        - webhook_id: Shopify webhook ID to delete

    Query Parameters:
        - merchant_id: Unique merchant identifier

    Returns:
        Deletion confirmation
    """
    merchant = db.query(ShopifyStore).filter(
        ShopifyStore.merchant_id == merchant_id,
        ShopifyStore.is_active == 1
    ).first()

    if not merchant:
        raise HTTPException(
            status_code=404,
            detail="ShopifyStore not found or not active"
        )

    if not has_stored_token(merchant):
        raise HTTPException(
            status_code=400,
            detail="ShopifyStore has no access token. Complete OAuth first."
        )

    # Outside the try: TokenNeedsReauth/TokenRefreshUnavailable must reach the
    # app's handlers (409/503), not the generic 500 below.
    access_token = await aget_store_access_token(db, merchant)
    try:
        await delete_webhook(merchant.shop_domain, access_token, webhook_id, db)

        return {
            "status": "success",
            "message": "Webhook deleted successfully (marked as inactive in database)",
            "webhook_id": webhook_id,
            "merchant_id": merchant_id
        }
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to delete webhook: {str(e)}"
        )


@router.post("/sync")
async def sync_webhooks_endpoint(
    merchant_id: str = Query(..., description="ShopifyStore ID to sync webhooks for"),
    db: Session = Depends(get_db)
):
    """
    Sync webhooks between database and Shopify

    Detects and fixes drift:
    - Marks webhooks as inactive if deleted from Shopify
    - Discovers webhooks created outside this app

    Query Parameters:
        - merchant_id: Unique merchant identifier

    Returns:
        Sync results with counts
    """
    merchant = db.query(ShopifyStore).filter(
        ShopifyStore.merchant_id == merchant_id,
        ShopifyStore.is_active == 1
    ).first()

    if not merchant:
        raise HTTPException(
            status_code=404,
            detail="ShopifyStore not found or not active"
        )

    if not has_stored_token(merchant):
        raise HTTPException(
            status_code=400,
            detail="ShopifyStore has no access token. Complete OAuth first."
        )

    # Outside the try: TokenNeedsReauth/TokenRefreshUnavailable must reach the
    # app's handlers (409/503), not the generic 500 below.
    access_token = await aget_store_access_token(db, merchant)
    try:
        sync_results = await sync_webhooks(merchant.shop_domain, access_token, db, merchant.id)

        return {
            **sync_results,
            "merchant_id": merchant_id,
            "shop_domain": merchant.shop_domain
        }
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to sync webhooks: {str(e)}"
        )
