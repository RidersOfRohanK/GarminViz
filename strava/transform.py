# Reads raw JSON archives and writes typed, columnar Parquet files.
# Run this after every fetch to keep Parquet in sync with raw/.
#
# Tables produced:
#   data/strava/parquet/activities.parquet       — one row per detailed activity
#   data/strava/parquet/streams/YYYY-MM.parquet  — one file per calendar month
#
# The athlete profile lives only in data/strava/raw/athletes/athlete.json —
# a single-row Parquet adds overhead with no analytical benefit.

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

# Make the project root importable so the shared `schemas` package resolves
# no matter where this script is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pyarrow as pa
import pyarrow.parquet as pq

import schemas
from storage import (
    PARQUET_DIR,
    iter_activity_details,
    iter_streams,
)

STREAMS_DIR = PARQUET_DIR / "streams"


# ── Type coercion helpers ─────────────────────────────────────


def _ts(s: str | None):
    if not s:
        return None
    import pandas as pd

    return pd.Timestamp(s)


def _s(v) -> str | None:
    return str(v) if v is not None else None


def _f(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _i(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _b(v) -> bool | None:
    if v is None:
        return None
    return bool(v)


# ── Row extractors ────────────────────────────────────────────


def _extract_activity(a: dict) -> dict:
    slatlng = a.get("start_latlng") or []
    elatlng = a.get("end_latlng") or []
    return {
        "id": _i(a.get("id")),
        "athlete_id": _i((a.get("athlete") or {}).get("id")),
        "name": _s(a.get("name")),
        "description": _s(a.get("description")),
        "sport_type": _s(a.get("sport_type")),
        "type": _s(a.get("type")),
        "start_date": _ts(a.get("start_date")),
        "start_date_local": _ts(a.get("start_date_local")),
        "timezone": _s(a.get("timezone")),
        "utc_offset": _f(a.get("utc_offset")),
        "elapsed_time": _i(a.get("elapsed_time")),
        "moving_time": _i(a.get("moving_time")),
        "distance": _f(a.get("distance")),
        "total_elevation_gain": _f(a.get("total_elevation_gain")),
        "elev_high": _f(a.get("elev_high")),
        "elev_low": _f(a.get("elev_low")),
        "average_speed": _f(a.get("average_speed")),
        "max_speed": _f(a.get("max_speed")),
        "average_cadence": _f(a.get("average_cadence")),
        "average_watts": _f(a.get("average_watts")),
        "weighted_average_watts": _i(a.get("weighted_average_watts")),
        "kilojoules": _f(a.get("kilojoules")),
        "device_watts": _b(a.get("device_watts")),
        "average_heartrate": _f(a.get("average_heartrate")),
        "max_heartrate": _f(a.get("max_heartrate")),
        "suffer_score": _i(a.get("suffer_score")),
        "trainer": _b(a.get("trainer")),
        "commute": _b(a.get("commute")),
        "manual": _b(a.get("manual")),
        "private": _b(a.get("private")),
        "flagged": _b(a.get("flagged")),
        "gear_id": _s(a.get("gear_id")),
        "start_lat": _f(slatlng[0]) if len(slatlng) > 1 else None,
        "start_lng": _f(slatlng[1]) if len(slatlng) > 1 else None,
        "end_lat": _f(elatlng[0]) if len(elatlng) > 1 else None,
        "end_lng": _f(elatlng[1]) if len(elatlng) > 1 else None,
        "location_city": _s(a.get("location_city")),
        "location_state": _s(a.get("location_state")),
        "location_country": _s(a.get("location_country")),
        "kudos_count": _i(a.get("kudos_count")),
        "comment_count": _i(a.get("comment_count")),
        "pr_count": _i(a.get("pr_count")),
        "achievement_count": _i(a.get("achievement_count")),
    }


def _extract_stream_rows(activity_id: int, streams: dict) -> list[dict]:
    """Flatten a StreamSet dict into one row per (activity, stream_type, index)."""
    rows = []
    for stream_type, stream_obj in streams.items():
        if not isinstance(stream_obj, dict):
            continue
        data = stream_obj.get("data", [])
        for idx, val in enumerate(data):
            row: dict = {
                "activity_id": activity_id,
                "stream_type": stream_type,
                "idx": idx,
                "value_float": None,
                "lat": None,
                "lng": None,
                "moving": None,
            }
            if (
                stream_type == "latlng"
                and isinstance(val, (list, tuple))
                and len(val) == 2
            ):
                row["lat"] = _f(val[0])
                row["lng"] = _f(val[1])
            elif stream_type == "moving":
                row["moving"] = _b(val)
            else:
                row["value_float"] = _f(val)
            rows.append(row)
    return rows


# ── Writers ───────────────────────────────────────────────────


def _rows_to_table(rows: list[dict], schema: pa.Schema) -> pa.Table:
    if not rows:
        return schema.empty_table()
    import pandas as pd

    df = pd.DataFrame(rows)
    for field in schema:
        if pa.types.is_timestamp(field.type) and field.name in df.columns:
            df[field.name] = pd.to_datetime(
                df[field.name], utc=(field.type.tz == "UTC")
            )
            if field.type.tz is None:
                df[field.name] = df[field.name].dt.tz_localize(None)
    return pa.Table.from_pandas(df, schema=schema, safe=False)


def _existing_ids(parquet_path: Path, id_column: str) -> set[int]:
    if not parquet_path.exists():
        return set()
    table = pq.read_table(parquet_path, columns=[id_column])
    return set(table.column(id_column).to_pylist())


def _existing_stream_activity_ids() -> set[int]:
    if not STREAMS_DIR.exists():
        return set()
    ids: set[int] = set()
    for path in STREAMS_DIR.glob("*.parquet"):
        table = pq.read_table(path, columns=["activity_id"])
        ids.update(table.column("activity_id").to_pylist())
    return ids


def _activity_month_lookup() -> dict[int, str]:
    """Return {activity_id: 'YYYY-MM'} for grouping streams by month."""
    lookup = {}
    for a in iter_activity_details():
        aid = a.get("id")
        date_str = a.get("start_date_local") or a.get("start_date")
        if aid and date_str:
            lookup[aid] = date_str[:7]
    return lookup


# ── Public build functions ────────────────────────────────────


def build_activities_parquet() -> None:
    path = PARQUET_DIR / "activities.parquet"
    existing_ids = _existing_ids(path, "id")

    new_rows = [
        _extract_activity(a)
        for a in iter_activity_details()
        if a.get("id") not in existing_ids
    ]

    if not new_rows:
        print(
            f"activities.parquet — no new activities (existing: {len(existing_ids):,})"
        )
        return

    new_table = _rows_to_table(new_rows, schemas.strava_activities)

    if existing_ids:
        existing_table = pq.read_table(path)
        combined = pa.concat_tables([existing_table, new_table])
    else:
        combined = new_table

    pq.write_table(combined, path, compression="snappy")
    print(
        f"activities.parquet — +{len(new_rows):,} new "
        f"(total: {len(existing_ids) + len(new_rows):,})  → {path}"
    )


def build_streams_parquet() -> None:
    STREAMS_DIR.mkdir(parents=True, exist_ok=True)

    existing_ids = _existing_stream_activity_ids()
    month_lookup = _activity_month_lookup()

    by_month: dict[str, list[dict]] = defaultdict(list)
    for activity_id, streams in iter_streams():
        if activity_id in existing_ids:
            continue
        month = month_lookup.get(activity_id)
        if not month:
            print(f"  ⚠  no date found for activity {activity_id}, skipping streams")
            continue
        by_month[month].extend(_extract_stream_rows(activity_id, streams))

    if not by_month:
        print(f"streams/ — no new streams (existing: {len(existing_ids):,} activities)")
        return

    total_new_rows = 0
    for month, rows in sorted(by_month.items()):
        month_path = STREAMS_DIR / f"{month}.parquet"
        new_table = _rows_to_table(rows, schemas.strava_streams)

        if month_path.exists():
            existing_table = pq.read_table(month_path)
            combined = pa.concat_tables([existing_table, new_table])
        else:
            combined = new_table

        pq.write_table(combined, month_path, compression="snappy")
        total_new_rows += len(rows)
        print(f"  streams/{month}.parquet — +{len(rows):,} rows")

    print(
        f"streams/ — +{total_new_rows:,} total new rows across {len(by_month)} month(s)"
    )


def build_all() -> None:
    print("Building Parquet tables…")
    build_activities_parquet()
    build_streams_parquet()
    print("Done.")


if __name__ == "__main__":
    build_all()
