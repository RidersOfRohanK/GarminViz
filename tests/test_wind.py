"""
Tests for the wind geometry and physics in `analytics`. Pure functions, so no
database: the parts most likely to be silently wrong are a flipped sign (wind
FROM vs TO, headwind vs tailwind) and the drag model's asymmetry.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

import analytics


class TestHeading:
    @pytest.mark.parametrize(
        "dlat, dlon, expected",
        [(0.01, 0, 0), (0, 0.01, 90), (-0.01, 0, 180), (0, -0.01, 270)],
        ids=["north", "east", "south", "west"],
    )
    def test_compass_points(self, dlat, dlon, expected):
        h = analytics.heading_deg(41.88, -87.63, 41.88 + dlat, -87.63 + dlon)
        assert min(abs(h - expected), 360 - abs(h - expected)) < 0.1

    def test_is_vectorised(self):
        h = analytics.heading_deg(
            np.array([0, 0]), np.array([0, 0]), np.array([1, 0]), np.array([0, 1])
        )
        assert h == pytest.approx([0, 90], abs=0.01)


class TestWindComponents:
    """Meteorological convention: direction is where the wind blows FROM."""

    def test_running_into_a_north_wind_is_a_headwind(self):
        head, cross = analytics.wind_components(5.0, 0.0, 0.0)  # from N, running N
        assert (head, cross) == pytest.approx((5.0, 0.0), abs=1e-9)

    def test_running_away_from_it_is_a_tailwind(self):
        head, _ = analytics.wind_components(5.0, 0.0, 180.0)
        assert head == pytest.approx(-5.0)

    def test_side_on_is_all_crosswind(self):
        head, cross = analytics.wind_components(5.0, 0.0, 90.0)
        assert head == pytest.approx(0.0, abs=1e-9)
        assert cross == pytest.approx(5.0)

    def test_crosswind_is_unsigned(self):
        _, left = analytics.wind_components(5.0, 0.0, 90.0)
        _, right = analytics.wind_components(5.0, 0.0, 270.0)
        assert left == right == pytest.approx(5.0)


class TestStillAirSpeed:
    def test_no_wind_changes_nothing(self):
        assert analytics.still_air_speed(3.0, 0.0) == pytest.approx(3.0)

    def test_a_headwind_costs_like_running_faster(self):
        assert analytics.still_air_speed(3.0, 2.0) > 3.0

    def test_a_tailwind_costs_like_running_slower(self):
        assert analytics.still_air_speed(3.0, -2.0) < 3.0

    def test_headwind_costs_more_than_tailwind_gives(self):
        """Drag is quadratic in air speed — the asymmetry Pugh measured."""
        v = 3.0
        cost = analytics.still_air_speed(v, 2.0) - v
        gift = v - analytics.still_air_speed(v, -2.0)
        assert cost > gift > 0

    def test_matches_the_power_balance(self):
        v, w = 3.2, 1.5
        u = analytics.still_air_speed(v, w)
        k, cr = analytics.AIR_K, analytics.COST_OF_RUNNING
        assert u * (cr + k * u * u) == pytest.approx(v * (cr + k * (v + w) ** 2))

    def test_pugh_calibration(self):
        """At 5 m/s in still air, air resistance is 7.8% of the cost."""
        aero = analytics.AIR_K * 25
        assert aero / (analytics.COST_OF_RUNNING + aero) == pytest.approx(0.078)

    def test_is_vectorised(self):
        u = analytics.still_air_speed(
            np.array([3.0, 3.0, 3.0]), np.array([-1.0, 0.0, 1.0])
        )
        assert u[1] == pytest.approx(3.0)
        assert u[0] < u[1] < u[2]


class TestCostAndVerdict:
    def test_cost_is_positive_into_the_wind(self):
        rw = pd.DataFrame({"speed_ms": [3.0, 3.0], "still_air_speed_ms": [3.2, 2.9]})
        cost = analytics.wind_cost_sec(rw, "mi")
        assert cost.iloc[0] > 0 > cost.iloc[1]

    def check(self, lo, hi, est=0.0, model=-1.4):
        return {
            "headwind_ci": [lo, hi],
            "headwind_pct_per_ms": est,
            "model_pct_per_ms": model,
        }

    def test_interval_around_zero_excluding_the_model(self):
        v = analytics.wind_verdict(self.check(-0.1, 0.4))
        assert "does not confirm" in v and "rules out" in v

    def test_interval_around_zero_including_the_model(self):
        v = analytics.wind_verdict(self.check(-2.0, 0.5))
        assert "does not confirm" in v and "rules out" not in v

    def test_negative_interval_containing_the_model_confirms(self):
        assert "confirms" in analytics.wind_verdict(self.check(-2.0, -0.8))

    def test_negative_interval_missing_the_model(self):
        v = analytics.wind_verdict(self.check(-0.6, -0.2))
        assert "not the size" in v
