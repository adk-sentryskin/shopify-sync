"""Shared pytest setup.

Unit tests run with no network and no database: settings are pinned to inert
test values *before* any `app.*` import (app.config instantiates Settings at
import time), and outbound socket connects are refused. Integration tests are
marked `db` and run only when TEST_DB_DSN points at a throwaway Postgres with
pgvector — never a shared or production database.
"""

import os
import socket
from urllib.parse import urlparse

import pytest
from cryptography.fernet import Fernet

TEST_DB_DSN = os.environ.get("TEST_DB_DSN")

# Pin every required setting explicitly (not setdefault) so a developer shell
# that exports real credentials can never leak into a test run.
os.environ.update({
    "DB_DSN": TEST_DB_DSN or "postgresql://unit:unit@127.0.0.1:9/unit-tests-have-no-db",
    "API_KEY": "test-api-key",
    "SHOPIFY_API_KEY": "test-shopify-key",
    "SHOPIFY_API_SECRET": "test-shopify-secret",
    "OAUTH_REDIRECT_URL": "https://app.test/api/oauth/callback",
    "ENCRYPTION_KEY": Fernet.generate_key().decode(),
    "ENABLE_SCHEDULER": "false",
    "ENABLE_EMBEDDINGS": "false",
    "GCP_PROJECT_ID": "unit-test-project",
})
os.environ.pop("APP_URL", None)

_db_addr = None
if TEST_DB_DSN:
    _u = urlparse(TEST_DB_DSN)
    _db_addr = (_u.hostname, _u.port or 5432)

_real_connect = socket.socket.connect


def _guarded_connect(self, address):
    if self.family == getattr(socket, "AF_UNIX", None):
        return _real_connect(self, address)
    host, port = address[0], address[1]
    if _db_addr and port == _db_addr[1] and host in {_db_addr[0], "127.0.0.1", "::1", "localhost"}:
        return _real_connect(self, address)
    raise RuntimeError(f"Network access blocked in tests: attempted connect to {address!r}")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", _guarded_connect)


def pytest_collection_modifyitems(config, items):
    if TEST_DB_DSN:
        return
    skip = pytest.mark.skip(reason="TEST_DB_DSN not set (run `make verify-db` against a throwaway Postgres)")
    for item in items:
        if "db" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def anyio_backend():
    return "asyncio"
