"""
End-to-end tests for `streams_unified`.

The wide shape is canonical because Garmin carries in 1.21M rows what Strava
stores in 9.5M. Garmin's records are already that shape and pass through;
Strava's long streams are pivoted, and only for Strava-only activities — where
both lanes have the activity Garmin wins, having agreed to 0 m and 0 s on every
matched pair tested.

Strava streams carry an index rather than a timestamp, so the instant is derived
as `start_utc + time` from the `time` stream. That derivation is the part most
likely to break silently, so it is pinned hard below.
"""

from __future__ import annotations

import pytest
from conftest import garmin_activity, garmin_record, strava_activity, strava_stream

T = 1_700_000_000
PHONE = "Strava App"


def strava_point(aid: int, idx: int, t_off: float, **vals) -> list[dict]:
    """One instant of a Strava activity, exploded into its long-format rows."""
    rows = [strava_stream(aid, "time", idx, value_float=t_off)]
    for stream_type, key in (
        ("distance", "distance"),
        ("altitude", "altitude"),
        ("velocity_smooth", "speed"),
        ("heartrate", "heart_rate"),
        ("cadence", "cadence"),
        ("watts", "power"),
        ("grade_smooth", "grade"),
    ):
        if key in vals:
            rows.append(strava_stream(aid, stream_type, idx, value_float=vals[key]))
    if "lat" in vals:
        rows.append(strava_stream(aid, "latlng", idx, lat=vals["lat"], lng=vals["lon"]))
    if "moving" in vals:
        rows.append(strava_stream(aid, "moving", idx, moving=vals["moving"]))
    return rows


class TestGarminPassthrough:
    def test_records_pass_through_with_values_intact(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
            garmin_records=[
                garmin_record(
                    "g1",
                    T + 5,
                    lat=43.07,
                    lon=-89.40,
                    altitude=260.0,
                    heart_rate=150,
                    cadence=85,
                    power=240,
                    speed=3.2,
                    distance=16.0,
                )
            ],
        )
        row = con.execute(
            "SELECT stream_source, epoch(ts_utc)::BIGINT, t_offset_sec, lat, lon, "
            "altitude, heart_rate, cadence, power, speed, distance, grade, moving "
            "FROM streams_unified"
        ).fetchone()
        assert row[0] == "garmin"
        assert row[1] == T + 5
        assert row[2] == 5
        assert row[3] == pytest.approx(43.07)
        assert row[4] == pytest.approx(-89.40)
        assert row[5] == pytest.approx(260.0)
        assert row[6] == pytest.approx(150.0)
        assert row[7] == pytest.approx(85.0)
        assert row[8] == pytest.approx(240.0)
        assert row[9] == pytest.approx(3.2)
        assert row[10] == pytest.approx(16.0)

    def test_grade_and_moving_are_null_for_garmin(self, use_dataset):
        """FIT records carry neither; Strava computes both."""
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
            garmin_records=[garmin_record("g1", T, speed=3.0)],
        )
        row = con.execute("SELECT grade, moving FROM streams_unified").fetchone()
        assert row == (None, None)

    def test_t_offset_is_relative_to_the_activity_start(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
            garmin_records=[garmin_record("g1", T + i, speed=1.0) for i in (0, 1, 60)],
        )
        offsets = [
            r[0]
            for r in con.execute(
                "SELECT t_offset_sec FROM streams_unified ORDER BY t_offset_sec"
            ).fetchall()
        ]
        assert offsets == [0, 1, 60]


class TestStravaPivot:
    def test_long_rows_pivot_into_the_right_wide_columns(self, use_dataset):
        """
        The mapping that is easy to get wrong: velocity_smooth -> speed,
        watts -> power, grade_smooth -> grade, latlng -> lat/lon.
        """
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T, device_name=PHONE)],
            garmin_activities=[garmin_activity("g9", T + 90_000)],
            strava_streams=strava_point(
                1,
                0,
                0.0,
                distance=0.0,
                altitude=255.0,
                speed=3.5,
                heart_rate=142.0,
                cadence=84.0,
                power=210.0,
                grade=1.5,
                lat=37.5,
                lon=-122.5,
                moving=True,
            ),
        )
        row = con.execute(
            "SELECT stream_source, altitude, speed, heart_rate, cadence, power, "
            "grade, lat, lon, moving FROM streams_unified"
        ).fetchone()
        assert row[0] == "strava"
        assert row[1] == pytest.approx(255.0)
        assert row[2] == pytest.approx(3.5), "velocity_smooth -> speed"
        assert row[3] == pytest.approx(142.0)
        assert row[4] == pytest.approx(84.0)
        assert row[5] == pytest.approx(210.0), "watts -> power"
        assert row[6] == pytest.approx(1.5), "grade_smooth -> grade"
        assert row[7] == pytest.approx(37.5)
        assert row[8] == pytest.approx(-122.5)
        assert row[9] is True

    def test_timestamp_is_start_plus_the_time_stream(self, use_dataset):
        """
        Strava streams have an index, not a clock. Getting this wrong would
        shift an entire activity's time series.
        """
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T, device_name=PHONE)],
            garmin_activities=[garmin_activity("g9", T + 90_000)],
            strava_streams=(
                strava_point(1, 0, 0.0, speed=1.0)
                + strava_point(1, 1, 7.0, speed=1.0)
                + strava_point(1, 2, 125.0, speed=1.0)
            ),
        )
        got = con.execute(
            "SELECT t_offset_sec, epoch(ts_utc)::BIGINT FROM streams_unified "
            "ORDER BY t_offset_sec"
        ).fetchall()
        assert got == [(0, T), (7, T + 7), (125, T + 125)]

    def test_points_without_a_time_value_are_dropped(self, use_dataset):
        """
        No `time` means no derivable instant, so the row cannot be placed on a
        timeline and is excluded rather than defaulting to the start.
        """
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T, device_name=PHONE)],
            garmin_activities=[garmin_activity("g9", T + 90_000)],
            strava_streams=(
                strava_point(1, 0, 0.0, speed=1.0)
                # idx 1 has a heartrate but no time stream
                + [strava_stream(1, "heartrate", 1, value_float=150.0)]
            ),
        )
        assert con.execute("SELECT COUNT(*) FROM streams_unified").fetchone()[0] == 1


class TestGarminWinsForMatchedActivities:
    def test_a_linked_activity_yields_only_garmin_rows(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
            garmin_records=[garmin_record("g1", T, speed=9.9)],
            strava_streams=strava_point(1, 0, 0.0, speed=1.1),
        )
        rows = con.execute(
            "SELECT stream_source, speed FROM streams_unified"
        ).fetchall()
        assert rows == [("garmin", pytest.approx(9.9))]

    def test_no_activity_ever_has_two_stream_sources(self, use_dataset):
        """
        The pivot is filtered to `source = 'strava_only'`, so a matched
        activity cannot contribute twice and double its point count.
        """
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                strava_activity(2, T + 1_000, device_name=PHONE),
            ],
            garmin_activities=[
                garmin_activity("g1", T),
                garmin_activity("g2", T + 2_000),
            ],
            garmin_records=[
                garmin_record("g1", T, speed=1.0),
                garmin_record("g2", T + 2_000, speed=1.0),
            ],
            strava_streams=(
                strava_point(1, 0, 0.0, speed=1.0) + strava_point(2, 0, 0.0, speed=1.0)
            ),
        )
        dupes = con.execute(
            "SELECT COUNT(*) FROM (SELECT activity_uid FROM streams_unified "
            "GROUP BY 1 HAVING COUNT(DISTINCT stream_source) > 1)"
        ).fetchone()[0]
        assert dupes == 0

    def test_each_source_covers_its_own_activities(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                strava_activity(2, T + 1_000, device_name=PHONE),
            ],
            garmin_activities=[
                garmin_activity("g1", T),
                garmin_activity("g2", T + 2_000),
            ],
            garmin_records=[
                garmin_record("g1", T, speed=1.0),
                garmin_record("g2", T + 2_000, speed=1.0),
            ],
            strava_streams=strava_point(2, 0, 0.0, speed=1.0),
        )
        got = dict(
            con.execute(
                "SELECT stream_source, COUNT(*) FROM streams_unified GROUP BY 1"
            ).fetchall()
        )
        assert got == {"garmin": 2, "strava": 1}


class TestStreamCoverage:
    def test_an_activity_with_no_stream_data_simply_has_no_rows(self, use_dataset):
        """
        Manual entries and Strava's no-stream sentinels mean plenty of
        activities legitimately have no time series. They are absent from
        `streams_unified` rather than present with null columns.
        """
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T, manual=True, device_name=None),
                strava_activity(2, T + 10, device_name=PHONE),
            ],
            garmin_activities=[garmin_activity("g9", T + 90_000)],
            # Only activity 2 has a track.
            strava_streams=strava_point(2, 0, 0.0, speed=1.0),
        )
        covered = [
            r[0]
            for r in con.execute(
                "SELECT DISTINCT activity_uid FROM streams_unified"
            ).fetchall()
        ]
        assert covered == [T + 10]

    def test_the_view_is_not_created_when_no_source_has_streams(self, use_dataset):
        """
        Sharp edge worth knowing: `_register_streams` returns early when
        neither lane has stream data, so `streams_unified` does not exist at
        all rather than existing and being empty. Consistent with how both
        lane `db.py` modules register views conditionally, but it means a
        caller cannot query it unconditionally on a bare dataset. Never
        reachable on the real archive, where both lanes have streams.
        """
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
        )
        views = {r[0] for r in con.execute("SHOW TABLES").fetchall()}
        assert "streams_unified" not in views
        assert "activities_unified" in views

    def test_streams_join_back_to_the_unified_activity(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
            garmin_records=[garmin_record("g1", T + i, speed=1.0) for i in range(5)],
        )
        n = con.execute(
            "SELECT COUNT(*) FROM streams_unified s "
            "JOIN activities_unified a USING (activity_uid)"
        ).fetchone()[0]
        assert n == 5
