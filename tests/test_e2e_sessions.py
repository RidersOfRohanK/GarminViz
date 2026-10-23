"""
End-to-end tests for `dedupe_pending`, `session_group` and `data_note`.

Lifting is the one overlap the timestamp join cannot resolve: on the real
archive 121 Garmin `training` rows and 167 Strava `WeightTraining` rows share 83
calendar days, more than an hour apart on the clock because the Strava entries
are manual. Both rows are kept and flagged rather than guessed at.

The pairing heuristic exists so a CSV consumer does not read two rows as two
sessions. The property that matters most is that it distinguishes a
double-logged session from a genuine two-a-day — so both cases are tested
side by side.
"""

from __future__ import annotations

import pytest
from conftest import garmin_activity, strava_activity

# 2024-01-15, chosen so several activities sit inside one UTC calendar day.
DAY = 1_705_300_000
HOUR = 3_600
HEVY = "Hevy"
PHONE = "Strava App"


def lift_strava(sid: int, epoch: int, **kw) -> dict:
    defaults = dict(
        sport_type="WeightTraining",
        device_name=HEVY,
        distance=0.0,
        manual=True,
    )
    defaults.update(kw)
    return strava_activity(sid, epoch, **defaults)


def lift_garmin(gid: str, epoch: int, **kw) -> dict:
    return garmin_activity(
        gid,
        epoch,
        sport="training",
        sub_sport="strength_training",
        total_distance_m=0.0,
        **kw,
    )


class TestDedupePending:
    def test_flagged_on_single_source_lifting(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[lift_strava(1, DAY)],
            garmin_activities=[lift_garmin("g1", DAY + HOUR * 5)],
        )
        got = con.execute(
            "SELECT source, dedupe_pending FROM activities_unified "
            "ORDER BY activity_uid"
        ).fetchall()
        assert got == [("strava_only", True), ("garmin_only", True)]

    def test_not_flagged_when_lifting_actually_linked(self, use_dataset):
        """
        A lifting pair that matches on the exact second is resolved like any
        other activity — 4 such pairs exist on the real archive.
        """
        con, _ = use_dataset(
            strava_activities=[lift_strava(1, DAY, manual=False)],
            garmin_activities=[lift_garmin("g1", DAY)],
        )
        got = con.execute(
            "SELECT source, dedupe_pending FROM activities_unified"
        ).fetchall()
        assert got == [("both", False)]

    def test_not_flagged_for_non_lifting_sports(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, DAY, device_name=PHONE)],
            garmin_activities=[garmin_activity("g1", DAY + HOUR)],
        )
        flagged = con.execute(
            "SELECT COUNT(*) FROM activities_unified WHERE dedupe_pending"
        ).fetchone()[0]
        assert flagged == 0

    def test_lifting_is_exactly_the_canonical_training_sport(
        self, use_dataset, unified_lane
    ):
        _, _, sport_map, _ = unified_lane
        assert sport_map.LIFTING_CANONICAL == {"training"}


class TestSessionGroup:
    def test_same_day_cross_source_pair_shares_a_group(self, use_dataset):
        """
        The 2026-05-26 case from the real archive: a Hevy upload and the watch
        recording 11 seconds apart, obviously one session. They must collapse.
        """
        con, _ = use_dataset(
            strava_activities=[lift_strava(1, DAY)],
            garmin_activities=[lift_garmin("g1", DAY + 11)],
        )
        groups = [
            r[0]
            for r in con.execute(
                "SELECT session_group FROM activities_unified_clean "
                "ORDER BY activity_uid"
            ).fetchall()
        ]
        assert len(groups) == 2
        assert groups[0] == groups[1]
        assert groups[0].startswith("lift-")

    def test_a_genuine_two_a_day_stays_two_sessions(self, use_dataset):
        """
        The 2026-07-27 case: `Legs pt1` and `Legs pt 2`, both Strava-only,
        1h37m apart. With no Garmin row to pair against, nothing collapses —
        which is the whole reason the heuristic pairs across sources rather
        than merging everything on a date.
        """
        con, _ = use_dataset(
            strava_activities=[
                lift_strava(1, DAY, name="Legs pt1"),
                lift_strava(2, DAY + HOUR + 2_220, name="Legs pt 2"),
            ],
            garmin_activities=[garmin_activity("g9", DAY + 86_400 * 5)],
        )
        rows = con.execute(
            "SELECT name, session_group FROM activities_unified_clean "
            "WHERE sport_canonical = 'training' ORDER BY activity_uid"
        ).fetchall()
        assert len(rows) == 2
        assert rows[0][1] != rows[1][1]
        assert (
            con.execute(
                "SELECT COUNT(DISTINCT session_group) FROM activities_unified_clean "
                "WHERE sport_canonical = 'training'"
            ).fetchone()[0]
            == 2
        )

    def test_asymmetric_day_pairs_one_and_leaves_the_rest(self, use_dataset):
        """
        One Garmin row and two Strava rows on a day: the heuristic pairs the
        first of each and leaves the second Strava row alone. It cannot know
        which Strava row the watch recording belongs to — the manual clock
        times are unrelated to the session — so it under-merges deliberately.
        """
        con, _ = use_dataset(
            strava_activities=[
                lift_strava(1, DAY),
                lift_strava(2, DAY + HOUR * 3),
            ],
            garmin_activities=[lift_garmin("g1", DAY + 60)],
        )
        n_rows, n_groups = con.execute(
            "SELECT COUNT(*), COUNT(DISTINCT session_group) "
            "FROM activities_unified_clean WHERE sport_canonical = 'training'"
        ).fetchone()
        assert (n_rows, n_groups) == (3, 2)

    def test_non_lifting_rows_get_a_unique_uid_group(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, DAY),
                strava_activity(2, DAY + 100, device_name=PHONE),
            ],
            garmin_activities=[
                garmin_activity("g1", DAY),
                garmin_activity("g2", DAY + 200),
            ],
        )
        groups = [
            r[0]
            for r in con.execute(
                "SELECT session_group FROM activities_unified_clean"
            ).fetchall()
        ]
        assert all(g.startswith("uid-") for g in groups)
        assert len(set(groups)) == len(groups)

    def test_only_lifting_ever_collapses(self, use_dataset):
        """
        `COUNT(DISTINCT session_group)` must equal the row count for every
        sport except lifting, or the honest-count column would under-report
        real activities.
        """
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, DAY, device_name=PHONE),
                strava_activity(2, DAY + 100, device_name=PHONE),
                lift_strava(3, DAY + 200),
            ],
            garmin_activities=[
                garmin_activity("g1", DAY + 300),
                lift_garmin("g2", DAY + 400),
            ],
        )
        per_sport = con.execute(
            "SELECT sport_canonical, COUNT(*), COUNT(DISTINCT session_group) "
            "FROM activities_unified_clean GROUP BY 1"
        ).fetchall()
        for sport, n_rows, n_groups in per_sport:
            if sport == "training":
                assert n_groups < n_rows
            else:
                assert n_groups == n_rows, f"{sport} collapsed unexpectedly"

    def test_group_keys_are_scoped_per_day(self, use_dataset):
        """Two separate double-logged days must not share a group key."""
        con, _ = use_dataset(
            strava_activities=[
                lift_strava(1, DAY),
                lift_strava(2, DAY + 86_400),
            ],
            garmin_activities=[
                lift_garmin("g1", DAY + 30),
                lift_garmin("g2", DAY + 86_400 + 30),
            ],
        )
        n_rows, n_groups = con.execute(
            "SELECT COUNT(*), COUNT(DISTINCT session_group) "
            "FROM activities_unified_clean"
        ).fetchone()
        assert (n_rows, n_groups) == (4, 2)


class TestDataNote:
    def test_null_exactly_where_dedupe_pending_is_false(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, DAY, device_name=PHONE),
                lift_strava(2, DAY + 100),
            ],
            garmin_activities=[
                garmin_activity("g1", DAY + 200),
                lift_garmin("g2", DAY + 300),
            ],
        )
        mismatched = con.execute(
            "SELECT COUNT(*) FROM activities_unified_clean "
            "WHERE (data_note IS NULL) <> (NOT dedupe_pending)"
        ).fetchone()[0]
        assert mismatched == 0

    def test_cross_source_pair_is_told_not_to_count_twice(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[lift_strava(1, DAY)],
            garmin_activities=[lift_garmin("g1", DAY + 11)],
        )
        notes = {
            r[0]
            for r in con.execute(
                "SELECT data_note FROM activities_unified_clean"
            ).fetchall()
        }
        assert len(notes) == 1
        note = notes.pop()
        assert "possible duplicate" in note
        assert "session_group" in note
        assert "do not count twice" in note

    def test_single_source_lifting_is_told_to_count_once(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[lift_strava(1, DAY)],
            garmin_activities=[garmin_activity("g9", DAY + 86_400 * 9)],
        )
        note = con.execute(
            "SELECT data_note FROM activities_unified_clean WHERE strava_id = 1"
        ).fetchone()[0]
        assert "single-source" in note
        assert "count once" in note

    def test_the_note_is_self_contained_prose(self, use_dataset):
        """
        A CSV has no channel but its column names and values, so the note has
        to be readable on its own — not a code a reader has to look up.
        """
        con, _ = use_dataset(
            strava_activities=[lift_strava(1, DAY)],
            garmin_activities=[lift_garmin("g1", DAY + 11)],
        )
        note = con.execute(
            "SELECT data_note FROM activities_unified_clean LIMIT 1"
        ).fetchone()[0]
        assert len(note) > 60
        assert " " in note.strip()


class TestCleanViewExportShape:
    def test_every_row_has_a_session_group(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, DAY, device_name=PHONE),
                lift_strava(2, DAY + 100),
            ],
            garmin_activities=[
                garmin_activity("g1", DAY + 200),
                lift_garmin("g2", DAY + 300),
            ],
        )
        nulls = con.execute(
            "SELECT COUNT(*) FROM activities_unified_clean WHERE session_group IS NULL"
        ).fetchone()[0]
        assert nulls == 0

    def test_the_export_columns_a_consumer_relies_on_are_present(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[strava_activity(1, DAY)],
            garmin_activities=[garmin_activity("g1", DAY)],
        )
        cols = {
            r[0]
            for r in con.execute(
                "DESCRIBE SELECT * FROM activities_unified_clean"
            ).fetchall()
        }
        assert {
            "activity_uid",
            "source",
            "start_utc",
            "sport_canonical",
            "session_group",
            "data_note",
            "dedupe_pending",
            "strava_id",
            "garmin_activity_id",
        } <= cols

    def test_honest_count_is_below_row_count_only_because_of_lifting(self, use_dataset):
        con, _ = use_dataset(
            strava_activities=[
                strava_activity(1, DAY, device_name=PHONE),
                lift_strava(2, DAY + 100),
            ],
            garmin_activities=[
                garmin_activity("g1", DAY + 86_400),
                lift_garmin("g2", DAY + 160),
            ],
        )
        n_rows, n_groups = con.execute(
            "SELECT COUNT(*), COUNT(DISTINCT session_group) "
            "FROM activities_unified_clean"
        ).fetchone()
        assert n_rows == 4
        assert n_groups == 3, "the one lifting pair collapses, nothing else"


@pytest.mark.parametrize("gap_seconds", [11, 26, HOUR * 5])
def test_pairing_is_by_calendar_day_not_by_clock_proximity(use_dataset, gap_seconds):
    """
    Deliberate design choice. The real Hevy-direct pairs are 11-26 s apart but
    the manual ones are hours apart, and a +/-60s tolerance was measured to link
    only 4 extra rows while creating an ambiguous candidate. So the heuristic
    uses the calendar day and ignores the gap entirely.
    """
    con, _ = use_dataset(
        strava_activities=[lift_strava(1, DAY)],
        garmin_activities=[lift_garmin("g1", DAY + gap_seconds)],
    )
    n_groups = con.execute(
        "SELECT COUNT(DISTINCT session_group) FROM activities_unified_clean"
    ).fetchone()[0]
    assert n_groups == 1
