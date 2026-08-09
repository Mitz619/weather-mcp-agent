-- Lakebase (Postgres) schema for the weather MCP server.
--
-- Run this against the same Lakebase instance the existing weather-alert
-- harvest pipeline writes to, using the native Postgres role whose static
-- password is stored in the `database/lakebase-url` Databricks secret.
--
-- Two objects:
--   1. weather_agent_queries - new table, written by the MCP server on every
--      tool call and read by the dashboard app.
--   2. mcp_alert_search      - a VIEW that adapts the existing alert tables
--      into the shape search_alert_history expects. This is the ONLY place
--      the MCP server is coupled to the harvest pipeline's schema: edit the
--      view, not the Python.


-- ---------------------------------------------------------------------------
-- 1. Tool-call log
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS weather_agent_queries (
    id              BIGSERIAL PRIMARY KEY,
    user_email      TEXT,                 -- from the X-Forwarded-User header
    tool_name       TEXT NOT NULL,
    location_input  TEXT,                 -- exactly what the agent passed in
    resolved_location TEXT,               -- what the geocoder resolved it to
    latitude        DOUBLE PRECISION,
    longitude       DOUBLE PRECISION,
    source          TEXT,                 -- NWS or Open-Meteo
    verdict         TEXT,                 -- the tool's headline answer
    detail          JSONB,                -- thresholds/inputs behind the verdict
    status          TEXT NOT NULL DEFAULT 'success',   -- success | error
    error_message   TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS weather_agent_queries_created_idx
    ON weather_agent_queries (created_at DESC);

CREATE INDEX IF NOT EXISTS weather_agent_queries_tool_idx
    ON weather_agent_queries (tool_name, created_at DESC);


-- ---------------------------------------------------------------------------
-- 2. Compatibility view over the existing harvested-alert tables
-- ---------------------------------------------------------------------------
--
-- search_alert_history queries a single relation with these columns:
--
--   id, event, headline, area_desc, severity, effective, expires,
--   chunk_text, embedding (vector(384))
--
-- Below is the shape assumed by the alert pipeline (one alerts table plus one
-- chunk-embeddings table). Change the table and column names on the right-hand
-- side to match the real schema - nothing in Python needs to change as long as
-- the output column names stay the same.
--
-- Check what you actually have first:
--     \d weather_alerts
--     \d weather_alert_embeddings

CREATE EXTENSION IF NOT EXISTS vector;

CREATE OR REPLACE VIEW mcp_alert_search AS
SELECT
    a.id::text          AS id,
    a.event             AS event,
    a.headline          AS headline,
    a.area_desc         AS area_desc,
    a.severity          AS severity,
    a.effective         AS effective,
    a.expires           AS expires,
    e.chunk_text        AS chunk_text,
    e.embedding         AS embedding
FROM weather_alerts a
JOIN weather_alert_embeddings e
  ON e.alert_id = a.id;

-- If the pipeline stores alert text and embedding in one table, the view is
-- simpler - drop the join and select the columns directly:
--
-- CREATE OR REPLACE VIEW mcp_alert_search AS
-- SELECT id::text, event, headline, area_desc, severity,
--        effective, expires, alert_text AS chunk_text, embedding
-- FROM weather_alerts;


-- ---------------------------------------------------------------------------
-- 3. Optional: speed up the vector search once the archive is large
-- ---------------------------------------------------------------------------
-- An index has to be built on the underlying table, not the view. Match the
-- operator class to the distance used in alert_store.search_alerts (<=>,
-- cosine).
--
-- CREATE INDEX IF NOT EXISTS weather_alert_embeddings_cosine_idx
--     ON weather_alert_embeddings
--     USING ivfflat (embedding vector_cosine_ops)
--     WITH (lists = 100);
