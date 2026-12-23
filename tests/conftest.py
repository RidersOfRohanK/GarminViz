"""
Shared test infrastructure.

Two things here are load-bearing and worth reading before adding tests.

**Import order matters.** Both original lanes use flat imports resolved through
each script's own `sys.path` entry, so two lanes imported into one process fight
over `sys.modules`. We only ever import the Garmin lane (which claims
`storage`) and the unified lane (which deliberately uses `paths` instead), so
there is no collision — but adding `strava/transform.py` to a test would
reintroduce one. Load it under an explicit name via `importlib` if you need it.

**`unified/db.py` opens its connection at import time.** Line 544 is
`conn = _open()`, which calls `register_all` and raises `RuntimeError` when
neither lane has Parquet on disk. A test checkout has no `data/` directory at
all, so `paths` is redirected at a baseline fixture dataset *before* `db` is
imported. Individual tests then repoint it at their own dataset with
`use_dataset()`.
"""

from __future__ import annotations

import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Deliberate and ordered: project root for `schemas`, then each lane's own
# directory so its flat imports resolve.
for _p in (
    PROJECT_ROOT,
    PROJECT_ROOT / "garmin",
    PROJECT_ROOT / "weather",
    PROJECT_ROOT / "unified",
):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import schemas  # noqa: E402

# ── Fixture dataset ───────────────────────────────────────────────────────────
#
# Row factories return every column the schema declares, defaulting to None, so
# a test only has to name the fields it actually cares about. That keeps the
# intent of each fixture visible instead of buried in 36 columns of noise.


def _row(sch: pa.Schema, **kw) -> dict:
    row = {f.name: None for f in sch}
    unknown = set(kw) - set(row)
    if unknown:
        raise AssertionError(f"not columns of this schema: {sorted(unknown)}")
    row.update(kw)
    return row


def utc(epoch: int) -> datetime:
    return datetime.fromtimestamp(epoch, tz=timezone.utc)


def strava_activity(sid: int, start_epoch: int, **kw) -> dict:
    """A Strava activity row. `start_epoch` drives the join key."""
    defaults = dict(
        id=sid,
        athlete_id=1,
        name=f"activity {sid}",
        sport_type="Run",
        type="Run",
        device_name="Garmin Forerunner 255",
        start_date=utc(start_epoch),
        start_date_local=utc(start_epoch).replace(tzinfo=None),
        timezone="(GMT-06:00) America/Chicago",
        utc_offset=-21600.0,
        elapsed_time=3600,
        moving_time=3500,
        distance=10000.0,
        manual=False,
        trainer=False,
        private=False,
        pr_count=0,
        achievement_count=0,
    )
    defaults.update(kw)
    return _row(schemas.strava_activities, **defaults)


def strava_stream(aid: int, stream_type: str, idx: int, **kw) -> dict:
    return _row(
        schemas.strava_streams, activity_id=aid, stream_type=stream_type, idx=idx, **kw
    )


def garmin_activity(gid: str, start_epoch: int, **kw) -> dict:
    defaults = dict(
        garmin_activity_id=gid,
        start_time=start_epoch,
        end_time=start_epoch + 3600,
        duration_sec=3600,
        moving_time_sec=3500,
        sport="running",
        sub_sport="generic",
        total_distance_m=10000.0,
        source_file_id=gid,
    )
    defaults.update(kw)
    return _row(schemas.garmin_activities, **defaults)


def garmin_record(gid: str, ts: int, **kw) -> dict:
    return _row(schemas.garmin_records, garmin_activity_id=gid, timestamp=ts, **kw)


@dataclass
class Dataset:
    """A synthetic pair of lane Parquet trees, written under `root`."""

    root: Path
    strava_activities: list[dict] = field(default_factory=list)
    strava_streams: list[dict] = field(default_factory=list)
    garmin_activities: list[dict] = field(default_factory=list)
    garmin_records: list[dict] = field(default_factory=list)
    weather_hourly: list[dict] = field(default_factory=list)
    overrides_csv: str | None = None

    def write(self) -> Dataset:
        sp = self.root / "strava" / "parquet"
        gp = self.root / "garmin" / "parquet"
        (sp / "streams").mkdir(parents=True, exist_ok=True)
        gp.mkdir(parents=True, exist_ok=True)
        (self.root / "unified").mkdir(parents=True, exist_ok=True)

        _write(
            self.strava_activities, schemas.strava_activities, sp / "activities.parquet"
        )
        _write(
            self.garmin_activities, schemas.garmin_activities, gp / "activities.parquet"
        )

        if self.strava_streams:
            _write(
                self.strava_streams,
                schemas.strava_streams,
                sp / "streams" / "2024-01.parquet",
            )
        if self.garmin_records:
            # Hive layout, matching the real lane: records/year=Y/month=MM/.
            part = gp / "records" / "year=2024" / "month=01"
            part.mkdir(parents=True, exist_ok=True)
            _write(
                self.garmin_records, schemas.garmin_records, part / "part-0000.parquet"
            )

        if self.weather_hourly:
            _write(
                self.weather_hourly,
                schemas.weather_hourly,
                self.root / "weather" / "parquet" / "hourly.parquet",
            )

        if self.overrides_csv is not None:
            (self.root / "unified" / "link_overrides.csv").write_text(
                self.overrides_csv, encoding="utf-8"
            )
        return self


def _write(rows: list[dict], sch: pa.Schema, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    cols = {f.name: [r.get(f.name) for r in rows] for f in sch}
    pq.write_table(pa.table(cols, schema=sch), dest)


# ── Baseline dataset, so `unified.db` can be imported at all ─────────────────

_BASELINE_ROOT = Path(tempfile.mkdtemp(prefix="garminviz-baseline-"))
Dataset(
    root=_BASELINE_ROOT,
    strava_activities=[strava_activity(1, 1_700_000_000)],
    garmin_activities=[garmin_activity("g1", 1_700_000_000)],
).write()

paths = __import__("paths")
links = __import__("links")
sport_map = __import__("sport_map")


def _point_paths_at(root: Path) -> None:
    """
    Redirect every path the unified lane resolved at import time.

    `paths.sources_present()` reads module globals by name, so patching the
    `paths` module is enough for it. `links` and `db` used `from paths import
    ...`, which copies the values into their own namespaces, so those have to be
    patched too — the names below are exactly the ones they bound.
    """
    paths.DATA_DIR = root
    paths.STRAVA_PARQUET = root / "strava" / "parquet"
    paths.GARMIN_PARQUET = root / "garmin" / "parquet"
    paths.UNIFIED_DIR = root / "unified"
    paths.DB_PATH = root / "unified" / "unified.duckdb"
    paths.OVERRIDES_PATH = root / "unified" / "link_overrides.csv"
    paths.STRAVA_ACTIVITIES = paths.STRAVA_PARQUET / "activities.parquet"
    paths.STRAVA_STREAMS_GLOB = paths.STRAVA_PARQUET / "streams" / "*.parquet"
    paths.GARMIN_ACTIVITIES = paths.GARMIN_PARQUET / "activities.parquet"
    paths.GARMIN_SESSIONS = paths.GARMIN_PARQUET / "sessions.parquet"
    paths.GARMIN_LAPS = paths.GARMIN_PARQUET / "laps.parquet"
    paths.GARMIN_RECORDS_GLOB = paths.GARMIN_PARQUET / "records" / "**" / "*.parquet"
    paths.WEATHER_HOURLY = root / "weather" / "parquet" / "hourly.parquet"

    links.STRAVA_ACTIVITIES = paths.STRAVA_ACTIVITIES
    links.GARMIN_ACTIVITIES = paths.GARMIN_ACTIVITIES
    links.OVERRIDES_PATH = paths.OVERRIDES_PATH

    if _db is not None:
        for name in (
            "STRAVA_ACTIVITIES",
            "STRAVA_STREAMS_GLOB",
            "GARMIN_ACTIVITIES",
            "GARMIN_SESSIONS",
            "GARMIN_LAPS",
            "GARMIN_RECORDS_GLOB",
            "WEATHER_HOURLY",
            "DB_PATH",
        ):
            setattr(_db, name, getattr(paths, name))


_db = None
_point_paths_at(_BASELINE_ROOT)
db = __import__("db")  # `conn = _open()` runs here; needs the baseline above
_db = db
_point_paths_at(_BASELINE_ROOT)


# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def garmin_lane():
    """The Garmin lane's `decode` and `transform` modules."""
    import decode
    import transform

    return decode, transform


@pytest.fixture(scope="session")
def unified_lane():
    """The unified lane's modules, with paths already redirected."""
    return db, links, sport_map, paths


@pytest.fixture
def use_dataset(tmp_path, monkeypatch):
    """
    Build a dataset, point the unified lane at it, and register every view on a
    fresh in-memory connection. Returns (connection, dataset).

    Module-level patches are undone by monkeypatch, and the baseline is restored
    so later tests are unaffected.
    """
    import duckdb

    created = []

    def _make(**kwargs) -> tuple[duckdb.DuckDBPyConnection, Dataset]:
        root = tmp_path / f"ds{len(created)}"
        ds = Dataset(root=root, **kwargs).write()
        _point_paths_at(root)
        con = duckdb.connect(":memory:")
        created.append(con)
        db.register_all(con)
        return con, ds

    yield _make

    for con in created:
        con.close()
    _point_paths_at(_BASELINE_ROOT)


@pytest.fixture
def raw_dataset(tmp_path):
    """
    Build and register a dataset, but let the caller invoke `register_all` so a
    test can assert on *registration* failing.
    """
    import duckdb

    def _make(**kwargs) -> tuple[duckdb.DuckDBPyConnection, Dataset]:
        root = tmp_path / "raw"
        ds = Dataset(root=root, **kwargs).write()
        _point_paths_at(root)
        return duckdb.connect(":memory:"), ds

    yield _make
    _point_paths_at(_BASELINE_ROOT)
