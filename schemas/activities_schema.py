import pyarrow as pa

schema = pa.schema(
    [  # TODO - I don't need these
        # identity
        pa.field("id", pa.int64()),
        pa.field("athlete_id", pa.int64()),
        pa.field("name", pa.string()),
        pa.field("description", pa.string()),
        pa.field("sport_type", pa.string()),
        pa.field("type", pa.string()),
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
        pa.field("device_watts", pa.bool_()),
        pa.field("average_heartrate", pa.float32()),
        pa.field("max_heartrate", pa.float32()),
        pa.field("suffer_score", pa.int32()),
        # flags
        pa.field("trainer", pa.bool_()),
        pa.field("commute", pa.bool_()),
        pa.field("manual", pa.bool_()),
        pa.field("private", pa.bool_()),
        pa.field("flagged", pa.bool_()),
        pa.field("gear_id", pa.string()),
        # location
        pa.field("start_lat", pa.float64()),
        pa.field("start_lng", pa.float64()),
        pa.field("end_lat", pa.float64()),
        pa.field("end_lng", pa.float64()),
        pa.field("location_city", pa.string()),
        pa.field("location_state", pa.string()),
        pa.field("location_country", pa.string()),
        # counts
        pa.field("kudos_count", pa.int32()),
        pa.field("comment_count", pa.int32()),
        pa.field("pr_count", pa.int32()),
        pa.field("achievement_count", pa.int32()),
    ]
)
