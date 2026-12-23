"""
End-to-end tests for the link layer, run against synthetic Parquet through the
real `db.register_all` path.

The matcher is three lines of SQL; what makes it trustworthy after every sync is
the invariant block around it. So the most valuable tests here are the ones that
prove each invariant *fails* when it should — an assertion that never fires is
indistinguishable from one that cannot.
"""

from __future__ import annotations

import pytest
from conftest import garmin_activity, strava_activity
from helpers import (
    SCALE_DEPENDENT,
    assert_invariants_hold,
    check_value,
    failing_checks,
)

T = 1_700_000_000
PHONE = "Strava App"  # no FIT counterpart is expected for these


class TestTheMatcher:
    def test_identical_start_second_links(self, use_dataset, unified_lane):
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
        )
        rows = con.execute(
            "SELECT activity_uid, strava_id, garmin_activity_id, source, link_method "
            "FROM activity_links"
        ).fetchall()
        assert rows == [(T, 1, "g1", "both", "exact_time")]

    def test_one_second_apart_does_not_link(self, use_dataset):
        """
        Exact-second equality is the whole signal. Strava inherits
        `session.start_time` from the FIT verbatim, so a real pair is never off
        by one — and loosening the window was measured to add 5 links out of
        558 while creating an ambiguous candidate.
        """
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T, device_name=PHONE)],
            garmin_activities=[garmin_activity("g1", T + 1)],
        )
        got = dict(
            con.execute(
                "SELECT source, COUNT(*) FROM activity_links GROUP BY 1"
            ).fetchall()
        )
        assert got == {"strava_only": 1, "garmin_only": 1}

    def test_activity_uid_is_the_utc_start_second(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T, device_name=PHONE)],
            garmin_activities=[garmin_activity("g1", T + 500)],
        )
        uids = {
            r[0]
            for r in con.execute("SELECT activity_uid FROM activity_links").fetchall()
        }
        assert uids == {T, T + 500}

    def test_start_utc_round_trips_the_uid(self, use_dataset):
        """The int64 epoch becomes a real UTC timestamp exactly once."""
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
        )
        got = con.execute(
            "SELECT epoch(start_utc)::BIGINT FROM activities_unified"
        ).fetchone()[0]
        assert got == T

    def test_three_way_mix(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                strava_activity(2, T + 1000),
                strava_activity(3, T + 2000, device_name=PHONE),
            ],
            garmin_activities=[
                garmin_activity("g1", T),
                garmin_activity("g2", T + 1000),
                garmin_activity("g3", T + 3000),
            ],
        )
        got = dict(
            con.execute(
                "SELECT source, COUNT(*) FROM activity_links GROUP BY 1"
            ).fetchall()
        )
        assert got == {"both": 2, "strava_only": 1, "garmin_only": 1}


class TestInvariantsHold:
    def test_a_well_formed_fixture_passes_everything_but_the_scale_guard(
        self, use_dataset, unified_lane
    ):
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                strava_activity(2, T + 1000),
                strava_activity(3, T + 2000, device_name=PHONE),
            ],
            garmin_activities=[
                garmin_activity("g1", T),
                garmin_activity("g2", T + 1000),
                garmin_activity("g3", T + 3000),
            ],
        )
        assert_invariants_hold(con, links)

    def test_only_the_scale_guard_fails_on_a_small_fixture(
        self, use_dataset, unified_lane
    ):
        """
        Pins the exemption set. If another check ever becomes
        scale-dependent, this fails and forces a deliberate decision rather
        than letting `assert_invariants_hold` quietly cover it.
        """
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
        )
        results = links.check_invariants(con, strict=False)
        assert failing_checks(results) == set(SCALE_DEPENDENT)

    def test_eight_checks_are_reported(self, use_dataset, unified_lane):
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
        )
        assert len(links.check_invariants(con, strict=False)) == 8

    def test_row_count_identity(self, use_dataset, unified_lane):
        """activity_links rows == strava + garmin - matched."""
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                strava_activity(2, T + 10, device_name=PHONE),
            ],
            garmin_activities=[
                garmin_activity("g1", T),
                garmin_activity("g2", T + 20),
                garmin_activity("g3", T + 30),
            ],
        )
        n_links, n_both = con.execute(
            "SELECT COUNT(*), SUM(CASE WHEN source='both' THEN 1 ELSE 0 END) "
            "FROM activity_links"
        ).fetchone()
        assert (n_links, n_both) == (2 + 3 - 1, 1)


class TestInvariantsFailWhenTheyShould:
    def test_unexplained_garmin_origin_activity_is_caught(
        self, use_dataset, unified_lane
    ):
        """
        A Strava activity whose `device_name` says it came from a Garmin watch,
        with no FIT counterpart and a start inside the export's coverage, means
        either the export is incomplete or the join broke. On the real archive
        this holds for all 639 such activities bar one, which is acknowledged.
        """
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                # Garmin device, no FIT, and earlier than the newest FIT.
                strava_activity(2, T + 10, device_name="Garmin Forerunner 235"),
            ],
            garmin_activities=[garmin_activity("g1", T), garmin_activity("g2", T + 99)],
        )
        results = links.check_invariants(con, strict=False)
        assert "garmin_origin_unexplained" in failing_checks(results)

        with pytest.raises(links.LinkAssertionError, match="garmin_origin_unexplained"):
            links.check_invariants(con, strict=True)

    def test_acknowledging_it_silences_the_check(self, use_dataset, unified_lane):
        """This is what `link_overrides.csv` exists for."""
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                strava_activity(2, T + 10, device_name="Garmin Forerunner 235"),
            ],
            garmin_activities=[garmin_activity("g1", T), garmin_activity("g2", T + 99)],
            overrides_csv=(
                "action,strava_id,garmin_activity_id,note\n"
                "acknowledge,2,,no FIT in the export for this one\n"
            ),
        )
        assert_invariants_hold(con, links)

    def test_activity_newer_than_the_export_is_not_flagged(
        self, use_dataset, unified_lane
    ):
        """
        The real reason most Garmin-origin activities are unmatched: they
        postdate the last bulk export. The check is cutoff-aware so that a
        stale export produces no false failures.
        """
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, T),
                strava_activity(2, T + 10_000, device_name="Garmin Forerunner 255"),
            ],
            garmin_activities=[garmin_activity("g1", T)],
        )
        assert_invariants_hold(con, links)

    def test_linked_pair_with_wildly_different_distance_is_caught(
        self, use_dataset, unified_lane
    ):
        """
        Distance is independent of the timestamp, so it catches a coincidental
        collision that the time join would accept. Real pairs agree to a
        median 0.04 m.
        """
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T, distance=10_000.0)],
            garmin_activities=[garmin_activity("g1", T, total_distance_m=25_000.0)],
        )
        failed = failing_checks(links.check_invariants(con, strict=False))
        assert "linked_distance_max_under_200m" in failed
        assert "linked_distance_median_under_1m" in failed

        with pytest.raises(links.LinkAssertionError):
            links.check_invariants(con, strict=True)

    def test_one_outlier_among_agreeing_pairs_is_tolerated(
        self, use_dataset, unified_lane
    ):
        """
        Mirrors the real distribution: 148.6 m is the worst pair in the archive
        but the median is 0.04 m, because the other 557 agree almost exactly.
        Both thresholds have to accept that shape — the median check is what
        would catch a systematically wrong join, the max check catches a single
        coincidental collision.
        """
        _, links, _, _ = unified_lane
        con, results = use_dataset(
            strava_activities=[
                strava_activity(i, T + i * 100, distance=10_000.0) for i in range(5)
            ]
            + [strava_activity(99, T + 9000, distance=10_000.0)],
            garmin_activities=[
                garmin_activity(f"g{i}", T + i * 100, total_distance_m=10_000.04)
                for i in range(5)
            ]
            + [garmin_activity("g99", T + 9000, total_distance_m=10_148.6)],
        )
        results = assert_invariants_hold(con, links)
        assert check_value(results, "linked_distance_max_under_200m") == pytest.approx(
            148.6, abs=0.1
        )
        assert check_value(results, "linked_distance_median_under_1m") < 1.0

    def test_duplicate_garmin_id_linking_twice_is_caught(
        self, use_dataset, unified_lane
    ):
        """
        Two Strava activities sharing a start second would both claim the same
        FIT file. Impossible on the real archive — 0 ambiguous candidates at
        every tolerance up to +/-120s — but the guard must still work.
        """
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T), strava_activity(2, T)],
            garmin_activities=[garmin_activity("g1", T)],
        )
        failed = failing_checks(links.check_invariants(con, strict=False))
        assert "no_garmin_claimed_twice" in failed


class TestOverrides:
    def test_unlink_suppresses_a_timestamp_match(self, use_dataset, unified_lane):
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T, device_name=PHONE)],
            garmin_activities=[garmin_activity("g1", T)],
            overrides_csv=(
                "action,strava_id,garmin_activity_id,note\n"
                "unlink,1,g1,coincidental collision\n"
            ),
        )
        got = dict(
            con.execute(
                "SELECT source, COUNT(*) FROM activity_links GROUP BY 1"
            ).fetchall()
        )
        assert got == {"strava_only": 1, "garmin_only": 1}

    def test_link_forces_a_pair_the_clock_missed(self, use_dataset, unified_lane):
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T + 3600)],
            overrides_csv=(
                "action,strava_id,garmin_activity_id,note\n"
                "link,1,g1,manual Strava entry, verified same session\n"
            ),
        )
        rows = con.execute(
            "SELECT source, link_method, strava_id, garmin_activity_id "
            "FROM activity_links"
        ).fetchall()
        assert rows == [("both", "override", 1, "g1")]

    def test_summary_counts_overrides(self, use_dataset, unified_lane):
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T + 3600)],
            overrides_csv=(
                "action,strava_id,garmin_activity_id,note\nlink,1,g1,forced\n"
            ),
        )
        s = links.summary(con)
        assert s["overridden"] == 1
        assert s["both"] == 1
        assert s["total"] == 1

    def test_redundant_link_override_is_a_no_op(self, use_dataset, unified_lane):
        """
        A `link` override naming a pair the timestamp join already matched is
        redundant, not wrong. It used to be emitted twice — once by `auto` and
        once by `manual` — and trip four invariants at once.
        """
        _, links, _, _ = unified_lane
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T)],
            overrides_csv=(
                "action,strava_id,garmin_activity_id,note\n"
                "link,1,g1,redundant - already matches on time\n"
            ),
        )
        rows = con.execute("SELECT source, link_method FROM activity_links").fetchall()
        assert rows == [("both", "exact_time")]
        assert_invariants_hold(con, links)

    @pytest.mark.parametrize(
        "row, missing",
        [
            ("link,1,g_typo,mistyped garmin id", "garmin_activity_id=g_typo"),
            ("link,999,g1,mistyped strava id", "strava_id=999"),
        ],
    )
    def test_link_override_to_a_missing_activity_raises(
        self, raw_dataset, unified_lane, row, missing
    ):
        """
        `manual` LEFT JOINs the sources, so a mistyped id would build a 'both'
        row with nothing behind one half — and then fail far away, as an
        UnmappedSportError blaming the sport map. Name the override instead.
        """
        db, _, _, _ = unified_lane
        con, _ = raw_dataset(
            strava_activities=[strava_activity(1, T)],
            garmin_activities=[garmin_activity("g1", T + 3600)],
            overrides_csv=f"action,strava_id,garmin_activity_id,note\n{row}\n",
        )
        with pytest.raises(ValueError, match=rf"{missing} \(not found\)"):
            db.register_all(con)
        con.close()
