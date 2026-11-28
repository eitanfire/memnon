from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import datetime, timezone


OPEN_METEO_GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"
OPEN_METEO_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
CENSUS_GEOCODE_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"
WEATHER_TIMEOUT_SECONDS = 4.0
WEATHER_MICRO_CUE_LABEL = "Outside context"
# Rain, snow and storms are spoken only when the forecast gives them at least
# this daily probability. Below it the day's weathercode (the worst condition
# expected anywhere in the day) overstates what the listener will see.
WEATHER_PRECIP_SURFACE_PROBABILITY = 60
# Temperature is spoken only at these extremes of the day's forecast high,
# and only as a number ("A high of 14 today."), never as a kind of day.
WEATHER_EXTREME_COLD_HIGH_F = 20
WEATHER_EXTREME_HOT_HIGH_F = 95
HOME_ANCHOR_PREFIX = "home:"
# Conditions that can slow a drive enough to be worth a traffic check.
COMMUTE_NUDGE_DAY_TYPES = {"snowy", "icy", "stormy", "rainy"}
COMMUTE_NUDGE_TEXT = "It may be worth checking traffic before you leave, in case leaving a little early helps."


def build_weather_anchor(user_data: dict) -> str:
    """The place the forecast is for: home when the user gave one, else school.
    The home anchor is cached under a prefix so a school with the same text
    never reuses its coordinates."""
    home_address = str((user_data or {}).get("home_address") or "").strip()
    if home_address:
        return f"{HOME_ANCHOR_PREFIX}{home_address}"
    school_name = str((user_data or {}).get("school_name") or "").strip()
    school_state = str((user_data or {}).get("school_state") or "").strip()
    if not school_name:
        return ""
    return f"{school_name}, {school_state}" if school_state else school_name


def clear_weather_cache_fields() -> dict:
    return {
        "weather_location_label": "",
        "weather_latitude": None,
        "weather_longitude": None,
        "weather_timezone": "",
        "weather_geocoded_from": "",
        "weather_location_updated_at": None,
    }


def _fetch_json(url: str, *, timeout_seconds: float) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "memnon-weather/1.0"})
    with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
        return json.loads(response.read().decode("utf-8"))


def _weather_code_to_day_type(code: int) -> str:
    if code in {95, 96, 99}:
        return "stormy"
    if code in {61, 63, 65, 80, 81, 82}:
        return "rainy"
    if code in {71, 73, 75, 77, 85, 86}:
        return "snowy"
    if code in {56, 57, 66, 67}:
        return "icy"
    if code in {0, 1}:
        return "clear"
    return "mixed"


PRECIP_DAY_TYPES = {"stormy", "rainy", "snowy", "icy"}
# What each surfaced day type is called in plain speech.
PRECIP_NOUNS = {"stormy": "Storms", "rainy": "Rain", "snowy": "Snow", "icy": "Freezing rain"}
WEATHER_PRECIP_LIKELY_PROBABILITY = 80


def _precip_likelihood_phrase(noun: str, precip_probability: int) -> str:
    """Plain, hedged forecast wording; never present tense, never a day label.
    The daily forecast has no hour, so it never names a part of the day."""
    verb = "are" if noun.endswith("s") else "is"
    if precip_probability >= WEATHER_PRECIP_LIKELY_PROBABILITY:
        return f"{noun} {verb} likely today."
    return f"{noun} {verb} possible today."


def _is_extreme_high(high: float) -> bool:
    return high <= WEATHER_EXTREME_COLD_HIGH_F or high >= WEATHER_EXTREME_HOT_HIGH_F


def _build_orientation_cue(day_type: str, precip_probability: int, high: float) -> str:
    """Only rain, snow, storms and ice at or above the surfacing probability,
    and an extreme forecast high, are spoken. Everything else (mild or merely
    cold temperatures, wind, "mixed" days) says nothing: a day-level label is
    not something the forecast can stand behind."""
    parts = []
    if day_type in PRECIP_DAY_TYPES:
        parts.append(_precip_likelihood_phrase(PRECIP_NOUNS[day_type], precip_probability))
    if _is_extreme_high(high):
        parts.append(f"A high of {round(high)} today.")
    return " ".join(parts)


def _weather_should_surface(day_type: str, high: float) -> tuple[bool, str]:
    # day_type is only a precipitation type at or above the surfacing
    # probability (see _forecast_day_type).
    if day_type in PRECIP_DAY_TYPES or _is_extreme_high(high):
        return True, ""
    return False, "below_precip_threshold"


def with_commute_nudge(context: dict | None, commute_day: bool) -> dict | None:
    """On a commute day with snow, ice, storms or rain surfaced (the day type
    is only one of these at or above the surfacing probability), the cue may
    suggest a traffic check. No minutes, routes or predicted delay."""
    if not context or not commute_day or not context.get("should_surface"):
        return context
    if context.get("day_type") not in COMMUTE_NUDGE_DAY_TYPES:
        return context
    cue = f"{context.get('orientation_cue', '')} {COMMUTE_NUDGE_TEXT}".strip()
    return {
        **context,
        "orientation_cue": cue,
        "micro_cue_text": f"{context.get('micro_cue_label') or WEATHER_MICRO_CUE_LABEL}: {cue}",
        "commute_nudge": True,
    }


def _resolved_location_matches_anchor(top: dict, anchor: str) -> bool:
    school_name = anchor.split(",")[0].strip().lower()
    resolved_name = str(top.get("name") or "").strip().lower()
    return bool(school_name and resolved_name and school_name in resolved_name)


def _forecast_day_type(weather_code: int, precip_probability: int) -> str:
    """The day type as the listener should hear it. A precipitation code
    below the surfacing probability is downgraded to "mixed" so the brief
    never speaks of snow or rain the forecast only half expects."""
    day_type = _weather_code_to_day_type(weather_code)
    if day_type in PRECIP_DAY_TYPES and precip_probability < WEATHER_PRECIP_SURFACE_PROBABILITY:
        return "mixed"
    return day_type


def _geocode_home_address(address: str, *, timeout_seconds: float) -> dict | None:
    """Coordinates for a street address. Open-Meteo's geocoder only knows
    place names, so the full address goes to the US Census geocoder (free,
    no key); if that fails, the town, then the ZIP, goes to Open-Meteo.
    Returns a dict shaped like an Open-Meteo result (timezone may be empty;
    the forecast then uses auto). The address is never logged."""
    query = urllib.parse.urlencode({"address": address, "benchmark": "Public_AR_Current", "format": "json"})
    try:
        payload = _fetch_json(f"{CENSUS_GEOCODE_URL}?{query}", timeout_seconds=timeout_seconds)
        matches = ((payload or {}).get("result") or {}).get("addressMatches") or []
    except Exception:
        matches = []
    if matches:
        coordinates = (matches[0] or {}).get("coordinates") or {}
        try:
            return {
                "name": "Home",
                "admin1": "",
                "latitude": float(coordinates["y"]),
                "longitude": float(coordinates["x"]),
                "timezone": "",
            }
        except (KeyError, TypeError, ValueError):
            pass
    # "218 Main St, Longmont, CO 80501" -> try "Longmont", then "80501".
    parts = [p.strip() for p in address.split(",")[1:]]
    towns = [" ".join(w for w in part.split() if not w.isdigit()).strip() for part in parts]
    for town in [t for t in towns if len(t) >= 3]:
        top = _geocode_place(town, timeout_seconds=timeout_seconds)
        if top is not None:
            return top
    zips = [w for part in parts for w in part.split() if w.isdigit() and len(w) == 5]
    for zip_code in zips:
        top = _geocode_postcode(zip_code, timeout_seconds=timeout_seconds)
        if top is not None:
            return top
    return None


def _geocode_postcode(zip_code: str, *, timeout_seconds: float) -> dict | None:
    query = urllib.parse.urlencode({"name": zip_code, "count": 5, "language": "en", "format": "json", "countryCode": "US"})
    try:
        payload = _fetch_json(f"{OPEN_METEO_GEOCODE_URL}?{query}", timeout_seconds=timeout_seconds)
    except Exception:
        return None
    for top in payload.get("results") or []:
        if zip_code in (top.get("postcodes") or []) and top.get("latitude") is not None and top.get("longitude") is not None:
            return top
    return None


def _geocode_place(name: str, *, timeout_seconds: float) -> dict | None:
    """Return the top Open-Meteo match for name if it plausibly is that place."""
    geocode_query = urllib.parse.urlencode({
        "name": name,
        "count": 1,
        "language": "en",
        "format": "json",
    })
    try:
        geocode_payload = _fetch_json(
            f"{OPEN_METEO_GEOCODE_URL}?{geocode_query}",
            timeout_seconds=timeout_seconds,
        )
    except Exception:
        return None
    results = geocode_payload.get("results") or []
    if not results:
        return None
    top = results[0]
    if not top.get("timezone") or not _resolved_location_matches_anchor(top, name):
        return None
    if top.get("latitude") is None or top.get("longitude") is None:
        return None
    return top


def load_weather_context(
    user_data: dict,
    *,
    timeout_seconds: float = WEATHER_TIMEOUT_SECONDS,
) -> tuple[dict | None, dict, dict]:
    anchor = build_weather_anchor(user_data)
    if not anchor:
        return None, {}, {
            "available": False,
            "source": "",
            "unavailable_reason": "missing_location_context",
        }

    cached_anchor = str((user_data or {}).get("weather_geocoded_from") or "").strip()
    latitude = (user_data or {}).get("weather_latitude")
    longitude = (user_data or {}).get("weather_longitude")
    timezone_name = str((user_data or {}).get("weather_timezone") or "").strip()
    cache_updates: dict = {}
    source = ""

    if cached_anchor == anchor and latitude is not None and longitude is not None:
        source = "cached_coordinates"
    elif anchor.startswith(HOME_ANCHOR_PREFIX):
        # Home wins over school whenever it is set; it is never sent to the model.
        top = _geocode_home_address(anchor[len(HOME_ANCHOR_PREFIX):], timeout_seconds=timeout_seconds)
        source = "geocoded_home_address"
        if top is None:
            return None, {}, {
                "available": False,
                "source": "",
                "unavailable_reason": "geocoding_failed",
            }
        latitude = top.get("latitude")
        longitude = top.get("longitude")
        timezone_name = str(top.get("timezone") or "").strip()
        cache_updates = {
            "weather_location_label": "Home",
            "weather_latitude": latitude,
            "weather_longitude": longitude,
            "weather_timezone": timezone_name,
            "weather_geocoded_from": anchor,
            "weather_location_updated_at": datetime.now(timezone.utc),
        }
    else:
        # School names rarely resolve in a place-name geocoder, so fall back to
        # the school's city. The cache stays keyed by the school anchor.
        top = _geocode_place(anchor, timeout_seconds=timeout_seconds)
        source = "geocoded_school_name"
        school_city = str((user_data or {}).get("school_city") or "").strip()
        if top is None and school_city:
            top = _geocode_place(school_city, timeout_seconds=timeout_seconds)
            source = "geocoded_school_city"
        if top is None:
            return None, {}, {
                "available": False,
                "source": "",
                "unavailable_reason": "geocoding_failed",
            }
        latitude = top.get("latitude")
        longitude = top.get("longitude")
        timezone_name = str(top.get("timezone") or "").strip()
        resolved_name = " ".join(
            str(top.get(key) or "").strip()
            for key in ("name", "admin1")
            if str(top.get(key) or "").strip()
        )
        cache_updates = {
            "weather_location_label": resolved_name,
            "weather_latitude": latitude,
            "weather_longitude": longitude,
            "weather_timezone": timezone_name,
            "weather_geocoded_from": anchor,
            "weather_location_updated_at": datetime.now(timezone.utc),
        }

    forecast_query = urllib.parse.urlencode({
        "latitude": latitude,
        "longitude": longitude,
        "timezone": timezone_name or "auto",
        "temperature_unit": "fahrenheit",
        "wind_speed_unit": "mph",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,precipitation_sum,weathercode,wind_speed_10m_max",
        "forecast_days": 1,
    })
    try:
        forecast_payload = _fetch_json(
            f"{OPEN_METEO_FORECAST_URL}?{forecast_query}",
            timeout_seconds=timeout_seconds,
        )
    except Exception:
        return None, {}, {
            "available": False,
            "source": source,
            "unavailable_reason": "forecast_failed",
        }
    daily = forecast_payload.get("daily") or {}
    high = float((daily.get("temperature_2m_max") or [0])[0])
    low = float((daily.get("temperature_2m_min") or [0])[0])
    precip_probability = int((daily.get("precipitation_probability_max") or [0])[0])
    precip_sum = float((daily.get("precipitation_sum") or [0])[0])
    wind_speed = float((daily.get("wind_speed_10m_max") or [0])[0])
    weather_code = int((daily.get("weathercode") or [3])[0])
    day_type = _forecast_day_type(weather_code, precip_probability)
    orientation_cue = _build_orientation_cue(day_type, precip_probability, high)
    should_surface, omission_reason = _weather_should_surface(day_type, high)

    context = {
        "day_type": day_type,
        "temperature_summary": f"High {round(high)}F, low {round(low)}F",
        "precipitation_summary": f"{precip_probability}% precipitation risk, {precip_sum:.1f} mm expected",
        "precipitation_probability": precip_probability,
        "forecast_condition": _weather_code_to_day_type(weather_code),
        "wind_summary": f"Peak wind {round(wind_speed)} mph",
        "orientation_cue": orientation_cue,
        "should_surface": should_surface,
        "omission_reason": "" if should_surface else omission_reason,
        "micro_cue_label": WEATHER_MICRO_CUE_LABEL,
        "micro_cue_text": f"{WEATHER_MICRO_CUE_LABEL}: {orientation_cue}" if orientation_cue else "",
    }
    diagnostics = {
        "available": True,
        "source": source,
        "unavailable_reason": "",
    }
    return context, cache_updates, diagnostics
