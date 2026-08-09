"""
Weather agent console: a small Flask app to WATCH what the Agent Bricks agent
is doing through the weather MCP server.

Same role as Day 3's `dashboard/app.py`. It never serves MCP traffic - it reads
the `weather_agent_queries` table the MCP server writes to on every tool call,
and it can run the same broker functions the agent's tools call so you can
compare the agent's answer against the raw data side by side.

Deploy this as its OWN Databricks App, separate from the MCP server: one app
serves tool calls to the agent, the other serves this UI.

Each Databricks App deploys from its own folder with its own requirements, and
there's no shared package install across apps - so `weather_broker.py`,
`advice.py`, `alert_store.py` and `lakebase.py` are duplicated here rather than
imported from ../mcp_server, exactly as Day 3 duplicates `alpaca_broker.py`.

Run locally:
    python app.py
"""

import logging
import os

from flask import Flask, jsonify, render_template, request

import advice
import alert_store
import weather_broker
from weather_broker import WeatherApiError

logging.basicConfig(level=logging.INFO)

app = Flask(__name__)

DEFAULT_LOCATION = os.environ.get("DEFAULT_LOCATION", "Chicago, IL")


@app.route("/healthz")
def healthz():
    return jsonify({"status": "ok"})


@app.errorhandler(Exception)
def handle_exception(err):
    """Return JSON for every unhandled error instead of an HTML error page."""
    status_code = getattr(err, "code", 500)
    if not isinstance(status_code, int):
        status_code = 500
    app.logger.exception("Unhandled error")
    return jsonify({"error": str(err)}), status_code


@app.route("/")
def index():
    return render_template("index.html", default_location=DEFAULT_LOCATION)


@app.route("/api/calls")
def api_calls():
    """Recent MCP tool calls, newest first, as logged by the MCP server."""
    limit = min(int(request.args.get("limit", 40)), 200)
    try:
        return jsonify({"calls": alert_store.recent_calls(limit)})
    except Exception as exc:
        # A missing table or an unreachable Lakebase shouldn't blank the page -
        # the live lookup panel still works without it.
        return jsonify({"calls": [], "error": str(exc)})


@app.route("/api/lookup")
def api_lookup():
    """
    Run the same broker calls the agent's tools run, for one location.

    Returns current conditions, the 5-day forecast, active alerts and the
    travel recommendation in a single payload so the page can render in one
    round trip.
    """
    location = request.args.get("location", DEFAULT_LOCATION)

    try:
        current = weather_broker.get_current_conditions(location)
        forecast = weather_broker.get_forecast(location, days=5)
    except WeatherApiError as exc:
        return jsonify({"error": str(exc)}), 400

    alerts = {"alerts": [], "supported": True}
    try:
        alerts = weather_broker.get_active_alerts(location)
    except WeatherApiError as exc:
        alerts = {"alerts": [], "supported": True, "note": str(exc)}

    day = forecast["days"][0] if forecast["days"] else {}
    score = advice.travel_score(day, alerts.get("alerts"))
    clothing = advice.clothing_advice(day.get("high_c"), day.get("low_c"), day.get("wind_kph"))
    umbrella = advice.umbrella_verdict(
        day.get("precip_chance_pct"), day.get("wind_kph"), day.get("conditions")
    )

    return jsonify(
        {
            "current": current,
            "forecast": forecast,
            "alerts": alerts,
            "recommendation": {
                "score": score["score"],
                "rating": score["rating"],
                "deductions": score["deductions"],
                "clothing": clothing["advice"],
                "umbrella": umbrella["verdict"],
                "umbrella_reason": umbrella["reason"],
            },
        }
    )


if __name__ == "__main__":
    host = os.getenv("FLASK_RUN_HOST", "0.0.0.0")
    port = int(os.getenv("DATABRICKS_APP_PORT", os.getenv("FLASK_RUN_PORT", 8001)))
    app.run(host=host, port=port)
