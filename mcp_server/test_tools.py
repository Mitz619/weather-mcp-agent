"""
Offline tests for the pure logic in advice.py and weather_broker.py.

No network, no Lakebase - these run against a saved NWS payload so the
thresholds and the day/night folding can be verified before deploying.

Run:
    cd mcp_server && python test_tools.py
"""

import advice
from weather_broker import fold_nws_periods

# A trimmed real-shaped NWS /gridpoints/.../forecast payload: two calendar days
# as four 12-hour periods.
NWS_PERIODS = [
    {
        "number": 1,
        "name": "Today",
        "startTime": "2026-08-09T06:00:00-05:00",
        "isDaytime": True,
        "temperature": 88,
        "temperatureUnit": "F",
        "probabilityOfPrecipitation": {"value": 70},
        "windSpeed": "10 to 15 mph",
        "shortForecast": "Showers And Thunderstorms Likely",
        "detailedForecast": "Showers and thunderstorms likely, mainly after noon.",
    },
    {
        "number": 2,
        "name": "Tonight",
        "startTime": "2026-08-09T18:00:00-05:00",
        "isDaytime": False,
        "temperature": 71,
        "temperatureUnit": "F",
        "probabilityOfPrecipitation": {"value": 30},
        "windSpeed": "5 mph",
        "shortForecast": "Chance Showers",
        "detailedForecast": "A chance of showers before 1am.",
    },
    {
        "number": 3,
        "name": "Monday",
        "startTime": "2026-08-10T06:00:00-05:00",
        "isDaytime": True,
        "temperature": 79,
        "temperatureUnit": "F",
        "probabilityOfPrecipitation": {"value": 10},
        "windSpeed": "5 to 10 mph",
        "shortForecast": "Sunny",
        "detailedForecast": "Sunny, with a high near 79.",
    },
    {
        "number": 4,
        "name": "Monday Night",
        "startTime": "2026-08-10T18:00:00-05:00",
        "isDaytime": False,
        "temperature": 62,
        "temperatureUnit": "F",
        "probabilityOfPrecipitation": {"value": None},
        "windSpeed": "5 mph",
        "shortForecast": "Clear",
        "detailedForecast": "Clear, with a low around 62.",
    },
]


def check(label, condition):
    print(f"{'PASS' if condition else 'FAIL'}  {label}")
    assert condition, label


def test_folding():
    days = fold_nws_periods(NWS_PERIODS)
    check("two 12-hour period pairs fold into two days", len(days) == 2)

    today = days[0]
    check("daytime period supplies the high", today["high_f"] == 88)
    check("night period supplies the low", today["low_f"] == 71)
    check("Fahrenheit is converted to Celsius", today["high_c"] == 31.1)
    check("wettest half of the day wins", today["precip_chance_pct"] == 70)
    check("wind range takes the top of the range", today["wind_mph"] == 15.0)
    check("mph is converted to kph", round(today["wind_kph"]) == 24)

    tomorrow = days[1]
    check("a null precip chance doesn't clobber the day", tomorrow["precip_chance_pct"] == 10)
    check("dates are kept in order", tomorrow["date"] == "2026-08-10")


def test_umbrella_thresholds():
    check("70% is a yes", advice.umbrella_verdict(70)["verdict"] == "yes")
    check("60% is the boundary of yes", advice.umbrella_verdict(60)["verdict"] == "yes")
    check("45% is a probably", advice.umbrella_verdict(45)["verdict"] == "probably")
    check("25% is unlikely", advice.umbrella_verdict(25)["verdict"] == "unlikely")
    check("10% is a no", advice.umbrella_verdict(10)["verdict"] == "no")
    check("no data is unknown", advice.umbrella_verdict(None)["verdict"] == "unknown")

    windy = advice.umbrella_verdict(80, wind_kph=55)
    check("high wind overrides a high precip chance", windy["verdict"] == "no")
    check("the wind override explains itself", "invert" in windy["reason"])

    snow = advice.umbrella_verdict(90, conditions="Heavy Snow Likely")
    check("snow overrides a high precip chance", snow["verdict"] == "no")

    check("every verdict carries a reason", all(
        advice.umbrella_verdict(pct).get("reason") for pct in (0, 25, 45, 70)
    ))


def test_travel_score():
    dry = {"precip_chance_pct": 5, "wind_kph": 8, "high_c": 22, "low_c": 14}
    check("a mild dry day scores well", advice.travel_score(dry)["score"] >= 80)

    wet = {"precip_chance_pct": 90, "wind_kph": 45, "high_c": 4, "low_c": -2}
    wet_score = advice.travel_score(wet)
    check("a cold wet windy day scores badly", wet_score["score"] < 50)
    check("deductions are itemised", len(wet_score["deductions"]) >= 3)

    blocked = advice.travel_score(dry, alerts=[{"severity": "Extreme", "event": "Tornado Warning"}])
    check("an Extreme alert forces a zero", blocked["score"] == 0)
    check("an Extreme alert forces do-not-travel", blocked["rating"] == "do not travel")
    check("the blocking alert is returned", blocked["blocking_alert"]["event"] == "Tornado Warning")

    hot = advice.travel_score({"precip_chance_pct": 0, "wind_kph": 5, "high_c": 41, "low_c": 28})
    check("extreme heat is penalised", hot["score"] < 80)


def test_pick_day():
    days = fold_nws_periods(NWS_PERIODS)
    day, err = advice.pick_day(days)
    check("no date returns the first day", day["date"] == "2026-08-09" and err is None)

    day, err = advice.pick_day(days, "2026-08-10")
    check("a matching date is found", day["date"] == "2026-08-10" and err is None)

    day, err = advice.pick_day(days, "2026-12-25")
    check("an out-of-window date returns an explanation", day is None and "forecast window" in err)
    check("the error lists what is available", "2026-08-09" in err)


def test_clothing():
    check("freezing gets a winter coat", advice.clothing_advice(-3, -9)["layer"] == "heavy winter")
    check("mild gets light layers", advice.clothing_advice(24, 16)["layer"] == "light layers")
    check("hot triggers heat caution", advice.clothing_advice(36, 26)["layer"] == "heat caution")
    check(
        "wind is mentioned when it matters",
        "colder" in advice.clothing_advice(12, 6, wind_kph=35)["advice"],
    )


if __name__ == "__main__":
    for suite in (
        test_folding,
        test_umbrella_thresholds,
        test_travel_score,
        test_pick_day,
        test_clothing,
    ):
        print(f"\n--- {suite.__name__}")
        suite()
    print("\nAll checks passed.")
