"""Webhook registration: APP_URL fallback and the app/uninstalled topic."""

from unittest.mock import MagicMock

import pytest

from app.config import settings
from app.services import webhook_manager


@pytest.mark.anyio
async def test_register_webhooks_derives_app_url_when_unset(monkeypatch):
    assert settings.APP_URL is None
    created = []

    async def fake_existing(*a, **k):
        return None

    async def fake_create(shop, token, webhook):
        created.append(webhook["address"])
        return {"webhook": {"id": len(created)}}

    monkeypatch.setattr(webhook_manager, "get_existing_webhook", fake_existing)
    monkeypatch.setattr(webhook_manager, "create_webhook", fake_create)
    db = MagicMock()
    store = MagicMock(id=1, merchant_id="m", scope="read_products")
    db.query.return_value.filter.return_value.first.side_effect = [store] + [None] * 50

    await webhook_manager.register_webhooks("s.myshopify.com", "t", db, 1)
    assert created
    assert all(a.startswith("https://app.test/api/webhooks/") for a in created), created


def test_app_uninstalled_is_registered():
    topics = {w["topic"]: w["address"] for w in webhook_manager.WEBHOOK_CONFIG}
    assert topics.get("app/uninstalled") == "{app_url}/api/webhooks/app/uninstalled"
