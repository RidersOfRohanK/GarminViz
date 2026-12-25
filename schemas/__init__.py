# Shared schema package for both pipelines.
#
# Everything is exported with an explicit source prefix so the two
# pipelines can never silently shadow each other's table definitions.

from schemas.strava_schemas import (
    activities as strava_activities,
    streams as strava_streams,
)
from schemas.garmin_schemas import (
    activities as garmin_activities,
    sessions as garmin_sessions,
    laps as garmin_laps,
    records as garmin_records,
)
from schemas.weather_schemas import (
    GRID_DEG as weather_grid_deg,
    hourly as weather_hourly,
)

__all__ = [
    "strava_activities",
    "strava_streams",
    "garmin_activities",
    "garmin_sessions",
    "garmin_laps",
    "garmin_records",
    "weather_grid_deg",
    "weather_hourly",
]
