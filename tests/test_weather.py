"""
Tests for the weather lane and the unified weather views.

Weather is keyed by (grid cell, UTC hour), never by activity, so the risky
parts are all in the matching: the grid index has to agree between Python (which
names the raw files) and SQL (which joins activities to them), days have to be
computed in UTC whatever the session timezone, and interpolation has to treat
wind direction and precipitation differently from temperature.

No test makes a network call. The Open-Meteo client is driven by a fake session.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

import duckdb
import pyarrow.parquet as pq
import pytest
from conftest import _row, db, garmin_activity, schemas

import fetch
import open_meteo
import wx_archive
import wx_transform

# 2024-03-10 12:00:00 UTC
NOON = 1_710_072_000
DAY = date(2024, 3, 10)
LAT, LON = 41.88, -87.63  # cell (838, -1753)
CELL = (wx_archive.cell_index(LAT), wx_archive.cell_index(LON))


def outdoor_run(gid: str, start: int, **kw) -> dict:
    defaults = dict(start_lat=LAT, start_lon=LON)
    defaults.update(kw)
    return garmin_activity(gid, start, **defaults)


def wx_hour(hour: datetime, cell=CELL, **kw) -> dict:
    defaults = dict(
        cell_lat=cell[0],
        cell_lon=cell[1],
        time_utc=hour,
        temperature_c=10.0,
        relative_humidity_pct=50.0,
        wind_speed_ms=3.0,
        wind_direction_deg=180.0,
    )
    defaults.update(kw)
    return _row(schemas.weather_hourly, **defaults)


def payload(day: date, temp: float = 10.0, **overrides) -> dict:
    """A complete Open-Meteo response for one UTC day."""
    hourly = {"time": [f"{day.isoformat()}T{h:02d}:00" for h in range(24)]}
    for var in open_meteo.HOURLY_VARIABLES:
        hourly[var] = [temp if var == "temperature_2m" else 1.0] * 24
    hourly["weather_code"] = [3] * 24
    hourly.update(overrides)
    return {"latitude": 41.9, "longitude": -87.6, "elevation": 180.0, "hourly": hourly}


class FakeSession:
    """Stands in for requests: returns canned JSON per requested day."""

    def __init__(self, responses: dict[str, dict] | None = None, status: int = 200):
        self.responses = responses or {}
        self.status = status
        self.calls: list[dict] = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        body = self.responses.get(params["start_date"]) or payload(
            date.fromisoformat(params["start_date"])
        )
        status = self.status

        class R:
            status_code = status

            def raise_for_status(self):
                if status >= 400:
                    raise RuntimeError(f"HTTP {status}")

            def json(self):
                return body

        return R()


@pytest.fixture
def wx_dirs(tmp_path, monkeypatch):
    """Point the weather lane's archive and Parquet at a temp directory."""
    monkeypatch.setattr(wx_archive, "RAW_DIR", tmp_path / "raw" / "open_meteo")
    monkeypatch.setattr(wx_archive, "HOURLY_PARQUET", tmp_path / "hourly.parquet")
    monkeypatch.setattr(fetch, "SLEEP_SEC", 0)
    return tmp_path


# ── The grid ──────────────────────────────────────────────────────────────────


class TestGrid:
    @pytest.mark.parametrize(
        "x", [0.0, 0.025, -0.025, 0.075, -0.075, 41.875, -87.625, 89.99, -179.975]
    )
    def test_python_and_sql_agree(self, x):
        """Including exact halves, where round() and floor(x+.5) would differ."""
        (sql,) = duckdb.execute(
            f"SELECT {db._cell('x')} FROM (SELECT ?::DOUBLE AS x)", [x]
        ).fetchone()
        assert sql == wx_archive.cell_index(x)

    def test_centre_is_within_half_a_cell(self):
        for x in (41.88, -87.63, 0.01, -0.01):
            centre = wx_archive.cell_centre(wx_archive.cell_index(x))
            assert abs(centre - x) <= schemas.weather_grid_deg / 2 + 1e-9

    def test_centre_has_no_float_noise(self):
        assert wx_archive.cell_centre(3) == 0.15


# ── weather_needed ────────────────────────────────────────────────────────────


class TestWeatherNeeded:
    def needed(self, con):
        return con.execute(
            "SELECT cell_lat, cell_lon, day FROM weather_needed ORDER BY day"
        ).fetchall()

    def test_one_day_for_a_midday_run(self, use_dataset):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        assert self.needed(con) == [(*CELL, DAY)]

    def test_crossing_utc_midnight_needs_both_days(self, use_dataset):
        late = NOON + 11 * 3600 + 30 * 60  # 23:30 UTC
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", late)])
        assert self.needed(con) == [(*CELL, DAY), (*CELL, DAY + timedelta(days=1))]

    def test_ending_just_before_midnight_still_fetches_the_next_hour(self, use_dataset):
        # 22:30 + 1 h ends 23:30; the hour after that is on the next day.
        start = NOON + 10 * 3600 + 30 * 60
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", start)])
        assert [d for *_, d in self.needed(con)] == [DAY, DAY + timedelta(days=1)]

    def test_days_are_utc_whatever_the_session_timezone(self, use_dataset):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        con.execute("SET TimeZone = 'Pacific/Kiritimati'")  # UTC+14
        assert self.needed(con) == [(*CELL, DAY)]

    def test_shared_cell_and_day_is_fetched_once(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[
                outdoor_run("g1", NOON),
                outdoor_run("g2", NOON + 7200, start_lat=LAT + 0.01),
            ]
        )
        assert self.needed(con) == [(*CELL, DAY)]

    @pytest.mark.parametrize(
        "kw",
        [
            dict(start_lat=None, start_lon=None),
            dict(sub_sport="treadmill"),
            dict(sport="training", sub_sport="strength_training"),
        ],
        ids=["no-coordinates", "treadmill", "lifting"],
    )
    def test_indoor_and_unlocated_activities_are_excluded(self, use_dataset, kw):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON, **kw)])
        assert self.needed(con) == []


# ── activity_weather ──────────────────────────────────────────────────────────


def hour(h: int, d: date = DAY) -> datetime:
    return datetime(d.year, d.month, d.day, h)


class TestActivityWeather:
    def weather(self, con, col: str):
        return con.execute(f"SELECT {col} FROM activity_weather").fetchall()

    def test_absent_until_the_weather_lane_has_run(self, use_dataset):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        assert "weather_needed" in tables
        assert "activity_weather" not in tables

    def test_temperature_is_interpolated_at_the_midpoint(self, use_dataset):
        # 12:00 + 60 min → midpoint 12:30, halfway between 10 °C and 20 °C.
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            weather_hourly=[
                wx_hour(hour(12), temperature_c=10.0),
                wx_hour(hour(13), temperature_c=20.0),
            ],
        )
        assert self.weather(con, "temperature_c") == [(pytest.approx(15.0),)]

    def test_quarter_hour_interpolates_a_quarter_of_the_way(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON, duration_sec=1800)],
            weather_hourly=[
                wx_hour(hour(12), temperature_c=10.0),
                wx_hour(hour(13), temperature_c=20.0),
            ],
        )
        assert self.weather(con, "temperature_c") == [(pytest.approx(12.5),)]

    @pytest.mark.parametrize("duration, expected", [(1800, 350.0), (3600, 10.0)])
    def test_wind_direction_takes_the_nearest_hour(
        self, use_dataset, duration, expected
    ):
        """Averaging 350° and 10° would give 180°: exactly the wrong way."""
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON, duration_sec=duration)],
            weather_hourly=[
                wx_hour(hour(12), wind_direction_deg=350.0),
                wx_hour(hour(13), wind_direction_deg=10.0),
            ],
        )
        assert self.weather(con, "wind_direction_deg") == [(expected,)]

    def test_precipitation_comes_from_the_hour_containing_the_midpoint(
        self, use_dataset
    ):
        # Open-Meteo labels rain at the END of the hour it fell in, so rain at
        # 12:30 is in the 13:00 row.
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON, duration_sec=1800)],
            weather_hourly=[
                wx_hour(hour(12), precipitation_mm=0.0),
                wx_hour(hour(13), precipitation_mm=2.5),
            ],
        )
        assert self.weather(con, "precipitation_mm") == [(2.5,)]

    def test_missing_later_hour_falls_back_to_the_earlier(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            weather_hourly=[wx_hour(hour(12), temperature_c=10.0)],
        )
        assert self.weather(con, "temperature_c") == [(pytest.approx(10.0),)]

    def test_another_cells_weather_does_not_match(self, use_dataset):
        far = (CELL[0] + 1, CELL[1])
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            weather_hourly=[wx_hour(hour(12), cell=far), wx_hour(hour(13), cell=far)],
        )
        assert self.weather(con, "activity_uid") == []

    def test_one_row_per_activity(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON), outdoor_run("g2", NOON + 3600)],
            weather_hourly=[wx_hour(hour(h)) for h in range(11, 16)],
        )
        assert sorted(self.weather(con, "activity_uid")) == [
            (NOON,),
            (NOON + 3600,),
        ]


# ── The Open-Meteo client ─────────────────────────────────────────────────────


class TestOpenMeteo:
    def test_complete_day(self):
        assert open_meteo.is_complete(payload(DAY))

    def test_a_null_required_hour_is_incomplete(self):
        temps = [10.0] * 23 + [None]
        assert not open_meteo.is_complete(payload(DAY, temperature_2m=temps))

    def test_a_short_day_is_incomplete(self):
        p = payload(DAY)
        p["hourly"] = {k: v[:23] for k, v in p["hourly"].items()}
        assert not open_meteo.is_complete(p)

    def test_nulls_in_optional_variables_are_tolerated(self):
        """Requiring every variable would retry such a day forever."""
        assert open_meteo.is_complete(payload(DAY, wind_gusts_10m=[None] * 24))

    def test_rate_limit_raises(self):
        with pytest.raises(open_meteo.RateLimitedError):
            open_meteo.fetch_day(LAT, LON, DAY, session=FakeSession(status=429))

    def test_requests_ask_for_utc_and_si_units(self):
        params = open_meteo.request_params(LAT, LON, DAY)
        assert params["timezone"] == "GMT"
        assert params["wind_speed_unit"] == "ms"
        assert params["start_date"] == params["end_date"] == "2024-03-10"


# ── The raw archive ───────────────────────────────────────────────────────────


class TestArchive:
    def test_raw_files_are_write_once(self, wx_dirs):
        wx_archive.write_raw(*CELL, DAY, {"x": 1})
        with pytest.raises(FileExistsError):
            wx_archive.write_raw(*CELL, DAY, {"x": 2})

    def test_archived_cell_days_round_trips_negative_cells(self, wx_dirs):
        wx_archive.write_raw(-5, -1753, DAY, {})
        assert wx_archive.archived_cell_days() == {(-5, -1753, DAY)}


# ── Fetch, end to end ─────────────────────────────────────────────────────────


class TestFetchRun:
    def test_fetches_archives_and_feeds_the_view(self, use_dataset, wx_dirs):
        con, ds = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        session = FakeSession({DAY.isoformat(): payload(DAY, temp=18.0)})

        stats = fetch.run(con, session=session)
        assert stats == {
            "pending": 1,
            "fetched": 1,
            "incomplete": 0,
            "rate_limited": False,
        }
        assert fetch.pending(con) == []

        # The request carried the cell centre, never the activity's coordinates.
        sent = session.calls[0]
        assert (float(sent["latitude"]), float(sent["longitude"])) == (
            wx_archive.cell_centre(CELL[0]),
            wx_archive.cell_centre(CELL[1]),
        )
        assert float(sent["latitude"]) != LAT

        # Rebuild into the path the unified lane reads, then re-register.
        wx_archive.HOURLY_PARQUET = ds.root / "weather" / "parquet" / "hourly.parquet"
        assert wx_transform.rebuild() == 24
        assert pq.read_schema(wx_archive.HOURLY_PARQUET).equals(schemas.weather_hourly)
        db.register_all(con)
        assert con.execute("SELECT temperature_c FROM activity_weather").fetchall() == [
            (pytest.approx(18.0),)
        ]

    def test_incomplete_days_are_not_archived(self, use_dataset, wx_dirs):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        gap = payload(DAY, temperature_2m=[None] * 24)
        stats = fetch.run(con, session=FakeSession({DAY.isoformat(): gap}))
        assert (stats["fetched"], stats["incomplete"]) == (0, 1)
        assert wx_archive.archived_cell_days() == set()
        assert len(fetch.pending(con)) == 1  # retried next run

    def test_rate_limit_stops_the_run_cleanly(self, use_dataset, wx_dirs):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        stats = fetch.run(con, session=FakeSession(status=429))
        assert stats["rate_limited"] and stats["fetched"] == 0

    def test_dry_run_makes_no_requests(self, use_dataset, wx_dirs):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        session = FakeSession()
        assert fetch.run(con, dry_run=True, session=session)["pending"] == 1
        assert session.calls == []
