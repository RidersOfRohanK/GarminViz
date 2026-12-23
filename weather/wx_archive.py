# wx_archive.py
#
# Paths, the location grid, and the raw weather archive with its invariants.
#
# Named `wx_archive`, not `storage`: the other lanes' flat imports mean two
# modules with one name fight over sys.modules (see CLAUDE.md, "Module naming
# gotcha"). Every module in this lane carries a name no other lane uses.
#
# Layout:
#   data/weather/raw/open_meteo/<cell_lat>_<cell_lon>/<YYYY-MM-DD>.json   write-once
#   data/weather/parquet/hourly.parquet                                   rebuilt
#
# A raw file is one UTC day of hourly weather for one grid cell, exactly as the
# API returned it, plus the request that produced it. Nothing in the raw archive
# refers to an activity, so it never goes stale when activities change.

from __future__ import annotations

import json
import math
import sys
from datetime import date
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from schemas.weather_schemas import GRID_DEG  # noqa: E402

# ── Console encoding ───────────────────────────────────────────────────────────
# Same as every other lane: Windows consoles default to cp1252 and cannot encode
# the status characters these scripts print.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

# ── Directory tree ─────────────────────────────────────────────────────────────

WEATHER_DIR = PROJECT_ROOT / "data" / "weather"
RAW_DIR = WEATHER_DIR / "raw" / "open_meteo"
PARQUET_DIR = WEATHER_DIR / "parquet"
HOURLY_PARQUET = PARQUET_DIR / "hourly.parquet"


# ── Grid ───────────────────────────────────────────────────────────────────────


def cell_index(degrees: float) -> int:
    """Grid index for one coordinate. floor(x + 0.5), matching the SQL side."""
    return math.floor(degrees / GRID_DEG + 0.5)


def cell_centre(index: int) -> float:
    """Centre of a cell in degrees, rounded to strip float noise (0.05*3 etc.)."""
    return round(index * GRID_DEG, 6)


# ── Raw archive ────────────────────────────────────────────────────────────────


def raw_path(cell_lat: int, cell_lon: int, day: date) -> Path:
    return RAW_DIR / f"{cell_lat}_{cell_lon}" / f"{day.isoformat()}.json"


def archived_cell_days() -> set[tuple[int, int, date]]:
    """Every (cell_lat, cell_lon, day) already on disk."""
    out = set()
    for p in RAW_DIR.glob("*_*/*.json"):
        lat, lon = p.parent.name.split("_")
        out.add((int(lat), int(lon), date.fromisoformat(p.stem)))
    return out


def write_raw(cell_lat: int, cell_lon: int, day: date, data: Any) -> Path:
    """
    Write-once, like the Strava archive: raises FileExistsError if the file
    exists. A raw response is never modified after it lands.

    Only complete days should reach this — see `open_meteo.is_complete`. A day
    archived while the reanalysis still had gaps would be frozen with them.
    """
    path = raw_path(cell_lat, cell_lon, day)
    if path.exists():
        raise FileExistsError(f"Raw file already exists (immutable): {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def iter_raw() -> list[Path]:
    return sorted(RAW_DIR.glob("*_*/*.json"))
