import pyarrow as pa

# ── activities.parquet ─────────────────────────────────────────────────────────
# One row per activity session — top-level summary.

activities = pa.schema([
    pa.field("garmin_activity_id", pa.string()),
    pa.field("start_time",         pa.int64()),   # UTC epoch seconds
    pa.field("end_time",           pa.int64()),
    pa.field("duration_sec",       pa.int32()),
    pa.field("sport",              pa.string()),
    pa.field("total_distance_m",   pa.float64()),
    pa.field("total_ascent_m",     pa.float64()),  # nullable
    pa.field("avg_hr",             pa.float32()),  # nullable
    pa.field("max_hr",             pa.float32()),  # nullable
    pa.field("avg_power",          pa.float32()),  # nullable
    pa.field("normalized_power",   pa.float32()),  # nullable
    pa.field("calories",           pa.int32()),    # nullable
    pa.field("source_file_id",     pa.string()),
])

# ── sessions.parquet ───────────────────────────────────────────────────────────
# FIT session-message metadata (one per FIT session block).

sessions = pa.schema([
    pa.field("garmin_activity_id",    pa.string()),
    pa.field("start_time",            pa.int64()),
    pa.field("end_time",              pa.int64()),
    pa.field("sport",                 pa.string()),
    pa.field("sub_sport",             pa.string()),
    pa.field("trigger",               pa.string()),
    pa.field("device_id",             pa.string()),  # nullable
    pa.field("total_elapsed_time",    pa.int32()),
    pa.field("total_timer_time",      pa.int32()),
    pa.field("source_file_id",        pa.string()),
])

# ── laps.parquet ───────────────────────────────────────────────────────────────
# One row per lap within an activity.

laps = pa.schema([
    pa.field("garmin_activity_id", pa.string()),
    pa.field("lap_index",          pa.int32()),
    pa.field("start_time",         pa.int64()),
    pa.field("end_time",           pa.int64()),
    pa.field("lap_distance_m",     pa.float64()),
    pa.field("lap_duration_sec",   pa.int32()),
    pa.field("avg_hr",             pa.float32()),  # nullable
    pa.field("max_hr",             pa.float32()),  # nullable
    pa.field("avg_power",          pa.float32()),  # nullable
    pa.field("source_file_id",     pa.string()),
])

# ── records.parquet ────────────────────────────────────────────────────────────
# Most-granular time-series (one row per FIT record message).
# Partitioned on write by year/month derived from timestamp.

records = pa.schema([
    pa.field("garmin_activity_id", pa.string()),
    pa.field("timestamp",          pa.int64()),   # UTC epoch seconds
    pa.field("lat",                pa.float64()),  # nullable — WGS84
    pa.field("lon",                pa.float64()),  # nullable
    pa.field("altitude",           pa.float64()),  # meters, nullable
    pa.field("heart_rate",         pa.int32()),    # bpm, nullable
    pa.field("cadence",            pa.int32()),    # rpm, nullable
    pa.field("power",              pa.int32()),    # watts, nullable
    pa.field("speed",              pa.float64()),  # m/s, nullable
    pa.field("distance",           pa.float64()),  # meters cumulative, nullable
    pa.field("source_file_id",     pa.string()),
])
