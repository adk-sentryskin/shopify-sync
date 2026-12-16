"""products/create and products/update: change notification -> fetch latest -> upsert.

Shopify needs a 2xx within 5s, delivers at-least-once and possibly out of
order. So a products/* delivery is treated as "this product changed", not as
the new state:

1. Fetch the product's current state (GET products/{id}.json) under a tight
   timeout and upsert THAT, so the newest prices/variants land in raw_data no
   matter which delivery arrives last.
2. If the fetch fails, fall back to the delivered payload only if it is newer
   than what we store; otherwise skip and let reconciliation catch up.
3. Regenerate the embedding only when the embedded text changed (price is not
   part of it), off the event loop with a hard timeout; on timeout the stored
   vector is kept (ON CONFLICT ... COALESCE in _execute_upsert).

Budget (seconds, measured from the start of the handler):
    fetch <= 1.5  +  embedding <= 2.0  +  DB reserve 0.5  =  4.0  < 5.0
leaving ~1s for HMAC, the two DB round trips and network to Shopify. Each step
is capped by what is left of the 4.0s Deadline, so slow steps can't add up.
"""

import asyncio
import hashlib
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Callable, Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.models import Product, ShopifyStore
from app.services import product_sync, shopify_oauth
from app.services.shopify_tokens import MissingAccessToken, TokenRefreshUnavailable, get_store_access_token

logger = logging.getLogger(__name__)

WEBHOOK_BUDGET_SECONDS = 4.0
FETCH_TIMEOUT_SECONDS = 1.5
EMBED_TIMEOUT_SECONDS = 2.0
DB_RESERVE_SECONDS = 0.5

# Dedicated, small pool for Vertex calls. The SDK call has no timeout of its
# own; asyncio.wait_for stops *waiting* but cannot kill the thread. Bounding
# the pool means hung Vertex calls can exhaust at most these 4 threads (later
# webhooks then time out and keep the old vector) instead of starving the
# default executor / threadpool that DB work runs in.
_EMBED_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="webhook-embed")


class Deadline:
    def __init__(self, total_seconds: float):
        self._end = time.monotonic() + total_seconds

    def remaining(self) -> float:
        return max(0.0, self._end - time.monotonic())

    def cap(self, step_seconds: float) -> float:
        return max(0.0, min(step_seconds, self.remaining()))


def _parse_ts(value: Any) -> Optional[datetime]:
    return product_sync._parse_datetime(value) if isinstance(value, str) else None


def choose_product_payload(
    fetched: Optional[dict],
    fetch_ok: bool,
    delivered: dict,
    stored_updated_at: Optional[datetime],
) -> tuple[Optional[dict], str]:
    """Pick what to write. Returns (payload or None to skip, reason).

    Timestamps compare with >= throughout, matching the SQL guard in
    product_sync._execute_upsert: Shopify's updated_at has 1s resolution, so
    two edits in the same second share a timestamp and the later-arriving one
    must still be allowed to land.
    """
    delivered_at = _parse_ts(delivered.get("updated_at"))

    if fetch_ok:
        if fetched is None:
            return None, "gone_in_shopify"  # 404: deleted since; products/delete owns it
        candidate, reason = fetched, "fetched"
        candidate_at = _parse_ts(fetched.get("updated_at"))
        if delivered_at and candidate_at and delivered_at > candidate_at:
            # The GET served a copy older than the event we were sent (replica
            # lag): the delivered payload is the newer state.
            candidate, reason, candidate_at = delivered, "delivered_newer_than_fetch", delivered_at
        if stored_updated_at and candidate_at and candidate_at < stored_updated_at:
            return None, "stale_fetch"
        return candidate, reason

    if stored_updated_at is None:
        return delivered, "delivered_unknown_product"
    if delivered_at is None:
        return None, "no_timestamp"
    if delivered_at >= stored_updated_at:
        return delivered, "delivered_newer"
    return None, "stale_delivery"


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def embedding_needed(
    stored_raw: Optional[dict],
    stored_has_vector: bool,
    new_payload: dict,
    prepare: Callable[[dict], str],
    stored_hash: Optional[str] = None,
) -> bool:
    """Price/inventory aren't in the embedded text, so a price-only update
    needs no new vector. stored_hash ('' = an earlier attempt timed out) is
    authoritative when present; legacy rows compare text from raw_data."""
    if not stored_has_vector:
        return True
    new_text = prepare(new_payload)
    if stored_hash is not None:
        return stored_hash != text_hash(new_text)
    if not stored_raw:
        return True
    return prepare(stored_raw) != new_text


def _prepare_text(product_data: dict) -> str:
    from app.services.embedding_service import prepare_product_text

    return prepare_product_text(product_data)


def _embedding_service():
    # Looked up at call time so a lazy first init happens inside the bounded
    # worker thread, never on the event loop.
    return product_sync.get_embedding_service()


def _generate_embedding_blocking(text: str):
    svc = _embedding_service()
    return svc.generate_embedding(text) if svc else None


async def generate_embedding_bounded(text: str, timeout: float) -> Optional[list]:  # noqa: ASYNC109 — explicit per-step budget from Deadline
    """Embedding for `text`, or None if it fails or doesn't finish in time."""
    if timeout <= 0:
        return None
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_EMBED_EXECUTOR, _generate_embedding_blocking, text), timeout
        )
    except TimeoutError:
        logger.warning(f"[Webhook] Embedding timed out after {timeout:.1f}s; keeping stored vector")
    except Exception as e:
        logger.warning(f"[Webhook] Embedding failed ({e}); keeping stored vector")
    return None


@dataclass
class ProductContext:
    store_id: int
    merchant_id: str
    shop_domain: str
    token: Optional[str]  # via get_store_access_token
    product_id: int
    exists: bool
    stored_raw: Optional[dict]
    stored_updated_at: Optional[datetime]
    stored_has_vector: bool
    stored_hash: Optional[str] = None
    is_deleted: bool = False


def load_product_context(db: Session, store: ShopifyStore, product_id: int) -> ProductContext:
    """Sync (run in a thread). Plain values only, so nothing ORM-bound crosses
    the await points that follow."""
    row = db.query(
        Product.raw_data, Product.shopify_updated_at, Product.embedding.isnot(None),
        Product.embedding_text_hash, Product.is_deleted,
    ).filter(Product.shopify_product_id == product_id).first()
    try:
        # No inline refresh: it could blow the 5s webhook budget. An expired
        # token means no fetch; the delivered payload is the fallback.
        token = get_store_access_token(db, store, allow_refresh=False)
    except (MissingAccessToken, TokenRefreshUnavailable):
        token = None
    ctx = ProductContext(
        store_id=store.id,
        merchant_id=store.merchant_id,
        shop_domain=store.shop_domain,
        token=token,
        product_id=product_id,
        exists=row is not None,
        stored_raw=row[0] if row else None,
        stored_updated_at=row[1] if row else None,
        stored_has_vector=bool(row[2]) if row else False,
        stored_hash=row[3] if row else None,
        is_deleted=bool(row[4]) if row else False,
    )
    db.commit()  # end the read transaction; return the connection during the fetch
    return ctx


def write_product_payload(
    db: Session,
    ctx: ProductContext,
    payload: dict,
    embedding: Optional[list],
    embedding_text_hash: Optional[str] = None,
) -> bool:
    """Sync (run in a thread). Race- and order-safe single-product upsert.
    Returns False if nothing was written (refused create, or the stored row
    turned out newer by the time the statement ran)."""
    row = product_sync._parse_product_columns(payload)
    if product_sync._is_partial_row(row) and not ctx.exists:
        logger.warning(
            f"[Webhook] Not creating product {ctx.product_id} from an incomplete payload "
            f"(missing {product_sync.missing_product_keys(payload)})"
        )
        return False
    owner = SimpleNamespace(id=ctx.store_id, merchant_id=ctx.merchant_id)
    row["store_id"], row["merchant_id"] = owner.id, owner.merchant_id
    row["embedding"] = embedding  # None -> COALESCE keeps the stored vector
    if embedding_text_hash is not None:
        row["embedding_text_hash"] = embedding_text_hash
    try:
        written = product_sync._execute_upsert(db, [row], only_if_not_older=True)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return written > 0


async def apply_product_change(
    db: Session,
    ctx: ProductContext,
    delivered: dict,
    deadline: Deadline,
    run_sync: Callable,
) -> dict:
    """Async orchestration; every blocking step goes through `run_sync`
    (starlette's run_in_threadpool in the router)."""
    if ctx.is_deleted:
        # Deleted (or GDPR-redacted) locally: Shopify product ids are never
        # reused, so this is a late event for a dead product. Don't resurrect it.
        return {"status": "skipped", "reason": "deleted_locally", "product_id": ctx.product_id}

    fetched, fetch_ok = None, False
    if ctx.token:
        budget = deadline.cap(FETCH_TIMEOUT_SECONDS)
        try:
            fetched = await asyncio.wait_for(
                shopify_oauth.fetch_product(ctx.shop_domain, ctx.token, ctx.product_id, timeout=budget),
                timeout=budget,
            )
            fetch_ok = True
        except Exception as e:  # timeout, 429, 5xx, transport: fall back
            logger.warning(
                f"[Webhook] Fetch of product {ctx.product_id} for {ctx.merchant_id} failed "
                f"({type(e).__name__}: {e}); considering delivered payload"
            )

    payload, source = choose_product_payload(fetched, fetch_ok, delivered, ctx.stored_updated_at)
    if payload is None:
        logger.info(f"[Webhook] Product {ctx.product_id}: skipped ({source})")
        return {"status": "skipped", "reason": source, "product_id": ctx.product_id}

    embedding, new_hash, embedding_state = None, None, "disabled"
    if settings.ENABLE_EMBEDDINGS:
        new_text = _prepare_text(payload)
        if embedding_needed(ctx.stored_raw, ctx.stored_has_vector, payload, _prepare_text, ctx.stored_hash):
            budget = min(EMBED_TIMEOUT_SECONDS, deadline.remaining() - DB_RESERVE_SECONDS)
            embedding = await generate_embedding_bounded(new_text, timeout=budget)
            if embedding:
                new_hash, embedding_state = text_hash(new_text), "regenerated"
            else:
                # Keep the old vector (better than none for search) but mark it
                # stale so the next delivery for this product retries.
                new_hash, embedding_state = "", "kept_stored_stale"
        else:
            new_hash, embedding_state = text_hash(new_text), "unchanged_text"

    written = await run_sync(write_product_payload, db, ctx, payload, embedding, new_hash)
    return {
        "status": "processed" if written else "skipped",
        "source": source,
        "embedding": embedding_state,
        "product_id": ctx.product_id,
    }
