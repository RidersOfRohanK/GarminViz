# decode.py
#
# Wraps the Garmin FIT SDK to produce normalised intermediate structs.
#
# Public API
# ----------
#   decode_fit(file_path)  →  DecodedFit  (dataclass with four lists of dicts)
#
# All values are returned in spec-canonical units before any Parquet conversion:
#   distance  → metres
#   altitude  → metres
#   speed     → m/s
#   lat/lon   → WGS84 decimal degrees
#   timestamp → UTC epoch seconds (int)
#   power     → watts
#   heart_rate→ bpm
#   cadence   → rpm

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from garmin_fit_sdk import Decoder, Stream

# ── Garmin epoch offset ────────────────────────────────────────────────────────
# Garmin timestamps count seconds since 1989-12-31 00:00:00 UTC.
_GARMIN_EPOCH = datetime(1989, 12, 31, tzinfo=timezone.utc).timestamp()


def _garmin_ts_to_epoch(garmin_ts) -> int | None:
    """
    Convert a Garmin FIT timestamp to a UTC epoch integer.

    The SDK can return:
      • a Python datetime (when convert_datetimes_to_dates=True)
      • an int (raw Garmin seconds since 1989-12-31)
      • None
    """
    if garmin_ts is None:
        return None
    if isinstance(garmin_ts, datetime):
        if garmin_ts.tzinfo is None:
            garmin_ts = garmin_ts.replace(tzinfo=timezone.utc)
        return int(garmin_ts.timestamp())
    # raw int
    try:
        return int(int(garmin_ts) + _GARMIN_EPOCH)
    except (TypeError, ValueError):
        return None


def _semicircles_to_degrees(val) -> float | None:
    """Convert Garmin semicircle units (int32) to WGS84 decimal degrees."""
    if val is None:
        return None
    try:
        return float(val) * (180.0 / 2**31)
    except (TypeError, ValueError):
        return None


def _safe_float(val) -> float | None:
    if val is None:
        return None
    try:
        v = float(val)
        return None if math.isnan(v) or math.isinf(v) else v
    except (TypeError, ValueError):
        return None


def _safe_int(val) -> int | None:
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _safe_str(val) -> str | None:
    return str(val) if val is not None else None


# ── Intermediate struct ────────────────────────────────────────────────────────


@dataclass
class DecodedFit:
    """All decoded messages from a single FIT file, normalised to spec units."""

    source_file_id: str

    # One entry per FIT 'session' message
    sessions: list[dict] = field(default_factory=list)

    # One entry per FIT 'lap' message
    laps: list[dict] = field(default_factory=list)

    # One entry per FIT 'record' message (time-series)
    records: list[dict] = field(default_factory=list)

    # Garmin activity ID extracted from file_id or device_info messages
    garmin_activity_id: str = ""

    # Seconds to add to a UTC timestamp to get the wall-clock time the athlete
    # saw. Derived from the FIT `activity` message as
    # `local_timestamp - timestamp`. It genuinely varies with travel (+3h, -5h
    # and -7h all appear in this archive), so it cannot be assumed constant.
    #
    # This is the only local-time source for Garmin-only activities. Without it
    # they can only be bucketed by UTC date, which is wrong for 22 of them (and
    # for 28% of all activities that have both timestamps) because a US evening
    # run falls on the next UTC day.
    utc_offset_sec: int | None = None

    # FIT file_id.type — 'activity' for real workouts. A Garmin bulk export is
    # mostly *not* activities: monitoring_b (daily steps/HR), '49' (sleep),
    # '68' (HRV), and a couple of unidentified numeric types. Only 'activity'
    # files carry session/lap/record data; see CLAUDE.md for the full census.
    file_type: str = ""

    # Any decode errors surfaced by the SDK
    errors: list[Exception] = field(default_factory=list)


# ── Internal message extractors ────────────────────────────────────────────────


def _extract_garmin_id(messages: dict, file_stem: str) -> str:
    """
    Best-effort activity ID from the FIT 'activity' or 'file_id' message.
    Falls back to the filename stem so every file always has an ID.
    """
    for mesg in messages.get("activity_mesgs", []):
        local_ts = mesg.get("local_timestamp") or mesg.get("timestamp")
        if local_ts is not None:
            ts = _garmin_ts_to_epoch(local_ts)
            if ts:
                return f"{file_stem}_{ts}"

    for mesg in messages.get("file_id_mesgs", []):
        serial = mesg.get("serial_number")
        ts_raw = mesg.get("time_created")
        if serial and ts_raw:
            ts = _garmin_ts_to_epoch(ts_raw)
            if ts:
                return f"{serial}_{ts}"

    return file_stem


def _coord(val) -> float | None:
    """
    FIT position fields are semicircles. The SDK sometimes applies the scale
    itself, so treat anything implausibly large as raw semicircles.
    """
    if val is None:
        return None
    try:
        v = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(v) or math.isinf(v):
        return None
    if abs(v) > 180.0:
        return _semicircles_to_degrees(v)
    return v


def _extract_utc_offset(messages: dict) -> int | None:
    """
    Seconds between the activity's local wall clock and UTC.

    The FIT `activity` message carries both `timestamp` (UTC) and
    `local_timestamp` (the same instant as local wall-clock time), so their
    difference is the offset in effect when the activity was recorded.
    """
    for mesg in messages.get("activity_mesgs", []):
        local = _garmin_ts_to_epoch(mesg.get("local_timestamp"))
        utc = _garmin_ts_to_epoch(mesg.get("timestamp"))
        if local is None or utc is None:
            continue
        offset = local - utc
        # Real offsets run -12h..+14h. Anything outside that is a decode
        # artifact, not a timezone.
        if -12 * 3600 <= offset <= 14 * 3600:
            return int(offset)
    return None


def _extract_sessions(messages: dict, aid: str, source_file_id: str) -> list[dict]:
    rows = []
    for mesg in messages.get("session_mesgs", []):
        start = _garmin_ts_to_epoch(mesg.get("start_time"))
        total_elapsed = _safe_int(mesg.get("total_elapsed_time"))
        end = (start + total_elapsed) if (start and total_elapsed) else None

        rows.append(
            {
                "garmin_activity_id": aid,
                "start_time": start,
                "end_time": end,
                "sport": _safe_str(mesg.get("sport")),
                "sub_sport": _safe_str(mesg.get("sub_sport")),
                "sport_profile_name": _safe_str(mesg.get("sport_profile_name")),
                "trigger": _safe_str(mesg.get("trigger")),
                "device_id": _safe_str(mesg.get("device_index")),
                "total_elapsed_time": total_elapsed,
                "total_timer_time": _safe_int(mesg.get("total_timer_time")),
                "total_distance_m": _safe_float(mesg.get("total_distance")),
                "total_calories": _safe_int(mesg.get("total_calories")),
                "avg_heart_rate": _safe_float(mesg.get("avg_heart_rate")),
                "max_heart_rate": _safe_float(mesg.get("max_heart_rate")),
                "avg_cadence": _safe_float(mesg.get("avg_cadence")),
                "max_cadence": _safe_float(mesg.get("max_cadence")),
                "avg_running_cadence": _safe_float(mesg.get("avg_running_cadence")),
                "avg_speed": _safe_float(mesg.get("enhanced_avg_speed"))
                or _safe_float(mesg.get("avg_speed")),
                "max_speed": _safe_float(mesg.get("max_speed")),
                "enhanced_max_speed": _safe_float(mesg.get("enhanced_max_speed")),
                "total_ascent": _safe_float(mesg.get("total_ascent")),
                "total_descent": _safe_float(mesg.get("total_descent")),
                "avg_power": _safe_float(mesg.get("avg_power")),
                "max_power": _safe_float(mesg.get("max_power")),
                "normalized_power": _safe_float(mesg.get("normalized_power")),
                "total_training_effect": _safe_float(mesg.get("total_training_effect")),
                "total_anaerobic_training_effect": _safe_float(
                    mesg.get("total_anaerobic_training_effect")
                ),
                "start_lat": _coord(mesg.get("start_position_lat")),
                "start_lon": _coord(mesg.get("start_position_long")),
                "end_lat": _coord(mesg.get("end_position_lat")),
                "end_lon": _coord(mesg.get("end_position_long")),
                "avg_vertical_oscillation": _safe_float(
                    mesg.get("avg_vertical_oscillation")
                ),
                "avg_stance_time": _safe_float(mesg.get("avg_stance_time")),
                "avg_vertical_ratio": _safe_float(mesg.get("avg_vertical_ratio")),
                "avg_step_length": _safe_float(mesg.get("avg_step_length")),
                "total_strides": _safe_int(mesg.get("total_strides")),
                "nec_lat": _coord(mesg.get("nec_lat")),
                "nec_lon": _coord(mesg.get("nec_long")),
                "swc_lat": _coord(mesg.get("swc_lat")),
                "swc_lon": _coord(mesg.get("swc_long")),
                "source_file_id": source_file_id,
            }
        )
    return rows


def _extract_laps(messages: dict, aid: str, source_file_id: str) -> list[dict]:
    rows = []
    for idx, mesg in enumerate(messages.get("lap_mesgs", [])):
        start = _garmin_ts_to_epoch(mesg.get("start_time"))
        duration = _safe_int(mesg.get("total_elapsed_time"))
        end = (start + duration) if (start and duration) else None

        rows.append(
            {
                "garmin_activity_id": aid,
                "lap_index": idx,
                "start_time": start,
                "end_time": end,
                "lap_distance_m": _safe_float(mesg.get("total_distance")),
                "lap_duration_sec": duration,
                "avg_hr": _safe_float(mesg.get("avg_heart_rate")),
                "max_hr": _safe_float(mesg.get("max_heart_rate")),
                "avg_power": _safe_float(mesg.get("avg_power")),
                "source_file_id": source_file_id,
            }
        )
    return rows


def _extract_records(messages: dict, aid: str, source_file_id: str) -> list[dict]:
    rows = []
    for mesg in messages.get("record_mesgs", []):
        ts = _garmin_ts_to_epoch(mesg.get("timestamp"))
        if ts is None:
            continue  # records without a timestamp are unusable

        # Coordinates: SDK returns degrees when scale/offset applied, but may
        # still return semicircles for some devices — handle both.
        raw_lat = mesg.get("position_lat")
        raw_lon = mesg.get("position_long")

        if isinstance(raw_lat, (int,)) and abs(raw_lat) > 90_000:
            lat = _semicircles_to_degrees(raw_lat)
            lon = _semicircles_to_degrees(raw_lon)
        else:
            lat = _safe_float(raw_lat)
            lon = _safe_float(raw_lon)

        rows.append(
            {
                "garmin_activity_id": aid,
                "timestamp": ts,
                "lat": lat,
                "lon": lon,
                "altitude": _safe_float(mesg.get("altitude")),
                "heart_rate": _safe_int(mesg.get("heart_rate")),
                "cadence": _safe_int(mesg.get("cadence")),
                "power": _safe_int(mesg.get("power")),
                "speed": _safe_float(mesg.get("speed")),
                "distance": _safe_float(mesg.get("distance")),
                "source_file_id": source_file_id,
            }
        )
    return rows


# ── Public decode function ─────────────────────────────────────────────────────


def decode_fit(file_path: Path) -> DecodedFit:
    """
    Decode a single FIT file using the Garmin FIT SDK.

    Returns a DecodedFit with normalised sessions, laps, and records.
    Raises RuntimeError if the file is not a valid FIT file.
    Logs SDK errors into DecodedFit.errors without re-raising (caller decides).
    """
    file_path = Path(file_path)
    source_file_id = file_path.stem

    stream = Stream.from_file(str(file_path))
    decoder = Decoder(stream)

    if not decoder.is_fit():
        raise RuntimeError(f"Not a valid FIT file: {file_path}")

    messages, errors = decoder.read(
        apply_scale_and_offset=True,
        convert_datetimes_to_dates=True,  # get Python datetimes
        convert_types_to_strings=True,  # sport='running' not sport=1
        enable_crc_check=True,
        expand_sub_fields=True,
        expand_components=True,
        merge_heart_rates=True,  # splice HR from hr_mesgs → records
    )

    aid = _extract_garmin_id(messages, source_file_id)

    file_id_mesgs = messages.get("file_id_mesgs") or [{}]
    file_type = _safe_str(file_id_mesgs[0].get("type")) or ""

    return DecodedFit(
        source_file_id=source_file_id,
        garmin_activity_id=aid,
        file_type=file_type,
        utc_offset_sec=_extract_utc_offset(messages),
        sessions=_extract_sessions(messages, aid, source_file_id),
        laps=_extract_laps(messages, aid, source_file_id),
        records=_extract_records(messages, aid, source_file_id),
        errors=errors,
    )
