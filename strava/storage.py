# Raw JSON archive.
#
# Athlete profile — one mutable file, always overwritten on refresh:
#   data/strava/raw/athletes/athlete.json
#
# Activities and streams — write-once, never modified:
#   data/strava/raw/activities/detail_<id>_<iso_ts>.json
#   data/strava/raw/streams/<activity_id>_<iso_ts>.json
#
# No-stream sentinels — written when an activity is confirmed to have no
# stream data, preventing repeated fetch attempts:
#   data/strava/raw/streams/nostream_<activity_id>.json

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ── Console encoding ───────────────────────────────────────────
# Windows consoles default to cp1252, which cannot encode the box-drawing and
# status characters (─ ✓ ⚠) these scripts print — every entry point would die
# with UnicodeEncodeError on its first print(), before doing any work.
# Every entry point in this package imports this module, so fixing it here
# covers all of them. errors="replace" so an exotic console degrades instead
# of crashing.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


# ── Paths ─────────────────────────────────────────────────────
# File-relative so scripts work regardless of the current working directory.

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DATA_DIR = PROJECT_ROOT / "data" / "strava"
RAW_DIR = DATA_DIR / "raw"

RAW_ATHLETES = RAW_DIR / "athletes"
RAW_ACTIVITIES = RAW_DIR / "activities"
RAW_STREAMS = RAW_DIR / "streams"

PARQUET_DIR = DATA_DIR / "parquet"

ATHLETE_FILE = RAW_ATHLETES / "athlete.json"

for _d in (RAW_ATHLETES, RAW_ACTIVITIES, RAW_STREAMS, PARQUET_DIR):
    _d.mkdir(parents=True, exist_ok=True)


# ── Internal helpers ──────────────────────────────────────────


def _now_ts() -> str:
    """ISO-8601 UTC timestamp safe for filenames."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _write_immutable(path: Path, data: Any) -> Path:
    """Write-once: raises FileExistsError if the file already exists."""
    if path.exists():
        raise FileExistsError(f"Raw file already exists (immutable): {path}")
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  saved → {path}")
    return path


def _write_overwrite(path: Path, data: Any) -> Path:
    """Always write, replacing any existing content."""
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"  saved → {path}")
    return path


# ── Athlete (single mutable file) ─────────────────────────────


def save_athlete(athlete: dict) -> Path:
    """Save (or overwrite) the single athlete profile JSON."""
    return _write_overwrite(ATHLETE_FILE, athlete)


def get_athlete() -> dict | None:
    """Return the cached athlete profile, or None if it has never been fetched."""
    if not ATHLETE_FILE.exists():
        return None
    return _load_json(ATHLETE_FILE)


# ── Activities (write-once / immutable) ───────────────────────


def save_activity_detail(activity: dict) -> Path:
    """Save a /activities/{id} detailed response. Raises if already on disk."""
    ts = _now_ts()
    aid = activity["id"]
    return _write_immutable(RAW_ACTIVITIES / f"detail_{aid}_{ts}.json", activity)


def save_streams(activity_id: int, streams: dict) -> Path:
    """Save a /activities/{id}/streams response. Raises error if already on disk."""
    ts = _now_ts()
    return _write_immutable(RAW_STREAMS / f"{activity_id}_{ts}.json", streams)


# ── Stream eligibility ────────────────────────────────────────


def can_have_streams(activity: dict) -> bool:
    """
    Return True if an activity is likely to have stream data worth fetching.

    Works on both summary (list endpoint) and detailed activity dicts.
    An activity qualifies if it has any of:
      - GPS coordinates (start_latlng populated)
      - A heart-rate monitor paired   (has_heartrate flag or average_heartrate)
      - A power meter                 (device_watts or average_watts)

    Manual activities logged without a device, and indoor activities with
    no sensors, will have none of these and are skipped.
    """
    if activity.get("start_latlng"):
        return True
    if activity.get("has_heartrate"):
        return True
    if activity.get("average_heartrate"):
        return True
    if activity.get("device_watts") or activity.get("average_watts"):
        return True
    return False


def mark_no_streams(activity_id: int) -> None:
    """
    Write a sentinel file so this activity is never re-queued for stream fetch.
    Safe to call repeatedly — skips the write if the sentinel already exists.
    """
    path = RAW_STREAMS / f"nostream_{activity_id}.json"
    if not path.exists():
        path.write_text(
            json.dumps({"activity_id": activity_id, "skipped": True}),
            encoding="utf-8",
        )


# ── Readers ───────────────────────────────────────────────────


def _load_json(path: Path) -> Any | None:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        print(f"  ⚠  skipping empty file: {path.name}")
        return None
    return json.loads(text)


def iter_activity_details() -> list[dict]:
    files = sorted(RAW_ACTIVITIES.glob("detail_*.json"))
    return [r for f in files if (r := _load_json(f)) is not None]


def iter_streams():
    # Only yield real stream files, not nostream sentinels
    for path in sorted(RAW_STREAMS.glob("*.json")):
        if path.name.startswith("nostream_"):
            continue
        data = _load_json(path)
        if data is None:
            continue
        activity_id = int(path.name.split("_")[0])
        yield activity_id, data


def archived_detail_ids() -> set[int]:
    """IDs of activities whose detail JSON is already on disk."""
    ids = set()
    for path in RAW_ACTIVITIES.glob("detail_*.json"):
        try:
            ids.add(int(path.name.split("_")[1]))
        except (IndexError, ValueError):
            pass
    return ids


def archived_stream_ids() -> set[int]:
    """
    IDs of activities already resolved for streams — either a stream file
    exists on disk, or a no-stream sentinel was written to skip it permanently.
    """
    ids = set()
    for path in RAW_STREAMS.glob("*.json"):
        try:
            stem = path.stem
            if stem.startswith("nostream_"):
                ids.add(int(stem[len("nostream_") :]))
            else:
                # Regular stream file: <activity_id>_<timestamp>
                ids.add(int(stem.split("_")[0]))
        except (IndexError, ValueError):
            pass
    return ids


def purge_zero_byte_files() -> int:
    """Delete any zero-byte raw JSON files and return the count removed."""
    removed = []
    print("Checking for corrupt files...")
    for d in (RAW_ATHLETES, RAW_ACTIVITIES, RAW_STREAMS):
        for path in d.glob("*.json"):
            if path.stat().st_size == 0:
                path.unlink()
                removed.append(path)
    if removed:
        print(f"  ⚠  Purged {len(removed)} zero-byte file(s):")
        for p in removed:
            print(f"     {p.name}")
    return len(removed)
