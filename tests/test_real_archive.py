"""
Read-only smoke tests against the real archive.

Every test here is skipped unless both lanes' Parquet is actually on disk, so a
clean checkout (and any CI runner) passes without them. They exist for runs from
a working checkout, where they are the only tests that can catch a problem the
synthetic fixtures cannot — a schema drift in the real Parquet, an override file
that no longer covers what it needs to, a sport appearing from a new device.

Nothing here writes. `data/` is the source of truth and the tests only read it.
"""

from __future__ import annotations

import time

import duckdb
import pytest
from conftest import PROJECT_ROOT, _point_paths_at
from helpers import SCALE_DEPENDENT, failing_checks

REAL_DATA = PROJECT_ROOT / "data"
REAL_STRAVA = REAL_DATA / "strava" / "parquet" / "activities.parquet"
REAL_GARMIN = REAL_DATA / "garmin" / "parquet" / "activities.parquet"

pytestmark = [
    pytest.mark.real_archive,
    pytest.mark.skipif(
        not (REAL_STRAVA.exists() and REAL_GARMIN.exists()),
        reason="real archive not present (expected in a fresh checkout or worktree)",
    ),
]


@pytest.fixture(scope="module")
def real(unified_lane):
    """Register every view over the real archive on a throwaway connection."""
    db, links, sport_map, paths = unified_lane
    _point_paths_at(REAL_DATA)
    con = duckdb.connect(":memory:")
    try:
        db.register_all(con)
        yield con, links
    finally:
        con.close()
        from conftest import _BASELINE_ROOT

        _point_paths_at(_BASELINE_ROOT)


class TestInvariants:
    def test_every_invariant_passes_including_the_scale_guard(self, real):
        """
        On the real archive nothing is exempt — `link_count_at_least_558` is
        precisely the check that only means something here.
        """
        con, links = real
        assert failing_checks(links.check_invariants(con, strict=False)) == set()

    def test_strict_mode_does_not_raise(self, real):
        con, links = real
        links.check_invariants(con, strict=True)

    def test_no_garmin_origin_activity_is_unexplained(self, real):
        """
        The strongest statement the suite makes about the join: every Strava
        activity from a Garmin device either links to a FIT file, postdates the
        export cutoff, or is acknowledged in link_overrides.csv.
        """
        con, _ = real
        unexplained = con.execute("""
            SELECT COUNT(*) FROM src_strava s
            WHERE s.device_name LIKE 'Garmin%'
              AND s.id NOT IN (SELECT strava_id FROM activity_links
                               WHERE strava_id IS NOT NULL AND source = 'both')
              AND s.start_epoch <= (SELECT MAX(start_epoch) FROM src_garmin)
              AND s.id NOT IN (SELECT strava_id FROM overrides
                               WHERE action = 'acknowledge' AND strava_id IS NOT NULL)
        """).fetchone()[0]
        assert unexplained == 0

    def test_scale_guard_is_the_only_fixture_exempt_check(self, real):
        """Guards the exemption list in helpers.py against drift."""
        con, links = real
        names = {r["check"] for r in links.check_invariants(con, strict=False)}
        assert SCALE_DEPENDENT <= names


class TestUnifiedActivities:
    def test_no_null_start_utc(self, real):
        con, _ = real
        n = con.execute(
            "SELECT COUNT(*) FROM activities_unified WHERE start_utc IS NULL"
        ).fetchone()[0]
        assert n == 0

    def test_no_null_sport_canonical(self, real):
        """
        A NULL here would silently drop the row out of every sport filter.
        `register_all` already asserts this, so a failure means the assertion
        itself regressed.
        """
        con, _ = real
        n = con.execute(
            "SELECT COUNT(*) FROM activities_unified WHERE sport_canonical IS NULL"
        ).fetchone()[0]
        assert n == 0

    def test_row_count_matches_the_link_identity(self, real):
        con, _ = real
        n_unified, n_strava, n_garmin, n_both = con.execute("""
            SELECT (SELECT COUNT(*) FROM activities_unified),
                   (SELECT COUNT(*) FROM src_strava),
                   (SELECT COUNT(*) FROM src_garmin),
                   (SELECT COUNT(*) FROM activity_links WHERE source = 'both')
        """).fetchone()
        assert n_unified == n_strava + n_garmin - n_both

    def test_activity_uid_is_unique(self, real):
        con, _ = real
        dupes = con.execute(
            "SELECT COUNT(*) FROM (SELECT activity_uid FROM activities_unified "
            "GROUP BY 1 HAVING COUNT(*) > 1)"
        ).fetchone()[0]
        assert dupes == 0

    def test_elevation_resolves_to_strava_on_every_linked_activity(self, real):
        """
        Strava DEM-corrects elevation and no Garmin method reproduces it, so a
        linked row must never fall back to the Garmin derivation.
        """
        con, _ = real
        n_linked, n_from_strava = con.execute("""
            SELECT COUNT(*),
                   SUM(CASE WHEN u.elevation_gain_m = s.total_elevation_gain
                            THEN 1 ELSE 0 END)
            FROM activities_unified u
            JOIN src_strava s ON s.id = u.strava_id
            WHERE u.source = 'both' AND s.total_elevation_gain IS NOT NULL
        """).fetchone()
        assert n_linked > 0
        assert n_from_strava == n_linked

    def test_no_obfuscated_strava_coordinate_surfaces(self, real):
        """
        Strava rounds summary coordinates to <=2 dp inside a privacy zone, a
        median ~500 m error on 261 of 523 matched activities. No unified row
        may carry one.
        """
        con, _ = real
        leaked = con.execute("""
            SELECT COUNT(*)
            FROM activities_unified u
            JOIN src_strava s ON s.id = u.strava_id
            WHERE u.start_lat = s.start_lat
              AND LENGTH(SPLIT_PART(ABS(s.start_lat)::VARCHAR, '.', 2)) <= 2
        """).fetchone()[0]
        assert leaked == 0


class TestSessionGroups:
    def test_every_row_has_a_session_group(self, real):
        con, _ = real
        n = con.execute(
            "SELECT COUNT(*) FROM activities_unified_clean WHERE session_group IS NULL"
        ).fetchone()[0]
        assert n == 0

    def test_only_lifting_collapses(self, real):
        con, _ = real
        rows = con.execute("""
            SELECT sport_canonical, COUNT(*), COUNT(DISTINCT session_group)
            FROM activities_unified_clean GROUP BY 1
        """).fetchall()
        for sport, n_rows, n_groups in rows:
            if sport == "training":
                assert n_groups <= n_rows
            else:
                assert n_groups == n_rows, f"{sport} collapsed unexpectedly"

    def test_data_note_is_null_exactly_where_not_pending(self, real):
        con, _ = real
        n = con.execute(
            "SELECT COUNT(*) FROM activities_unified_clean "
            "WHERE (data_note IS NULL) <> (NOT dedupe_pending)"
        ).fetchone()[0]
        assert n == 0


class TestStreams:
    def test_no_activity_has_two_stream_sources(self, real):
        con, _ = real
        n = con.execute(
            "SELECT COUNT(*) FROM (SELECT activity_uid FROM streams_unified "
            "GROUP BY 1 HAVING COUNT(DISTINCT stream_source) > 1)"
        ).fetchone()[0]
        assert n == 0

    def test_single_activity_stream_query_is_fast(self, real):
        """
        The Strava pivot is the only non-instant operation in the layer. If a
        single activity's stream ever takes seconds, the view needs
        materialising — measured at ~0.1 s.
        """
        con, _ = real
        uid = con.execute(
            "SELECT activity_uid FROM activities_unified "
            "WHERE source = 'strava_only' ORDER BY start_utc DESC LIMIT 1"
        ).fetchone()
        if uid is None:
            pytest.skip("no Strava-only activity in the archive")

        start = time.perf_counter()
        con.execute(
            f"SELECT COUNT(*) FROM streams_unified WHERE activity_uid = {uid[0]}"
        ).fetchone()
        assert time.perf_counter() - start < 5.0

    def test_every_linked_activity_with_records_has_garmin_streams(self, real):
        con, _ = real
        n = con.execute("""
            SELECT COUNT(*) FROM (
                SELECT DISTINCT activity_uid FROM streams_unified
                WHERE stream_source = 'strava'
                  AND activity_uid IN (SELECT activity_uid FROM activity_links
                                       WHERE source = 'both'))
        """).fetchone()[0]
        assert n == 0, "a matched activity must take its stream from Garmin"
