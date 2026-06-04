import pyarrow as pa

schema = pa.schema(
    [  # TODO - These may be wrong
        pa.field("activity_id", pa.int64()),
        pa.field("stream_type", pa.string()),
        pa.field("idx", pa.int32()),
        pa.field("value_float", pa.float64()),
        pa.field("lat", pa.float64()),
        pa.field("lng", pa.float64()),
        pa.field("moving", pa.bool_()),
    ]
)
