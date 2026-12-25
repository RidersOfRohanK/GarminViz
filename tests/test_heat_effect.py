"""
Tests for `analytics.heat_effect`, the dew-point analysis behind the dashboard's
heat panel. It takes a frame, so these need no database.
"""

from __future__ import annotations

import pandas as pd
import pytest

import analytics


def frame(dew_f: list[float], rel: list[float | None], temp_f: float = 70.0):
    return pd.DataFrame(
        {
            "dew_point_f": dew_f,
            "ef_vs_baseline_pct": rel,
            "temperature_f": [temp_f] * len(dew_f),
        }
    )


class TestSlope:
    def test_efficiency_falling_with_dew_point_gives_a_negative_slope(self):
        dew = [40 + i for i in range(30)]
        rel = [5 - 0.4 * (d - 40) for d in dew]  # -0.4% per °F = -4% per 10°F
        h = analytics.heat_effect(frame(dew, rel))
        assert h["slope_pct_per_10f"] == pytest.approx(-4.0)
        assert h["n"] == 30

    def test_too_few_runs_gives_no_slope(self):
        h = analytics.heat_effect(frame([50.0] * 19, [1.0] * 19))
        assert h["slope_pct_per_10f"] is None

    def test_runs_without_efficiency_do_not_count(self):
        dew = [40 + i for i in range(30)]
        rel = [1.0] * 20 + [None] * 10
        assert analytics.heat_effect(frame(dew, rel))["n"] == 20


class TestBands:
    def band(self, h, label):
        return next(b for b in h["bands"] if b["label"] == label)

    def test_edges_are_lower_inclusive(self):
        """50 °F belongs to 50–55, not to the comfortable band below it."""
        h = analytics.heat_effect(frame([49.9, 50.0, 54.9, 55.0], [1, 2, 3, 4]))
        assert self.band(h, "< 50°F")["runs"] == 1
        assert self.band(h, "50–55°F")["runs"] == 2
        assert self.band(h, "55–60°F")["runs"] == 1

    def test_open_ended_top_band(self):
        h = analytics.heat_effect(frame([80.0, 95.0], [1, 1]))
        assert self.band(h, "75°F +")["runs"] == 2

    def test_median_needs_three_steady_runs(self):
        h = analytics.heat_effect(
            frame([52, 52, 62, 62, 62], [-1.0, -3.0, -2.0, -4.0, -9.0])
        )
        assert self.band(h, "50–55°F")["ef_vs_baseline_pct"] is None
        assert self.band(h, "60–65°F")["ef_vs_baseline_pct"] == pytest.approx(-4.0)

    def test_runs_count_every_run_with_steady_only_with_ef(self):
        h = analytics.heat_effect(frame([52, 52, 52], [1.0, None, None]))
        b = self.band(h, "50–55°F")
        assert (b["runs"], b["with_ef"]) == (3, 1)

    def test_bands_cover_the_whole_scale_without_gaps(self):
        edges = [
            (b["lo"], b["hi"]) for b in analytics.heat_effect(frame([60], [0]))["bands"]
        ]
        assert edges[0][0] is None and edges[-1][1] is None
        assert all(a[1] == b[0] for a, b in zip(edges, edges[1:]))
