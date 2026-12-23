# transform.py
#
# Converts a list of DecodedFit structs into the four spec Parquet outputs:
#
#   data/garmin/parquet/activities.parquet          (one row per activity)
#   data/garmin/parquet/sessions.parquet            (one row per FIT session)
#   data/garmin/parquet/laps.parquet                (one row per lap)
#   data/garmin/parquet/records/year=Y/month=MM/    (time-series, partitioned)
#
# All writes are overwrite-safe (temp file + atomic rename).
# Deduplication key: (garmin_activity_id, timestamp, record_type) for records;
# garmin_activity_id for the summary tables.

from __future__ import annotations

import os
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

# Make the project root importable so the shared `schemas` package resolves
# no matter where this script is invoked from.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

import schemas
from decode import DecodedFit
from storage import (
    ACTIVITIES_PATH,
    SESSIONS_PATH,
    LAPS_PATH,
    records_part_file,
)


# ── DataFrame helpers ──────────────────────────────────────────────────────────


def _to_table(rows: list[dict], schema: pa.Schema) -> pa.Table:
    if not rows:
        return schema.empty_table()
    df = pd.DataFrame(rows)
    # Ensure every schema column is present (fill missing with None)
    for field in schema:
        if field.name not in df.columns:
            df[field.name] = None
    return pa.Table.from_pandas(df[list(schema.names)], schema=schema, safe=False)


def _atomic_write(table: pa.Table, dest: Path) -> None:
    """Write Parquet to a temp file then rename atomically."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, suffix=".parquet.tmp")
    os.close(fd)
    try:
        pq.write_table(table, tmp, compression="snappy")
        os.replace(tmp, dest)
    except Exception:
        os.unlink(tmp)
        raise


# ── Activity-level summary builder ────────────────────────────────────────────

# Half-width of the centred rolling mean applied to record altitude before
# integrating ascent/descent. 15 either side is roughly a 31-second window at
# the 1 Hz the watch records at. Raw per-record deltas integrate GPS and
# barometric noise: unsmoothed they overshoot Strava by a median 228 m and
# report ~110 m of climb on treadmill runs. Smoothing roughly halves both (+73 m
# and ~49 m), beating the device's own total_ascent (+84 m) without matching
# Strava, which substitutes DEM elevation. Indoor barometric drift is real
# signal the filter cannot remove, so treadmill gain is reduced, not zeroed.
_ALT_SMOOTH_HALFWIDTH = 15


def _rolling_mean(vals: list[float], halfwidth: int) -> list[float]:
    """Centred rolling mean, shrinking the window at both ends."""
    n = len(vals)
    if n == 0:
        return []
    prefix = [0.0] * (n + 1)
    for i, v in enumerate(vals):
        prefix[i + 1] = prefix[i] + v
    out = []
    for i in range(n):
        lo = max(0, i - halfwidth)
        hi = min(n, i + halfwidth + 1)
        out.append((prefix[hi] - prefix[lo]) / (hi - lo))
    return out


def _smoothed_ascent_descent(records: list[dict]) -> tuple[float | None, float | None]:
    """
    Integrate positive / negative altitude deltas over a smoothed altitude
    series. Returns (ascent_m, descent_m), both None when there is no altitude.
    """
    series = [
        (r["timestamp"], r["altitude"])
        for r in records
        if r.get("timestamp") is not None and r.get("altitude") is not None
    ]
    if len(series) < 2:
        return None, None
    series.sort(key=lambda t: t[0])
    smoothed = _rolling_mean([a for _, a in series], _ALT_SMOOTH_HALFWIDTH)
    ascent = descent = 0.0
    for i in range(1, len(smoothed)):
        delta = smoothed[i] - smoothed[i - 1]
        if delta > 0:
            ascent += delta
        else:
            descent -= delta
    return ascent, descent


def _track_geometry(records: list[dict]) -> dict:
    """
    Start/end point and bounding box from the record stream.

    The record stream is the only full-resolution coordinate source available.
    Strava's summary start_latlng/end_latlng are privacy-zone obfuscated to
    ~500 m on about half of all activities, so they are never used for this.
    """
    pts = [
        (r["timestamp"], r["lat"], r["lon"])
        for r in records
        if r.get("timestamp") is not None
        and r.get("lat") is not None
        and r.get("lon") is not None
    ]
    if not pts:
        return {}
    pts.sort(key=lambda t: t[0])
    lats = [p[1] for p in pts]
    lons = [p[2] for p in pts]
    return {
        "start_lat": pts[0][1],
        "start_lon": pts[0][2],
        "end_lat": pts[-1][1],
        "end_lon": pts[-1][2],
        "bbox_north": max(lats),
        "bbox_south": min(lats),
        "bbox_east": max(lons),
        "bbox_west": min(lons),
    }


def _build_activity_row(fit: DecodedFit) -> dict | None:
    """
    Derive a single activities row from sessions + records.
    Returns None if there is no session data at all.

    Summary metrics are read off the FIT session message wherever the device
    reports them, falling back to the record stream only when it does not.
    Measured against Strava on 558 cross-matched activities, Strava's
    equivalents are relays of these same session fields (calories match
    exactly, max HR to within 2 bpm, avg HR to a p90 of 1.1 bpm), so there is
    nothing gained by preferring Strava and coverage to gain by not.

    Two deliberate exceptions:
      - ascent/descent are derived from a smoothed record series, which beats
        the device's own total_ascent (see _smoothed_ascent_descent)
      - average speed is distance / moving_time rather than a mean of the speed
        stream: a ratio of two quantities that already agree with Strava
        exactly, landing a p90 of 0.002 m/s instead of 0.097
    """
    if not fit.sessions:
        return None

    sessions = fit.sessions
    start_times = [s["start_time"] for s in sessions if s["start_time"]]
    end_times = [s["end_time"] for s in sessions if s["end_time"]]
    if not start_times:
        return None

    start = min(start_times)
    end = max(end_times) if end_times else None

    def _first(name: str):
        """First non-null value across session messages."""
        return next((s.get(name) for s in sessions if s.get(name) is not None), None)

    def _sum(name: str) -> float | None:
        vals = [s[name] for s in sessions if s.get(name) is not None]
        return sum(vals) if vals else None

    def _max(name: str) -> float | None:
        vals = [s[name] for s in sessions if s.get(name) is not None]
        return max(vals) if vals else None

    def _wavg(name: str, weight: str = "total_timer_time") -> float | None:
        """Timer-time-weighted mean across session messages."""
        pairs = [
            (s[name], s[weight])
            for s in sessions
            if s.get(name) is not None and s.get(weight)
        ]
        if not pairs:
            return _first(name)
        total_w = sum(w for _, w in pairs)
        if not total_w:
            return _first(name)
        return sum(v * w for v, w in pairs) / total_w

    def _record_mean(name: str) -> float | None:
        vals = [r[name] for r in fit.records if r.get(name) is not None]
        return sum(vals) / len(vals) if vals else None

    def _record_max(name: str) -> float | None:
        vals = [r[name] for r in fit.records if r.get(name) is not None]
        return max(vals) if vals else None

    moving_time = _sum("total_timer_time")
    elapsed = (end - start) if end else None

    total_distance = _sum("total_distance_m")
    if total_distance is None:
        total_distance = _record_max("distance")

    # Average speed as a ratio, not a stream mean - see docstring.
    avg_speed = None
    if total_distance and moving_time:
        avg_speed = total_distance / moving_time

    ascent, descent = _smoothed_ascent_descent(fit.records)

    geometry = _track_geometry(fit.records)
    if not geometry:
        # No GPS in the record stream; fall back to the device's own corners.
        geometry = {
            "start_lat": _first("start_lat"),
            "start_lon": _first("start_lon"),
            "end_lat": _first("end_lat"),
            "end_lon": _first("end_lon"),
            "bbox_north": _max("nec_lat"),
            "bbox_south": _first("swc_lat"),
            "bbox_east": _max("nec_lon"),
            "bbox_west": _first("swc_lon"),
        }

    row = {
        "garmin_activity_id": fit.garmin_activity_id,
        "start_time": start,
        "end_time": end,
        "duration_sec": elapsed,
        "moving_time_sec": moving_time,
        "start_local_epoch": (
            start + fit.utc_offset_sec if fit.utc_offset_sec is not None else None
        ),
        "utc_offset_sec": fit.utc_offset_sec,
        "sport": _first("sport"),
        "sub_sport": _first("sub_sport"),
        "total_distance_m": total_distance,
        "total_ascent_m": ascent,
        "total_descent_m": descent,
        "avg_hr": _wavg("avg_heart_rate") or _record_mean("heart_rate"),
        "max_hr": _max("max_heart_rate") or _record_max("heart_rate"),
        # Running cadence is the per-leg figure Strava reports; plain
        # avg_cadence agrees with it to a p90 of 1.8 rpm when present.
        "avg_cadence": _wavg("avg_running_cadence") or _wavg("avg_cadence"),
        "max_cadence": _max("max_cadence"),
        "avg_speed_ms": avg_speed,
        # enhanced_max_speed, not max_speed: the unenhanced field is unscaled
        # on some files and lands a p90 of 62 m/s away from Strava.
        "max_speed_ms": _max("enhanced_max_speed") or _max("max_speed"),
        "avg_power": _wavg("avg_power") or _record_mean("power"),
        "max_power": _max("max_power") or _record_max("power"),
        # The watch computes this itself - it is not, as previously assumed,
        # unavailable without a 30s rolling average.
        "normalized_power": _wavg("normalized_power"),
        "calories": _sum("total_calories"),
        "total_training_effect": _max("total_training_effect"),
        "total_anaerobic_training_effect": _max("total_anaerobic_training_effect"),
        "source_file_id": fit.source_file_id,
    }
    row.update(geometry)
    return row


# ── Public builders ────────────────────────────────────────────────────────────


def build_activities(fits: list[DecodedFit]) -> pa.Table:
    rows = []
    for fit in fits:
        row = _build_activity_row(fit)
        if row:
            rows.append(row)
    # Deduplicate by garmin_activity_id (keep last seen)
    seen: dict[str, dict] = {}
    for row in rows:
        seen[row["garmin_activity_id"]] = row
    return _to_table(list(seen.values()), schemas.garmin_activities)


def build_sessions(fits: list[DecodedFit]) -> pa.Table:
    rows = []
    seen: set[str] = set()
    for fit in fits:
        for s in fit.sessions:
            key = f"{s['garmin_activity_id']}_{s['start_time']}"
            if key not in seen:
                seen.add(key)
                rows.append(s)
    return _to_table(rows, schemas.garmin_sessions)


def build_laps(fits: list[DecodedFit]) -> pa.Table:
    rows = []
    seen: set[str] = set()
    for fit in fits:
        for lap in fit.laps:
            key = f"{lap['garmin_activity_id']}_{lap['lap_index']}"
            if key not in seen:
                seen.add(key)
                rows.append(lap)
    return _to_table(rows, schemas.garmin_laps)


def build_records_by_month(fits: list[DecodedFit]) -> dict[tuple[int, int], pa.Table]:
    """
    Group record rows into {(year, month): pa.Table} for partitioned writing.
    Deduplicates on (garmin_activity_id, timestamp).
    Sorts each partition by (garmin_activity_id, timestamp).
    """
    import datetime as dt

    buckets: dict[tuple[int, int], list[dict]] = defaultdict(list)
    seen: set[tuple[str, int]] = set()

    for fit in fits:
        for rec in fit.records:
            ts = rec.get("timestamp")
            if ts is None:
                continue
            key = (rec["garmin_activity_id"], ts)
            if key in seen:
                continue
            seen.add(key)
            d = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc)
            buckets[(d.year, d.month)].append(rec)

    result = {}
    for (year, month), rows in buckets.items():
        rows.sort(key=lambda r: (r["garmin_activity_id"], r["timestamp"]))
        result[(year, month)] = _to_table(rows, schemas.garmin_records)

    return result


# ── Write pipeline ─────────────────────────────────────────────────────────────


def write_activities(table: pa.Table) -> None:
    _atomic_write(table, ACTIVITIES_PATH)
    print(f"  activities.parquet          {len(table):>8,} rows  → {ACTIVITIES_PATH}")


def write_sessions(table: pa.Table) -> None:
    _atomic_write(table, SESSIONS_PATH)
    print(f"  sessions.parquet            {len(table):>8,} rows  → {SESSIONS_PATH}")


def write_laps(table: pa.Table) -> None:
    _atomic_write(table, LAPS_PATH)
    print(f"  laps.parquet                {len(table):>8,} rows  → {LAPS_PATH}")


def write_records(partitions: dict[tuple[int, int], pa.Table]) -> int:
    total = 0
    for (year, month), table in sorted(partitions.items()):
        dest = records_part_file(year, month)
        _atomic_write(table, dest)
        total += len(table)
        print(
            f"  records/year={year}/month={month:02d}/  {len(table):>8,} rows  → {dest}"
        )
    return total


def build_and_write(fits: list[DecodedFit]) -> dict:
    """
    Full transform + write pass for a list of DecodedFit objects.
    Returns row-count summary dict (used in run manifest).
    """
    print("\nBuilding tables…")
    act_table = build_activities(fits)
    sess_table = build_sessions(fits)
    laps_table = build_laps(fits)
    rec_parts = build_records_by_month(fits)

    print("\nWriting Parquet…")
    write_activities(act_table)
    write_sessions(sess_table)
    write_laps(laps_table)
    rec_rows = write_records(rec_parts)

    return {
        "activities": len(act_table),
        "sessions": len(sess_table),
        "laps": len(laps_table),
        "records": rec_rows,
    }
