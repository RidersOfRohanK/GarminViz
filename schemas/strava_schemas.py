import pyarrow as pa

# ── activities.parquet ─────────────────────────────────────────────────────────
# One row per detailed Strava activity.

activities = pa.schema(
    [
        # identity
        pa.field("id", pa.int64()),
        pa.field("athlete_id", pa.int64()),
        pa.field("name", pa.string()),
        pa.field("description", pa.string()),
        pa.field("sport_type", pa.string()),
        pa.field("type", pa.string()),
        # Provenance classifier. Separates Garmin / Hevy / phone uploads with
        # zero disagreement against external_id (639 vs 639), and covers the
        # null-external_id rows better (116 of 122 still report 'Hevy'). Also
        # splits the FR235 and FR255 eras — only the FR255 produces running
        # power, running dynamics and anaerobic training effect. The phase 1
        # link assertions key off this.
        pa.field("device_name", pa.string()),
        # time
        pa.field("start_date", pa.timestamp("us", tz="UTC")),
        pa.field("start_date_local", pa.timestamp("us", tz=None)),
        pa.field("timezone", pa.string()),
        pa.field("utc_offset", pa.float32()),
        pa.field("elapsed_time", pa.int32()),
        pa.field("moving_time", pa.int32()),
        # distance / elevation
        pa.field("distance", pa.float64()),
        pa.field("total_elevation_gain", pa.float32()),
        pa.field("elev_high", pa.float32()),
        pa.field("elev_low", pa.float32()),
        # performance
        pa.field("average_speed", pa.float32()),
        pa.field("max_speed", pa.float32()),
        pa.field("average_cadence", pa.float32()),
        pa.field("average_watts", pa.float32()),
        pa.field("weighted_average_watts", pa.int32()),
        pa.field("kilojoules", pa.float32()),
        pa.field("average_heartrate", pa.float32()),
        pa.field("max_heartrate", pa.float32()),
        pa.field("suffer_score", pa.int32()),
        # flags
        pa.field("trainer", pa.bool_()),
        pa.field("manual", pa.bool_()),
        pa.field("private", pa.bool_()),
        # Null in all 778 activities today (no gear registered on Strava).
        # Kept because it is the only possible source of shoe-mileage data:
        # Garmin FIT files carry no gear info at all.
        pa.field("gear_id", pa.string()),
        # location
        pa.field("start_lat", pa.float64()),
        pa.field("start_lng", pa.float64()),
        pa.field("end_lat", pa.float64()),
        pa.field("end_lng", pa.float64()),
        # segment achievements (pr_count <= achievement_count)
        pa.field("pr_count", pa.int32()),
        pa.field("achievement_count", pa.int32()),
    ]
)

# ── streams/YYYY-MM.parquet ────────────────────────────────────────────────────
# One row per (activity, stream_type, index).
#
# Verified against all 625 raw stream payloads: 10 stream types occur
# (time, distance, latlng, altitude, velocity_smooth, heartrate, cadence,
# watts, moving, grade_smooth) and these 7 columns cover every one --
# latlng splits into lat/lng, moving into the bool, the rest into value_float.

streams = pa.schema(
    [
        pa.field("activity_id", pa.int64()),
        pa.field("stream_type", pa.string()),
        pa.field("idx", pa.int32()),
        pa.field("value_float", pa.float64()),
        pa.field("lat", pa.float64()),
        pa.field("lng", pa.float64()),
        pa.field("moving", pa.bool_()),
    ]
)
