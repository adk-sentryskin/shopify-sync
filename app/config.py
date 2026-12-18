from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Optional
import os


class Settings(BaseSettings):
    """
    Application settings with flexible sourcing from environment variables or secrets.
    Values can be provided either as:
    - Plain environment variables (for development/non-sensitive data)
    - Secrets from Google Cloud Secret Manager (for production/sensitive data)

    The application will use whichever is provided.
    """

    # Database - can be provided as env var or secret
    DB_DSN: str

    # API Key for service-to-service authentication
    # Generate using: python -c "import secrets; print(secrets.token_urlsafe(32))"
    API_KEY: str

    # Shopify API - can be provided as env vars or secrets
    SHOPIFY_API_KEY: str
    SHOPIFY_API_SECRET: str
    SHOPIFY_API_VERSION: str = "2026-10"  # 2025-10 retired Oct 2026; bump with the toml files (tests/test_config_invariants.py)
    # Required scopes — always requested at OAuth. These are all read-only,
    # contain no protected customer data, and require NO Shopify review.
    SHOPIFY_SCOPES: str = (
        "read_inventory,read_product_listings,read_products,"
        "read_price_rules,read_discounts,read_gift_cards,"
        "read_legal_policies,read_shipping,read_content"
    )
    # Optional scopes — declared but NOT requested in the default OAuth flow.
    # read_orders accesses protected customer data and requires Shopify's
    # Protected Customer Data review before it can be granted, so it's kept
    # out of the required set to avoid forcing re-consent / blocking installs.
    # Requested per-merchant only after approval; order-reading code is gated
    # on the merchant's actual granted scopes (see utils.helpers.has_scope).
    SHOPIFY_OPTIONAL_SCOPES: str = "read_orders"

    # Application (optional - have sensible defaults)
    APP_HOST: str = "0.0.0.0"
    APP_PORT: int = 8000

    # Environment configuration
    ENVIRONMENT: str = "development"
    DEBUG: bool = True
    LOG_LEVEL: str = "DEBUG"

    # OAuth
    OAUTH_REDIRECT_URL: str

    # Application URL (for webhook registration)
    # If not provided, will be derived from OAUTH_REDIRECT_URL
    APP_URL: Optional[str] = None

    # Chatbot JS URL — written as a shop metafield so the Liquid extension
    # loads the correct build (staging vs production) without a runtime probe.
    CHATBOT_SRC: str = "https://ai-builder.chekout.ai/chatbot.js"

    # Security - Token Encryption
    # Generate key using: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    ENCRYPTION_KEY: str

    # Scheduler Configuration
    ENABLE_SCHEDULER: bool = True  # Set to False to disable scheduled jobs
    RECONCILIATION_HOUR: int = 2  # Hour of day (0-23) to run reconciliation (default: 2 AM)
    RECONCILIATION_MINUTE: int = 0  # Minute of hour (0-59) to run reconciliation (default: 0)

    # Google Cloud Platform (for Vertex AI embeddings)
    GCP_PROJECT_ID: Optional[str] = None  # Google Cloud project ID
    GCP_REGION: str = "us-central1"  # Vertex AI region (default: us-central1)
    ENABLE_EMBEDDINGS: bool = True  # Set to False to disable embedding generation
    GOOGLE_APPLICATION_CREDENTIALS: Optional[str] = None  # Path to service account key file

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=True,
        extra="ignore"
    )


# Helper function to get config value with fallback
def get_config_value(primary_key: str, fallback_key: Optional[str] = None, default: Optional[str] = None) -> Optional[str]:
    """
    Get configuration value with fallback logic.
    Tries primary key first, then fallback key, then default.
    """
    value = os.getenv(primary_key)
    if value:
        return value
    if fallback_key:
        value = os.getenv(fallback_key)
        if value:
            return value
    return default


settings = Settings()
