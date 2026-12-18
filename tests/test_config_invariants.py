"""Config consistency that isn't expressible as an AST rule."""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def _default_api_version():
    src = (REPO_ROOT / "app" / "config.py").read_text()
    return re.search(r'SHOPIFY_API_VERSION:\s*str\s*=\s*"([^"]+)"', src).group(1)


def test_toml_api_versions_match_config_default():
    """Webhook payload shape (shopify.app.toml) and Admin API calls (config)
    must be on the same version, and the extension with them."""
    version = _default_api_version()
    for toml in ("shopify.app.toml", "extensions/chatbot-embed/shopify.extension.toml"):
        found = re.findall(r'^api_version\s*=\s*"([^"]+)"', (REPO_ROOT / toml).read_text(), re.M)
        assert found == [version], f"{toml}: {found} != config default {version}"
