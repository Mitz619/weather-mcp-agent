#!/usr/bin/env python
"""
Live smoke test for the weather MCP server.

Same role as Day 3's `test_watchlist.py`: this one actually hits the network
and Lakebase, so it's the test to run *after* deploying (or from a notebook)
to confirm credentials, egress and schema are all wired up.

For the logic tests that run anywhere with no network and no database, use
`test_tools.py` instead. Run both:

    python test_tools.py    # offline: thresholds, unit conversion, period folding
    python smoke_test.py    # live: NWS, Open-Meteo, Lakebase, pgvector
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import advice
import weather_broker
from weather_broker import WeatherApiError

US_LOCATION = os.environ.get("SMOKE_US_LOCATION", "Chicago, IL")
INTL_LOCATION = os.environ.get("SMOKE_INTL_LOCATION", "Sydney")


def test_geocoding():
    """Resolve a place name to coordinates through Open-Meteo."""
    print("\n=== Testing geocoding ===")
    try:
        loc = weather_broker.resolve_location(US_LOCATION)
        print("✓ Resolved successfully:")
        print(f"  Query:      {loc['query']}")
        print(f"  Name:       {loc['name']}, {loc['region']}, {loc['country']}")
        print(f"  Coords:     {loc['latitude']}, {loc['longitude']}")
        return True
    except WeatherApiError as e:
        print(f"✗ Failed to geocode: {e}")
        return False


def test_bad_location():
    """A nonsense place name should produce a clean error, not a stack trace."""
    print("\n=== Testing bad-location handling ===")
    try:
        weather_broker.resolve_location("Narnia, Middle Earth")
        print("✗ Expected a WeatherApiError but the lookup succeeded")
        return False
    except WeatherApiError as e:
        print("✓ Clean error returned:")
        print(f"  {e}")
        return True
    except Exception as e:
        print(f"✗ Wrong exception type ({type(e).__name__}): {e}")
        return False


def test_current_conditions():
    """Fetch current conditions, ideally from an NWS observation station."""
    print("\n=== Testing get_current_weather ===")
    try:
        now = weather_broker.get_current_conditions(US_LOCATION)
        print("✓ Current conditions retrieved:")
        print(f"  Location:   {now['location']['name']}")
        print(f"  Source:     {now['source']}")
        print(f"  Station:    {now.get('station', 'n/a')}")
        print(f"  Conditions: {now['conditions']}")
        print(f"  Temp:       {now['temperature_c']}C / {now['temperature_f']}F")
        print(f"  Humidity:   {now['humidity_pct']}%")
        print(f"  Wind:       {now['wind_kph']} kph / {now['wind_mph']} mph")
        if "National Weather Service" not in now["source"]:
            print("  ⚠ Fell back to Open-Meteo - the nearest NWS station may be reporting nulls")
        return True
    except WeatherApiError as e:
        print(f"✗ Failed to get current conditions: {e}")
        return False


def test_forecast():
    """Fetch a 5-day forecast and confirm the day/night folding produced daily rows."""
    print("\n=== Testing get_forecast ===")
    try:
        forecast = weather_broker.get_forecast(US_LOCATION, days=5)
        days = forecast["days"]
        print(f"✓ Forecast retrieved from {forecast['source']}:")
        for day in days:
            print(
                f"  {day['date']}  high {day['high_c']}C / low {day['low_c']}C"
                f"  precip {day['precip_chance_pct']}%  {day['conditions']}"
            )
        if not days:
            print("✗ Forecast came back empty")
            return False
        if days[0]["high_c"] is None and days[0]["low_c"] is None:
            print("✗ First day has no temperatures - period folding may have failed")
            return False
        return True
    except WeatherApiError as e:
        print(f"✗ Failed to get forecast: {e}")
        return False


def test_international():
    """Non-US locations should fall through to Open-Meteo rather than failing."""
    print("\n=== Testing non-US fallback ===")
    try:
        forecast = weather_broker.get_forecast(INTL_LOCATION, days=3)
        print(f"✓ {forecast['location']['name']} covered by {forecast['source']}")
        print(f"  {len(forecast['days'])} days returned")

        alerts = weather_broker.get_active_alerts(INTL_LOCATION)
        if alerts.get("supported") is False:
            print("✓ Alerts correctly reported as unsupported outside NWS coverage:")
            print(f"  {alerts['note']}")
        else:
            print("  ⚠ Expected supported=False for a non-US location")
        return True
    except WeatherApiError as e:
        print(f"✗ Failed on international location: {e}")
        return False


def test_alerts():
    """Fetch active NWS alerts. Zero alerts is a pass - it means the feed answered."""
    print("\n=== Testing get_active_alerts ===")
    try:
        result = weather_broker.get_active_alerts(US_LOCATION)
        print(f"✓ Alert feed responded: {result['count']} active for {result['location']['name']}")
        for alert in result["alerts"][:3]:
            print(f"  - [{alert['severity']}] {alert['event']}: {alert['headline']}")
        return True
    except WeatherApiError as e:
        print(f"✗ Failed to get alerts: {e}")
        return False


def test_judgment():
    """Run the derived-judgment path end to end against live forecast data."""
    print("\n=== Testing predict_umbrella_needed (live data) ===")
    try:
        forecast = weather_broker.get_forecast(US_LOCATION, days=7)
        day, problem = advice.pick_day(forecast["days"])
        if problem:
            print(f"✗ {problem}")
            return False
        verdict = advice.umbrella_verdict(
            day.get("precip_chance_pct"), day.get("wind_kph"), day.get("conditions")
        )
        print(f"✓ Verdict for {day['date']}: {verdict['verdict']} ({verdict['confidence']})")
        print(f"  {verdict['reason']}")

        score = advice.travel_score(day)
        print(f"✓ Travel score: {score['score']}/100 - {score['rating']}")
        for line in score["deductions"]:
            print(f"  {line}")
        return True
    except WeatherApiError as e:
        print(f"✗ Failed: {e}")
        return False


def test_lakebase_log():
    """Write a row to weather_agent_queries and read it back."""
    print("\n=== Testing Lakebase tool-call log ===")
    try:
        import alert_store

        alert_store.log_tool_call(
            "smoke_test",
            location_input=US_LOCATION,
            verdict="smoke test row",
            detail={"source": "smoke_test.py"},
        )
        rows = alert_store.recent_calls(limit=5)
        if not rows:
            print("✗ Wrote a row but read none back - check QUERY_LOG_TABLE")
            return False
        print(f"✓ Log round-trip worked, {len(rows)} recent rows:")
        for row in rows[:3]:
            print(f"  {row['created_at']}  {row['tool_name']}  {row['verdict']}")
        return True
    except Exception as e:
        print(f"✗ Lakebase logging failed: {e}")
        print("  Run sql/schema_weather.sql, and check the database/lakebase-url secret.")
        return False


def test_vector_search():
    """Embed a query and search the archived alerts through the compatibility view."""
    print("\n=== Testing search_alert_history (pgvector) ===")
    try:
        import alert_store

        rows = alert_store.search_alerts("flooding along the river", limit=3)
        if not rows:
            print("⚠ Search ran but the archive returned nothing.")
            print("  Expected if the alert archive is empty - not a wiring failure.")
            return True
        print(f"✓ Retrieved {len(rows)} matches:")
        for row in rows:
            print(f"  [{row['similarity']}] {row['event']} - {row['area_desc']}")
        return True
    except Exception as e:
        print(f"✗ Vector search failed: {e}")
        print("  Check the mcp_alert_search view in sql/schema_weather.sql matches")
        print("  your real alert table and column names.")
        return False


def main():
    print("=" * 60)
    print("Weather MCP Server - Live Smoke Test")
    print(f"US location: {US_LOCATION}   International: {INTL_LOCATION}")
    print("=" * 60)

    checks = [
        ("geocoding", test_geocoding),
        ("bad location", test_bad_location),
        ("current conditions", test_current_conditions),
        ("forecast", test_forecast),
        ("non-US fallback", test_international),
        ("active alerts", test_alerts),
        ("derived judgment", test_judgment),
        ("lakebase log", test_lakebase_log),
        ("vector search", test_vector_search),
    ]

    results = []
    for name, check in checks:
        try:
            results.append((name, check()))
        except Exception as exc:
            print(f"✗ {name} raised an unexpected error: {exc}")
            results.append((name, False))

    passed = sum(1 for _, ok in results if ok)
    print("\n" + "=" * 60)
    print(f"Results: {passed}/{len(results)} passed")
    for name, ok in results:
        print(f"  {'✓' if ok else '✗'} {name}")
    print("=" * 60)

    if passed < len(results):
        print("\nThe last two checks need Lakebase. If you're running the weather")
        print("tools standalone (LOG_TOOL_CALLS=false), those failures are expected.")

    return all(ok for _, ok in results)


if __name__ == "__main__":
    sys.exit(0 if main() else 1)
