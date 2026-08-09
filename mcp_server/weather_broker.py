"""
Weather data adapter backing the weather MCP server.

Same role as Day 3's `alpaca_broker.py`: every HTTP call and every bit of
response parsing lives in this module, so the `@mcp.tool` functions in
`weather_mcp_server.py` stay thin (resolve -> call -> return dict).

Two upstream sources, both free and keyless:

  * **National Weather Service** (api.weather.gov) - the same source that
    backs the existing Lakebase alert-harvest pipeline. Used as the primary
    source for US locations because it is the only one of the two that
    carries official severe-weather alerts. US-only.
  * **Open-Meteo** (api.open-meteo.com) - global coverage, used for
    geocoding every location and as the forecast/current-conditions source
    outside NWS coverage or whenever an NWS hop fails.

Neither requires an API key, so there are no weather secrets to manage -
the only Databricks secret this project needs is the Lakebase URL.

Every public function returns a plain dict/list of JSON-safe primitives, and
raises `WeatherApiError` (never a bare requests exception, never a stack
trace) when something upstream goes wrong. Temperatures are always returned
in *both* C and F, and wind in both kph and mph, so the agent never has to
guess at units when comparing a US city against a non-US one.
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timezone

import requests

logger = logging.getLogger("weather-broker")

GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
NWS_BASE = "https://api.weather.gov"

# api.weather.gov requires a descriptive User-Agent with contact info and
# will 403 requests without one. Override via app.yaml if you fork this.
USER_AGENT = os.environ.get(
    "WEATHER_USER_AGENT",
    "databricks-weather-mcp/1.0 (bootcamp homework; contact: student@example.com)",
)
HTTP_TIMEOUT = float(os.environ.get("WEATHER_HTTP_TIMEOUT", "15"))

# NWS covers the US and its territories. Anything else goes to Open-Meteo.
NWS_COUNTRIES = {"US", "PR", "VI", "GU", "AS", "MP"}

_LATLON_RE = re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")

# A cold call makes four sequential HTTP hops: geocode -> NWS gridpoint ->
# station list -> latest observation. Only the last one is actually live data;
# a city's coordinates, its NWS gridpoint and its nearest station don't change.
# Caching the first three in process turns a repeat call into a single request,
# which is the difference between comfortably inside the MCP gateway's timeout
# and not. Process-local and unbounded on purpose: the key space is however
# many distinct places one agent asks about, and the app restarts daily anyway.
_GEOCODE_CACHE: dict[str, dict] = {}
_POINTS_CACHE: dict[str, dict | None] = {}
_STATION_CACHE: dict[str, tuple[str, str] | None] = {}

# WMO weather interpretation codes used by Open-Meteo.
WMO_CODES = {
    0: "Clear sky",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Freezing fog",
    51: "Light drizzle",
    53: "Moderate drizzle",
    55: "Dense drizzle",
    56: "Light freezing drizzle",
    57: "Dense freezing drizzle",
    61: "Slight rain",
    63: "Moderate rain",
    65: "Heavy rain",
    66: "Light freezing rain",
    67: "Heavy freezing rain",
    71: "Slight snowfall",
    73: "Moderate snowfall",
    75: "Heavy snowfall",
    77: "Snow grains",
    80: "Slight rain showers",
    81: "Moderate rain showers",
    82: "Violent rain showers",
    85: "Slight snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with slight hail",
    99: "Thunderstorm with heavy hail",
}


class WeatherApiError(Exception):
    """Raised for any upstream failure the caller should surface cleanly."""


# ---------------------------------------------------------------------------
# unit helpers
# ---------------------------------------------------------------------------


def c_to_f(celsius):
    return None if celsius is None else round(celsius * 9 / 5 + 32, 1)


def f_to_c(fahrenheit):
    return None if fahrenheit is None else round((fahrenheit - 32) * 5 / 9, 1)


def kph_to_mph(kph):
    return None if kph is None else round(kph * 0.621371, 1)


def mph_to_kph(mph):
    return None if mph is None else round(mph * 1.609344, 1)


def _temp_pair(value, unit):
    """Normalise a temperature in `unit` ('C'/'F') into a (celsius, fahrenheit) pair."""
    if value is None:
        return None, None
    if str(unit).upper().startswith("F"):
        return f_to_c(value), round(float(value), 1)
    return round(float(value), 1), c_to_f(value)


def _wind_pair(value, unit):
    """Normalise a wind speed in `unit` ('mph'/'kph') into a (kph, mph) pair."""
    if value is None:
        return None, None
    if "m" in str(unit).lower() and "k" not in str(unit).lower():
        return mph_to_kph(value), round(float(value), 1)
    return round(float(value), 1), kph_to_mph(value)


def _parse_wind_text(text):
    """
    Turn an NWS wind string into (kph, mph).

    NWS forecast periods describe wind as free text: "10 mph", "5 to 15 mph",
    "calm". Take the top of the range, since the judgment tools care about the
    strongest gust a person would actually walk into.
    """
    if not text:
        return None, None
    numbers = [float(n) for n in _NUMBER_RE.findall(str(text))]
    if not numbers:
        return (0.0, 0.0) if "calm" in str(text).lower() else (None, None)
    top = max(numbers)
    unit = "kph" if "km" in str(text).lower() else "mph"
    return _wind_pair(top, unit)


def _describe_code(code):
    if code is None:
        return "Unknown"
    return WMO_CODES.get(int(code), f"Weather code {int(code)}")


# ---------------------------------------------------------------------------
# HTTP plumbing
# ---------------------------------------------------------------------------


def _get_json(url, params=None, headers=None, label="weather service"):
    try:
        response = requests.get(
            url,
            params=params,
            headers={"User-Agent": USER_AGENT, "Accept": "application/geo+json", **(headers or {})},
            timeout=HTTP_TIMEOUT,
        )
    except requests.Timeout as exc:
        raise WeatherApiError(f"{label} timed out after {HTTP_TIMEOUT:.0f}s") from exc
    except requests.RequestException as exc:
        raise WeatherApiError(
            f"could not reach {label} ({type(exc).__name__}). If this app runs on "
            "Databricks Free Edition, outbound internet may be blocked - see the "
            "README section on the GitHub Actions egress fallback."
        ) from exc

    if response.status_code == 404:
        raise WeatherApiError(f"{label} has no data for that location (HTTP 404)")
    if response.status_code >= 400:
        raise WeatherApiError(f"{label} returned HTTP {response.status_code}")

    try:
        return response.json()
    except ValueError as exc:
        raise WeatherApiError(f"{label} returned a non-JSON response") from exc


def _nws_get(path_or_url, label="the National Weather Service API"):
    url = path_or_url if path_or_url.startswith("http") else f"{NWS_BASE}{path_or_url}"
    return _get_json(url, label=label)


# ---------------------------------------------------------------------------
# location resolution
# ---------------------------------------------------------------------------


def resolve_location(location: str) -> dict:
    """
    Turn a free-text location into coordinates.

    Accepts either "lat,lon" (used verbatim) or a place name such as
    "Chicago", "Austin, TX", or "Sydney", which is geocoded through
    Open-Meteo's keyless geocoding endpoint.

    Raises WeatherApiError if the place name cannot be resolved, so the agent
    can ask the user to be more specific instead of guessing.
    """
    if not location or not str(location).strip():
        raise WeatherApiError("a location is required (city name, 'City, ST', or 'lat,lon')")

    raw = str(location).strip()

    coords = _LATLON_RE.match(raw)
    if coords:
        lat, lon = float(coords.group(1)), float(coords.group(2))
        if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
            raise WeatherApiError(f"{raw!r} is not a valid latitude,longitude pair")
        return {
            "query": raw,
            "name": f"{lat},{lon}",
            "latitude": lat,
            "longitude": lon,
            "region": None,
            "country": None,
            "country_code": None,
            "timezone": "auto",
        }

    cache_key = raw.lower()
    if cache_key in _GEOCODE_CACHE:
        return dict(_GEOCODE_CACHE[cache_key], query=raw)

    payload = _get_json(
        GEOCODE_URL,
        params={"name": raw, "count": 1, "language": "en", "format": "json"},
        label="the geocoding service",
    )
    results = payload.get("results") or []
    if not results:
        raise WeatherApiError(
            f"could not find a place called {raw!r}. Try adding a state or country, "
            "e.g. 'Springfield, IL', or pass coordinates as 'lat,lon'."
        )

    hit = results[0]
    resolved = {
        "query": raw,
        "name": hit.get("name"),
        "latitude": hit.get("latitude"),
        "longitude": hit.get("longitude"),
        "region": hit.get("admin1"),
        "country": hit.get("country"),
        "country_code": hit.get("country_code"),
        "timezone": hit.get("timezone", "auto"),
    }
    _GEOCODE_CACHE[cache_key] = resolved
    return resolved


def _display_name(loc):
    parts = [loc.get("name"), loc.get("region"), loc.get("country")]
    return ", ".join(str(p) for p in parts if p)


def _nws_eligible(loc):
    code = loc.get("country_code")
    return code is None or str(code).upper() in NWS_COUNTRIES


def _nws_points(loc):
    """Fetch the NWS gridpoint metadata for a location, or None if not covered."""
    key = f"{loc['latitude']:.4f},{loc['longitude']:.4f}"
    if key in _POINTS_CACHE:
        return _POINTS_CACHE[key]

    try:
        payload = _nws_get(f"/points/{key}")
        points = payload.get("properties") or None
    except WeatherApiError as exc:
        logger.info("NWS gridpoint lookup failed for %s: %s", _display_name(loc), exc)
        # Cache the miss too - a location outside NWS coverage will be outside
        # it on the next call as well, and re-asking costs a round trip.
        points = None

    _POINTS_CACHE[key] = points
    return points


# ---------------------------------------------------------------------------
# current conditions
# ---------------------------------------------------------------------------


def get_current_conditions(location: str) -> dict:
    """
    Current temperature, conditions, humidity and wind for a location.

    Tries the nearest NWS observation station first for US locations, and
    falls back to Open-Meteo when the station is outside NWS coverage or is
    reporting nulls (which real stations do fairly often).
    """
    loc = resolve_location(location)

    if _nws_eligible(loc):
        observed = _nws_current(loc)
        if observed:
            return observed

    return _open_meteo_current(loc)


def _nearest_station(points):
    """Resolve (and cache) the nearest observation station for a gridpoint."""
    url = points.get("observationStations")
    if not url:
        return None
    if url in _STATION_CACHE:
        return _STATION_CACHE[url]

    station = None
    try:
        stations = _nws_get(url)
        features = stations.get("features") or []
        if features:
            station = (
                features[0].get("id"),
                (features[0].get("properties") or {}).get("name"),
            )
    except WeatherApiError as exc:
        logger.info("NWS station lookup failed: %s", exc)

    _STATION_CACHE[url] = station
    return station


def _open_meteo_condition(loc):
    """
    Fetch just a conditions description from Open-Meteo.

    NWS stations report a `textDescription` only sometimes - an automated
    station can return a perfectly good temperature, humidity and wind with a
    blank sky condition, which surfaced to users as "Unknown". Rather than
    discard good NWS measurements over one missing string, fill that one field
    from Open-Meteo's weather code. Best-effort: never raises.
    """
    try:
        payload = _get_json(
            OPEN_METEO_URL,
            params={
                "latitude": loc["latitude"],
                "longitude": loc["longitude"],
                "current": "weather_code",
                "timezone": "auto",
            },
            label="Open-Meteo",
        )
        return _describe_code((payload.get("current") or {}).get("weather_code"))
    except Exception:
        logger.info("Could not backfill conditions from Open-Meteo", exc_info=True)
        return None


def _nws_current(loc):
    points = _nws_points(loc)
    if not points:
        return None

    station = _nearest_station(points)
    if not station:
        return None
    station_id, station_name = station

    try:
        latest = _nws_get(f"{station_id}/observations/latest")
    except WeatherApiError as exc:
        logger.info("NWS observation lookup failed for %s: %s", _display_name(loc), exc)
        return None

    props = latest.get("properties") or {}
    temp_c = (props.get("temperature") or {}).get("value")
    if temp_c is None:
        # Station is online but not reporting a temperature - not useful.
        return None

    humidity = (props.get("relativeHumidity") or {}).get("value")
    wind_kmh = (props.get("windSpeed") or {}).get("value")
    feels_c = (props.get("heatIndex") or {}).get("value")
    if feels_c is None:
        feels_c = (props.get("windChill") or {}).get("value")

    conditions = props.get("textDescription")
    source = "National Weather Service (api.weather.gov)"
    if not conditions or not conditions.strip():
        conditions = _open_meteo_condition(loc)
        if conditions:
            source = "National Weather Service, conditions from Open-Meteo"
        else:
            conditions = "Not reported"

    return {
        "location": _location_out(loc, points),
        "source": source,
        "station": station_name or station_id,
        "observed_at": props.get("timestamp"),
        "conditions": conditions,
        "temperature_c": round(temp_c, 1),
        "temperature_f": c_to_f(temp_c),
        "feels_like_c": round(feels_c, 1) if feels_c is not None else None,
        "feels_like_f": c_to_f(feels_c),
        "humidity_pct": round(humidity) if humidity is not None else None,
        "wind_kph": round(wind_kmh, 1) if wind_kmh is not None else None,
        "wind_mph": kph_to_mph(wind_kmh),
        "wind_direction_deg": (props.get("windDirection") or {}).get("value"),
    }


def _open_meteo_current(loc):
    payload = _get_json(
        OPEN_METEO_URL,
        params={
            "latitude": loc["latitude"],
            "longitude": loc["longitude"],
            "current": (
                "temperature_2m,apparent_temperature,relative_humidity_2m,"
                "precipitation,weather_code,wind_speed_10m,wind_direction_10m"
            ),
            "timezone": "auto",
        },
        label="Open-Meteo",
    )
    current = payload.get("current") or {}
    if not current:
        raise WeatherApiError("Open-Meteo returned no current conditions for that location")

    temp_c = current.get("temperature_2m")
    feels_c = current.get("apparent_temperature")
    wind_kph = current.get("wind_speed_10m")

    return {
        "location": _location_out(loc),
        "source": "Open-Meteo (api.open-meteo.com)",
        "station": None,
        "observed_at": current.get("time"),
        "conditions": _describe_code(current.get("weather_code")),
        "temperature_c": temp_c,
        "temperature_f": c_to_f(temp_c),
        "feels_like_c": feels_c,
        "feels_like_f": c_to_f(feels_c),
        "humidity_pct": current.get("relative_humidity_2m"),
        "wind_kph": wind_kph,
        "wind_mph": kph_to_mph(wind_kph),
        "wind_direction_deg": current.get("wind_direction_10m"),
    }


def _location_out(loc, points=None):
    out = {
        "query": loc.get("query"),
        "name": _display_name(loc),
        "latitude": loc.get("latitude"),
        "longitude": loc.get("longitude"),
        "timezone": loc.get("timezone"),
    }
    if points:
        out["nws_office"] = points.get("gridId")
        out["nws_grid"] = f"{points.get('gridX')},{points.get('gridY')}"
    return out


# ---------------------------------------------------------------------------
# forecast
# ---------------------------------------------------------------------------


def get_forecast(location: str, days: int = 5) -> dict:
    """
    Daily forecast for the next `days` days (1-7).

    NWS publishes 12-hour day/night periods rather than daily rows, so the
    NWS path folds each pair into one day: daytime period supplies the high,
    precipitation chance and narrative; the following night supplies the low.
    """
    days = max(1, min(int(days or 5), 7))
    loc = resolve_location(location)

    if _nws_eligible(loc):
        forecast = _nws_forecast(loc, days)
        if forecast:
            return forecast

    return _open_meteo_forecast(loc, days)


def _nws_forecast(loc, days):
    points = _nws_points(loc)
    if not points or not points.get("forecast"):
        return None

    try:
        payload = _nws_get(points["forecast"])
    except WeatherApiError as exc:
        logger.info("NWS forecast lookup failed for %s: %s", _display_name(loc), exc)
        return None

    periods = (payload.get("properties") or {}).get("periods") or []
    if not periods:
        return None

    return {
        "location": _location_out(loc, points),
        "source": "National Weather Service (api.weather.gov)",
        "days": fold_nws_periods(periods)[:days],
    }


def fold_nws_periods(periods):
    """
    Fold NWS 12-hour day/night periods into daily rows.

    Kept as a module-level pure function (no HTTP) so it can be unit-tested
    against a saved API payload - see test_tools.py.
    """
    by_date = {}
    order = []

    for period in periods:
        start = period.get("startTime") or ""
        date = start[:10]
        if not date:
            continue
        if date not in by_date:
            by_date[date] = {
                "date": date,
                "high_c": None,
                "high_f": None,
                "low_c": None,
                "low_f": None,
                "precip_chance_pct": None,
                "conditions": None,
                "wind_kph": None,
                "wind_mph": None,
                "summary": None,
            }
            order.append(date)

        row = by_date[date]
        temp_c, temp_f = _temp_pair(period.get("temperature"), period.get("temperatureUnit"))
        chance = (period.get("probabilityOfPrecipitation") or {}).get("value")
        wind_kph, wind_mph = _parse_wind_text(period.get("windSpeed"))

        if period.get("isDaytime"):
            row["high_c"], row["high_f"] = temp_c, temp_f
            row["conditions"] = period.get("shortForecast")
            row["summary"] = period.get("detailedForecast")
            row["wind_kph"], row["wind_mph"] = wind_kph, wind_mph
        else:
            row["low_c"], row["low_f"] = temp_c, temp_f
            if row["conditions"] is None:
                row["conditions"] = period.get("shortForecast")
                row["summary"] = period.get("detailedForecast")
            if row["wind_kph"] is None:
                row["wind_kph"], row["wind_mph"] = wind_kph, wind_mph

        # Keep the highest precipitation chance seen for the date - if either
        # half of the day is wet, the day is wet as far as an umbrella goes.
        if chance is not None:
            row["precip_chance_pct"] = max(row["precip_chance_pct"] or 0, int(chance))

    return [by_date[d] for d in order]


def _open_meteo_forecast(loc, days):
    payload = _get_json(
        OPEN_METEO_URL,
        params={
            "latitude": loc["latitude"],
            "longitude": loc["longitude"],
            "daily": (
                "temperature_2m_max,temperature_2m_min,precipitation_probability_max,"
                "precipitation_sum,weather_code,wind_speed_10m_max"
            ),
            "forecast_days": days,
            "timezone": "auto",
        },
        label="Open-Meteo",
    )
    daily = payload.get("daily") or {}
    dates = daily.get("time") or []
    if not dates:
        raise WeatherApiError("Open-Meteo returned no forecast for that location")

    rows = []
    for i, date in enumerate(dates[:days]):
        high_c = _at(daily.get("temperature_2m_max"), i)
        low_c = _at(daily.get("temperature_2m_min"), i)
        wind_kph = _at(daily.get("wind_speed_10m_max"), i)
        chance = _at(daily.get("precipitation_probability_max"), i)
        conditions = _describe_code(_at(daily.get("weather_code"), i))
        rows.append(
            {
                "date": date,
                "high_c": high_c,
                "high_f": c_to_f(high_c),
                "low_c": low_c,
                "low_f": c_to_f(low_c),
                "precip_chance_pct": int(chance) if chance is not None else None,
                "precip_mm": _at(daily.get("precipitation_sum"), i),
                "conditions": conditions,
                "wind_kph": wind_kph,
                "wind_mph": kph_to_mph(wind_kph),
                "summary": None,
            }
        )

    return {
        "location": _location_out(loc),
        "source": "Open-Meteo (api.open-meteo.com)",
        "days": rows,
    }


def _at(seq, index):
    if not seq or index >= len(seq):
        return None
    return seq[index]


# ---------------------------------------------------------------------------
# active alerts (NWS only)
# ---------------------------------------------------------------------------


def get_active_alerts(location: str) -> dict:
    """
    Active NWS watches, warnings and advisories for a location.

    This is the live counterpart to the Lakebase alert archive: the same
    api.weather.gov alert feed the harvest pipeline embeds, read straight
    through for right-now questions. Non-US locations return an empty list
    with `supported: False` rather than an error, so the agent can say
    "no alert coverage there" instead of failing the whole turn.
    """
    loc = resolve_location(location)

    if not _nws_eligible(loc):
        return {
            "location": _location_out(loc),
            "supported": False,
            "source": "National Weather Service (api.weather.gov)",
            "note": "NWS alerts cover the United States and its territories only.",
            "alerts": [],
        }

    payload = _nws_get(f"/alerts/active?point={loc['latitude']:.4f},{loc['longitude']:.4f}")
    alerts = []
    for feature in payload.get("features") or []:
        props = feature.get("properties") or {}
        alerts.append(
            {
                "event": props.get("event"),
                "headline": props.get("headline"),
                "severity": props.get("severity"),
                "urgency": props.get("urgency"),
                "certainty": props.get("certainty"),
                "area": props.get("areaDesc"),
                "effective": props.get("effective"),
                "expires": props.get("expires"),
                "instruction": props.get("instruction"),
            }
        )

    return {
        "location": _location_out(loc),
        "supported": True,
        "source": "National Weather Service (api.weather.gov)",
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "count": len(alerts),
        "alerts": alerts,
    }