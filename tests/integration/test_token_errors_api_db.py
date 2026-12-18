"""Token failures surface as clear HTTP answers on every Admin-API route.

TokenNeedsReauth -> 409 shopify_reauth_required, TokenRefreshUnavailable ->
503 + Retry-After (app.services.shopify_tokens.register_token_error_handlers).
Routes used to fetch the token inside `try: ... except Exception -> 500`,
which swallowed both, so the 409/503 handlers never ran.
"""

from datetime import timedelta

import pytest

from .conftest import API_HEADERS, load_store, make_token_store

pytestmark = pytest.mark.db


@pytest.mark.parametrize("path,method", [
    ("/api/products/count", "GET"),
    ("/api/products/", "GET"),
    ("/api/sync/reconcile", "POST"),
    ("/api/sync/force-resync", "POST"),
])
def test_rejected_refresh_marks_needs_reauth_and_api_answers_409(app_client, ctx, shopify, path, method):
    store = make_token_store(ctx, token="shpat_expired", expires_in=timedelta(minutes=-5), refresh_token="shprt_revoked")
    shopify.token_responses = [(400, {"error": "invalid_grant"})]

    r = app_client.request(method, path, headers={**API_HEADERS, "X-Merchant-Id": store.merchant_id})

    assert r.status_code == 409, r.text
    assert r.json()["code"] == "shopify_reauth_required"
    assert load_store(store.id).needs_reauth == 1
    assert shopify.admin_calls() == []

    # Later calls short-circuit: no further token requests while needs_reauth.
    r2 = app_client.request(method, path, headers={**API_HEADERS, "X-Merchant-Id": store.merchant_id})
    assert r2.status_code == 409 and len(shopify.token_calls()) == 1


def test_transient_refresh_failure_on_expired_token_is_503_with_retry_after(app_client, ctx, shopify):
    store = make_token_store(ctx, token="shpat_expired", expires_in=timedelta(minutes=-5), refresh_token="shprt_1")
    shopify.token_responses = [(502, {"error": "bad gateway"})]

    r = app_client.get("/api/products/count", headers={**API_HEADERS, "X-Merchant-Id": store.merchant_id})

    assert r.status_code == 503, r.text
    assert r.headers.get("Retry-After")
    s = load_store(store.id)
    assert s.needs_reauth == 0 and s.refresh_token == "shprt_1"


@pytest.mark.parametrize("path,method", [
    ("/api/webhooks/list", "GET"),
    ("/api/webhooks/sync", "POST"),
    ("/api/webhooks/register", "POST"),
])
def test_webhook_admin_routes_answer_409_when_reauth_needed(app_client, ctx, shopify, path, method):
    store = make_token_store(ctx, token="shpat_expired", expires_in=timedelta(minutes=-5), refresh_token="shprt_revoked")
    shopify.token_responses = [(401, {"error": "invalid_grant"})]
    r = app_client.request(method, path, params={"merchant_id": store.merchant_id}, headers=API_HEADERS)
    assert r.status_code == 409, r.text
