"""
Weather-prediction MCP server.

Exposes weather tools over MCP (Model Context Protocol) so a Databricks Agent
Bricks agent can call them like any other tool:

    - get_current_weather(location)          current conditions
    - get_forecast(location, days)           multi-day forecast
    - predict_umbrella_needed(location, date)   derived judgment
    - get_travel_recommendation(location, date) derived judgment
    - get_active_alerts(location)            live NWS watches/warnings
    - search_alert_history(query, limit)     pgvector recall over Lakebase
    - compare_locations(locations, date)     side-by-side day comparison

Structure mirrors Day 3's `alpaca_mcp_server.py`: the tool bodies here are thin
wrappers that resolve arguments, delegate, and shape a return dict. Every HTTP
call lives in `weather_broker.py`, every threshold in `advice.py`, and every
Lakebase read/write in `alert_store.py`.

Data sources are the National Weather Service (api.weather.gov - the same feed
the existing Lakebase alert-harvest pipeline embeds) plus Open-Meteo for
geocoding and non-US coverage. Neither needs an API key, so the only Databricks
secret this app reads is the Lakebase URL.

Deploy this as its own Databricks App (same app.yaml + FastMCP entrypoint
pattern as Day 3, documented at
https://docs.databricks.com/aws/en/agents/mcp-tools/custom-mcp), separate from
the dashboard app, then register its URL as an external MCP server.

Run locally:
    python weather_mcp_server.py
"""

import logging
import os
import threading
from contextvars import ContextVar

from fastmcp import FastMCP
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

import advice
import alert_store
import weather_broker
from weather_broker import WeatherApiError

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("weather-mcp-server")

# Turn Lakebase logging off entirely if you want to run the MCP server without
# a database (the weather tools themselves have no Lakebase dependency).
LOG_TOOL_CALLS = os.environ.get("LOG_TOOL_CALLS", "true").lower() == "true"

# search_alert_history reads the harvested alert archive. Postgres can't query
# across databases, so if this app's database doesn't contain (or can't reach)
# the alert tables, the tool is left unregistered rather than exposed as a tool
# that always errors - an agent that can't see a tool won't call it and won't
# have to explain a failure to the user.
ALERT_SEARCH_ENABLED = os.environ.get("ALERT_SEARCH_ENABLED", "true").lower() == "true"

_request_context: ContextVar[dict] = ContextVar("request_context", default={})

mcp = FastMCP("weather-forecast")


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Capture the HTTP headers Databricks injects with end-user identity."""

    async def dispatch(self, request: Request, call_next):
        _request_context.set(
            {
                "x-forwarded-user": request.headers.get("x-forwarded-user"),
                "x-forwarded-email": request.headers.get("x-forwarded-email"),
            }
        )
        return await call_next(request)


def _end_user_email():
    """The end user behind the request, falling back to the service principal."""
    headers = _request_context.get()
    forwarded = headers.get("x-forwarded-user") or headers.get("x-forwarded-email")
    if forwarded:
        return forwarded
    try:
        from databricks.sdk import WorkspaceClient

        return WorkspaceClient().current_user.me().user_name
    except Exception:
        return None


def _log(tool_name, **kwargs):
    """
    Record a tool call without blocking the response.

    Logging used to run inline, which meant a Lakebase instance waking from
    scale-to-zero could hold the request open long enough for the MCP gateway
    to reset the stream (RST_STREAM / INTERNAL_ERROR) - even though the weather
    data had already been fetched successfully. The log is telemetry, so it
    goes to a daemon thread and the tool returns immediately.

    The end-user identity is read here, on the request thread, because the
    ContextVar holding it isn't visible from the worker thread.
    """
    if not LOG_TOOL_CALLS:
        return

    user_email = _end_user_email()

    def _write():
        alert_store.log_tool_call(tool_name, user_email=user_email, **kwargs)

    threading.Thread(target=_write, daemon=True, name=f"log-{tool_name}").start()


def _error(tool_name, message, location_input=None):
    """
    Shape an upstream failure into something the agent can act on.

    Deliberately not raised: the agent's system prompt tells it to relay tool
    errors verbatim and ask the user to clarify, which only works if the error
    arrives as a normal tool result rather than a transport-level exception.
    """
    logger.info("%s failed: %s", tool_name, message)
    _log(tool_name, location_input=location_input, status="error", error_message=str(message))
    return {"status": "error", "tool": tool_name, "message": str(message)}


# ---------------------------------------------------------------------------
# Required tool 1: current conditions
# ---------------------------------------------------------------------------


@mcp.tool
def get_current_weather(location: str) -> dict:
    """
    Get current observed weather conditions for a location.

    Uses the nearest National Weather Service observation station for US
    locations and Open-Meteo everywhere else. Temperatures are returned in both
    Celsius and Fahrenheit, and wind in both km/h and mph, so no unit
    conversion is needed before answering.

    Args:
        location: City name ("Chicago"), city and state ("Austin, TX"), or
            coordinates as "lat,lon" ("41.88,-87.63").

    Returns:
        A dict with status, location (resolved name and coordinates), source,
        observed_at, conditions, temperature_c/f, feels_like_c/f, humidity_pct,
        wind_kph/mph and wind_direction_deg. On failure: status "error" and a
        message explaining what went wrong.
    """
    try:
        result = weather_broker.get_current_conditions(location)
    except WeatherApiError as exc:
        return _error("get_current_weather", exc, location)

    result["status"] = "success"
    _log(
        "get_current_weather",
        location_input=location,
        resolved_location=result["location"]["name"],
        latitude=result["location"]["latitude"],
        longitude=result["location"]["longitude"],
        source=result["source"],
        verdict=result["conditions"],
        detail={"temperature_c": result["temperature_c"]},
    )
    return result


# ---------------------------------------------------------------------------
# Required tool 2: forecast
# ---------------------------------------------------------------------------


@mcp.tool
def get_forecast(location: str, days: int = 5) -> dict:
    """
    Get a daily forecast for the next N days.

    National Weather Service forecasts arrive as 12-hour day/night periods and
    are folded into one row per calendar day: the daytime half supplies the
    high, the narrative and the precipitation chance, the night half supplies
    the low. Non-US locations come from Open-Meteo in the same shape.

    Args:
        location: City name, "City, ST", or "lat,lon".
        days: How many days to return, 1-7 (default 5). Values outside that
            range are clamped rather than rejected.

    Returns:
        A dict with status, location, source, and days: a list of dicts each
        with date (YYYY-MM-DD), high_c/high_f, low_c/low_f, precip_chance_pct,
        conditions, wind_kph/wind_mph and summary.
    """
    try:
        result = weather_broker.get_forecast(location, days)
    except WeatherApiError as exc:
        return _error("get_forecast", exc, location)

    result["status"] = "success"
    _log(
        "get_forecast",
        location_input=location,
        resolved_location=result["location"]["name"],
        latitude=result["location"]["latitude"],
        longitude=result["location"]["longitude"],
        source=result["source"],
        verdict=f"{len(result['days'])} day forecast",
    )
    return result


# ---------------------------------------------------------------------------
# Required tool 3: derived prediction
# ---------------------------------------------------------------------------


@mcp.tool
def predict_umbrella_needed(location: str, date: str = "") -> dict:
    """
    Decide whether someone should carry an umbrella, and explain why.

    This is a judgment call, not a passthrough of the forecast. The rules:

      * 60% or higher chance of precipitation -> "yes"
      * 40-59% -> "probably" (pack a compact umbrella, you may not open it)
      * 20-39% -> "unlikely"
      * under 20% -> "no"
      * snow in the forecast -> "no" regardless of percentage, because an
        umbrella is the wrong tool for snow
      * winds at or above 40 km/h with a 40%+ chance -> "no", because an
        umbrella inverts at that speed; recommend a hooded rain shell instead

    Args:
        location: City name, "City, ST", or "lat,lon".
        date: Target date as YYYY-MM-DD. Defaults to the first day in the
            forecast window (today) when omitted.

    Returns:
        A dict with status, location, date, verdict (yes / probably / unlikely
        / no / unknown), confidence, reason (the threshold that fired), and the
        forecast row the decision was based on.
    """
    try:
        forecast = weather_broker.get_forecast(location, days=7)
    except WeatherApiError as exc:
        return _error("predict_umbrella_needed", exc, location)

    day, problem = advice.pick_day(forecast["days"], date or None)
    if problem:
        return _error("predict_umbrella_needed", problem, location)

    verdict = advice.umbrella_verdict(
        day.get("precip_chance_pct"), day.get("wind_kph"), day.get("conditions")
    )

    result = {
        "status": "success",
        "location": forecast["location"],
        "source": forecast["source"],
        "date": day["date"],
        "verdict": verdict["verdict"],
        "confidence": verdict["confidence"],
        "reason": verdict["reason"],
        "forecast": day,
    }
    _log(
        "predict_umbrella_needed",
        location_input=location,
        resolved_location=forecast["location"]["name"],
        latitude=forecast["location"]["latitude"],
        longitude=forecast["location"]["longitude"],
        source=forecast["source"],
        verdict=verdict["verdict"],
        detail={"date": day["date"], "precip_chance_pct": day.get("precip_chance_pct")},
    )
    return result


# ---------------------------------------------------------------------------
# Stretch tool: composite travel recommendation
# ---------------------------------------------------------------------------


@mcp.tool
def get_travel_recommendation(location: str, date: str = "") -> dict:
    """
    Score a day 0-100 for being outdoors and say what to wear and bring.

    Combines three signals: the forecast row, the umbrella judgment above, and
    any active NWS alert. Deductions are precipitation up to 35 points, wind
    up to 20, and temperature extremes up to 30 - and an active Severe or
    Extreme alert overrides the arithmetic with a score of 0 and a "do not
    travel" rating, since no amount of pleasant temperature offsets a tornado
    warning.

    Args:
        location: City name, "City, ST", or "lat,lon".
        date: Target date as YYYY-MM-DD. Defaults to the first forecast day.

    Returns:
        A dict with status, location, date, score, rating (great / good /
        mixed / poor / stay in / do not travel), deductions (the arithmetic,
        itemised), clothing advice, umbrella verdict, and any active alerts.
    """
    try:
        forecast = weather_broker.get_forecast(location, days=7)
    except WeatherApiError as exc:
        return _error("get_travel_recommendation", exc, location)

    day, problem = advice.pick_day(forecast["days"], date or None)
    if problem:
        return _error("get_travel_recommendation", problem, location)

    # Alerts are advisory here: if the alert feed is down, still return a
    # recommendation rather than failing the whole tool, but say so.
    alerts, alert_note = [], None
    try:
        alert_payload = weather_broker.get_active_alerts(location)
        alerts = alert_payload.get("alerts", [])
        if not alert_payload.get("supported", True):
            alert_note = alert_payload.get("note")
    except WeatherApiError as exc:
        alert_note = f"Active alerts could not be checked: {exc}"

    score = advice.travel_score(day, alerts)
    clothing = advice.clothing_advice(day.get("high_c"), day.get("low_c"), day.get("wind_kph"))
    umbrella = advice.umbrella_verdict(
        day.get("precip_chance_pct"), day.get("wind_kph"), day.get("conditions")
    )

    result = {
        "status": "success",
        "location": forecast["location"],
        "source": forecast["source"],
        "date": day["date"],
        "score": score["score"],
        "rating": score["rating"],
        "deductions": score["deductions"],
        "clothing": clothing["advice"],
        "layer": clothing["layer"],
        "umbrella": umbrella["verdict"],
        "umbrella_reason": umbrella["reason"],
        "active_alerts": alerts,
        "alert_note": alert_note,
        "forecast": day,
    }
    _log(
        "get_travel_recommendation",
        location_input=location,
        resolved_location=forecast["location"]["name"],
        latitude=forecast["location"]["latitude"],
        longitude=forecast["location"]["longitude"],
        source=forecast["source"],
        verdict=f"{score['rating']} ({score['score']})",
        detail={"date": day["date"], "alerts": len(alerts)},
    )
    return result


# ---------------------------------------------------------------------------
# Stretch tool: live severe weather alerts
# ---------------------------------------------------------------------------


@mcp.tool
def get_active_alerts(location: str) -> dict:
    """
    Get active National Weather Service watches, warnings and advisories.

    US and US territories only. For locations outside that coverage the tool
    returns supported=False with an empty alert list rather than an error, so
    the agent can say "there's no official alert coverage there" instead of
    treating it as a failure.

    Args:
        location: City name, "City, ST", or "lat,lon".

    Returns:
        A dict with status, location, supported, count, and alerts: a list of
        dicts with event, headline, severity, urgency, certainty, area,
        effective, expires and instruction.
    """
    try:
        result = weather_broker.get_active_alerts(location)
    except WeatherApiError as exc:
        return _error("get_active_alerts", exc, location)

    result["status"] = "success"
    _log(
        "get_active_alerts",
        location_input=location,
        resolved_location=result["location"]["name"],
        latitude=result["location"]["latitude"],
        longitude=result["location"]["longitude"],
        source=result["source"],
        verdict=f"{result.get('count', 0)} active",
    )
    return result


# ---------------------------------------------------------------------------
# Stretch tool: semantic recall over the Lakebase alert archive
# ---------------------------------------------------------------------------


def search_alert_history(query: str, limit: int = 5, event_type: str = "") -> dict:
    """
    Semantic search over previously harvested NWS alerts stored in Lakebase.

    Answers questions about what has already happened ("what flood warnings
    were issued around Houston?") rather than what is happening now. The query
    is embedded with all-MiniLM-L6-v2 and matched against archived alert-text
    chunks using pgvector cosine distance.

    Use get_active_alerts for anything happening right now; this tool reads an
    archive and may return expired alerts.

    Args:
        query: Natural-language description of the alerts to find.
        limit: Max results, default 5.
        event_type: Optional filter on NWS event type, e.g. "Flood" or
            "Winter Storm". Matched case-insensitively as a substring.

    Returns:
        A dict with status, query, count, and results: a list of dicts with
        event, headline, area_desc, severity, effective, expires, chunk_text
        and similarity (0-1, higher is closer).
    """
    if not query or not query.strip():
        return _error("search_alert_history", "a search query is required")

    try:
        rows = alert_store.search_alerts(query, limit, event_type or None)
    except Exception as exc:
        logger.exception("Alert history search failed")
        return _error(
            "search_alert_history",
            f"could not search the alert archive: {exc}",
        )

    _log("search_alert_history", location_input=query, verdict=f"{len(rows)} hits")
    return {
        "status": "success",
        "query": query,
        "count": len(rows),
        "model": alert_store.EMBEDDING_MODEL,
        "results": rows,
    }


# Registered as an MCP tool only when the alert archive is actually reachable
# from this app's database. mcp.tool() works as a plain function here, which is
# all @mcp.tool does above.
if ALERT_SEARCH_ENABLED:
    search_alert_history = mcp.tool(search_alert_history)
else:
    logger.info(
        "ALERT_SEARCH_ENABLED=false - search_alert_history is not registered. "
        "Set it true once the harvested alert tables are reachable from the "
        "database in LAKEBASE_SECRET_KEY."
    )


# ---------------------------------------------------------------------------
# Stretch tool: multi-city comparison
# ---------------------------------------------------------------------------


@mcp.tool
def compare_locations(locations: str, date: str = "") -> dict:
    """
    Compare the same forecast day across several locations and rank them.

    Each location is scored with the same 0-100 travel score used by
    get_travel_recommendation, so the ranking is comparable across cities in
    different countries and unit systems.

    Args:
        locations: Comma-separated list of 2-5 locations, e.g.
            "Chicago, Austin, Denver".
        date: Target date as YYYY-MM-DD. Defaults to the first forecast day.

    Returns:
        A dict with status, date, ranked (best first, each with location,
        score, rating, high/low and precip chance) and failed (locations that
        could not be resolved, with the reason for each).
    """
    names = [n.strip() for n in (locations or "").split(",") if n.strip()]
    if len(names) < 2:
        return _error("compare_locations", "pass at least two comma-separated locations")
    names = names[:5]

    ranked, failed = [], []
    for name in names:
        try:
            forecast = weather_broker.get_forecast(name, days=7)
            day, problem = advice.pick_day(forecast["days"], date or None)
            if problem:
                failed.append({"location": name, "reason": problem})
                continue
            score = advice.travel_score(day)
            ranked.append(
                {
                    "location": forecast["location"]["name"],
                    "date": day["date"],
                    "score": score["score"],
                    "rating": score["rating"],
                    "high_c": day.get("high_c"),
                    "high_f": day.get("high_f"),
                    "low_c": day.get("low_c"),
                    "low_f": day.get("low_f"),
                    "precip_chance_pct": day.get("precip_chance_pct"),
                    "conditions": day.get("conditions"),
                }
            )
        except WeatherApiError as exc:
            failed.append({"location": name, "reason": str(exc)})

    if not ranked:
        return _error("compare_locations", "none of those locations could be resolved", locations)

    ranked.sort(key=lambda row: row["score"], reverse=True)
    _log("compare_locations", location_input=locations, verdict=f"best: {ranked[0]['location']}")
    return {
        "status": "success",
        "date": ranked[0]["date"],
        "ranked": ranked,
        "failed": failed,
    }


if __name__ == "__main__":
    # Middleware must be attached before the server starts serving.
    if getattr(mcp, "app", None) is not None:
        mcp.app.add_middleware(RequestContextMiddleware)

    # Databricks Apps route external HTTP traffic to this port via app.yaml;
    # streamable-http is the transport the Databricks MCP client/gateway
    # expects when you host your own MCP server as an app.
    port = int(os.getenv("DATABRICKS_APP_PORT", os.getenv("PORT", 8000)))
    mcp.run(transport="http", host="0.0.0.0", port=port)