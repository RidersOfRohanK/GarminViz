"""
Tests for the weather lane and the unified weather views.

Weather is keyed by (grid cell, UTC hour), never by activity, so the risky
parts are all in the matching: the grid index has to agree between Python (which
names the raw files) and SQL (which joins samples to them), samples have to land
every 15 minutes along the track, days have to be computed in UTC whatever the
session timezone, and interpolation and aggregation have to treat wind direction
and precipitation differently from temperature.

No test makes a network call. The Open-Meteo client is driven by a fake session.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from types import SimpleNamespace

import duckdb
import pyarrow.parquet as pq
import pytest
from conftest import _row, db, garmin_activity, garmin_record, schemas

import fetch
import open_meteo
import wx_archive
import wx_transform

# 2024-03-10 12:00:00 UTC
NOON = 1_710_072_000
DAY = date(2024, 3, 10)
LAT, LON = 41.88, -87.63
CELL = (wx_archive.cell_index(LAT), wx_archive.cell_index(LON))
STEP = 0.01  # ~1 km of latitude per track point, so each point is its own cell


def outdoor_run(gid: str, start: int, **kw) -> dict:
    """An outdoor run with a start position but no track (the fallback path)."""
    defaults = dict(start_lat=LAT, start_lon=LON)
    defaults.update(kw)
    return garmin_activity(gid, start, **defaults)


def track(gid: str, start: int, minutes: int, every_sec: int = 60) -> list[dict]:
    """A GPS track heading north, one point every `every_sec`."""
    return [
        garmin_record(gid, start + t, lat=LAT + STEP * t / 3600, lon=LON)
        for t in range(0, minutes * 60 + 1, every_sec)
    ]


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


def hour(h: int, d: date = DAY) -> datetime:
    return datetime(d.year, d.month, d.day, h)


def payload(day: date, temp: float = 10.0, **overrides) -> dict:
    """A complete Open-Meteo response for one location and UTC day."""
    hourly = {"time": [f"{day.isoformat()}T{h:02d}:00" for h in range(24)]}
    for var in open_meteo.HOURLY_VARIABLES:
        hourly[var] = [temp if var == "temperature_2m" else 1.0] * 24
    hourly["weather_code"] = [3] * 24
    hourly.update(overrides)
    return {"latitude": 41.9, "longitude": -87.6, "elevation": 180.0, "hourly": hourly}


class FakeSession:
    """
    Stands in for requests. Answers like the real API: an object for one
    location, a list for several. `responses` maps a day to the payload every
    location gets that day.
    """

    def __init__(
        self, responses: dict[str, dict] | None = None, status: int | list[int] = 200
    ):
        """`status` is one code for every call, or a list consumed in order."""
        self.responses = responses or {}
        self.statuses = status if isinstance(status, list) else None
        self.status = status
        self.calls: list[dict] = []

    def get(self, url, params=None, timeout=None):
        self.calls.append(params)
        day = params["start_date"]
        one = self.responses.get(day) or payload(date.fromisoformat(day))
        n = len(params["latitude"].split(","))
        body = one if n == 1 else [one] * n
        status = self.statuses.pop(0) if self.statuses else self.status
        if isinstance(status, list):  # list exhausted: succeed from here on
            status = 200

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
    slept: list[float] = []
    monkeypatch.setattr(fetch, "_sleep", slept.append)
    # `slept` lets a test inspect the pacing without waiting for it.
    return SimpleNamespace(path=tmp_path, slept=slept)


# ── The grid ──────────────────────────────────────────────────────────────────


class TestGrid:
    @pytest.mark.parametrize(
        "x", [0.0, 0.0005, -0.0005, 0.0015, -0.0015, 41.8805, -87.6305, -179.9995]
    )
    def test_python_and_sql_agree(self, x):
        """Including exact halves, where round() and floor(x+.5) would differ."""
        (sql,) = duckdb.execute(
            f"SELECT {db._cell('x')} FROM (SELECT ?::DOUBLE AS x)", [x]
        ).fetchone()
        assert sql == wx_archive.cell_index(x)

    def test_centre_is_within_half_a_cell(self):
        for x in (41.8812, -87.6349, 0.0001, -0.0001):
            centre = wx_archive.cell_centre(wx_archive.cell_index(x))
            assert abs(centre - x) <= schemas.weather_grid_deg / 2 + 1e-9

    def test_centre_has_no_float_noise(self):
        assert wx_archive.cell_centre(3) == 0.003


# ── weather_samples ───────────────────────────────────────────────────────────


class TestSamples:
    def samples(self, con):
        return con.execute(
            "SELECT t_offset_sec, lat, cell_lat, cell_lon FROM weather_samples "
            "ORDER BY t_offset_sec"
        ).fetchall()

    def test_one_sample_per_15_minutes_plus_the_end(self, use_dataset):
        # 40 minutes: buckets start at 0, 15 and 30 min, plus the 40-min end.
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            garmin_records=track("g1", NOON, minutes=40),
        )
        assert [r[0] for r in self.samples(con)] == [0, 900, 1800, 2400]

    def test_samples_take_the_track_position_not_the_start(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            garmin_records=track("g1", NOON, minutes=30),
        )
        lats = [r[1] for r in self.samples(con)]
        assert lats == pytest.approx([LAT, LAT + STEP / 4, LAT + STEP / 2])

    def test_end_is_not_doubled_when_it_starts_a_bucket(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            garmin_records=track("g1", NOON, minutes=15, every_sec=900),
        )
        assert [r[0] for r in self.samples(con)] == [0, 900]

    def test_no_track_falls_back_to_start_at_the_midpoint(self, use_dataset):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        assert self.samples(con) == [(1800.0, LAT, *CELL)]

    def test_records_without_gps_count_as_no_track(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            garmin_records=[
                garmin_record("g1", NOON + t, heart_rate=140) for t in (0, 60)
            ],
        )
        assert [r[0] for r in self.samples(con)] == [1800.0]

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
        assert self.samples(con) == []


# ── weather_needed ────────────────────────────────────────────────────────────


class TestWeatherNeeded:
    def needed(self, con):
        return con.execute(
            "SELECT cell_lat, cell_lon, day FROM weather_needed ORDER BY day, cell_lat"
        ).fetchall()

    def test_one_day_for_a_midday_run(self, use_dataset):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        assert self.needed(con) == [(*CELL, DAY)]

    def test_every_sampled_cell_is_needed(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            garmin_records=track("g1", NOON, minutes=30),
        )
        assert len(self.needed(con)) == 3

    def test_a_late_sample_also_needs_the_next_day(self, use_dataset):
        """Its later interpolation hour is midnight, on the next UTC day."""
        late = NOON + 11 * 3600 + 15 * 60  # 23:15 UTC, no track → sample 23:45
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", late)])
        assert self.needed(con) == [(*CELL, DAY), (*CELL, DAY + timedelta(days=1))]

    def test_an_early_sample_also_fetches_the_previous_day(self, use_dataset):
        """The hour before 00:15 is on the previous day; fetched as margin."""
        midnight = NOON - 12 * 3600
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", midnight, duration_sec=1800)]
        )
        assert self.needed(con) == [(*CELL, DAY - timedelta(days=1)), (*CELL, DAY)]

    def test_days_are_utc_whatever_the_session_timezone(self, use_dataset):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        con.execute("SET TimeZone = 'Pacific/Kiritimati'")  # UTC+14
        assert self.needed(con) == [(*CELL, DAY)]

    def test_shared_cell_and_day_is_fetched_once(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[
                outdoor_run("g1", NOON),
                outdoor_run("g2", NOON + 3600, start_lat=LAT + 0.0001),
            ]
        )
        assert self.needed(con) == [(*CELL, DAY)]


# ── activity_weather_samples: interpolation ───────────────────────────────────


class TestSampleInterpolation:
    """One fallback sample at the midpoint, so the arithmetic is easy to see."""

    def weather(self, con, col: str):
        return con.execute(f"SELECT {col} FROM activity_weather_samples").fetchall()

    def test_absent_until_the_weather_lane_has_run(self, use_dataset):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        tables = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        assert {"weather_samples", "weather_needed"} <= tables
        assert not {"activity_weather", "activity_weather_samples"} & tables

    def test_temperature_is_interpolated_at_the_sample(self, use_dataset):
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

    def test_precipitation_comes_from_the_hour_containing_the_sample(self, use_dataset):
        # Open-Meteo labels rain at the END of the hour it fell in, so rain at
        # 12:15 is in the 13:00 row.
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON, duration_sec=1800)],
            weather_hourly=[
                wx_hour(hour(12), precipitation_mm=0.0),
                wx_hour(hour(13), precipitation_mm=2.5),
            ],
        )
        assert self.weather(con, "precipitation_mm") == [(2.5,)]

    @pytest.mark.parametrize(
        "col", ["rain_mm", "snowfall_cm", "sunshine_duration_s", "direct_radiation_wm2"]
    )
    def test_hourly_sums_come_from_the_containing_hour(self, use_dataset, col):
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON, duration_sec=1800)],
            weather_hourly=[
                wx_hour(hour(12), **{col: 0.0}),
                wx_hour(hour(13), **{col: 7.0}),
            ],
        )
        assert self.weather(con, col) == [(7.0,)]

    def test_both_hours_present_is_flagged(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            weather_hourly=[wx_hour(hour(12)), wx_hour(hour(13))],
        )
        assert self.weather(con, "both_hours") == [(True,)]

    def test_missing_later_hour_falls_back_to_the_earlier(self, use_dataset):
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            weather_hourly=[wx_hour(hour(12), temperature_c=10.0)],
        )
        assert self.weather(con, "temperature_c") == [(pytest.approx(10.0),)]
        assert self.weather(con, "both_hours") == [(False,)]
        assert con.execute(
            "SELECT samples_one_hour FROM activity_weather"
        ).fetchone() == (1,)

    def test_another_cells_weather_does_not_match(self, use_dataset):
        far = (CELL[0] + 1, CELL[1])
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            weather_hourly=[wx_hour(hour(12), cell=far), wx_hour(hour(13), cell=far)],
        )
        assert self.weather(con, "activity_uid") == []


# ── activity_weather: aggregation ─────────────────────────────────────────────


def cells_of(records: list[dict]) -> set[tuple[int, int]]:
    return {
        (wx_archive.cell_index(r["lat"]), wx_archive.cell_index(r["lon"]))
        for r in records
    }


class TestActivityAggregate:
    def test_one_row_per_activity_with_its_sample_count(self, use_dataset):
        recs = track("g1", NOON, minutes=40)
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON), outdoor_run("g2", NOON + 7200)],
            garmin_records=recs,
            weather_hourly=[
                wx_hour(hour(h), cell=c)
                for c in cells_of(recs) | {CELL}
                for h in range(11, 16)
            ],
        )
        rows = con.execute(
            "SELECT activity_uid, samples, samples_missing FROM activity_weather "
            "ORDER BY activity_uid"
        ).fetchall()
        assert rows == [(NOON, 4, 0), (NOON + 7200, 1, 0)]

    def test_temperature_mean_and_range_across_samples(self, use_dataset):
        # Samples at 12:00, 12:15, 12:30 against 10 → 20 °C: 10, 12.5, 15.
        recs = track("g1", NOON, minutes=30)
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            garmin_records=recs,
            weather_hourly=[
                wx_hour(hour(h), cell=c, temperature_c=t)
                for c in cells_of(recs)
                for h, t in ((12, 10.0), (13, 20.0))
            ],
        )
        row = con.execute(
            "SELECT temperature_c, temperature_min_c, temperature_max_c "
            "FROM activity_weather"
        ).fetchone()
        assert row == pytest.approx((12.5, 10.0, 15.0))

    def test_wind_direction_is_a_vector_mean(self, use_dataset):
        """350° and 10° average to 0°, not 180°."""
        recs = track("g1", NOON, minutes=15, every_sec=900)  # samples 12:00, 12:15
        c0, c1 = sorted(cells_of(recs))
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            garmin_records=recs,
            weather_hourly=[
                wx_hour(hour(h), cell=c, wind_direction_deg=d)
                for c, d in ((c0, 350.0), (c1, 10.0))
                for h in (12, 13)
            ],
        )
        (deg,) = con.execute(
            "SELECT wind_direction_deg FROM activity_weather"
        ).fetchone()
        assert min(deg, 360 - deg) == pytest.approx(0.0, abs=1e-6)

    def test_partial_coverage_is_reported_not_hidden(self, use_dataset):
        recs = track("g1", NOON, minutes=30)
        first = min(cells_of(recs))
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)],
            garmin_records=recs,
            weather_hourly=[wx_hour(hour(h), cell=first) for h in (12, 13)],
        )
        assert con.execute(
            "SELECT samples, samples_missing FROM activity_weather"
        ).fetchone() == (3, 2)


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
            open_meteo.fetch_day([(LAT, LON)], DAY, session=FakeSession(status=429))

    def test_single_location_comes_back_as_a_list(self):
        out = open_meteo.fetch_day([(LAT, LON)], DAY, session=FakeSession())
        assert isinstance(out, list) and len(out) == 1

    def test_several_locations_go_in_one_request(self):
        session = FakeSession()
        out = open_meteo.fetch_day([(LAT, LON), (LAT + 1, LON)], DAY, session=session)
        assert len(out) == 2 and len(session.calls) == 1
        assert session.calls[0]["latitude"] == f"{LAT:.6f},{LAT + 1:.6f}"

    def test_every_running_variable_is_requested(self):
        asked = open_meteo.request_params([(LAT, LON)], DAY)["hourly"].split(",")
        for var in (
            "dew_point_2m",
            "wet_bulb_temperature_2m",
            "vapour_pressure_deficit",
            "shortwave_radiation",
            "surface_pressure",
            "soil_moisture_0_to_7cm",
        ):
            assert var in asked

    def test_every_variable_has_a_schema_column(self):
        cols = set(schemas.weather_hourly.names)
        assert set(open_meteo.HOURLY_VARIABLES.values()) <= cols

    def test_is_day_becomes_a_boolean(self):
        raw = {
            "request": {"cell_lat": 1, "cell_lon": 2},
            "response": payload(DAY, is_day=[0] * 12 + [1] * 12),
        }
        rows = wx_transform.rows_from_raw(raw)
        assert [r["is_day"] for r in rows[11:13]] == [False, True]

    def test_requests_ask_for_utc_and_si_units(self):
        params = open_meteo.request_params([(LAT, LON)], DAY)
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
        wx_archive.write_raw(-5, -87630, DAY, {})
        assert wx_archive.archived_cell_days() == {(-5, -87630, DAY)}


# ── Fetch, end to end ─────────────────────────────────────────────────────────


class TestBatches:
    def test_one_request_per_day(self):
        todo = [(1, 1, DAY), (2, 2, DAY), (1, 1, DAY + timedelta(days=1))]
        assert fetch.batches(todo) == [
            (DAY, [(1, 1), (2, 2)]),
            (DAY + timedelta(days=1), [(1, 1)]),
        ]

    def test_a_busy_day_splits_at_the_location_cap(self):
        n = open_meteo.MAX_LOCATIONS + 1
        plan = fetch.batches([(i, 0, DAY) for i in range(n)])
        assert [len(cells) for _, cells in plan] == [n - 1, 1]


class TestFetchRun:
    def test_fetches_archives_and_feeds_the_view(self, use_dataset, wx_dirs):
        recs = track("g1", NOON, minutes=30)
        con, ds = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)], garmin_records=recs
        )
        session = FakeSession({DAY.isoformat(): payload(DAY, temp=18.0)})
        sampled = sorted(
            wx_archive.cell_centre(r[0])
            for r in con.execute("SELECT cell_lat FROM weather_samples").fetchall()
        )

        stats = fetch.run(con, session=session)
        assert stats == {
            "pending": 3,
            "requests": 1,
            "fetched": 3,
            "incomplete": 0,
            "rate_limited": False,
            "retries": 0,
        }
        assert fetch.pending(con) == []

        # One request, carrying each cell's centre.
        (sent,) = session.calls
        sent_lats = [float(x) for x in sent["latitude"].split(",")]
        assert sent_lats == sampled

        # Rebuild into the path the unified lane reads, then re-register.
        wx_archive.HOURLY_PARQUET = ds.root / "weather" / "parquet" / "hourly.parquet"
        assert wx_transform.rebuild() == 3 * 24
        assert pq.read_schema(wx_archive.HOURLY_PARQUET).equals(schemas.weather_hourly)
        db.register_all(con)
        row = con.execute(
            "SELECT samples, samples_missing, temperature_c, elevation_m "
            "FROM activity_weather"
        ).fetchone()
        assert row == (3, 0, pytest.approx(18.0), pytest.approx(180.0))

    def test_incomplete_locations_are_not_archived(self, use_dataset, wx_dirs):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        gap = payload(DAY, temperature_2m=[None] * 24)
        stats = fetch.run(con, session=FakeSession({DAY.isoformat(): gap}))
        assert (stats["fetched"], stats["incomplete"]) == (0, 1)
        assert wx_archive.archived_cell_days() == set()
        assert len(fetch.pending(con)) == 1  # retried next run

    def test_persistent_rate_limit_stops_the_run_cleanly(self, use_dataset, wx_dirs):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        session = FakeSession(status=429)
        stats = fetch.run(con, session=session)
        assert stats["rate_limited"] and stats["fetched"] == 0
        assert len(session.calls) == fetch.MAX_RETRIES + 1
        assert wx_dirs.slept == [fetch.backoff_sec(i) for i in range(fetch.MAX_RETRIES)]

    def test_backoff_doubles_and_outlasts_the_hourly_window(self):
        waits = [fetch.backoff_sec(i) for i in range(fetch.MAX_RETRIES)]
        assert all(b == 2 * a for a, b in zip(waits, waits[1:]))
        assert sum(waits) > 3600

    def test_a_rate_limit_is_waited_out_and_retried(self, use_dataset, wx_dirs):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        stats = fetch.run(con, session=FakeSession(status=[429, 429]))
        assert not stats["rate_limited"]
        assert (stats["retries"], stats["fetched"]) == (2, 1)

    def test_pacing_is_proportional_to_the_calls_charged(self, use_dataset, wx_dirs):
        recs = track("g1", NOON, minutes=30)  # three cells, one request
        con, _ = use_dataset(
            garmin_activities=[outdoor_run("g1", NOON)], garmin_records=recs
        )
        fetch.run(con, session=FakeSession())
        expected = open_meteo.call_weight(3) * 3600 / fetch.CALLS_PER_HOUR
        assert wx_dirs.slept == [pytest.approx(expected)]

    def test_call_weight_counts_variables_past_ten(self):
        """24 variables at one location for one day is charged as 2.4 calls."""
        n = len(open_meteo.HOURLY_VARIABLES)
        assert open_meteo.call_weight(1) == pytest.approx(n / 10)
        assert open_meteo.call_weight(3) == pytest.approx(3 * n / 10)

    def test_dry_run_makes_no_requests(self, use_dataset, wx_dirs):
        con, _ = use_dataset(garmin_activities=[outdoor_run("g1", NOON)])
        session = FakeSession()
        stats = fetch.run(con, dry_run=True, session=session)
        assert (stats["pending"], stats["requests"]) == (1, 1)
        assert session.calls == []
