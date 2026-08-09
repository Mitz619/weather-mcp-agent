-- Lakebase (Postgres) schema for the weather MCP server.
--
-- This project runs against its OWN database inside the single Lakebase
-- project Free Edition allows (one project per account; up to 500 databases
-- per branch). A separate database keeps the MCP server's tables away from the
-- weather-harvest pipeline's tables.
--
-- IMPORTANT: sections 0 and 1 run against DIFFERENT databases. Postgres has no
-- USE statement - reconnect between them by changing the database name in the
-- connection URL, or by picking the database in the Lakebase SQL editor.


-- ===========================================================================
-- 0. Create the database  (connect to: databricks_postgres)
-- ===========================================================================
-- The role in your connection URL needs CREATEDB. If it doesn't have it,
-- create the database from the Lakebase UI instead and skip to section 1.

-- CREATE DATABASE weather_mcp;
-- GRANT ALL PRIVILEGES ON DATABASE weather_mcp TO <your_role>;

-- Now RECONNECT to weather_mcp before running anything below. The connection
-- URL is the same host, port and role with a new database name on the end:
--   postgresql://ROLE:PASSWORD@HOST:5432/weather_mcp?sslmode=require
--
-- Store it as a NEW secret key. Do not overwrite database/lakebase-url - the
-- other apps still use that one:
--   databricks secrets put-secret database lakebase-url-mcp \
--     --string-value "$(echo -n 'postgresql://...weather_mcp?sslmode=require' | base64)"


-- ===========================================================================
-- 1. Tool-call log  (connect to: weather_mcp)
-- ===========================================================================
-- Extensions are per-database, so pgvector has to be installed here even if
-- it's already installed in databricks_postgres.

CREATE EXTENSION IF NOT EXISTS vector;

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

-- That is everything the MCP server needs to run. With ALERT_SEARCH_ENABLED
-- set to "false" in app.yaml, stop here: six of the seven tools work and none
-- of them touch the alert archive.


-- ===========================================================================
-- 2. OPTIONAL: make search_alert_history work
-- ===========================================================================
-- Postgres cannot query across databases. The harvested alert tables live in
-- databricks_postgres, so a view created here cannot reach them. Pick one:
--
--   Option A - leave it off.  ALERT_SEARCH_ENABLED=false. The tool is never
--     registered, the agent never sees it, nothing fails. Six tools still
--     beats the three the assignment requires.
--
--   Option B - copy the alerts into this database.  Read from
--     databricks_postgres and write here from a notebook (pg8000 on both
--     sides - psycopg2 aborts in serverless kernels). Embeddings are just
--     float arrays; cast them back with ::vector on insert. Create the tables
--     below, load them, create the view, then flip the flag to true.
--
--   Option C - run the MCP server against databricks_postgres after all.
--     Point LAKEBASE_SECRET_KEY back at "lakebase-url", run section 1 there,
--     and the view below works as written - at the cost of the separation the
--     new database was created for.

-- --- Option B: target tables in this database ------------------------------

-- CREATE TABLE IF NOT EXISTS weather_alerts (
--     id          TEXT PRIMARY KEY,
--     event       TEXT,
--     headline    TEXT,
--     area_desc   TEXT,
--     severity    TEXT,
--     effective   TIMESTAMPTZ,
--     expires     TIMESTAMPTZ
-- );
--
-- CREATE TABLE IF NOT EXISTS weather_alert_embeddings (
--     id          BIGSERIAL PRIMARY KEY,
--     alert_id    TEXT REFERENCES weather_alerts (id),
--     chunk_index INT,
--     chunk_text  TEXT,
--     embedding   VECTOR(384)     -- all-MiniLM-L6-v2
-- );

-- --- The view search_alert_history queries ---------------------------------
-- It needs exactly these output column names:
--   id, event, headline, area_desc, severity, effective, expires,
--   chunk_text, embedding
-- Change the right-hand side to match your real column names; nothing in
-- Python changes as long as the output names stay put. Check first with:
--   \d weather_alerts

-- CREATE OR REPLACE VIEW mcp_alert_search AS
-- SELECT
--     a.id::text   AS id,
--     a.event      AS event,
--     a.headline   AS headline,
--     a.area_desc  AS area_desc,
--     a.severity   AS severity,
--     a.effective  AS effective,
--     a.expires    AS expires,
--     e.chunk_text AS chunk_text,
--     e.embedding  AS embedding
-- FROM weather_alerts a
-- JOIN weather_alert_embeddings e ON e.alert_id = a.id;

-- If the pipeline keeps alert text and embedding in one table, drop the join:
--
-- CREATE OR REPLACE VIEW mcp_alert_search AS
-- SELECT id::text, event, headline, area_desc, severity,
--        effective, expires, alert_text AS chunk_text, embedding
-- FROM weather_alerts;


-- ===========================================================================
-- 3. OPTIONAL: index the vectors once the archive is large
-- ===========================================================================
-- Build on the underlying table, not the view. The operator class has to match
-- the distance used in alert_store.search_alerts (<=>, cosine).

-- CREATE INDEX IF NOT EXISTS weather_alert_embeddings_cosine_idx
--     ON weather_alert_embeddings
--     USING ivfflat (embedding vector_cosine_ops)
--     WITH (lists = 100);