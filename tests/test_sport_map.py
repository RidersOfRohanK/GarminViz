"""
Unit tests for `unified/sport_map.py`.

Two properties matter more than the individual mappings:

1. An unmapped sport must **fail loudly**, never resolve to NULL. A silent NULL
   drops the row out of every `sport_canonical = ...` filter, which is a
   data-loss bug that looks like a quiet result.
2. The Python helpers and the generated SQL `CASE` must agree, because the
   unified view uses the SQL path while anything calling into the module uses
   the Python path.
"""

from __future__ import annotations

import duckdb
import pytest


class TestCanonicalVocabulary:
    def test_every_garmin_target_is_canonical(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        for src, dst in sport_map.GARMIN_TO_CANONICAL.items():
            assert dst in sport_map.CANONICAL, f"{src} -> {dst} is not canonical"

    def test_every_strava_target_is_canonical(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        for src, dst in sport_map.STRAVA_TO_CANONICAL.items():
            assert dst in sport_map.CANONICAL, f"{src} -> {dst} is not canonical"

    def test_lifting_is_a_subset_of_canonical(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        assert sport_map.LIFTING_CANONICAL <= sport_map.CANONICAL

    def test_canonical_is_garmin_snake_case(self, unified_lane):
        """
        The agreed vocabulary is Garmin's, so `running` not `Run`. A CamelCase
        value creeping in would mean someone mapped to Strava's spelling.
        """
        _, _, sport_map, _ = unified_lane
        for value in sport_map.CANONICAL:
            assert value == value.lower()
            assert " " not in value

    def test_garmin_mapping_is_identity(self, unified_lane):
        """
        Garmin's vocabulary *is* the canonical one, so every entry maps to
        itself. Listed explicitly rather than passed through, so a new sport
        from a future device raises instead of leaking.
        """
        _, _, sport_map, _ = unified_lane
        for src, dst in sport_map.GARMIN_TO_CANONICAL.items():
            assert src == dst


class TestFromGarmin:
    def test_round_trips_every_key(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        for src, dst in sport_map.GARMIN_TO_CANONICAL.items():
            assert sport_map.from_garmin(src) == dst

    def test_none_passes_through(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        assert sport_map.from_garmin(None) is None

    def test_unknown_raises_rather_than_returning_none(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        with pytest.raises(sport_map.UnmappedSportError):
            sport_map.from_garmin("paragliding")

    def test_strava_spelling_is_not_accepted(self, unified_lane):
        """`Run` is Strava's value; feeding it to from_garmin is a caller bug."""
        _, _, sport_map, _ = unified_lane
        with pytest.raises(sport_map.UnmappedSportError):
            sport_map.from_garmin("Run")


class TestFromStrava:
    def test_round_trips_every_key(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        for src, dst in sport_map.STRAVA_TO_CANONICAL.items():
            assert sport_map.from_strava(src) == dst

    def test_none_passes_through(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        assert sport_map.from_strava(None) is None

    def test_unknown_raises_rather_than_returning_none(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        with pytest.raises(sport_map.UnmappedSportError):
            sport_map.from_strava("Kitesurf")

    @pytest.mark.parametrize(
        ("strava", "canonical"),
        [
            ("Run", "running"),
            ("TrailRun", "running"),
            ("Ride", "cycling"),
            ("WeightTraining", "training"),
            ("Workout", "generic"),
            ("Pickleball", "racket"),
            ("Swim", "swimming"),
        ],
    )
    def test_the_non_mechanical_mappings(self, unified_lane, strava, canonical):
        """
        The cases that cannot be derived by case conversion, and so are the
        ones most likely to be broken by a careless edit. `TrailRun` collapsing
        to `running` is deliberate — the distinction survives in
        `strava_sport_type` on the unified view.
        """
        _, _, sport_map, _ = unified_lane
        assert sport_map.from_strava(strava) == canonical


class TestSqlCaseExpressions:
    """
    The unified view maps sports in SQL, not Python. These execute the
    generated CASE against a VALUES list so the two paths cannot drift.
    """

    def test_garmin_case_matches_the_python_helper(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        con = duckdb.connect(":memory:")
        case = sport_map.garmin_case("v.sport")
        rows = ", ".join(f"('{s}')" for s in sport_map.GARMIN_TO_CANONICAL)
        got = con.execute(
            f"SELECT v.sport, {case} FROM (VALUES {rows}) AS v(sport)"
        ).fetchall()
        for src, mapped in got:
            assert mapped == sport_map.from_garmin(src)
        con.close()

    def test_strava_case_matches_the_python_helper(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        con = duckdb.connect(":memory:")
        case = sport_map.strava_case("v.sport_type")
        rows = ", ".join(f"('{s}')" for s in sport_map.STRAVA_TO_CANONICAL)
        got = con.execute(
            f"SELECT v.sport_type, {case} FROM (VALUES {rows}) AS v(sport_type)"
        ).fetchall()
        for src, mapped in got:
            assert mapped == sport_map.from_strava(src)
        con.close()

    def test_sql_case_yields_null_for_an_unmapped_value(self, unified_lane):
        """
        The SQL path cannot raise, so it returns NULL — which is precisely why
        `db._assert_sports_mapped` exists to catch it at registration time.
        """
        _, _, sport_map, _ = unified_lane
        con = duckdb.connect(":memory:")
        case = sport_map.garmin_case("v.sport")
        got = con.execute(
            f"SELECT {case} FROM (VALUES ('paragliding')) AS v(sport)"
        ).fetchone()[0]
        assert got is None
        con.close()


class TestUnmappedReport:
    def test_lists_only_the_unknown_values(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        report = sport_map.unmapped_report(
            ["running", "paragliding"], ["Run", "Kitesurf"]
        )
        joined = " ".join(report)
        assert "paragliding" in joined
        assert "Kitesurf" in joined
        assert "running" not in joined
        assert "'Run'" not in joined

    def test_empty_when_everything_maps(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        assert sport_map.unmapped_report(["running"], ["Run"]) == []

    def test_ignores_nones(self, unified_lane):
        _, _, sport_map, _ = unified_lane
        assert sport_map.unmapped_report([None], [None]) == []
