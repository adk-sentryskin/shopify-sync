"""The one read path for a store's Shopify Admin API access token.

Every caller that needs a token to talk to Shopify goes through
get_store_access_token(). Today it returns the stored (decrypted) offline
token. When stores move to expiring offline tokens, the refresh logic lands
here and no call site changes. Enforced by the TOKEN-VIA-GETTER invariant
(scripts/lint_invariants.py): `.access_token` reads anywhere else are debt.
"""

from sqlalchemy.orm import Session

from app.models import ShopifyStore


class MissingAccessToken(Exception):
    """The store has no usable token (uninstalled, redacted, or undecryptable)."""


def get_store_access_token(db: Session, store: ShopifyStore) -> str:
    """Return a usable Admin API token for `store`, or raise MissingAccessToken.

    `db` is unused for now; it is part of the signature because refreshing an
    expiring token will need to persist the new one.
    """
    token = store.access_token  # the hybrid property decrypts
    if not token:
        raise MissingAccessToken(f"No access token for store {store.merchant_id}")
    return token
