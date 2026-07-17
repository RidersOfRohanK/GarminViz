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

def _build_activity_row(fit: DecodedFit) -> dict | None:
    """
    Derive a single activities row from sessions + records.
    Returns None if there is no session data at all.
    """
    if not fit.sessions:
        return None

    # Aggregate across all session messages for this file
    start_times = [s["start_time"] for s in fit.sessions if s["start_time"]]
    end_times   = [s["end_time"]   for s in fit.sessions if s["end_time"]]

    if not start_times:
        return None

    start = min(start_times)
    end   = max(end_times) if end_times else None

    # Prefer session-level totals; fall back to summing across sessions
    def _sum_field(field: str) -> float | None:
        vals = [s[field] for s in fit.sessions if s.get(field) is not None]
        return sum(vals) if vals else None

    def _wavg_field(val_field: str, weight_field: str) -> float | None:
        pairs = [
            (s[val_field], s[weight_field])
            for s in fit.sessions
            if s.get(val_field) is not None and s.get(weight_field)
        ]
        if not pairs:
            return None
        total_w = sum(w for _, w in pairs)
        return sum(v * w for v, w in pairs) / total_w if total_w else None

    # Sport from first session
    sport = fit.sessions[0].get("sport") if fit.sessions else None

    # HR / power aggregated from records for accuracy
    hr_vals    = [r["heart_rate"] for r in fit.records if r.get("heart_rate") is not None]
    power_vals = [r["power"]      for r in fit.records if r.get("power")      is not None]

    avg_hr    = sum(hr_vals)    / len(hr_vals)    if hr_vals    else None
    max_hr    = max(hr_vals)                      if hr_vals    else None
    avg_power = sum(power_vals) / len(power_vals) if power_vals else None

    # Ascent: sum positive altitude deltas from records
    altitudes = [r["altitude"] for r in fit.records if r.get("altitude") is not None]
    total_ascent = None
    if len(altitudes) > 1:
        total_ascent = sum(
            max(0.0, altitudes[i] - altitudes[i - 1])
            for i in range(1, len(altitudes))
        )

    # Calories: first session that has it
    calories = next(
        (s.get("calories") for s in fit.sessions if s.get("calories") is not None),
        None,
    )

    total_distance = _sum_field("total_distance_m") if "total_distance_m" in (fit.sessions[0] if fit.sessions else {}) else None
    # sessions rows don't have total_distance_m yet — derive from the last records row
    if total_distance is None and fit.records:
        distances = [r["distance"] for r in fit.records if r.get("distance") is not None]
        total_distance = max(distances) if distances else None

    return {
        "garmin_activity_id": fit.garmin_activity_id,
        "start_time":         start,
        "end_time":           end,
        "duration_sec":       (end - start) if end else None,
        "sport":              sport,
        "total_distance_m":   total_distance,
        "total_ascent_m":     total_ascent,
        "avg_hr":             avg_hr,
        "max_hr":             max_hr,
        "avg_power":          avg_power,
        "normalized_power":   None,   # requires 30s rolling avg — not computed here
        "calories":           calories,
        "source_file_id":     fit.source_file_id,
    }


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
        print(f"  records/year={year}/month={month:02d}/  {len(table):>8,} rows  → {dest}")
    return total


def build_and_write(fits: list[DecodedFit]) -> dict:
    """
    Full transform + write pass for a list of DecodedFit objects.
    Returns row-count summary dict (used in run manifest).
    """
    print("\nBuilding tables…")
    act_table  = build_activities(fits)
    sess_table = build_sessions(fits)
    laps_table = build_laps(fits)
    rec_parts  = build_records_by_month(fits)

    print("\nWriting Parquet…")
    write_activities(act_table)
    write_sessions(sess_table)
    write_laps(laps_table)
    rec_rows = write_records(rec_parts)

    return {
        "activities": len(act_table),
        "sessions":   len(sess_table),
        "laps":       len(laps_table),
        "records":    rec_rows,
    }
