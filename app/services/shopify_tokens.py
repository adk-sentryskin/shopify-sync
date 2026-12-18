"""The one read/write path for a store's Shopify Admin API access token.

Every caller that needs a token to talk to Shopify goes through
get_store_access_token() / aget_store_access_token(). Enforced by the
TOKEN-VIA-GETTER invariant (scripts/lint_invariants.py).

Expiring offline tokens (Shopify requirement, Jan 1 2027):
- An expiring token lives 60 minutes (`expires_in`) and comes with a refresh
  token that lives 90 days (`refresh_token_expires_in`). Each refresh returns
  a NEW refresh token (rotation); the presented one stays usable until the new
  one is used, so a lost refresh response is recoverable by refreshing again.
- We refresh ahead of expiry (REFRESH_MARGIN) so a token handed to a caller
  outlives any single sync we run, and we refresh under a row lock
  (SELECT ... FOR UPDATE) in our own session, so N Cloud Run instances that
  notice expiry together produce one refresh, not N racing rotations.
- A refresh Shopify rejects (401/400) marks the store needs_reauth: the
  merchant has to reconnect. Anything else (timeouts, 5xx, 429) is transient:
  hand back the current token if it is still valid, else raise
  TokenRefreshUnavailable and let the caller fail softly.
- Legacy non-expiring tokens (expiry NULL) and merchants' custom-app tokens
  are returned as-is; scripts/migrate_to_expiring_tokens.py converts the former.

Docs: shopify.dev/docs/apps/build/authentication-authorization/access-tokens
and .../migrate-to-expiring-offline-access-tokens.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Callable, Optional

import httpx
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import ShopifyStore
from app.utils.helpers import sanitize_shop_domain

logger = logging.getLogger(__name__)

# A token we hand out has at least this long to live. Full catalog syncs here
# run in seconds to a few minutes, well inside it.
REFRESH_MARGIN = timedelta(minutes=15)
LOCK_TIMEOUT = "10s"
TOKEN_HTTP_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
_PRE_SEND_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)

TOKEN_SOURCE_OAUTH = "oauth"  # noqa: S105 - a label, not a credential
TOKEN_SOURCE_CUSTOM_APP = "custom_app"  # noqa: S105 - a label, not a credential


class MissingAccessToken(Exception):
    """The store has no usable token (uninstalled, redacted, or undecryptable)."""


class TokenNeedsReauth(MissingAccessToken):
    """Shopify rejected the refresh token; the merchant must reconnect the app."""


class TokenRefreshUnavailable(Exception):
    """A refresh was needed but failed transiently; try again later."""


class RefreshRejected(Exception):
    """Shopify answered the token request with a definitive rejection."""


def _now() -> datetime:
    return datetime.now(UTC)


def has_stored_token(store: ShopifyStore) -> bool:
    """True when a token is stored (no refresh, no network). For guards only."""
    return bool(store.access_token)


def needs_refresh(store: ShopifyStore, now: datetime) -> bool:
    exp = store.access_token_expires_at
    if exp is None:
        return False  # legacy non-expiring or custom-app token
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=UTC)
    return exp - now <= REFRESH_MARGIN


def apply_token_response(store: ShopifyStore, data: dict, now: Optional[datetime] = None,
                         source: str = TOKEN_SOURCE_OAUTH) -> None:
    """Persist a Shopify token response (code grant, refresh, or exchange) on `store`.

    Writes token + expiries together so a store can never hold a new access
    token next to a stale expiry. Caller commits.
    """
    now = now or _now()
    access = data.get("access_token")
    if not access:
        raise ValueError("token response has no access_token")
    store.access_token = access
    if data.get("scope"):
        store.scope = data["scope"]
    expires_in = data.get("expires_in")
    store.access_token_expires_at = now + timedelta(seconds=int(expires_in)) if expires_in else None
    # Only overwrite the refresh token when Shopify sent one; a non-expiring
    # response carries none, and then neither should we.
    store.refresh_token = data.get("refresh_token") if expires_in else None
    rt_in = data.get("refresh_token_expires_in")
    store.refresh_token_expires_at = now + timedelta(seconds=int(rt_in)) if (expires_in and rt_in) else None
    store.token_source = source
    store.needs_reauth = 0


def clear_tokens(store: ShopifyStore) -> None:
    """Forget every credential for `store` (uninstall, redaction). Caller commits."""
    store.access_token = None
    store.refresh_token = None
    store.access_token_expires_at = None
    store.refresh_token_expires_at = None


def post_token_request(shop_domain: str, payload: dict,
                       client: Optional[httpx.Client] = None) -> dict:
    """POST /admin/oauth/access_token (refresh or token exchange), synchronously.

    Retries once only on errors raised before the request left this machine,
    so a token request is never replayed after Shopify may have processed it.
    Raises RefreshRejected on 400/401 (Shopify said no), httpx errors otherwise.
    """
    url = f"https://{sanitize_shop_domain(shop_domain)}/admin/oauth/access_token"
    body = {"client_id": settings.SHOPIFY_API_KEY, "client_secret": settings.SHOPIFY_API_SECRET, **payload}
    owns = client is None
    client = client or httpx.Client(timeout=TOKEN_HTTP_TIMEOUT)
    try:
        for attempt in (1, 2):
            try:
                resp = client.post(url, json=body)
                break
            except _PRE_SEND_ERRORS:
                if attempt == 2:
                    raise
        if resp.status_code in (400, 401):
            # Body is {"error": "..."}; never log the request (it has secrets).
            err = ""
            try:
                err = str(resp.json().get("error", ""))[:100]
            except ValueError:
                err = "(non-JSON body)"
            raise RefreshRejected(f"HTTP {resp.status_code} {err}".strip())
        resp.raise_for_status()
        return resp.json()
    finally:
        if owns:
            client.close()


def _refresh_locked(store_id: int, *, force: bool, stale_token: Optional[str],
                    session_factory: Callable[[], Session],
                    http_post: Callable[[str, dict], dict],
                    now_fn: Callable[[], datetime] = _now) -> str:
    """Refresh under a row lock in a dedicated session; return a usable token."""
    with session_factory() as s:
        try:
            s.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
            row = (s.query(ShopifyStore).filter(ShopifyStore.id == store_id)
                   .with_for_update().one_or_none())
            if row is None or not row.access_token:
                raise MissingAccessToken(f"No access token for store id {store_id}")
            if row.needs_reauth:
                raise TokenNeedsReauth(f"Store {row.merchant_id} must reconnect")
            now = now_fn()
            current = row.access_token
            # Someone refreshed while we waited for the lock: use theirs.
            if force and stale_token is not None and current != stale_token:
                return current
            if not force and not needs_refresh(row, now):
                return current
            refresh = row.refresh_token
            if not refresh:
                return current  # legacy non-expiring / custom-app: nothing to refresh
            try:
                data = http_post(row.shop_domain, {"grant_type": "refresh_token", "refresh_token": refresh})
            except RefreshRejected as e:
                row.needs_reauth = 1
                s.commit()
                logger.error("[Tokens] Refresh rejected for %s (%s); marked needs_reauth", row.merchant_id, e)
                raise TokenNeedsReauth(f"Store {row.merchant_id} must reconnect") from e
            except (httpx.HTTPError, ValueError) as e:
                s.rollback()
                exp = row.access_token_expires_at
                if exp is not None and exp.tzinfo is None:
                    exp = exp.replace(tzinfo=UTC)
                logger.warning("[Tokens] Refresh failed transiently for store id %s: %s", store_id,
                               type(e).__name__)
                if not force and exp is not None and exp > now:
                    return current  # still valid; next call retries the refresh
                raise TokenRefreshUnavailable(f"Token refresh unavailable for store id {store_id}") from e
            apply_token_response(row, data, now, source=row.token_source or TOKEN_SOURCE_OAUTH)
            s.commit()
            logger.info("[Tokens] Refreshed token for %s", row.merchant_id)
            return row.access_token
        except Exception:
            s.rollback()
            raise


def _is_lock_timeout(exc: OperationalError) -> bool:
    return getattr(getattr(exc, "orig", None), "pgcode", None) == "55P03"  # lock_not_available


def _token_while_locked_out(store: ShopifyStore, token: str, *, force: bool, now: datetime,
                            exc: OperationalError) -> str:
    """Another worker held the row lock past LOCK_TIMEOUT (its refresh call to
    Shopify can take up to TOKEN_HTTP_TIMEOUT, longer than the lock wait).
    Same contract as a transient refresh failure: the current token if it is
    still valid, else TokenRefreshUnavailable (503), never a raw DB error."""
    if not _is_lock_timeout(exc):
        raise exc
    exp = store.access_token_expires_at
    if exp is not None and exp.tzinfo is None:
        exp = exp.replace(tzinfo=UTC)
    logger.warning("[Tokens] Refresh lock busy for store id %s; another worker is refreshing", store.id)
    if not force and exp is not None and exp > now:
        return token
    raise TokenRefreshUnavailable(f"Token refresh in progress for store id {store.id}") from exc


def _default_session_factory() -> Session:
    from app.database import SessionLocal
    return SessionLocal()


def get_store_access_token(db: Optional[Session], store: ShopifyStore, *, force_refresh: bool = False,
                           allow_refresh: bool = True,
                           now: Optional[datetime] = None,
                           session_factory: Optional[Callable[[], Session]] = None,
                           http_post: Optional[Callable[[str, dict], dict]] = None) -> str:
    """Return a usable Admin API token for `store`, refreshing it if needed.

    Synchronous (may do DB + HTTP when a refresh is due); from async code use
    aget_store_access_token. `db` is the caller's session and is never
    committed here: the refresh runs in its own session under a row lock.
    force_refresh=True (after a 401) refreshes unless another worker already did.
    allow_refresh=False is for latency-bound paths (webhooks have 5s): a token
    inside the refresh margin is still handed out while it is valid; an expired
    one raises TokenRefreshUnavailable instead of refreshing inline.
    """
    token = store.access_token  # the hybrid property decrypts
    if not token:
        raise MissingAccessToken(f"No access token for store {store.merchant_id}")
    if store.needs_reauth:
        raise TokenNeedsReauth(f"Store {store.merchant_id} must reconnect")
    now_value = now or _now()
    if not force_refresh and not needs_refresh(store, now_value):
        return token
    if not store.refresh_token:
        return token
    if not allow_refresh:
        exp = store.access_token_expires_at
        if exp is not None and exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        if exp is not None and exp > now_value:
            return token
        raise TokenRefreshUnavailable(f"Token for {store.merchant_id} expired; refresh not allowed here")
    try:
        return _refresh_locked(
            store.id, force=force_refresh, stale_token=token if force_refresh else None,
            session_factory=session_factory or _default_session_factory,
            http_post=http_post or post_token_request,
            now_fn=(lambda: now) if now else _now,
        )
    except OperationalError as e:
        return _token_while_locked_out(store, token, force=force_refresh, now=now_value, exc=e)


async def aget_store_access_token(db: Optional[Session], store: ShopifyStore, *, force_refresh: bool = False) -> str:
    """Async variant: the common no-refresh path stays on the event loop (it only
    reads already-loaded attributes); a refresh runs in a worker thread with
    its own session, never touching the caller's session off-thread."""
    token = store.access_token
    if not token:
        raise MissingAccessToken(f"No access token for store {store.merchant_id}")
    if store.needs_reauth:
        raise TokenNeedsReauth(f"Store {store.merchant_id} must reconnect")
    now = _now()
    if not force_refresh and not needs_refresh(store, now):
        return token
    if not store.refresh_token:
        return token
    try:
        return await asyncio.to_thread(
            _refresh_locked, store.id, force=force_refresh,
            stale_token=token if force_refresh else None,
            session_factory=_default_session_factory, http_post=post_token_request,
        )
    except OperationalError as e:
        return _token_while_locked_out(store, token, force=force_refresh, now=now, exc=e)


def exchange_for_expiring_token(shop_domain: str, non_expiring_token: str,
                                http_post: Optional[Callable[[str, dict], dict]] = None) -> dict:
    """Trade a legacy non-expiring offline token for an expiring one.

    Shopify permanently invalidates the old token on success, so the caller
    must persist the response before doing anything else.
    """
    return (http_post or post_token_request)(shop_domain, {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": non_expiring_token,
        "subject_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
        "requested_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
        "expiring": "1",
    })


def migrate_store_to_expiring(db: Session, store: ShopifyStore,
                              http_post: Optional[Callable[[str, dict], dict]] = None,
                              now: Optional[datetime] = None) -> str:
    """Exchange one store's legacy token for an expiring one and commit it.

    Lives here (not in the script) because it is the one legitimate reader of
    the raw legacy token. Returns an outcome label; never raises for Shopify
    or network errors, and leaves the store untouched unless it migrated.
    """
    old = store.access_token
    if not old:
        return "skipped: token undecryptable"
    try:
        data = exchange_for_expiring_token(store.shop_domain, old, http_post=http_post)
    except RefreshRejected as e:
        # Usually a custom-app token (not ours to exchange) or an uninstalled store.
        return f"rejected by Shopify ({e}); left unchanged"
    except (httpx.HTTPError, ValueError) as e:
        return f"error: {type(e).__name__}; left unchanged (safe to retry)"
    if not data.get("expires_in"):
        return "error: response was not an expiring token; left unchanged"
    apply_token_response(store, data, now or _now())
    db.commit()  # the old token is dead now; persist before anything else
    return "migrated"


def register_token_error_handlers(app) -> None:
    """Map token failures to clear HTTP answers instead of a generic 500."""
    from fastapi import Request
    from fastapi.responses import JSONResponse

    @app.exception_handler(TokenNeedsReauth)
    async def _needs_reauth(request: Request, exc: TokenNeedsReauth):
        # Shopify rejected the refresh token: only the merchant reconnecting fixes it.
        return JSONResponse(status_code=409, content={
            "detail": "Shopify connection expired. Reconnect the store to continue.",
            "code": "shopify_reauth_required",
        })

    @app.exception_handler(TokenRefreshUnavailable)
    async def _refresh_unavailable(request: Request, exc: TokenRefreshUnavailable):
        return JSONResponse(status_code=503, headers={"Retry-After": "30"}, content={
            "detail": "Shopify token refresh is temporarily unavailable. Try again shortly.",
        })
