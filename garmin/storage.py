# storage.py
#
# Raw FIT files are immutable inputs:
#   data/garmin/raw/fit/*.fit
#
# Derived Parquet outputs are overwrite-safe:
#   data/garmin/parquet/activities.parquet
#   data/garmin/parquet/sessions.parquet
#   data/garmin/parquet/laps.parquet
#   data/garmin/parquet/records/year=YYYY/month=MM/part-*.parquet
#   data/garmin/parquet/_metadata/run_manifest.json

from __future__ import annotations

from pathlib import Path

# ── Directory tree ─────────────────────────────────────────────────────────────
# File-relative so scripts work regardless of the current working directory.

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DATA_DIR   = PROJECT_ROOT / "data"
GARMIN_DIR = DATA_DIR / "garmin"

RAW_DIR  = GARMIN_DIR / "raw" / "fit"       # *.fit input files (read-only in practice)
PARQ_DIR = GARMIN_DIR / "parquet"           # derived outputs
META_DIR = PARQ_DIR / "_metadata"
RECORDS_DIR = PARQ_DIR / "records"          # partitioned: year=YYYY/month=MM/

for _d in (RAW_DIR, PARQ_DIR, META_DIR, RECORDS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

# Fixed output paths for the non-partitioned tables
ACTIVITIES_PATH = PARQ_DIR / "activities.parquet"
SESSIONS_PATH   = PARQ_DIR / "sessions.parquet"
LAPS_PATH       = PARQ_DIR / "laps.parquet"
MANIFEST_PATH   = META_DIR / "run_manifest.json"


# ── FIT file discovery ─────────────────────────────────────────────────────────

def iter_fit_files() -> list[Path]:
    """Return all *.fit files in the raw input directory, sorted by name."""
    return sorted(RAW_DIR.glob("*.fit"))


def fit_file_id(path: Path) -> str:
    """Derive a stable source_file_id from the FIT filename (stem)."""
    return path.stem


# ── Records partition helpers ──────────────────────────────────────────────────

def records_partition_path(year: int, month: int) -> Path:
    """
    Return the directory for a specific year/month partition.
    Creates the directory if it does not exist.
    """
    p = RECORDS_DIR / f"year={year}" / f"month={month:02d}"
    p.mkdir(parents=True, exist_ok=True)
    return p


def records_part_file(year: int, month: int, part: int = 0) -> Path:
    """Full path for a single Parquet part-file within a partition."""
    return records_partition_path(year, month) / f"part-{part:04d}.parquet"
