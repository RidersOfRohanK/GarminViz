import pyarrow as pa

# ── The location grid ──────────────────────────────────────────────────────────
# Weather is fetched per grid cell, not per activity. A cell is identified by
# integer indices, cell = floor(degrees / GRID_DEG + 0.5), and its centre is
# cell * GRID_DEG. Integers rather than rounded floats so the join from an
# activity to its cell is exact equality.
#
# 0.001° is ~110 m. Not for the weather itself: the models behind Open-Meteo's
# archive run on a ~9 km grid (coarser before 2017), so wind, humidity and
# cloud are identical anywhere inside one model square. It is for TEMPERATURE,
# which Open-Meteo downscales to the ground height at the requested point using
# a 90 m terrain model. Two points 4 km apart in the same model square came back
# with identical wind and temperatures 0.1 °C apart, from 227 m vs 237 m ground.
# On trails the height differences are larger, so the cell has to be near the
# DEM's own resolution for that correction to land on the right terrain.
#
# That terrain height is used rather than sending the watch's altitude: the
# barometric altimeter drifts (~49 m of phantom climb on a treadmill), and
# Strava-only activities have no altitude to send.
#
# Repeat locations still share cells: 2,170 track samples across 684 outdoor
# activities need 1,898 cell-days.
#
# Both the weather lane (Python) and the unified views (SQL) compute the index,
# so it is defined once here and both use floor(x + 0.5), never round(): Python's
# round() is banker's rounding and DuckDB's is half-away-from-zero, which would
# disagree on exact halves.
GRID_DEG = 0.001

# ── hourly.parquet ─────────────────────────────────────────────────────────────
# One row per (cell, UTC hour). A faithful flattening of the archived Open-Meteo
# responses — nothing here is per-activity. Interpolation onto activities is a
# view in unified/db.py, so it can change without re-fetching anything.

hourly = pa.schema(
    [
        pa.field("cell_lat", pa.int32()),  # floor(lat / GRID_DEG + 0.5)
        pa.field("cell_lon", pa.int32()),
        # Naive timestamp, always UTC. Deliberately not tz-aware: DuckDB renders
        # a tz-aware column in the session timezone, and casting that to a date
        # or hour silently shifts it (see the join gotcha in CLAUDE.md).
        # Milliseconds because Parquet has no seconds unit: a timestamp("s")
        # column is written as ms anyway, and would read back unequal to this
        # schema.
        pa.field("time_utc", pa.timestamp("ms")),
        # Instantaneous at the hour unless marked "sum over the preceding hour".
        # ── heat stress
        pa.field("temperature_c", pa.float32()),  # 2 m air temperature
        pa.field("relative_humidity_pct", pa.float32()),
        pa.field("dew_point_c", pa.float32()),
        pa.field("apparent_temperature_c", pa.float32()),  # "feels like"
        pa.field("wet_bulb_c", pa.float32()),
        pa.field("vapour_pressure_deficit_kpa", pa.float32()),
        # ── sun (radiation is the mean over the preceding hour)
        pa.field("shortwave_radiation_wm2", pa.float32()),  # global horizontal
        pa.field("direct_radiation_wm2", pa.float32()),
        pa.field("diffuse_radiation_wm2", pa.float32()),
        pa.field("sunshine_duration_s", pa.float32()),  # sum over the preceding hour
        pa.field("is_day", pa.bool_()),
        pa.field("cloud_cover_pct", pa.float32()),
        # ── wind
        pa.field("wind_speed_ms", pa.float32()),  # 10 m, hourly mean
        pa.field("wind_direction_deg", pa.float32()),  # direction wind blows FROM
        pa.field("wind_gusts_ms", pa.float32()),
        # ── air density
        pa.field("surface_pressure_hpa", pa.float32()),
        # ── footing
        pa.field("precipitation_mm", pa.float32()),  # sum over the preceding hour
        pa.field("rain_mm", pa.float32()),  # sum over the preceding hour
        pa.field("snowfall_cm", pa.float32()),  # sum over the preceding hour
        pa.field("snow_depth_m", pa.float32()),
        pa.field("soil_moisture_m3m3", pa.float32()),  # top 0-7 cm
        pa.field("weather_code", pa.int16()),  # WMO code
        # The model grid point the API evaluated, as it reports it. Differs from
        # the cell centre by up to half a model grid square (~4.5 km).
        pa.field("grid_lat", pa.float32()),
        pa.field("grid_lon", pa.float32()),
        # Ground height at the cell centre from the API's 90 m terrain model:
        # the height temperature was downscaled to. Not the model point's.
        pa.field("elevation_m", pa.float32()),
    ]
)
