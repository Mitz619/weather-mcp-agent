"""
One-time setup: create the Databricks secret scope and store the Lakebase URL.

Run this locally with the Databricks CLI configured, or from a notebook -
never commit the resulting secret value anywhere.

This project needs exactly ONE secret. Both weather sources (api.weather.gov
and api.open-meteo.com) are keyless, so there is no weather API key to store.

Usage:
    python setup_secrets.py
"""

import getpass

from databricks.sdk import WorkspaceClient
from databricks.sdk.service import workspace

SCOPE = "database"

w = WorkspaceClient()

try:
    w.secrets.create_scope(scope=SCOPE)
    print(f"Created secret scope {SCOPE!r}")
except Exception as exc:
    print(f"Scope {SCOPE!r} already exists (or could not be created): {exc}")

# This app runs against its own database inside the shared Lakebase project,
# so it gets its own secret key. Do NOT overwrite "lakebase-url" - the other
# apps still point at databricks_postgres through that key.
#
# Example value (note: no trailing whitespace - a stray newline here makes
# Postgres reject the sslmode parameter with a confusing error):
#   postgresql://ROLE:PASSWORD@HOST.database.cloud.databricks.com:5432/weather_mcp?sslmode=require
w.secrets.put_secret(
    scope=SCOPE,
    key="lakebase-url-mcp",
    string_value=getpass.getpass("Paste your weather_mcp Lakebase URL: ").strip(),
)
print("Stored database/lakebase-url-mcp")

# Let the app service principal read the scope.
w.secrets.put_acl(
    scope=SCOPE,
    principal="users",
    permission=workspace.AclPermission.READ,
)
print("Granted READ on the scope to 'users'")