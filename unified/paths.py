# paths.py
#
# Paths for the unified layer.
#
# Named `paths`, not `storage`, deliberately: both other lanes have a
# `storage.py`, and the flat-import convention means whichever lane is
# imported first wins `sys.modules['storage']`. That collision silently
# broke the unified CSV export when strava/main.py imported both.
#
# This lane owns no raw data and writes no Parquet. It reads the two existing
# lanes' Parquet outputs and exposes views over them, so the only file it owns
# is the hand-edited override list:
#
#   data/unified/link_overrides.csv   cross-source linking exceptions
#   data/unified/unified.duckdb       view container (rebuildable, disposable)

from __future__ import annotations

import sys
from pathlib import Path

# ── Console encoding ───────────────────────────────────────────────────────────
# Same reason as the other two lanes: Windows consoles default to cp1252 and
# cannot encode the box-drawing and status characters (─ ✓ ⚠) these scripts
# print, so every entry point would die on its first print(). Every entry point
# in this package imports this module, directly or via db.py.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


# ── Directory tree ─────────────────────────────────────────────────────────────
# File-relative so scripts work regardless of the current working directory.

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DATA_DIR = PROJECT_ROOT / "data"

STRAVA_PARQUET = DATA_DIR / "strava" / "parquet"
GARMIN_PARQUET = DATA_DIR / "garmin" / "parquet"

UNIFIED_DIR = DATA_DIR / "unified"
UNIFIED_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = UNIFIED_DIR / "unified.duckdb"
OVERRIDES_PATH = UNIFIED_DIR / "link_overrides.csv"

# ── Source Parquet paths ───────────────────────────────────────────────────────

STRAVA_ACTIVITIES = STRAVA_PARQUET / "activities.parquet"
STRAVA_STREAMS_GLOB = STRAVA_PARQUET / "streams" / "*.parquet"

GARMIN_ACTIVITIES = GARMIN_PARQUET / "activities.parquet"
GARMIN_SESSIONS = GARMIN_PARQUET / "sessions.parquet"
GARMIN_LAPS = GARMIN_PARQUET / "laps.parquet"
GARMIN_RECORDS_GLOB = GARMIN_PARQUET / "records" / "**" / "*.parquet"

# Optional. Written by weather/fetch.py; the weather views appear only when it
# exists, so nothing here requires the weather lane to have run.
WEATHER_HOURLY = DATA_DIR / "weather" / "parquet" / "hourly.parquet"


def as_sql(path: Path) -> str:
    """Render a path for embedding in DuckDB SQL (forward slashes)."""
    return str(path).replace("\\", "/")


def sources_present() -> dict[str, bool]:
    """Which upstream Parquet outputs exist. Both lanes are optional."""
    return {
        "strava_activities": STRAVA_ACTIVITIES.exists(),
        "strava_streams": any(STRAVA_PARQUET.glob("streams/*.parquet")),
        "garmin_activities": GARMIN_ACTIVITIES.exists(),
        "garmin_records": any(GARMIN_PARQUET.glob("records/**/*.parquet")),
    }
