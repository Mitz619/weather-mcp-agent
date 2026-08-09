"""
Lakebase (Databricks-managed Postgres) connection helper.

Same pattern as Day 2/Day 3's `lakebase.py`: connect with a single
LAKEBASE_URL read from a Databricks secret, pointing at a native Postgres
role with a static, non-expiring password.

Why a static-password role rather than the SDK's credential generator: on
Databricks Free Edition `generate_database_credential()` isn't available, so
a role created in the Lakebase UI with its own password is the reliable path.

Driver note: `psycopg2-binary` is used here because this module only ever runs
inside a Databricks App. Do not reuse it as-is inside a serverless notebook -
psycopg2/psycopg segfault there; use `pg8000` in notebook code instead.
"""

import base64
import os
from contextlib import contextmanager

import psycopg2
from databricks.sdk import WorkspaceClient
from psycopg2.extras import Json, RealDictCursor

_w = WorkspaceClient()

_SCOPE = os.environ.get("LAKEBASE_SECRET_SCOPE", "database")
_KEY = os.environ.get("LAKEBASE_SECRET_KEY", "lakebase-url")

# On Free Edition, Lakebase scales to zero. The first connection after an idle
# period has to wake the compute, which can take tens of seconds. Nothing here
# is on a user-visible critical path (the weather tools work without a
# database), so fail fast rather than let a sleeping database hold a request
# open until the MCP gateway resets the stream.
_CONNECT_TIMEOUT = int(os.environ.get("LAKEBASE_CONNECT_TIMEOUT", "5"))

__all__ = ["Json", "get_connection", "run_query", "run_write"]


def _lakebase_url() -> str:
    """Fetch and decode the Lakebase connection URL from the Databricks secret scope."""
    # An env var wins if set, which makes local development possible without
    # secret-scope access. .strip() matters: a trailing newline in the stored
    # secret makes Postgres reject the sslmode parameter with a confusing error.
    direct = os.environ.get("LAKEBASE_URL")
    if direct:
        return direct.strip()

    secret = _w.secrets.get_secret(scope=_SCOPE, key=_KEY)
    return base64.b64decode(secret.value).decode("utf-8").strip()


@contextmanager
def get_connection():
    """Yield a raw psycopg2 connection with a RealDictCursor factory."""
    conn = psycopg2.connect(
        _lakebase_url(),
        cursor_factory=RealDictCursor,
        connect_timeout=_CONNECT_TIMEOUT,
    )
    try:
        yield conn
    finally:
        conn.close()


def run_query(sql: str, params: tuple | dict | None = None) -> list[dict]:
    """Run a read query against Lakebase and return rows as list[dict]."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def run_write(sql: str, params: tuple | dict | None = None) -> int:
    """Run an INSERT/UPDATE/DELETE against Lakebase, return affected row count."""
    with get_connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            conn.commit()
            return cur.rowcount