"""One-off: convert stores' legacy non-expiring offline tokens to expiring ones.

Shopify token exchange (grant urn:ietf:params:oauth:grant-type:token-exchange,
subject_token_type urn:shopify:params:oauth:token-type:offline-access-token,
expiring=1) returns an expiring token + refresh token and PERMANENTLY
invalidates the old token. So each store is exchanged and committed on its
own, before moving to the next; if a commit fails after a successful exchange,
re-running within 7 days recovers the same response (Shopify docs).

Candidates: stores with a stored token, no expiry yet, not needs_reauth, and
token_source != 'custom_app' (a merchant's custom-app token belongs to their
app, not ours; the exchange would be rejected and must not be attempted).

Run where the app's egress IP is allowlisted (Shopify rejects Admin/OAuth calls
from other IPs once enforcement is on): e.g. as a Cloud Run job on the same
image, network and secrets as the shopify-sync service. Deploy the expiring-
token code first: an old revision cannot refresh what this script creates.

    python scripts/migrate_to_expiring_tokens.py                 # dry run: list candidates
    python scripts/migrate_to_expiring_tokens.py --apply --merchant nuthatch-naturals
    python scripts/migrate_to_expiring_tokens.py --apply         # all candidates

Prints merchant ids and outcomes only; never tokens.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.database import SessionLocal  # noqa: E402
from app.models import ShopifyStore  # noqa: E402
from app.services.shopify_tokens import (  # noqa: E402
    TOKEN_SOURCE_CUSTOM_APP,
    migrate_store_to_expiring,
)


def candidates(db, merchant=None):
    q = db.query(ShopifyStore).filter(
        ShopifyStore._access_token.isnot(None),
        ShopifyStore.access_token_expires_at.is_(None),
        ShopifyStore.needs_reauth == 0,
        (ShopifyStore.token_source.is_(None)) | (ShopifyStore.token_source != TOKEN_SOURCE_CUSTOM_APP),
    )
    if merchant:
        q = q.filter(ShopifyStore.merchant_id == merchant)
    return q.order_by(ShopifyStore.merchant_id).all()


def migrate_one(db, store, http_post=None, now=None) -> str:
    """Exchange and persist one store's token. Returns an outcome label."""
    return migrate_store_to_expiring(db, store, http_post=http_post, now=now)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="perform the exchange (default: dry run)")
    ap.add_argument("--merchant", help="limit to one merchant_id")
    args = ap.parse_args(argv)

    db = SessionLocal()
    try:
        stores = candidates(db, args.merchant)
        print(f"{len(stores)} candidate store(s){' (dry run)' if not args.apply else ''}:")
        failures = 0
        for store in stores:
            label = f"  {store.merchant_id} ({store.shop_domain}, active={store.is_active})"
            if not args.apply:
                print(label)
                continue
            outcome = migrate_one(db, store)
            failures += outcome != "migrated"
            print(f"{label}: {outcome}")
        return 1 if failures else 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
