"""
End-to-end tests for `activities_unified`.

The precedence test below is the centrepiece: it builds one linked pair where
*every* contested field differs between the two sources, then pins which side
wins each one. The rule, from CLAUDE.md, is that Strava relays the FIT rather
than computing over it — so Garmin wins almost everywhere, and Strava wins only
elevation (DEM-corrected) and `max_speed` (its own smoothed velocity stream).

Sentinel values are deliberately far apart so a wrong winner is obvious rather
than a rounding question.
"""

from __future__ import annotations

import pytest
from conftest import garmin_activity, garmin_record, strava_activity, strava_stream
from helpers import assert_invariants_hold

T = 1_700_000_000
PHONE = "Strava App"

# Garmin-side sentinels
G = dict(
    total_distance_m=10_050.0,
    duration_sec=3_600,
    moving_time_sec=3_500,
    avg_hr=150.0,
    max_hr=180.0,
    avg_cadence=85.0,
    max_cadence=95.0,
    avg_power=240.0,
    max_power=300.0,
    normalized_power=250.0,
    avg_speed_ms=2.87,
    max_speed_ms=4.00,
    total_ascent_m=173.0,
    total_descent_m=168.0,
    calories=777,
    total_training_effect=3.9,
    total_anaerobic_training_effect=1.2,
    start_lat=43.0,
    start_lon=-89.0,
    end_lat=43.5,
    end_lon=-89.5,
    sport="running",
    sub_sport="treadmill",
)

# Strava-side sentinels, all different from the Garmin ones
S = dict(
    distance=10_000.0,
    elapsed_time=9_999,
    moving_time=9_998,
    average_heartrate=111.0,
    max_heartrate=112.0,
    average_cadence=11.0,
    average_watts=113.0,
    weighted_average_watts=114,
    average_speed=1.11,
    max_speed=5.55,
    total_elevation_gain=100.0,
    elev_high=300.0,
    elev_low=200.0,
    kilojoules=888.0,
    # Deliberately wrong: Strava's summary coordinates are privacy-obfuscated
    # by ~500 m on about half of all real activities and must never surface.
    start_lat=1.0,
    start_lng=1.0,
    end_lat=1.0,
    end_lng=1.0,
    name="the strava name",
    description="the strava description",
    trainer=True,
    manual=False,
    private=True,
    gear_id="b123",
    pr_count=3,
    achievement_count=7,
    sport_type="TrailRun",
)


@pytest.fixture
def contested(use_dataset):
    """One linked pair, every contested field different on each side."""
    con, _ = use_dataset(
        strava_activities=[strava_activity(1, T, **S)],
        garmin_activities=[garmin_activity("g1", T, **G)],
        garmin_records=[
            garmin_record("g1", T, lat=43.0, lon=-89.0, altitude=250.0),
            garmin_record("g1", T + 10, lat=43.5, lon=-89.5, altitude=260.0),
        ],
    )
    row = con.execute("SELECT * FROM activities_unified").df().iloc[0]
    return con, row


class TestGarminWins:
    @pytest.mark.parametrize(
        ("column", "expected"),
        [
            ("distance_m", G["total_distance_m"]),
            ("elapsed_sec", G["duration_sec"]),
            ("moving_sec", G["moving_time_sec"]),
            ("avg_hr", G["avg_hr"]),
            ("max_hr", G["max_hr"]),
            ("avg_cadence", G["avg_cadence"]),
            ("avg_power", G["avg_power"]),
            ("normalized_power", G["normalized_power"]),
            ("avg_speed_ms", G["avg_speed_ms"]),
        ],
    )
    def test_contested_field_resolves_to_garmin(self, contested, column, expected):
        """
        Strava relays these same FIT session fields — calories match exactly on
        557 of 558 real pairs — so Garmin wins on coverage with nothing lost.
        """
        _, row = contested
        assert row[column] == pytest.approx(expected)

    @pytest.mark.parametrize(
        ("column", "expected"),
        [
            ("calories", G["calories"]),
            ("total_training_effect", G["total_training_effect"]),
            ("total_anaerobic_training_effect", G["total_anaerobic_training_effect"]),
            ("descent_m", G["total_descent_m"]),
            ("max_cadence", G["max_cadence"]),
            ("max_power", G["max_power"]),
            ("garmin_sub_sport", G["sub_sport"]),
        ],
    )
    def test_garmin_only_field_is_present(self, contested, column, expected):
        _, row = contested
        if isinstance(expected, str):
            assert row[column] == expected
        else:
            assert row[column] == pytest.approx(expected)


class TestStravaWins:
    @pytest.mark.parametrize(
        ("column", "expected"),
        [
            # DEM-corrected; no Garmin method reproduces it. The smoothed
            # derivation still reads ~73 m high and invents ~49 m of climb on
            # treadmills, so it is the fallback only.
            ("elevation_gain_m", S["total_elevation_gain"]),
            ("elev_high_m", S["elev_high"]),
            ("elev_low_m", S["elev_low"]),
            # Strava smooths its own velocity stream; enhanced_max_speed is
            # still p90 1.7 m/s away and the unenhanced field is unscaled on
            # some files.
            ("max_speed_ms", S["max_speed"]),
        ],
    )
    def test_contested_field_resolves_to_strava(self, contested, column, expected):
        _, row = contested
        assert row[column] == pytest.approx(expected)

    @pytest.mark.parametrize(
        ("column", "expected"),
        [
            ("name", S["name"]),
            ("description", S["description"]),
            ("gear_id", S["gear_id"]),
            ("kilojoules", S["kilojoules"]),
            ("pr_count", S["pr_count"]),
            ("achievement_count", S["achievement_count"]),
            ("strava_sport_type", S["sport_type"]),
        ],
    )
    def test_strava_only_field_is_present(self, contested, column, expected):
        """None of these exist in a FIT file at all."""
        _, row = contested
        if isinstance(expected, str):
            assert row[column] == expected
        else:
            assert row[column] == pytest.approx(expected)

    def test_flags_come_from_strava(self, contested):
        _, row = contested
        assert bool(row["trainer"]) is True
        assert bool(row["private"]) is True
        assert bool(row["manual"]) is False


class TestCoordinatesNeverComeFromStravaSummary:
    def test_linked_activity_uses_the_garmin_track(self, contested):
        """
        The fixture's Strava summary coordinate is 1.0/1.0 — deliberately
        wrong. Real summary coordinates are privacy-zone rounded to a median
        ~500 m error on 261 of 523 matched activities, so surfacing one would
        silently corrupt route matching.
        """
        _, row = contested
        assert row["start_lat"] == pytest.approx(43.0)
        assert row["start_lon"] == pytest.approx(-89.0)
        assert row["end_lat"] == pytest.approx(43.5)
        assert row["end_lon"] == pytest.approx(-89.5)
        assert row["start_lat"] != pytest.approx(S["start_lat"])

    def test_strava_only_activity_falls_back_to_the_stream_not_the_summary(
        self, use_dataset
    ):
        """
        The streams are *not* obfuscated — they match Garmin's records to 0 m
        even where the summary field is half a kilometre out — so a Strava-only
        activity takes its coordinates from the `latlng` stream.
        """
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T, device_name=PHONE, start_lat=1.0, start_lng=1.0)
            ],
            garmin_activities=[garmin_activity("g9", T + 50_000)],
            strava_streams=[
                strava_stream(1, "latlng", 0, lat=37.5, lng=-122.5),
                strava_stream(1, "latlng", 1, lat=37.9, lng=-122.1),
            ],
        )
        row = con.execute(
            "SELECT start_lat, start_lon, end_lat, end_lon, "
            "bbox_north, bbox_south, bbox_east, bbox_west "
            "FROM activities_unified WHERE strava_id = 1"
        ).fetchone()
        assert row[0] == pytest.approx(37.5)
        assert row[1] == pytest.approx(-122.5)
        assert row[2] == pytest.approx(37.9)
        assert row[3] == pytest.approx(-122.1)
        assert (row[4], row[5]) == (pytest.approx(37.9), pytest.approx(37.5))
        assert (row[6], row[7]) == (pytest.approx(-122.1), pytest.approx(-122.5))

    def test_no_track_anywhere_leaves_coordinates_null(self, use_dataset):
        """
        Null, not the obfuscated summary value. An activity with no track has
        no trustworthy coordinate, and saying so is better than a 500 m guess.
        """
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T, device_name=PHONE, start_lat=1.0, start_lng=1.0)
            ],
            garmin_activities=[garmin_activity("g9", T + 50_000)],
        )
        row = con.execute(
            "SELECT start_lat, start_lon FROM activities_unified WHERE strava_id = 1"
        ).fetchone()
        assert row == (None, None)


class TestSportCanonicalisation:
    def test_garmin_sport_drives_canonical_for_a_linked_pair(self, contested):
        """
        Canonical is Garmin's snake_case vocabulary. The fixture's Strava
        `TrailRun` would also map to `running`, but the Garmin side is
        consulted first.
        """
        _, row = contested
        assert row["sport_canonical"] == "running"
        assert row["garmin_sport"] == "running"
        assert row["strava_sport_type"] == "TrailRun"

    def test_strava_sport_is_used_when_there_is_no_garmin_row(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T, sport_type="Pickleball", device_name=PHONE)
            ],
            garmin_activities=[garmin_activity("g1", T + 5_000)],
        )
        got = con.execute(
            "SELECT sport_canonical FROM activities_unified WHERE strava_id = 1"
        ).fetchone()[0]
        assert got == "racket", "Garmin files pickleball as sport=racket"

    def test_unmapped_garmin_sport_raises_for_a_garmin_only_activity(
        self, raw_dataset, unified_lane
    ):
        """
        An unmapped sport resolves to NULL in the SQL CASE, which would drop the
        row out of every sport filter. `_assert_sports_mapped` turns that into a
        loud failure at registration time instead.
        """
        db, _, sport_map, _ = unified_lane
        con, _ = raw_dataset(
            strava_activities=[strava_activity(1, T, device_name=PHONE)],
            garmin_activities=[garmin_activity("g1", T + 500, sport="paragliding")],
        )
        with pytest.raises(sport_map.UnmappedSportError, match="paragliding"):
            db.register_all(con)
        con.close()

    @pytest.mark.xfail(
        reason=(
            "KNOWN DEFECT. sport_canonical is "
            "COALESCE(garmin_case(g.sport), strava_case(s.sport_type)) at "
            "unified/db.py:195, and _assert_sports_mapped at unified/db.py:527 "
            "only looks for a NULL result. So an unmapped GARMIN sport on a "
            "LINKED activity is masked by Strava's mapping: the row gets "
            "sport_canonical='running' from sport_type='Run' and nothing "
            "raises, while garmin_sport stays 'paragliding'. A new sport from "
            "a future device therefore goes unnoticed for every activity that "
            "is also on Strava, then raises confusingly on the first "
            "Garmin-only one. Fix belongs on another branch: assert per-source "
            "mapping coverage rather than just the coalesced result."
        ),
        strict=True,
    )
    def test_unmapped_garmin_sport_should_raise_even_when_strava_maps(
        self, raw_dataset, unified_lane
    ):
        db, _, sport_map, _ = unified_lane
        con, _ = raw_dataset(
            strava_activities=[strava_activity(1, T, sport_type="Run")],
            garmin_activities=[garmin_activity("g1", T, sport="paragliding")],
        )
        with pytest.raises(sport_map.UnmappedSportError, match="paragliding"):
            db.register_all(con)
        con.close()

    def test_the_masking_is_observable_in_the_view(self, use_dataset):
        """
        Companion to the xfail above: this records what actually happens today,
        so the behaviour is visible rather than merely known-broken. Once the
        defect is fixed this test should be deleted along with the xfail.
        """
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T, sport_type="Run")],
            garmin_activities=[garmin_activity("g1", T, sport="paragliding")],
        )
        row = con.execute(
            "SELECT garmin_sport, strava_sport_type, sport_canonical "
            "FROM activities_unified"
        ).fetchone()
        assert row == ("paragliding", "Run", "running")

    def test_unmapped_strava_sport_raises_at_registration(
        self, raw_dataset, unified_lane
    ):
        db, _, sport_map, _ = unified_lane
        con, _ = raw_dataset(
            strava_activities=[
                strava_activity(1, T, sport_type="Kitesurf", device_name=PHONE)
            ],
            garmin_activities=[garmin_activity("g1", T + 10_000)],
        )
        with pytest.raises(sport_map.UnmappedSportError, match="Kitesurf"):
            db.register_all(con)
        con.close()

    def test_no_row_ever_has_a_null_sport(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                strava_activity(2, T + 9, device_name=PHONE),
            ],
            garmin_activities=[garmin_activity("g1", T), garmin_activity("g2", T + 77)],
        )
        assert (
            con.execute(
                "SELECT COUNT(*) FROM activities_unified WHERE sport_canonical IS NULL"
            ).fetchone()[0]
            == 0
        )


class TestRowCountIdentity:
    def test_unified_rows_equal_strava_plus_garmin_minus_links(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                strava_activity(2, T + 100),
                strava_activity(3, T + 200, device_name=PHONE),
                strava_activity(4, T + 300, device_name=PHONE),
            ],
            garmin_activities=[
                garmin_activity("g1", T),
                garmin_activity("g2", T + 100),
                garmin_activity("g3", T + 900),
            ],
        )
        n_unified, n_links = con.execute(
            "SELECT (SELECT COUNT(*) FROM activities_unified), "
            "(SELECT COUNT(*) FROM activity_links WHERE source='both')"
        ).fetchone()
        assert n_links == 2
        assert n_unified == 4 + 3 - 2

    def test_no_null_start_utc(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
        )
        assert (
            con.execute(
                "SELECT COUNT(*) FROM activities_unified WHERE start_utc IS NULL"
            ).fetchone()[0]
            == 0
        )


class TestCleanView:
    def test_unit_conversions(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T, total_elevation_gain=100.0, max_speed=5.0)
            ],
            garmin_activities=[
                garmin_activity(
                    "g1", T, total_distance_m=10_000.0, moving_time_sec=3_000
                )
            ],
        )
        row = con.execute(
            "SELECT distance_km, distance_mi, elapsed_min, moving_min, "
            "pace_min_per_km, elevation_gain_ft FROM activities_unified_clean"
        ).fetchone()
        assert row[0] == pytest.approx(10.0)
        assert row[1] == pytest.approx(6.214, abs=0.001)
        assert row[2] == pytest.approx(60.0)
        assert row[3] == pytest.approx(50.0)
        assert row[4] == pytest.approx(5.0), "50 moving min over 10 km"
        assert row[5] == pytest.approx(328.1, abs=0.1)

    def test_pace_is_null_for_a_zero_distance_activity(self, use_dataset):
        """Lifting has no distance, so a pace would be a division by zero."""
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T, sport_type="WeightTraining", distance=0.0)
            ],
            garmin_activities=[
                garmin_activity("g1", T, sport="training", total_distance_m=0.0)
            ],
        )
        assert (
            con.execute(
                "SELECT pace_min_per_km FROM activities_unified_clean"
            ).fetchone()[0]
            is None
        )

    def test_sport_summary_splits_by_provenance(self, use_dataset, unified_lane):
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                strava_activity(2, T + 100, device_name=PHONE),
            ],
            garmin_activities=[
                garmin_activity("g1", T),
                garmin_activity("g2", T + 900),
            ],
        )
        row = con.execute(
            "SELECT activity_count, in_both, strava_only, garmin_only "
            "FROM sport_summary_unified WHERE sport_canonical = 'running'"
        ).fetchone()
        assert row == (3, 1, 1, 1)
        assert_invariants_hold(con, links)
