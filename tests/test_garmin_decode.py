"""
Unit tests for `garmin/decode.py`'s normalisation helpers.

These are the functions that enforce the unit contract documented in CLAUDE.md
— Garmin epoch to Unix epoch, semicircles to degrees — so a regression here
silently corrupts every downstream timestamp or coordinate.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest

# Seconds between the Unix epoch and the Garmin epoch (1989-12-31 00:00 UTC).
GARMIN_EPOCH_OFFSET = 631_065_600

# A real coordinate pair from the archive: Madison, WI.
MADISON_LAT_SEMI = 513_809_559
MADISON_LON_SEMI = -1_066_643_796


class TestGarminTsToEpoch:
    def test_raw_int_adds_the_garmin_epoch_offset(self, garmin_lane):
        """FIT timestamps count from 1989-12-31, not 1970."""
        decode, _ = garmin_lane
        assert decode._garmin_ts_to_epoch(0) == GARMIN_EPOCH_OFFSET
        assert decode._garmin_ts_to_epoch(1_000) == GARMIN_EPOCH_OFFSET + 1_000

    def test_aware_datetime_passes_through_as_utc(self, garmin_lane):
        decode, _ = garmin_lane
        dt = datetime(2024, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
        assert decode._garmin_ts_to_epoch(dt) == int(dt.timestamp())

    def test_naive_datetime_is_treated_as_utc(self, garmin_lane):
        """
        A naive datetime must not be read in local time, or every activity
        shifts by the machine's offset.
        """
        decode, _ = garmin_lane
        naive = datetime(2024, 3, 1, 12, 0, 0)
        aware = naive.replace(tzinfo=timezone.utc)
        assert decode._garmin_ts_to_epoch(naive) == int(aware.timestamp())

    def test_none_and_garbage_give_none(self, garmin_lane):
        decode, _ = garmin_lane
        assert decode._garmin_ts_to_epoch(None) is None
        assert decode._garmin_ts_to_epoch("not a timestamp") is None


class TestSemicirclesToDegrees:
    def test_known_coordinates(self, garmin_lane):
        """513809559 / -1066643796 is Madison, WI — 43.07, -89.40."""
        decode, _ = garmin_lane
        assert decode._semicircles_to_degrees(MADISON_LAT_SEMI) == pytest.approx(
            43.07, abs=0.01
        )
        assert decode._semicircles_to_degrees(MADISON_LON_SEMI) == pytest.approx(
            -89.40, abs=0.01
        )

    def test_zero_and_none(self, garmin_lane):
        decode, _ = garmin_lane
        assert decode._semicircles_to_degrees(0) == 0.0
        assert decode._semicircles_to_degrees(None) is None

    def test_scale_factor_is_180_over_2_pow_31(self, garmin_lane):
        decode, _ = garmin_lane
        assert decode._semicircles_to_degrees(2**31) == pytest.approx(180.0)


class TestCoord:
    """
    `_coord` handles the SDK returning either degrees or raw semicircles for
    the same field, depending on device. Anything beyond +/-180 cannot be a
    degree value, so it is treated as semicircles.
    """

    def test_degrees_pass_through_untouched(self, garmin_lane):
        decode, _ = garmin_lane
        assert decode._coord(43.07) == pytest.approx(43.07)
        assert decode._coord(-89.40) == pytest.approx(-89.40)

    def test_out_of_range_is_converted_from_semicircles(self, garmin_lane):
        decode, _ = garmin_lane
        assert decode._coord(MADISON_LAT_SEMI) == pytest.approx(43.07, abs=0.01)
        assert decode._coord(MADISON_LON_SEMI) == pytest.approx(-89.40, abs=0.01)

    def test_boundary_180_is_treated_as_degrees(self, garmin_lane):
        """The guard is `abs(v) > 180`, so exactly 180 is a valid longitude."""
        decode, _ = garmin_lane
        assert decode._coord(180.0) == pytest.approx(180.0)
        assert decode._coord(-180.0) == pytest.approx(-180.0)

    def test_none_nan_and_garbage_give_none(self, garmin_lane):
        decode, _ = garmin_lane
        assert decode._coord(None) is None
        assert decode._coord(float("nan")) is None
        assert decode._coord(float("inf")) is None
        assert decode._coord("abc") is None


class TestSafeCoercions:
    def test_safe_float_rejects_nan_and_inf(self, garmin_lane):
        """NaN/inf would propagate into Parquet and poison any aggregate."""
        decode, _ = garmin_lane
        assert decode._safe_float(float("nan")) is None
        assert decode._safe_float(float("inf")) is None
        assert decode._safe_float(float("-inf")) is None

    def test_safe_float_passes_real_numbers(self, garmin_lane):
        decode, _ = garmin_lane
        assert decode._safe_float(3) == 3.0
        assert decode._safe_float("2.5") == 2.5
        assert decode._safe_float(0) == 0.0

    def test_safe_float_none_and_garbage(self, garmin_lane):
        decode, _ = garmin_lane
        assert decode._safe_float(None) is None
        assert decode._safe_float("abc") is None

    def test_safe_int_truncates_and_guards(self, garmin_lane):
        decode, _ = garmin_lane
        assert decode._safe_int(3.7) == 3
        assert decode._safe_int("5") == 5
        assert decode._safe_int(None) is None
        assert decode._safe_int("abc") is None

    def test_safe_int_rejects_nan(self, garmin_lane):
        """int(nan) raises ValueError, which _safe_int must absorb."""
        decode, _ = garmin_lane
        assert decode._safe_int(float("nan")) is None

    def test_safe_str(self, garmin_lane):
        decode, _ = garmin_lane
        assert decode._safe_str("running") == "running"
        assert decode._safe_str(5) == "5"
        assert decode._safe_str(None) is None

    def test_safe_int_zero_is_preserved_not_nulled(self, garmin_lane):
        """0 is a legitimate value — a falsy check instead of `is None` would
        turn zero cadence or zero power into a null."""
        decode, _ = garmin_lane
        assert decode._safe_int(0) == 0
        assert decode._safe_float(0.0) == 0.0
        assert not math.isnan(decode._safe_float(0.0))
