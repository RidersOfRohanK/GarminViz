"""
Unit tests for the override-file parser in `unified/links.py`.

`link_overrides.csv` is the one file the unified lane owns, and it is edited by
hand — so malformed input is expected, and has to fail with a message that says
what is wrong rather than silently dropping a row.
"""

from __future__ import annotations

import pytest

SEED_STRAVA_ID = "5364985167"


@pytest.fixture
def overrides_at(tmp_path, monkeypatch, unified_lane):
    """Point `links.OVERRIDES_PATH` at a temp CSV with the given content."""
    _, links, _, _ = unified_lane

    def _write(content: str | None):
        path = tmp_path / "link_overrides.csv"
        if content is not None:
            path.write_text(content, encoding="utf-8")
        monkeypatch.setattr(links, "OVERRIDES_PATH", path)
        return path

    return _write


class TestEnsureOverridesFile:
    def test_creates_the_file_with_its_seed_row(self, overrides_at, unified_lane):
        """
        A fresh checkout gets the one documented exception: the 2021-05-27
        Garmin-origin activity with no FIT counterpart.
        """
        _, links, _, _ = unified_lane
        path = overrides_at(None)
        assert not path.exists()

        links.ensure_overrides_file()

        assert path.exists()
        rows = links.load_overrides()
        assert len(rows) == 1
        assert rows[0]["action"] == "acknowledge"
        assert rows[0]["strava_id"] == SEED_STRAVA_ID
        assert rows[0]["garmin_activity_id"] is None
        assert "no FIT file" in rows[0]["note"]

    def test_does_not_overwrite_an_existing_file(self, overrides_at, unified_lane):
        _, links, _, _ = unified_lane
        overrides_at("action,strava_id,garmin_activity_id,note\n")
        links.ensure_overrides_file()
        assert links.load_overrides() == []


class TestLoadOverrides:
    def test_parses_all_three_actions(self, overrides_at, unified_lane):
        _, links, _, _ = unified_lane
        overrides_at(
            "action,strava_id,garmin_activity_id,note\n"
            "link,111,g-aaa,forced together\n"
            "unlink,222,g-bbb,wrong match\n"
            "acknowledge,333,,no fit exists\n"
        )
        rows = links.load_overrides()
        assert [r["action"] for r in rows] == ["link", "unlink", "acknowledge"]
        assert rows[0]["strava_id"] == "111"
        assert rows[0]["garmin_activity_id"] == "g-aaa"
        assert rows[2]["garmin_activity_id"] is None

    def test_blank_rows_are_skipped(self, overrides_at, unified_lane):
        _, links, _, _ = unified_lane
        overrides_at(
            "action,strava_id,garmin_activity_id,note\n"
            "link,111,g-aaa,ok\n"
            ",,,\n"
            "unlink,222,g-bbb,ok\n"
        )
        assert len(links.load_overrides()) == 2

    def test_comment_rows_are_skipped(self, overrides_at, unified_lane):
        """
        The file carries explanatory notes, so a `#` in the action column is a
        comment rather than an error.
        """
        _, links, _, _ = unified_lane
        overrides_at(
            "action,strava_id,garmin_activity_id,note\n"
            "# the next row is the 2021 anomaly,,,\n"
            "acknowledge,333,,no fit\n"
        )
        rows = links.load_overrides()
        assert len(rows) == 1
        assert rows[0]["action"] == "acknowledge"

    def test_whitespace_is_stripped(self, overrides_at, unified_lane):
        _, links, _, _ = unified_lane
        overrides_at(
            "action,strava_id,garmin_activity_id,note\n"
            "  link  ,  111  ,  g-aaa  ,  padded  \n"
        )
        row = links.load_overrides()[0]
        assert row["action"] == "link"
        assert row["strava_id"] == "111"
        assert row["garmin_activity_id"] == "g-aaa"
        assert row["note"] == "padded"

    def test_unknown_action_raises_with_a_useful_message(
        self, overrides_at, unified_lane
    ):
        """
        A typo like `aknowledge` must not be silently ignored — that would
        reintroduce the invariant failure the row was meant to suppress.
        """
        _, links, _, _ = unified_lane
        overrides_at("action,strava_id,garmin_activity_id,note\naknowledge,333,,typo\n")
        with pytest.raises(ValueError) as exc:
            links.load_overrides()
        assert "aknowledge" in str(exc.value)
        assert "link_overrides.csv" in str(exc.value)

    def test_empty_strings_become_none_not_empty_string(
        self, overrides_at, unified_lane
    ):
        """
        The values go straight into a DuckDB insert where a BIGINT column must
        receive NULL, not ''.
        """
        _, links, _, _ = unified_lane
        overrides_at("action,strava_id,garmin_activity_id,note\nunlink,,,\n")
        row = links.load_overrides()[0]
        assert row["strava_id"] is None
        assert row["garmin_activity_id"] is None
        assert row["note"] == ""

    def test_header_only_file_yields_nothing(self, overrides_at, unified_lane):
        _, links, _, _ = unified_lane
        overrides_at("action,strava_id,garmin_activity_id,note\n")
        assert links.load_overrides() == []

    def test_actions_constant_matches_what_is_accepted(self, unified_lane):
        _, links, _, _ = unified_lane
        assert set(links.ACTIONS) == {"link", "unlink", "acknowledge"}
