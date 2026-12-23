import pyarrow as pa

# ── activities.parquet ─────────────────────────────────────────────────────────
# One row per activity session — top-level summary.
#
# Field provenance (see CLAUDE.md "Strava is a pass-through, not a second
# opinion" for the measurements behind these choices):
#   device   — read straight off the FIT session message
#   derived  — computed from the record stream in transform.py
# Strava's equivalents are overwhelmingly relays of the same FIT session
# fields, so reading them here loses nothing and covers Garmin-only activities.

activities = pa.schema(
    [
        pa.field("garmin_activity_id", pa.string()),
        pa.field("start_time", pa.int64()),  # UTC epoch seconds
        pa.field("end_time", pa.int64()),
        pa.field("duration_sec", pa.int32()),
        pa.field("moving_time_sec", pa.int32()),  # device: total_timer_time
        # Local wall-clock start, from the FIT activity message's
        # `local_timestamp - timestamp` offset. The only local-time source for
        # Garmin-only activities, and required for correct day-bucketing:
        # bucketing by UTC date misplaces a US evening run onto the next day.
        pa.field("start_local_epoch", pa.int64()),  # nullable
        pa.field("utc_offset_sec", pa.int32()),  # nullable; varies with travel
        pa.field("sport", pa.string()),
        pa.field("sub_sport", pa.string()),
        pa.field("total_distance_m", pa.float64()),
        # Ascent is DERIVED from a 31-point centred rolling mean of record
        # altitude, not read from the device. The device's own total_ascent
        # runs ~84 m high vs Strava; the smoothed derivation is the best of the
        # three at +73 m, against +228 m for a naive delta sum. Treadmill
        # phantom climb falls from 110 m to ~49 m but does not reach zero.
        # All three sit above Strava, which substitutes DEM elevation we cannot
        # reproduce — prefer Strava's figure whenever a match exists.
        pa.field("total_ascent_m", pa.float64()),  # derived, nullable
        pa.field("total_descent_m", pa.float64()),  # derived, nullable
        pa.field("avg_hr", pa.float32()),  # device, nullable
        pa.field("max_hr", pa.float32()),  # device, nullable
        pa.field("avg_cadence", pa.float32()),  # device, nullable
        pa.field("max_cadence", pa.float32()),  # device, nullable
        pa.field("avg_speed_ms", pa.float64()),  # derived: distance / moving_time
        pa.field("max_speed_ms", pa.float64()),  # device: enhanced_max_speed
        pa.field("avg_power", pa.float32()),  # device, nullable
        pa.field("max_power", pa.float32()),  # device, nullable
        # Read from the device when present (it computes this itself) rather
        # than left permanently None as it was before.
        pa.field("normalized_power", pa.float32()),  # device, nullable
        pa.field("calories", pa.int32()),  # device, nullable
        pa.field("total_training_effect", pa.float32()),  # device, nullable
        pa.field("total_anaerobic_training_effect", pa.float32()),  # FR255+ only
        # Start/end coordinates come from the record stream, which is the only
        # full-resolution source. Strava's summary start_latlng/end_latlng are
        # privacy-zone obfuscated to ~500 m on roughly half of all activities
        # and must never be used for this.
        pa.field("start_lat", pa.float64()),  # derived, nullable
        pa.field("start_lon", pa.float64()),  # derived, nullable
        pa.field("end_lat", pa.float64()),  # derived, nullable
        pa.field("end_lon", pa.float64()),  # derived, nullable
        # Track bounding box — cheap pre-filter for route matching.
        pa.field("bbox_north", pa.float64()),
        pa.field("bbox_south", pa.float64()),
        pa.field("bbox_east", pa.float64()),
        pa.field("bbox_west", pa.float64()),
        pa.field("source_file_id", pa.string()),
    ]
)

# ── sessions.parquet ───────────────────────────────────────────────────────────
# Faithful mirror of the FIT session message. Device-reported values land here
# unmodified; `activities` carries the curated/derived summary built from them.

sessions = pa.schema(
    [
        pa.field("garmin_activity_id", pa.string()),
        pa.field("start_time", pa.int64()),
        pa.field("end_time", pa.int64()),
        pa.field("sport", pa.string()),
        pa.field("sub_sport", pa.string()),
        pa.field("sport_profile_name", pa.string()),  # nullable
        pa.field("trigger", pa.string()),
        pa.field("device_id", pa.string()),  # nullable
        pa.field("total_elapsed_time", pa.int32()),
        pa.field("total_timer_time", pa.int32()),
        pa.field("total_distance_m", pa.float64()),  # nullable
        pa.field("total_calories", pa.int32()),  # nullable
        pa.field("avg_heart_rate", pa.float32()),  # nullable
        pa.field("max_heart_rate", pa.float32()),  # nullable
        pa.field("avg_cadence", pa.float32()),  # nullable
        pa.field("max_cadence", pa.float32()),  # nullable
        pa.field("avg_running_cadence", pa.float32()),  # nullable
        pa.field("avg_speed", pa.float64()),  # m/s, nullable
        pa.field("max_speed", pa.float64()),  # m/s, nullable — prefer enhanced
        pa.field("enhanced_max_speed", pa.float64()),  # m/s, nullable
        pa.field("total_ascent", pa.float64()),  # m, nullable — device value
        pa.field("total_descent", pa.float64()),  # m, nullable — device value
        pa.field("avg_power", pa.float32()),  # nullable
        pa.field("max_power", pa.float32()),  # nullable
        pa.field("normalized_power", pa.float32()),  # nullable
        pa.field("total_training_effect", pa.float32()),  # nullable
        pa.field("total_anaerobic_training_effect", pa.float32()),  # nullable
        # Device-reported start/end position (semicircles → degrees). Sparser
        # than the record stream (92/120 and 13/120 in sampling), so
        # `activities` prefers the stream and falls back to these.
        pa.field("start_lat", pa.float64()),  # nullable
        pa.field("start_lon", pa.float64()),  # nullable
        pa.field("end_lat", pa.float64()),  # nullable
        pa.field("end_lon", pa.float64()),  # nullable
        # Running dynamics. FR255-era only (9 of 120 sampled files) and absent
        # from Strava entirely — its stream set is 10 types, none of them these —
        # so Garmin is the only possible source. Feeds the running-economy work.
        pa.field("avg_vertical_oscillation", pa.float32()),  # mm, nullable
        pa.field("avg_stance_time", pa.float32()),  # ms, nullable
        pa.field("avg_vertical_ratio", pa.float32()),  # percent, nullable
        pa.field("avg_step_length", pa.float32()),  # mm, nullable
        pa.field("total_strides", pa.int32()),  # nullable
        # Device-reported bounding box corners (north-east / south-west).
        pa.field("nec_lat", pa.float64()),  # nullable
        pa.field("nec_lon", pa.float64()),  # nullable
        pa.field("swc_lat", pa.float64()),  # nullable
        pa.field("swc_lon", pa.float64()),  # nullable
        pa.field("source_file_id", pa.string()),
    ]
)

# ── laps.parquet ───────────────────────────────────────────────────────────────
# One row per lap within an activity.

laps = pa.schema(
    [
        pa.field("garmin_activity_id", pa.string()),
        pa.field("lap_index", pa.int32()),
        pa.field("start_time", pa.int64()),
        pa.field("end_time", pa.int64()),
        pa.field("lap_distance_m", pa.float64()),
        pa.field("lap_duration_sec", pa.int32()),
        pa.field("avg_hr", pa.float32()),  # nullable
        pa.field("max_hr", pa.float32()),  # nullable
        pa.field("avg_power", pa.float32()),  # nullable
        pa.field("source_file_id", pa.string()),
    ]
)

# ── records.parquet ────────────────────────────────────────────────────────────
# Most-granular time-series (one row per FIT record message).
# Partitioned on write by year/month derived from timestamp.

records = pa.schema(
    [
        pa.field("garmin_activity_id", pa.string()),
        pa.field("timestamp", pa.int64()),  # UTC epoch seconds
        pa.field("lat", pa.float64()),  # nullable — WGS84
        pa.field("lon", pa.float64()),  # nullable
        pa.field("altitude", pa.float64()),  # meters, nullable
        pa.field("heart_rate", pa.int32()),  # bpm, nullable
        pa.field("cadence", pa.int32()),  # rpm, nullable
        pa.field("power", pa.int32()),  # watts, nullable
        pa.field("speed", pa.float64()),  # m/s, nullable
        pa.field("distance", pa.float64()),  # meters cumulative, nullable
        pa.field("source_file_id", pa.string()),
    ]
)
