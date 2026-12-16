"""Expiring offline tokens: response handling, refresh decisions, HTTP
classification, code-grant flag, and the one-off migration (no DB, no network)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
EXPIRING = {"access_token": "shpat_new", "scope": "read_products", "expires_in": 3600,
            "refresh_token": "shprt_new", "refresh_token_expires_in": 7776000}


def _store(**kw):
    from app.models import ShopifyStore
    s = ShopifyStore(id=7, merchant_id="m", shop_domain="m.myshopify.com", needs_reauth=0)
    s.access_token = kw.pop("token", "shpat_old")
    for k, v in kw.items():
        setattr(s, k, v)
    return s


# --- apply_token_response / clear_tokens ---------------------------------

def test_apply_expiring_response_sets_token_refresh_and_expiries():
    from app.services.shopify_tokens import apply_token_response
    s = _store(needs_reauth=1)
    apply_token_response(s, EXPIRING, NOW)
    assert s.access_token == "shpat_new" and s._access_token != "shpat_new"
    assert s.refresh_token == "shprt_new" and s._refresh_token != "shprt_new"  # encrypted at rest
    assert s.access_token_expires_at == NOW + timedelta(hours=1)
    assert s.refresh_token_expires_at == NOW + timedelta(days=90)
    assert s.token_source == "oauth" and s.needs_reauth == 0 and s.scope == "read_products"


def test_apply_non_expiring_response_clears_refresh_state():
    from app.services.shopify_tokens import apply_token_response
    s = _store()
    s.refresh_token = "shprt_stale"
    s.access_token_expires_at = NOW
    apply_token_response(s, {"access_token": "shpat_legacy", "scope": "x"}, NOW)
    assert s.access_token == "shpat_legacy"
    assert s.refresh_token is None and s.access_token_expires_at is None and s.refresh_token_expires_at is None


def test_apply_response_without_access_token_raises_and_changes_nothing():
    from app.services.shopify_tokens import apply_token_response
    s = _store()
    with pytest.raises(ValueError):
        apply_token_response(s, {"error": "nope"}, NOW)
    assert s.access_token == "shpat_old"


def test_clear_tokens_forgets_everything():
    from app.services.shopify_tokens import apply_token_response, clear_tokens
    s = _store()
    apply_token_response(s, EXPIRING, NOW)
    clear_tokens(s)
    assert (s.access_token, s.refresh_token, s.access_token_expires_at, s.refresh_token_expires_at) == (None,) * 4


# --- refresh decision -------------------------------------------------------

@pytest.mark.parametrize("left,expected", [
    (None, False),                    # legacy non-expiring
    (timedelta(minutes=40), False),
    (timedelta(minutes=15, seconds=1), False),
    (timedelta(minutes=15), True),    # margin is inclusive
    (timedelta(minutes=1), True),
    (timedelta(minutes=-5), True),    # already expired
])
def test_needs_refresh_margin(left, expected):
    from app.services.shopify_tokens import needs_refresh
    s = _store(access_token_expires_at=None if left is None else NOW + left)
    assert needs_refresh(s, NOW) is expected


def test_needs_refresh_treats_naive_datetimes_as_utc():
    from app.services.shopify_tokens import needs_refresh
    s = _store(access_token_expires_at=(NOW + timedelta(minutes=5)).replace(tzinfo=None))
    assert needs_refresh(s, NOW) is True


# --- getter paths (refresh itself is DB-tested in tests/integration) --------

def test_fresh_token_is_returned_without_refresh(monkeypatch):
    import app.services.shopify_tokens as t
    monkeypatch.setattr(t, "_refresh_locked", MagicMock(side_effect=AssertionError("no refresh")))
    s = _store(access_token_expires_at=NOW + timedelta(hours=1))
    s.refresh_token = "shprt"
    assert t.get_store_access_token(None, s, now=NOW) == "shpat_old"


def test_legacy_token_is_returned_without_refresh(monkeypatch):
    import app.services.shopify_tokens as t
    monkeypatch.setattr(t, "_refresh_locked", MagicMock(side_effect=AssertionError("no refresh")))
    assert t.get_store_access_token(None, _store(), now=NOW) == "shpat_old"
    assert t.get_store_access_token(None, _store(), now=NOW, force_refresh=True) == "shpat_old"


def test_stale_token_goes_through_locked_refresh(monkeypatch):
    import app.services.shopify_tokens as t
    spy = MagicMock(return_value="shpat_fresh")
    monkeypatch.setattr(t, "_refresh_locked", spy)
    s = _store(access_token_expires_at=NOW + timedelta(minutes=3))
    s.refresh_token = "shprt"
    assert t.get_store_access_token(None, s, now=NOW) == "shpat_fresh"
    assert spy.call_args.args == (7,) and spy.call_args.kwargs["force"] is False


def test_needs_reauth_store_raises():
    from app.services.shopify_tokens import TokenNeedsReauth, get_store_access_token
    with pytest.raises(TokenNeedsReauth):
        get_store_access_token(None, _store(needs_reauth=1), now=NOW)


def test_missing_token_raises():
    from app.services.shopify_tokens import MissingAccessToken, get_store_access_token
    with pytest.raises(MissingAccessToken):
        get_store_access_token(None, _store(token=None), now=NOW)


def test_async_getter_refreshes_off_the_event_loop(monkeypatch):
    import threading

    import app.services.shopify_tokens as t
    seen = {}

    def fake_refresh(store_id, **kw):
        seen["thread"] = threading.current_thread() is threading.main_thread()
        return "shpat_fresh"

    monkeypatch.setattr(t, "_refresh_locked", fake_refresh)
    s = _store(access_token_expires_at=datetime.now(UTC) + timedelta(minutes=1))
    s.refresh_token = "shprt"
    assert asyncio.run(t.aget_store_access_token(None, s)) == "shpat_fresh"
    assert seen["thread"] is False


# --- token HTTP ------------------------------------------------------------

def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_refresh_request_shape_and_success():
    from app.services.shopify_tokens import post_token_request
    seen = {}

    def handler(req):
        seen["url"] = str(req.url)
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=EXPIRING)

    out = post_token_request("m.myshopify.com", {"grant_type": "refresh_token", "refresh_token": "r"},
                             client=_client(handler))
    assert out["access_token"] == "shpat_new"
    assert seen["url"] == "https://m.myshopify.com/admin/oauth/access_token"
    assert seen["body"] == {"client_id": "test-shopify-key", "client_secret": "test-shopify-secret",
                            "grant_type": "refresh_token", "refresh_token": "r"}


@pytest.mark.parametrize("status", [400, 401])
def test_rejection_is_definitive(status):
    from app.services.shopify_tokens import RefreshRejected, post_token_request
    with pytest.raises(RefreshRejected):
        post_token_request("m.myshopify.com", {}, client=_client(
            lambda r: httpx.Response(status, json={"error": "invalid_request"})))


@pytest.mark.parametrize("status", [429, 500, 503])
def test_server_trouble_is_transient(status):
    from app.services.shopify_tokens import RefreshRejected, post_token_request
    with pytest.raises(httpx.HTTPStatusError) as e:
        post_token_request("m.myshopify.com", {}, client=_client(lambda r: httpx.Response(status)))
    assert not isinstance(e.value, RefreshRejected)


def test_pre_send_error_retried_once_read_error_never():
    from app.services.shopify_tokens import post_token_request
    calls = {"n": 0}

    def flaky(req):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("down", request=req)
        return httpx.Response(200, json=EXPIRING)

    assert post_token_request("m.myshopify.com", {}, client=_client(flaky))["access_token"] == "shpat_new"
    assert calls["n"] == 2

    reads = {"n": 0}

    def read_fail(req):
        reads["n"] += 1
        raise httpx.ReadTimeout("maybe processed", request=req)

    with pytest.raises(httpx.ReadTimeout):
        post_token_request("m.myshopify.com", {}, client=_client(read_fail))
    assert reads["n"] == 1  # never replayed: Shopify may already have rotated the token


def test_exchange_for_expiring_token_payload():
    from app.services.shopify_tokens import exchange_for_expiring_token
    post = MagicMock(return_value=EXPIRING)
    exchange_for_expiring_token("m.myshopify.com", "shpat_legacy", http_post=post)
    shop, payload = post.call_args.args
    assert shop == "m.myshopify.com"
    assert payload == {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": "shpat_legacy",
        "subject_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
        "requested_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
        "expiring": "1",
    }


def test_code_grant_requests_expiring_token(monkeypatch):
    from app.services import shopify_oauth
    seen = {}
    real = httpx.AsyncClient

    def handler(req):
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json=EXPIRING)

    monkeypatch.setattr(shopify_oauth.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler)))
    asyncio.run(shopify_oauth.ShopifyOAuth().exchange_code_for_token("m.myshopify.com", "code123"))
    assert seen["body"]["expiring"] == "1" and seen["body"]["code"] == "code123"


# --- one-off migration ------------------------------------------------------

def test_migrate_one_persists_then_reports():
    import scripts.migrate_to_expiring_tokens as mig
    db, s = MagicMock(), _store()
    assert mig.migrate_one(db, s, http_post=MagicMock(return_value=EXPIRING), now=NOW) == "migrated"
    assert s.access_token == "shpat_new" and s.refresh_token == "shprt_new"
    db.commit.assert_called_once()


def test_migrate_one_leaves_store_alone_when_rejected_or_not_expiring():
    import scripts.migrate_to_expiring_tokens as mig
    from app.services.shopify_tokens import RefreshRejected
    for post in (MagicMock(side_effect=RefreshRejected("HTTP 400")),
                 MagicMock(side_effect=httpx.ConnectError("x")),
                 MagicMock(return_value={"access_token": "shpat_legacy"})):
        db, s = MagicMock(), _store()
        assert mig.migrate_one(db, s, http_post=post, now=NOW) != "migrated"
        assert s.access_token == "shpat_old"
        db.commit.assert_not_called()


# --- latency-bound paths and HTTP mapping ------------------------------------

def test_no_refresh_mode_hands_out_valid_token_inside_margin(monkeypatch):
    import app.services.shopify_tokens as t
    monkeypatch.setattr(t, "_refresh_locked", MagicMock(side_effect=AssertionError("no inline refresh")))
    s = _store(access_token_expires_at=NOW + timedelta(minutes=5))
    s.refresh_token = "shprt"
    assert t.get_store_access_token(None, s, now=NOW, allow_refresh=False) == "shpat_old"


def test_no_refresh_mode_refuses_expired_token(monkeypatch):
    import app.services.shopify_tokens as t
    monkeypatch.setattr(t, "_refresh_locked", MagicMock(side_effect=AssertionError("no inline refresh")))
    s = _store(access_token_expires_at=NOW - timedelta(seconds=1))
    s.refresh_token = "shprt"
    with pytest.raises(t.TokenRefreshUnavailable):
        t.get_store_access_token(None, s, now=NOW, allow_refresh=False)


def test_webhook_context_never_refreshes_inline(monkeypatch):
    import app.services.product_webhooks as pw
    import app.services.shopify_tokens as t
    monkeypatch.setattr(t, "_refresh_locked", MagicMock(side_effect=AssertionError("no inline refresh")))
    s = _store(access_token_expires_at=datetime.now(UTC) - timedelta(minutes=1))
    s.refresh_token = "shprt"
    db = MagicMock()
    db.query.return_value.filter.return_value.first.return_value = None
    assert pw.load_product_context(db, s, 123).token is None


@pytest.mark.parametrize("exc,status", [("TokenNeedsReauth", 409), ("TokenRefreshUnavailable", 503)])
def test_token_errors_map_to_clear_http_statuses(exc, status):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import app.services.shopify_tokens as t

    app = FastAPI()
    t.register_token_error_handlers(app)

    @app.get("/boom")
    def boom():
        raise getattr(t, exc)("x")

    assert TestClient(app).get("/boom").status_code == status


def test_main_registers_token_error_handlers():
    src = open("app/main.py").read()
    assert "register_token_error_handlers(app)" in src
