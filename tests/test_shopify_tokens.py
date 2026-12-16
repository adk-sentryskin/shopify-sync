"""The token seam: one read path for a store's Admin API token."""

from unittest.mock import MagicMock

import pytest


def test_get_store_access_token_returns_decrypted_token():
    from app.models import ShopifyStore
    from app.services.shopify_tokens import get_store_access_token

    store = ShopifyStore(merchant_id="m", shop_domain="s.myshopify.com")
    store.access_token = "shpat_plain"
    assert store._access_token != "shpat_plain"  # stored encrypted
    assert get_store_access_token(MagicMock(), store) == "shpat_plain"


def test_get_store_access_token_without_token_raises():
    from app.models import ShopifyStore
    from app.services.shopify_tokens import MissingAccessToken, get_store_access_token

    with pytest.raises(MissingAccessToken):
        get_store_access_token(MagicMock(), ShopifyStore(merchant_id="m", shop_domain="s"))
