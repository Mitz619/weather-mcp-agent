"""
Derived judgment for the weather MCP server.

The two "prediction" tools (`predict_umbrella_needed`, `get_travel_recommendation`)
are supposed to do more than echo an API response, so the thresholds that turn
raw numbers into a recommendation live here as pure functions: no HTTP, no
Lakebase, no MCP. That keeps them unit-testable (see `test_tools.py`) and keeps
the thresholds in one place instead of scattered through tool bodies.

Every function returns its reasoning alongside its verdict, because the agent
is instructed to explain *why* it gave an answer, and an unexplained threshold
is indistinguishable from a hallucination to whoever is reading the transcript.
"""

from __future__ import annotations

# --- umbrella thresholds ---------------------------------------------------
# Chosen deliberately rather than at a single 50% cut: below 20% the forecast
# is effectively dry, and the 40-60% band is where carrying an umbrella is a
# judgment call rather than a clear yes or no.
UMBRELLA_CERTAIN_PCT = 60
UMBRELLA_LIKELY_PCT = 40
UMBRELLA_POSSIBLE_PCT = 20

# Above this, an umbrella turns inside out and a hooded shell is the better
# call - this is the piece of judgment a raw precipitation percentage can't make.
UMBRELLA_WIND_LIMIT_KPH = 40.0

# --- comfort thresholds (Celsius) ------------------------------------------
FREEZING_C = 0.0
COLD_C = 10.0
MILD_C = 18.0
WARM_C = 27.0
HOT_C = 33.0

# Severity levels that should stop a travel recommendation outright.
BLOCKING_SEVERITIES = {"Extreme", "Severe"}


def umbrella_verdict(precip_chance_pct, wind_kph=None, conditions=None):
    """
    Decide whether to carry an umbrella from precipitation chance and wind.

    Args:
        precip_chance_pct: Forecast chance of precipitation, 0-100, or None
            if the upstream forecast didn't publish one.
        wind_kph: Peak forecast wind in km/h, if known.
        conditions: Short forecast text, used only to spot snow (where an
            umbrella is the wrong tool regardless of the percentage).

    Returns:
        dict with `verdict` (one of yes / probably / unlikely / no / unknown),
        `confidence`, and `reason` explaining which threshold fired.
    """
    text = (conditions or "").lower()

    if precip_chance_pct is None:
        return {
            "verdict": "unknown",
            "confidence": "low",
            "reason": (
                "The forecast for that day didn't include a precipitation "
                "probability, so there's nothing to threshold against."
            ),
        }

    chance = int(precip_chance_pct)

    if "snow" in text or "flurr" in text:
        return {
            "verdict": "no",
            "confidence": "high",
            "reason": (
                f"The forecast calls for snow at a {chance}% chance. An umbrella "
                "handles rain, not snow - a hood and waterproof boots are the "
                "better call."
            ),
        }

    windy = wind_kph is not None and wind_kph >= UMBRELLA_WIND_LIMIT_KPH
    if windy and chance >= UMBRELLA_LIKELY_PCT:
        return {
            "verdict": "no",
            "confidence": "medium",
            "reason": (
                f"Precipitation chance is {chance}%, but winds reach {wind_kph:.0f} km/h "
                f"(over the {UMBRELLA_WIND_LIMIT_KPH:.0f} km/h limit where an umbrella "
                "inverts). Wear a hooded rain shell instead of carrying one."
            ),
        }

    if chance >= UMBRELLA_CERTAIN_PCT:
        return {
            "verdict": "yes",
            "confidence": "high",
            "reason": (
                f"Precipitation chance is {chance}%, at or above the "
                f"{UMBRELLA_CERTAIN_PCT}% threshold where rain is more likely than not."
            ),
        }

    if chance >= UMBRELLA_LIKELY_PCT:
        return {
            "verdict": "probably",
            "confidence": "medium",
            "reason": (
                f"Precipitation chance is {chance}%, in the {UMBRELLA_LIKELY_PCT}-"
                f"{UMBRELLA_CERTAIN_PCT}% band. Worth packing a compact umbrella, "
                "though you may not open it."
            ),
        }

    if chance >= UMBRELLA_POSSIBLE_PCT:
        return {
            "verdict": "unlikely",
            "confidence": "medium",
            "reason": (
                f"Precipitation chance is only {chance}%, below the "
                f"{UMBRELLA_LIKELY_PCT}% threshold. Rain is possible but not worth "
                "planning around."
            ),
        }

    return {
        "verdict": "no",
        "confidence": "high",
        "reason": (
            f"Precipitation chance is {chance}%, under the {UMBRELLA_POSSIBLE_PCT}% "
            "threshold - treat the day as dry."
        ),
    }


def clothing_advice(high_c, low_c, wind_kph=None):
    """
    Map a day's temperature range onto what to wear.

    Returns a dict with a `layer` label and a one-line `advice` string.
    """
    if high_c is None and low_c is None:
        return {"layer": "unknown", "advice": "No temperature data was available for that day."}

    high = high_c if high_c is not None else low_c
    low = low_c if low_c is not None else high_c
    swing = (high - low) if (high is not None and low is not None) else 0
    breezy = wind_kph is not None and wind_kph >= 25

    if high < FREEZING_C:
        layer, advice = "heavy winter", "Below freezing all day - insulated coat, hat and gloves."
    elif high < COLD_C:
        layer, advice = "winter", "Cold - a proper coat, and a scarf if you'll be outside long."
    elif high < MILD_C:
        layer, advice = "jacket", "Cool - a jacket or heavy sweater is enough."
    elif high < WARM_C:
        layer, advice = "light layers", "Mild - long sleeves or a light layer you can take off."
    elif high < HOT_C:
        layer, advice = "summer", "Warm - short sleeves, and water if you'll be walking."
    else:
        layer, advice = "heat caution", "Hot - light clothing, sun cover, and drink more than you think you need."

    if low is not None and low < COLD_C <= high:
        advice += f" It drops to {low:.0f}C overnight, so bring a layer for the evening."
    elif swing >= 12:
        advice += f" There's a {swing:.0f}C swing across the day - dress in layers."

    if breezy:
        advice += f" Winds up to {wind_kph:.0f} km/h will make it feel colder than the number."

    return {"layer": layer, "advice": advice}


def travel_score(day, alerts=None):
    """
    Score a forecast day 0-100 for how pleasant it is to be out in, and explain
    the deductions.

    Deductions are additive and capped: precipitation chance costs up to 35
    points, wind up to 20, and temperature extremes up to 30. An active Severe
    or Extreme alert overrides the arithmetic entirely and returns 0.

    Args:
        day: A forecast day dict from weather_broker.get_forecast().
        alerts: Optional list of active alert dicts from get_active_alerts().

    Returns:
        dict with `score`, `rating`, `deductions` (list of strings) and
        `blocking_alert` (the alert that forced a zero, or None).
    """
    deductions = []

    for alert in alerts or []:
        if (alert.get("severity") or "") in BLOCKING_SEVERITIES:
            return {
                "score": 0,
                "rating": "do not travel",
                "deductions": [f"Active {alert.get('severity')} alert: {alert.get('event')}"],
                "blocking_alert": alert,
            }

    score = 100

    chance = day.get("precip_chance_pct")
    if chance is not None:
        penalty = min(35, round(chance * 0.35))
        if penalty:
            score -= penalty
            deductions.append(f"-{penalty} for a {int(chance)}% chance of precipitation")

    wind = day.get("wind_kph")
    if wind is not None and wind > 20:
        penalty = min(20, round((wind - 20) * 0.5))
        if penalty:
            score -= penalty
            deductions.append(f"-{penalty} for winds up to {wind:.0f} km/h")

    high = day.get("high_c")
    if high is not None:
        if high >= HOT_C:
            penalty = min(30, round((high - HOT_C) * 4) + 10)
            score -= penalty
            deductions.append(f"-{penalty} for a high of {high:.0f}C")
        elif high <= FREEZING_C:
            penalty = min(30, round((FREEZING_C - high) * 3) + 10)
            score -= penalty
            deductions.append(f"-{penalty} for a high of only {high:.0f}C")
        elif high <= COLD_C:
            score -= 8
            deductions.append(f"-8 for a cold high of {high:.0f}C")

    score = max(0, min(100, score))

    if score >= 80:
        rating = "great"
    elif score >= 60:
        rating = "good"
    elif score >= 40:
        rating = "mixed"
    elif score >= 20:
        rating = "poor"
    else:
        rating = "stay in"

    return {
        "score": score,
        "rating": rating,
        "deductions": deductions or ["no deductions - nothing in the forecast counts against it"],
        "blocking_alert": None,
    }


def pick_day(days, target_date=None):
    """
    Choose the forecast day a question refers to.

    Args:
        days: List of forecast day dicts.
        target_date: ISO date string (YYYY-MM-DD), or None for the first
            available day.

    Returns:
        (day_dict, error_message). Exactly one of the two is None.
    """
    if not days:
        return None, "The forecast came back empty for that location."

    if not target_date:
        return days[0], None

    wanted = str(target_date).strip()[:10]
    for day in days:
        if day.get("date") == wanted:
            return day, None

    available = ", ".join(d.get("date", "?") for d in days)
    return None, (
        f"{wanted} isn't in the available forecast window. Forecast days: {available}."
    )
