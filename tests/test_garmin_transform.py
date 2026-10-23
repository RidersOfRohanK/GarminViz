"""
Unit tests for `garmin/transform.py`'s derivation helpers.

The elevation smoothing is the interesting one. CLAUDE.md records that a naive
sum of positive altitude deltas overshoots Strava by a median 228 m and invents
~110 m of climb on treadmill runs, because it integrates barometric and GPS
noise. The whole justification for `_rolling_mean` + `_smoothed_ascent_descent`
is that it roughly halves that, so there is a test below that measures exactly
this property rather than just checking the function runs.
"""

from __future__ import annotations

import pytest


def naive_ascent(altitudes: list[float]) -> float:
    """The derivation that was replaced: sum of raw positive deltas."""
    return sum(
        max(0.0, altitudes[i] - altitudes[i - 1]) for i in range(1, len(altitudes))
    )


def records(altitudes, start_ts: int = 1_700_000_000, step: int = 1) -> list[dict]:
    return [
        {"timestamp": start_ts + i * step, "altitude": a}
        for i, a in enumerate(altitudes)
    ]


class TestRollingMean:
    def test_empty_series(self, garmin_lane):
        _, transform = garmin_lane
        assert transform._rolling_mean([], 15) == []

    def test_single_element_is_itself(self, garmin_lane):
        _, transform = garmin_lane
        assert transform._rolling_mean([7.0], 15) == [7.0]

    def test_window_wider_than_series_gives_the_overall_mean(self, garmin_lane):
        """With a half-width past both ends, every point sees every sample."""
        _, transform = garmin_lane
        vals = [1.0, 2.0, 3.0, 4.0]
        out = transform._rolling_mean(vals, 100)
        assert out == pytest.approx([2.5] * 4)

    def test_is_centred_not_trailing(self, garmin_lane):
        """
        A trailing mean would lag the signal. With halfwidth 1 the middle point
        of [0, 3, 0] must average all three neighbours -> 1.0, not just the
        preceding ones.
        """
        _, transform = garmin_lane
        out = transform._rolling_mean([0.0, 3.0, 0.0], 1)
        assert out[1] == pytest.approx(1.0)

    def test_ends_shrink_rather_than_pad(self, garmin_lane):
        """
        Zero-padding the ends would drag the first and last values toward zero
        and invent elevation change. The window must shrink instead.
        """
        _, transform = garmin_lane
        out = transform._rolling_mean([10.0, 10.0, 10.0], 1)
        assert out == pytest.approx([10.0, 10.0, 10.0])

    def test_halfwidth_zero_is_identity(self, garmin_lane):
        _, transform = garmin_lane
        vals = [1.0, 5.0, 2.0]
        assert transform._rolling_mean(vals, 0) == pytest.approx(vals)

    def test_preserves_length(self, garmin_lane):
        _, transform = garmin_lane
        for n in (1, 2, 5, 40):
            assert len(transform._rolling_mean([1.0] * n, 15)) == n


class TestSmoothedAscentDescent:
    def test_monotonic_climb_loses_half_a_window_at_each_end(self, garmin_lane):
        """
        A straight 100 m ramp over 101 points comes back as 85 m, not 100 m.

        This is the shrinking window, not a bug. The centred mean at index 0
        averages samples 0..15, giving 7.5 rather than 0, and the last point
        averages 85..100, giving 92.5 — so the smoothed series spans 7.5..92.5
        and the integrated rise is 85. The loss is roughly
        `halfwidth * slope` at each end, a few metres on a real activity.

        Pinned deliberately: padding the ends to "fix" this would invent
        elevation change instead, which is worse. All three elevation methods
        still read high against Strava (CLAUDE.md: +73 m median for this one),
        so noise integration dominates this end effect by an order of
        magnitude.
        """
        _, transform = garmin_lane
        ascent, descent = transform._smoothed_ascent_descent(
            records([float(i) for i in range(101)])
        )
        assert ascent == pytest.approx(85.0, abs=1e-6)
        assert descent == pytest.approx(0.0, abs=1e-6)

    def test_monotonic_descent_is_reported_as_descent(self, garmin_lane):
        """Mirror of the climb case, same end effect: 100 m fall -> 85 m."""
        _, transform = garmin_lane
        ascent, descent = transform._smoothed_ascent_descent(
            records([float(100 - i) for i in range(101)])
        )
        assert ascent == pytest.approx(0.0, abs=1e-6)
        assert descent == pytest.approx(85.0, abs=1e-6)

    def test_ascent_and_descent_are_symmetric_for_an_out_and_back(self, garmin_lane):
        """A profile that returns to its start must gain what it loses."""
        _, transform = garmin_lane
        up = [float(i) for i in range(60)]
        profile = up + up[::-1]
        ascent, descent = transform._smoothed_ascent_descent(records(profile))
        assert ascent == pytest.approx(descent, abs=1e-6)

    def test_flat_series_is_zero_zero(self, garmin_lane):
        _, transform = garmin_lane
        assert transform._smoothed_ascent_descent(records([250.0] * 60)) == (0.0, 0.0)

    def test_fewer_than_two_altitude_points_gives_none(self, garmin_lane):
        """
        None, not 0.0 — "no altitude recorded" and "no climb" are different
        facts, and conflating them is what made the old prototype query report
        0.0 m of treadmill ascent for activities that had no altimeter data.
        """
        _, transform = garmin_lane
        assert transform._smoothed_ascent_descent([]) == (None, None)
        assert transform._smoothed_ascent_descent(records([100.0])) == (None, None)

    def test_records_with_null_altitude_are_skipped(self, garmin_lane):
        _, transform = garmin_lane
        rows = records([100.0, 110.0])
        rows.insert(1, {"timestamp": rows[0]["timestamp"] + 1, "altitude": None})
        ascent, descent = transform._smoothed_ascent_descent(rows)
        assert ascent is not None and descent is not None

    def test_null_timestamp_rows_are_skipped(self, garmin_lane):
        """
        The 999 m row must not reach the series. If it did, the smoothed range
        would be enormous; with it dropped we are left with two 100/110 points,
        which a 31-wide window flattens to a single mean -> 0 ascent.
        """
        _, transform = garmin_lane
        rows = records([100.0, 110.0]) + [{"timestamp": None, "altitude": 999.0}]
        assert transform._smoothed_ascent_descent(rows) == (0.0, 0.0)

    def test_series_shorter_than_the_window_flattens_to_zero(self, garmin_lane):
        """
        Two points 10 m apart report no ascent, because a 31-point window
        covers both and averages them to the same value. Real activities are
        thousands of samples long, so this only bites on degenerate input —
        but it is why "ascent is 0" and "no altitude data" (None) have to stay
        distinguishable.
        """
        _, transform = garmin_lane
        assert transform._smoothed_ascent_descent(records([100.0, 110.0])) == (
            0.0,
            0.0,
        )

    def test_out_of_order_records_are_sorted_by_timestamp(self, garmin_lane):
        """
        The function sorts internally, so shuffled input must give the same
        answer as ordered input — otherwise ascent depends on row order in
        Parquet.
        """
        _, transform = garmin_lane
        ordered = records([float(i) for i in range(50)])
        shuffled = list(reversed(ordered))
        assert transform._smoothed_ascent_descent(
            shuffled
        ) == transform._smoothed_ascent_descent(ordered)

    def test_sawtooth_noise_is_largely_filtered_out(self, garmin_lane):
        """
        The entire justification for the smoothing. A flat walk carrying +/-1 m
        of sensor jitter has no real climb at all, but the naive sum of
        positive deltas reports 300 m of it. The smoothed derivation reports
        ~9 m — a 30x reduction.

        The assertion is on the ratio rather than an absolute value, because
        the residual scales with the jitter amplitude and window width.
        """
        _, transform = garmin_lane
        jitter = [250.0 + (1.0 if i % 2 else -1.0) for i in range(300)]

        naive = naive_ascent(jitter)
        assert naive > 100.0  # the problem being solved

        ascent, _ = transform._smoothed_ascent_descent(records(jitter))
        assert ascent < naive / 20
        assert naive / ascent > 20

    def test_a_real_hill_survives_the_filter(self, garmin_lane):
        """
        Smoothing must not erase genuine terrain. A 60 m rise over 121 samples
        with jitter on top reports 52.5 m — the 7.5 m lost at each end is the
        window effect pinned above, not noise rejection eating real climb.
        """
        _, transform = garmin_lane
        profile = [200.0 + i * 0.5 + (0.8 if i % 2 else -0.8) for i in range(121)]
        ascent, _ = transform._smoothed_ascent_descent(records(profile))
        assert ascent == pytest.approx(52.5, abs=0.5)
        assert ascent > 0.8 * (profile[-1] - profile[0])


class TestTrackGeometry:
    def test_start_and_end_follow_timestamp_order_not_list_order(self, garmin_lane):
        """
        Parquet row order is not guaranteed, so the first point must be chosen
        by timestamp. Here the earliest row is last in the list.
        """
        _, transform = garmin_lane
        rows = [
            {"timestamp": 200, "lat": 2.0, "lon": 20.0},
            {"timestamp": 300, "lat": 3.0, "lon": 30.0},
            {"timestamp": 100, "lat": 1.0, "lon": 10.0},
        ]
        geom = transform._track_geometry(rows)
        assert (geom["start_lat"], geom["start_lon"]) == (1.0, 10.0)
        assert (geom["end_lat"], geom["end_lon"]) == (3.0, 30.0)

    def test_bounding_box_corners(self, garmin_lane):
        _, transform = garmin_lane
        rows = [
            {"timestamp": 1, "lat": 43.0, "lon": -89.5},
            {"timestamp": 2, "lat": 43.2, "lon": -89.1},
            {"timestamp": 3, "lat": 42.9, "lon": -89.9},
        ]
        geom = transform._track_geometry(rows)
        assert geom["bbox_north"] == 43.2
        assert geom["bbox_south"] == 42.9
        assert geom["bbox_east"] == -89.1
        assert geom["bbox_west"] == -89.9

    def test_no_gps_gives_empty_dict(self, garmin_lane):
        """
        An empty dict, not a dict of Nones — the caller tests truthiness to
        decide whether to fall back to the session's own corners.
        """
        _, transform = garmin_lane
        assert transform._track_geometry([]) == {}
        assert (
            transform._track_geometry([{"timestamp": 1, "lat": None, "lon": None}])
            == {}
        )

    def test_rows_with_partial_coordinates_are_skipped(self, garmin_lane):
        _, transform = garmin_lane
        rows = [
            {"timestamp": 1, "lat": 43.0, "lon": None},
            {"timestamp": 2, "lat": None, "lon": -89.0},
            {"timestamp": 3, "lat": 43.5, "lon": -89.5},
        ]
        geom = transform._track_geometry(rows)
        assert (geom["start_lat"], geom["start_lon"]) == (43.5, -89.5)
        assert geom["bbox_north"] == geom["bbox_south"] == 43.5

    def test_single_point_track(self, garmin_lane):
        _, transform = garmin_lane
        geom = transform._track_geometry([{"timestamp": 1, "lat": 1.0, "lon": 2.0}])
        assert geom["start_lat"] == geom["end_lat"] == 1.0
        assert geom["bbox_north"] == geom["bbox_south"] == 1.0
