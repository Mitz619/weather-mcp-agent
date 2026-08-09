# Weather-prediction MCP server + Agent Bricks agent

Homework build following the Day 3 pattern (`mcp_server/` + `dashboard/` split,
FastMCP over streamable HTTP, a broker adapter holding all the HTTP, secrets via
`WorkspaceClient().secrets.get_secret()`), with the Alpaca paper-trading layer
swapped for weather.

It reuses the existing Lakebase weather pipeline rather than starting fresh: the
harvested NWS alerts already sitting in Lakebase/pgvector are exposed as a
seventh tool, so the agent can answer historical alert questions as well as
live ones.

## Architecture

```
                                              +--> api.weather.gov  (NWS: forecasts, observations, alerts)
Agent Bricks agent --(MCP)--> mcp_server/ ----+
   "will it rain in                           +--> api.open-meteo.com (geocoding + non-US coverage)
    Chicago tomorrow?"        weather_mcp_server.py
                              weather_broker.py   <- all HTTP + parsing
                              advice.py           <- all thresholds
                              alert_store.py      <- all Lakebase
                                      |
                                      | writes every tool call
                                      | reads archived alert vectors
                                      v
                              Lakebase (Postgres + pgvector)
                                weather_agent_queries   (new)
                                mcp_alert_search        (view over the
                                      ^                  existing harvest tables)
                                      |
                              dashboard/app.py  <- reads the same log
```

Two separate Databricks Apps deployed from two subfolders of the same Git
folder. One serves MCP tool calls to the agent; the other serves a human-facing
console. They share code by duplication (`weather_broker.py`, `advice.py`,
`alert_store.py`, `lakebase.py` appear in both folders), because each app
deploys independently from its own folder with its own `requirements.txt` —
the same tradeoff Day 3 makes with `alpaca_broker.py`.

## Weather API + auth

| | |
| --- | --- |
| **Primary source** | National Weather Service, `api.weather.gov` |
| **Secondary source** | Open-Meteo, `api.open-meteo.com` |
| **Auth** | None. Both are keyless. |
| **Secrets stored** | One — the Lakebase URL, at `database/lakebase-url` |

NWS is primary because it's the same feed the existing alert-harvest pipeline
embeds, and because it's the only one of the two carrying official watches and
warnings. It's US-only and it publishes forecasts as 12-hour day/night periods,
so `weather_broker.fold_nws_periods()` folds each day/night pair into one
calendar day.

Open-Meteo does two jobs: it geocodes every location (NWS needs coordinates),
and it covers everything NWS doesn't — non-US locations, and US locations where
the nearest observation station is reporting nulls, which happens often enough
to matter. Falling back is automatic and the source is named in every response.

Neither API needs a key, which means there is nothing to leak. `setup_secrets.py`
stores only the Lakebase URL, and `.env` is gitignored.

**Units:** every temperature comes back in both C and F, every wind speed in
both kph and mph. The agent never converts by hand and never mixes units when
comparing a US city with a non-US one.

## Tools

Three required capabilities plus four stretch tools.

| Tool | Kind | What it does |
| --- | --- | --- |
| `get_current_weather(location)` | required | Current temp, conditions, humidity, wind. Nearest NWS station, else Open-Meteo. |
| `get_forecast(location, days)` | required | 1–7 day forecast: high/low, precipitation chance, conditions, wind. |
| `predict_umbrella_needed(location, date)` | required (judgment) | Umbrella verdict with the threshold that produced it. |
| `get_travel_recommendation(location, date)` | stretch (judgment) | 0–100 outdoor score, clothing advice, itemised deductions. |
| `get_active_alerts(location)` | stretch | Live NWS watches/warnings/advisories. |
| `search_alert_history(query, limit, event_type)` | stretch | pgvector semantic search over the archived alerts in Lakebase. |
| `compare_locations(locations, date)` | stretch | Ranks 2–5 places for the same day on the same score. |

### The judgment, spelled out

`predict_umbrella_needed` is the tool that isn't a passthrough. Its rules live
in `advice.py` as pure functions, and every verdict ships with the reason:

- ≥ 60% chance of precipitation → **yes**
- 40–59% → **probably** (pack a compact one, you may not open it)
- 20–39% → **unlikely**
- < 20% → **no**
- snow in the forecast → **no** at any percentage — an umbrella is the wrong
  tool for snow
- wind ≥ 40 km/h with a 40%+ chance → **no**, because an umbrella inverts at
  that speed; recommend a hooded shell instead

The 40/60 split rather than a single 50% cut is deliberate: below 20% the day is
effectively dry, above 60% rain is more likely than not, and the band between is
genuinely a judgment call — so the tool says so instead of pretending to be
certain. The wind and snow overrides are the part a raw percentage can't reach.

`get_travel_recommendation` scores a day out of 100: precipitation costs up to
35 points, wind up to 20, temperature extremes up to 30, and every deduction is
returned as a line of arithmetic the agent can read out. An active **Severe** or
**Extreme** NWS alert bypasses the arithmetic entirely and returns 0 / "do not
travel" — no amount of pleasant temperature offsets a tornado warning.

### Error handling

Tools return `{"status": "error", "message": ...}` rather than raising, because
the agent is instructed to relay failures and ask the user to clarify — which
only works if the error arrives as a normal tool result. Nothing returns a stack
trace.

- Unresolvable place name → *"could not find a place called 'Narnia'. Try adding
  a state or country, e.g. 'Springfield, IL', or pass coordinates as 'lat,lon'."*
- Date outside the forecast window → the error lists the dates that are available.
- Non-US location asking for alerts → `supported: false` and a note, not an
  error, so the agent says "no official alert coverage there" rather than
  implying it's safe.
- Alert feed down during a travel recommendation → still returns the
  recommendation, with `alert_note` explaining alerts couldn't be checked.
- Lakebase logging failure → swallowed. A logging problem must never turn a
  good weather answer into a tool error.

## Files

```
mcp_server/
  weather_mcp_server.py   FastMCP server, 7 @mcp.tool functions (thin)
  weather_broker.py       every HTTP call + response parsing
  advice.py               every threshold, as pure testable functions
  alert_store.py          pgvector search + tool-call logging
  lakebase.py             Postgres connection helper
  test_tools.py           offline tests for the logic (no network, no DB)
  smoke_test.py           live tests against NWS, Open-Meteo and Lakebase
  app.yaml, requirements.txt
dashboard/
  app.py                  Flask console (extra credit)
  templates/index.html
  weather_broker.py, advice.py, alert_store.py, lakebase.py   (duplicated)
  app.yaml, requirements.txt
sql/schema_weather.sql    tool-call log table + compatibility view
agent/system_prompt.md    Agent Bricks system prompt + eval prompts
setup_secrets.py          one-time Lakebase URL secret
```

## Setup

### 1. Create the Lakebase objects

Run `sql/schema_weather.sql` against the Lakebase instance the alert pipeline
already writes to. It creates `weather_agent_queries` (new) and the
`mcp_alert_search` view.

**Edit the view before running it.** It's the only place this project is
coupled to the harvest pipeline's schema — point it at the real table and column
names and no Python changes. Check what you have with `\d weather_alerts` first.

If you'd rather skip Lakebase entirely, set `LOG_TOOL_CALLS=false` in
`mcp_server/app.yaml`; the six weather tools have no database dependency and
only `search_alert_history` stops working.

### 2. Store the Lakebase secret

```bash
python setup_secrets.py
```

Or from the CLI:

```bash
databricks secrets put-secret database lakebase-url --string-value "$(echo -n 'postgresql://ROLE:PASSWORD@HOST.database.cloud.databricks.com:5432/databricks_postgres?sslmode=require' | base64)"
```

No trailing newline — a stray one makes Postgres reject `sslmode` with a
confusing error.

### 3. Run locally

```bash
cd mcp_server && pip install -r requirements.txt
python test_tools.py          # offline: thresholds + NWS period folding
python smoke_test.py          # live: NWS, Open-Meteo, Lakebase, pgvector
python weather_mcp_server.py  # MCP on :8000
```

`test_tools.py` runs anywhere — no network, no database — so it's the one to run
before deploying. `smoke_test.py` is the post-deploy check: it confirms egress,
the Lakebase secret, and that the `mcp_alert_search` view matches your real
tables. Its last two checks need Lakebase and will fail by design if you're
running with `LOG_TOOL_CALLS=false`.

Second terminal:

```bash
cd dashboard && pip install -r requirements.txt && python app.py   # UI on :8001
```

Sanity-check the tools with an [MCP Inspector](https://docs.databricks.com/aws/en/agents/mcp-tools/connect-clients)
against `http://localhost:8000` before deploying.

### 4. Deploy both apps

Git folder + Apps UI, no CLI needed, two apps from two subfolders:

1. Create a Git folder for this repo.
2. **Compute > Apps > Create app > Custom**, name it `weather-forecast-mcp`,
   point its source at the Git folder's `mcp_server/` subfolder. Deploy, copy
   the app URL.
3. Repeat for `dashboard/`, named e.g. `weather-agent-console`.

Before deploying, put a real contact address in `WEATHER_USER_AGENT` in both
`app.yaml` files — `api.weather.gov` returns 403 for requests without a
descriptive User-Agent.

### 5. Register the MCP server

**AI Gateway > MCPs > Add MCP**, paste the `weather-forecast-mcp` app URL as a
streamable-HTTP endpoint, name it `weather-forecast`, save. Databricks
introspects the server and lists all seven tools.

### 6. Build the agent

**Agents > Agent Bricks > Create agent > Custom LLM**, add the
`weather-forecast` MCP server under Tools, and paste the system prompt from
`agent/system_prompt.md`. That file also has seven evaluation prompts covering
each tool path, including a deliberately unresolvable location.

## Demo

> Replace the three transcripts below with your own before submitting —
> screenshots of the Agent Bricks chat showing the tool-call trace work well.

**1. "Will it rain in Chicago tomorrow?"**

```
tool: predict_umbrella_needed(location="Chicago", date="2026-08-10")
  -> verdict "probably", confidence "medium", precip_chance_pct 45
     reason: "Precipitation chance is 45%, in the 40-60% band. Worth packing a
              compact umbrella, though you may not open it."

Probably worth taking one. The National Weather Service has Chicago at a 45%
chance of showers on Monday 10 August — right in the band where it's a coin
flip, so a compact umbrella is the safe call. High of 26C / 79F.
```

**2. "Should I bring a jacket to Austin this weekend?"**

```
tool: get_travel_recommendation(location="Austin, TX", date="2026-08-15")
  -> score 62, rating "good", layer "heat caution"
     deductions: ["-11 for a 32% chance of precipitation", "-9 for a high of 35C"]

No jacket — the opposite problem. Austin hits 35C / 95F on Saturday, so light
clothing, sun cover, and more water than you think you need. There's a 32%
chance of afternoon storms, which isn't enough to plan around. Scores 62/100
for being outside, mostly docked for the heat.
```

**3. "Any severe weather near Oklahoma City right now?"**

```
tool: get_active_alerts(location="Oklahoma City")
  -> count 1, event "Severe Thunderstorm Warning", severity "Severe"

Yes — there's an active Severe Thunderstorm Warning for Oklahoma County,
in effect until 6:45 PM CDT. The NWS instruction is: "Move to an interior room
on the lowest floor of a building." Full details and updates at weather.gov.
```

## Notes on Databricks Free Edition

- `psycopg2-binary` is used in both apps because they're Databricks Apps.
  Don't reuse `lakebase.py` as-is in a serverless notebook — psycopg2 aborts
  there; use `pg8000` in notebook code.
- Auth is a native Postgres role with a static password (created in the
  Lakebase UI), not `generate_database_credential()`, which isn't available on
  Free Edition.
- If the MCP app can't reach `api.weather.gov` or `api.open-meteo.com`, the
  broker returns a clean error naming outbound-egress restrictions as the
  likely cause. The existing GitHub Actions sync that feeds the alert archive
  is the fallback path: with the archive populated, `search_alert_history`
  keeps working even when live calls don't.
- `sentence-transformers` is only in the MCP server's requirements, and the
  model loads lazily on the first `search_alert_history` call — so a cold start
  and the health check stay fast, and a model download failure can't take the
  server down at boot.
