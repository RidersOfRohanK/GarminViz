import pyarrow as pa

# ── The location grid ──────────────────────────────────────────────────────────
# Weather is fetched per grid cell, not per activity. A cell is identified by
# integer indices, cell = floor(degrees / GRID_DEG + 0.5), and its centre is
# cell * GRID_DEG. Integers rather than rounded floats so the join from an
# activity to its cell is exact equality.
#
# 0.05° is ~5.5 km north-south. That is finer than the ~9 km grid of the
# weather models behind Open-Meteo's archive, so snapping loses no accuracy —
# and it means the request only ever carries the cell centre, never the actual
# start point of a run. It also makes repeat locations share a cell: 684 outdoor
# activities collapse to 52 cells and ~650 cell-days.
#
# Both the weather lane (Python) and the unified views (SQL) compute the index,
# so it is defined once here and both use floor(x + 0.5), never round(): Python's
# round() is banker's rounding and DuckDB's is half-away-from-zero, which would
# disagree on exact halves.
GRID_DEG = 0.05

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
        pa.field("temperature_c", pa.float32()),  # 2 m air temperature
        pa.field("relative_humidity_pct", pa.float32()),
        pa.field("dew_point_c", pa.float32()),
        pa.field("apparent_temperature_c", pa.float32()),  # "feels like"
        pa.field("precipitation_mm", pa.float32()),  # sum over the preceding hour
        pa.field("cloud_cover_pct", pa.float32()),
        pa.field("wind_speed_ms", pa.float32()),  # 10 m, hourly mean
        pa.field("wind_direction_deg", pa.float32()),  # direction wind blows FROM
        pa.field("wind_gusts_ms", pa.float32()),
        pa.field("weather_code", pa.int16()),  # WMO code
        # Where the model actually evaluated, as reported by the API. Differs
        # from the cell centre by up to half a model grid square.
        pa.field("grid_lat", pa.float32()),
        pa.field("grid_lon", pa.float32()),
        pa.field("grid_elevation_m", pa.float32()),
    ]
)
