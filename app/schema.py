"""Startup schema guard: add what create_all() can't, without taking locks
when there is nothing to do.

create_all() creates missing tables but never adds a column or index to an
existing one, so columns added after a table was created (migrations/007,
008) and the products unique index are ensured here too, so a deploy that
runs before its migration does not 500 on every ShopifyStore query.

Why the catalog check comes first: `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`
takes ACCESS EXCLUSIVE on the table before it looks at the column, and
`CREATE INDEX IF NOT EXISTS` takes SHARE before it looks at the name. Run on
every instance start, a no-op ALTER queued behind any open transaction on
shopify_stores (e.g. a token refresh holding SELECT ... FOR UPDATE while it
calls Shopify) blocks every later read of that table until it gets its lock.
So the DDL runs only for what is actually missing, under a lock_timeout, and
a timeout is logged rather than blocking startup.
"""

import logging

from sqlalchemy import text
from sqlalchemy.engine import Engine

logger = logging.getLogger(__name__)

SCHEMA = "shopify_sync"
DDL_LOCK_TIMEOUT = "5s"

# (table, column, column DDL). Keep in step with app.models and migrations/.
REQUIRED_COLUMNS = (
    ("products", "embedding_text_hash", "VARCHAR(64)"),                     # 007
    ("shopify_stores", "refresh_token", "TEXT"),                            # 008
    ("shopify_stores", "access_token_expires_at", "TIMESTAMPTZ"),           # 008
    ("shopify_stores", "refresh_token_expires_at", "TIMESTAMPTZ"),          # 008
    ("shopify_stores", "token_source", "VARCHAR(20)"),                      # 008
    ("shopify_stores", "needs_reauth", "INTEGER NOT NULL DEFAULT 0"),       # 008
)

# (index name, DDL)
REQUIRED_INDEXES = (
    ("uq_products_shopify_product_id",
     f"CREATE UNIQUE INDEX IF NOT EXISTS uq_products_shopify_product_id ON {SCHEMA}.products (shopify_product_id)"),
)


def missing_columns(conn) -> list[tuple[str, str, str]]:
    present = {
        (r[0], r[1]) for r in conn.execute(text(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = :s"
        ), {"s": SCHEMA})
    }
    return [c for c in REQUIRED_COLUMNS if (c[0], c[1]) not in present]


def missing_indexes(conn) -> list[tuple[str, str]]:
    present = set(conn.execute(text(
        "SELECT indexname FROM pg_indexes WHERE schemaname = :s"
    ), {"s": SCHEMA}).scalars())
    return [i for i in REQUIRED_INDEXES if i[0] not in present]


def _run_ddl(engine: Engine, label: str, ddl: str) -> bool:
    with engine.connect() as conn:
        try:
            conn.execute(text(f"SET LOCAL lock_timeout = '{DDL_LOCK_TIMEOUT}'"))
            conn.execute(text(ddl))
            conn.commit()
            logger.info(f"[Schema] Applied: {label}")
            return True
        except Exception as e:
            conn.rollback()
            logger.warning(f"[Schema] Could not ensure {label} (run the migration): {e}")
            return False


def ensure_schema(engine: Engine) -> list[str]:
    """Create the schema/tables and add missing columns/indexes. Returns the
    labels of the DDL it ran (empty when the database is already current)."""
    import app.models  # noqa: F401 - register every table on Base.metadata
    from app.database import Base

    with engine.connect() as conn:
        conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
        conn.commit()
    Base.metadata.create_all(bind=engine)

    with engine.connect() as conn:
        cols = missing_columns(conn)
        idxs = missing_indexes(conn)
        conn.rollback()

    applied = []
    for table, column, decl in cols:
        label = f"{table}.{column}"
        if _run_ddl(engine, label, f"ALTER TABLE {SCHEMA}.{table} ADD COLUMN IF NOT EXISTS {column} {decl}"):
            applied.append(label)
    for name, ddl in idxs:
        if _run_ddl(engine, name, ddl):
            applied.append(name)
    return applied
