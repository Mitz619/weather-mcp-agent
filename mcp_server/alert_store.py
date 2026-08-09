"""
Lakebase-backed alert archive: semantic search and tool-call logging.

This is the module that reuses the existing weather pipeline rather than
starting over. That pipeline already harvests NWS free-text alerts, chunks
them, embeds them with `all-MiniLM-L6-v2` (384-dim) and stores the vectors in
Lakebase/pgvector - so the MCP server can expose historical alert recall as a
tool without re-ingesting anything.

Coupling to the existing schema is deliberately kept in ONE place: the SQL view
`mcp_alert_search` (see `sql/schema_weather.sql`). Point that view at whatever
the real table and column names are and nothing in this file needs to change.

All HTTP-free, all Lakebase - the weather API calls live in weather_broker.py.
"""

from __future__ import annotations

import json
import logging
import os

import lakebase

logger = logging.getLogger("alert-store")

ALERT_VIEW = os.environ.get("ALERT_SEARCH_VIEW", "mcp_alert_search")
QUERY_LOG_TABLE = os.environ.get("QUERY_LOG_TABLE", "weather_agent_queries")
EMBEDDING_MODEL = os.environ.get("EMBEDDING_MODEL", "sentence-transformers/all-MiniLM-L6-v2")

_embedding_model = None


def get_embedding_model():
    """
    Lazy-load the sentence-transformers model.

    Loading is deferred until the first semantic search so that the other six
    tools - and the app's health check - stay fast on a cold start, and so a
    model download failure can't take the whole MCP server down at boot.
    """
    global _embedding_model
    if _embedding_model is None:
        from sentence_transformers import SentenceTransformer

        logger.info("Loading embedding model: %s", EMBEDDING_MODEL)
        _embedding_model = SentenceTransformer(EMBEDDING_MODEL)
    return _embedding_model


def search_alerts(query: str, limit: int = 5, event_filter: str | None = None) -> list[dict]:
    """
    Cosine-similarity search over the archived alert chunks in Lakebase.

    Args:
        query: Natural-language description of the alert to find.
        limit: Max rows to return.
        event_filter: Optional case-insensitive substring match on the NWS
            event type, e.g. "Flood" or "Winter Storm".

    Returns:
        List of dicts with event, headline, area, severity, effective, expires,
        chunk_text and similarity (0-1, higher is closer).
    """
    embedding = get_embedding_model().encode(query).tolist()
    vector = str(embedding)

    where = ""
    params = [vector]
    if event_filter:
        where = "WHERE event ILIKE %s"
        params.append(f"%{event_filter}%")
    params += [vector, int(limit)]

    sql = f"""
        SELECT
            id,
            event,
            headline,
            area_desc,
            severity,
            effective,
            expires,
            chunk_text,
            1 - (embedding <=> %s::vector) AS similarity
        FROM {ALERT_VIEW}
        {where}
        ORDER BY embedding <=> %s::vector
        LIMIT %s
    """

    rows = lakebase.run_query(sql, tuple(params))
    for row in rows:
        if row.get("similarity") is not None:
            row["similarity"] = round(float(row["similarity"]), 4)
        for key in ("effective", "expires"):
            if row.get(key) is not None:
                row[key] = str(row[key])
    return rows


def log_tool_call(
    tool_name: str,
    user_email: str | None = None,
    location_input: str | None = None,
    resolved_location: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    source: str | None = None,
    verdict: str | None = None,
    detail: dict | None = None,
    status: str = "success",
    error_message: str | None = None,
) -> None:
    """
    Record one tool call in Lakebase for the dashboard.

    Best-effort by design: a logging failure must never turn a good weather
    answer into a tool error, so every exception here is swallowed after being
    written to the app log.
    """
    sql = f"""
        INSERT INTO {QUERY_LOG_TABLE}
            (user_email, tool_name, location_input, resolved_location,
             latitude, longitude, source, verdict, detail, status, error_message)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
    """
    try:
        lakebase.run_write(
            sql,
            (
                user_email,
                tool_name,
                location_input,
                resolved_location,
                latitude,
                longitude,
                source,
                verdict,
                lakebase.Json(detail) if detail is not None else None,
                status,
                error_message,
            ),
        )
    except Exception:
        logger.warning("Could not log tool call %s to Lakebase", tool_name, exc_info=True)


def recent_calls(limit: int = 50) -> list[dict]:
    """Most recent logged tool calls, newest first (used by the dashboard app)."""
    rows = lakebase.run_query(
        f"""
        SELECT id, user_email, tool_name, location_input, resolved_location,
               source, verdict, detail, status, error_message, created_at
        FROM {QUERY_LOG_TABLE}
        ORDER BY created_at DESC
        LIMIT %s
        """,
        (int(limit),),
    )
    for row in rows:
        row["created_at"] = row["created_at"].isoformat() if row.get("created_at") else None
        if isinstance(row.get("detail"), str):
            try:
                row["detail"] = json.loads(row["detail"])
            except ValueError:
                pass
    return rows
