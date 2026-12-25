# open_meteo.py
#
# Thin client for the Open-Meteo Historical Weather API.
#
#   https://open-meteo.com/en/docs/historical-weather-api
#
# Why this API: free for non-commercial use, no key, hourly reanalysis (ERA5,
# plus ECMWF IFS at ~9 km from 2017) for any coordinate back to 1940, and every
# variable the weather analysis needs in one call. Station-based sources
# (Meteostat) are patchy away from airports; keyed services (Visual Crossing)
# cap the free tier at 1,000 records/day.
#
# Limits on the free tier: 600 calls/minute, 5,000/hour, 10,000/day. A request
# is WEIGHTED, not counted: once per location, and proportionally more past 10
# variables, so 24 variables at one location for one day is 2.4 calls. The full
# backfill is ~2,600 location-days ≈ 6,300 calls — over the hourly cap, inside
# the daily one. fetch.py paces requests by `call_weight` to stay under the
# hourly cap; the first backfill used a flat 0.2 s sleep, hit the per-minute
# limit after 719 location-days, and is why this note exists.
#
# The archive lags real time by a few days, so recent hours come back as null.
# `is_complete` is the guard that keeps those days out of the write-once archive.

from __future__ import annotations

from datetime import date

import requests

ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"

# API variable name -> hourly.parquet column. Order is the request order.
#
# Chosen for what affects running. Probed against the archive on 2019 and 2025
# days; every one is populated. uv_index, visibility and cape are accepted by the
# archive but come back all-null, so they are not requested. Air quality and
# pollen live in a separate Open-Meteo API.
HOURLY_VARIABLES = {
    # Heat stress. Dew point is the best single humidity measure for running;
    # wet bulb is the floor sweat can cool you to; vapour pressure deficit is how
    # readily sweat evaporates at all.
    "temperature_2m": "temperature_c",
    "relative_humidity_2m": "relative_humidity_pct",
    "dew_point_2m": "dew_point_c",
    "apparent_temperature": "apparent_temperature_c",
    "wet_bulb_temperature_2m": "wet_bulb_c",
    "vapour_pressure_deficit": "vapour_pressure_deficit_kpa",
    # Sun load. Direct and diffuse separately because a WBGT estimate needs
    # both; sunshine duration and is_day say whether you ran in sun or dark.
    "shortwave_radiation": "shortwave_radiation_wm2",
    "direct_radiation": "direct_radiation_wm2",
    "diffuse_radiation": "diffuse_radiation_wm2",
    "sunshine_duration": "sunshine_duration_s",
    "is_day": "is_day",
    "cloud_cover": "cloud_cover_pct",
    # Wind: cooling and resistance.
    "wind_speed_10m": "wind_speed_ms",
    "wind_direction_10m": "wind_direction_deg",
    "wind_gusts_10m": "wind_gusts_ms",
    # Air density, which falls with altitude and in low-pressure weather.
    "surface_pressure": "surface_pressure_hpa",
    # Footing: falling rain or snow, lying snow, and how wet the ground is —
    # the one that matters on trails a day after the rain stops.
    "precipitation": "precipitation_mm",
    "rain": "rain_mm",
    "snowfall": "snowfall_cm",
    "snow_depth": "snow_depth_m",
    "soil_moisture_0_to_7cm": "soil_moisture_m3m3",
    "weather_code": "weather_code",
}

# A day is archived only when all 24 hours carry these. Others may legitimately
# be null in some models, and requiring them would retry such a day forever.
REQUIRED_VARIABLES = ("temperature_2m", "relative_humidity_2m", "wind_speed_10m")


def call_weight(n_locations: int, n_days: int = 1) -> float:
    """How many API calls Open-Meteo charges for one request."""
    per_location = max(1.0, len(HOURLY_VARIABLES) / 10) * max(1.0, n_days / 14)
    return n_locations * per_location


class RateLimitedError(RuntimeError):
    """HTTP 429. Stop the run; the archive keeps everything fetched so far."""


# Locations per request. Keeps the URL short; a day rarely needs more than ~10.
MAX_LOCATIONS = 50


def request_params(points: list[tuple[float, float]], day: date) -> dict:
    """Params for one UTC day at one or more (lat, lon) points."""
    return {
        "latitude": ",".join(f"{lat:.6f}" for lat, _ in points),
        "longitude": ",".join(f"{lon:.6f}" for _, lon in points),
        "start_date": day.isoformat(),
        "end_date": day.isoformat(),
        "hourly": ",".join(HOURLY_VARIABLES),
        # GMT makes the returned hours UTC, matching how activities are keyed.
        "timezone": "GMT",
        "temperature_unit": "celsius",
        "wind_speed_unit": "ms",
        "precipitation_unit": "mm",
    }


def fetch_day(points: list[tuple[float, float]], day: date, session=None) -> list[dict]:
    """
    One UTC day of hourly weather at each point, in the order given.

    The API answers a single location with an object and several with a list;
    this always returns a list, one response per point.
    """
    if not 0 < len(points) <= MAX_LOCATIONS:
        raise ValueError(f"need 1–{MAX_LOCATIONS} points, got {len(points)}")
    get = (session or requests).get
    r = get(ARCHIVE_URL, params=request_params(points, day), timeout=60)
    if r.status_code == 429:
        raise RateLimitedError("Open-Meteo rate limit hit (HTTP 429)")
    r.raise_for_status()
    body = r.json()
    out = body if isinstance(body, list) else [body]
    if len(out) != len(points):
        raise RuntimeError(f"asked for {len(points)} locations, got {len(out)}")
    return out


def is_complete(payload: dict) -> bool:
    """True when the response has 24 hours with every required variable set."""
    hourly = payload.get("hourly") or {}
    if len(hourly.get("time") or []) != 24:
        return False
    for var in REQUIRED_VARIABLES:
        values = hourly.get(var)
        if not values or len(values) != 24 or any(v is None for v in values):
            return False
    return True
