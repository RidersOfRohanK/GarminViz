"""
Rolling-mileage analytics over the local Strava DuckDB database.

All queries are pure DuckDB window functions — zero new packages.

Public API
----------
rolling_mileage(sport_types, unit)
    Daily mileage + 7 / 28 / 90 day rolling sums.
    Returns a pd.DataFrame; one row per day that had at least one activity.

rolling_mileage_by_sport(unit)
    Same windows, broken out per sport_type.

print_rolling_mileage(...)
    Pretty-print a tail of the rolling mileage table.

Usage
-----
    from analytics import rolling_mileage, print_rolling_mileage

    # All sports, miles (default)
    df = rolling_mileage()

    # Runs only
    df = rolling_mileage(["Run", "TrailRun"])

    # Kilometres
    df = rolling_mileage(unit="km")

    # Per-sport breakdown
    from analytics import rolling_mileage_by_sport
    df = rolling_mileage_by_sport(unit="km")

    # Print last 30 days to stdout
    print_rolling_mileage()

CLI
---
    python analytics.py
    python analytics.py --sport Run TrailRun
    python analytics.py --unit km --tail 60
    python analytics.py --by-sport
"""

from __future__ import annotations

import argparse

import pandas as pd

from db import conn

# ── Constants ─────────────────────────────────────────────────

_DIST = {
    "mi": "distance / 1609.344",
    "km": "distance / 1000.0",
}

# RANGE window bounds: we want N-day windows, so the interval is N-1 days back.
# e.g. a 7-day window covers today + 6 previous days → INTERVAL '6' DAY PRECEDING
_WINDOWS = {
    "rolling_7d": "INTERVAL '6'  DAY",
    "rolling_28d": "INTERVAL '27' DAY",
    "rolling_90d": "INTERVAL '89' DAY",
}


# ── Core queries ──────────────────────────────────────────────


def rolling_mileage(
    sport_types: list[str] | None = None,
    unit: str = "mi",
) -> pd.DataFrame:
    """
    Compute daily and rolling (7 / 28 / 90 day) mileage across all selected sports.

    Parameters
    ----------
    sport_types : Strava sport_type strings, e.g. ["Run", "TrailRun", "Ride"].
                  None → all sports with distance > 0.
    unit        : "mi" (default) or "km".

    Returns
    -------
    pd.DataFrame
        Columns: date, daily, rolling_7d, rolling_28d, rolling_90d
        • date       – calendar date of the activity day
        • daily      – total distance that day (unit)
        • rolling_7d  – sum of the preceding 7 days including today
        • rolling_28d – sum of the preceding 28 days including today
        • rolling_90d – sum of the preceding 90 days including today
        All distance values rounded to 2 dp.
    """
    _validate(unit, sport_types)
    dist_expr = _DIST[unit]
    sport_filter = _sport_filter(sport_types)

    sql = f"""
        WITH daily AS (
            SELECT
                start_date_local::DATE AS date,
                SUM({dist_expr})       AS daily
            FROM activities
            WHERE distance > 0
              {sport_filter}
            GROUP BY date
        )
        SELECT
            date,
            ROUND(daily, 2) AS daily,
            ROUND(SUM(daily) OVER (
                ORDER BY date
                RANGE BETWEEN {_WINDOWS["rolling_7d"]}  PRECEDING AND CURRENT ROW
            ), 2) AS rolling_7d,
            ROUND(SUM(daily) OVER (
                ORDER BY date
                RANGE BETWEEN {_WINDOWS["rolling_28d"]} PRECEDING AND CURRENT ROW
            ), 2) AS rolling_28d,
            ROUND(SUM(daily) OVER (
                ORDER BY date
                RANGE BETWEEN {_WINDOWS["rolling_90d"]} PRECEDING AND CURRENT ROW
            ), 2) AS rolling_90d
        FROM daily
        ORDER BY date
    """

    return conn.execute(sql).df()


def rolling_mileage_by_sport(unit: str = "mi") -> pd.DataFrame:
    """
    Same rolling windows as rolling_mileage(), but split by sport_type.

    Returns
    -------
    pd.DataFrame
        Columns: date, sport_type, daily, rolling_7d, rolling_28d, rolling_90d
        Ordered by (date, sport_type).
    """
    _validate(unit)
    dist_expr = _DIST[unit]

    sql = f"""
        WITH daily AS (
            SELECT
                start_date_local::DATE AS date,
                sport_type,
                SUM({dist_expr})       AS daily
            FROM activities
            WHERE distance > 0
            GROUP BY date, sport_type
        )
        SELECT
            date,
            sport_type,
            ROUND(daily, 2) AS daily,
            ROUND(SUM(daily) OVER (
                PARTITION BY sport_type
                ORDER BY date
                RANGE BETWEEN {_WINDOWS["rolling_7d"]}  PRECEDING AND CURRENT ROW
            ), 2) AS rolling_7d,
            ROUND(SUM(daily) OVER (
                PARTITION BY sport_type
                ORDER BY date
                RANGE BETWEEN {_WINDOWS["rolling_28d"]} PRECEDING AND CURRENT ROW
            ), 2) AS rolling_28d,
            ROUND(SUM(daily) OVER (
                PARTITION BY sport_type
                ORDER BY date
                RANGE BETWEEN {_WINDOWS["rolling_90d"]} PRECEDING AND CURRENT ROW
            ), 2) AS rolling_90d
        FROM daily
        ORDER BY date, sport_type
    """

    return conn.execute(sql).df()


# ── Pretty printer ────────────────────────────────────────────


def print_rolling_mileage(
    sport_types: list[str] | None = None,
    unit: str = "mi",
    tail: int = 30,
) -> None:
    """Print the last *tail* rows of rolling mileage to stdout."""
    df = rolling_mileage(sport_types=sport_types, unit=unit)

    sport_label = ", ".join(sport_types) if sport_types else "all sports"
    print(f"\n── Rolling mileage  ({sport_label} · {unit}) ─────────────────")
    print(f"  {'Date':<12} {'Daily':>9} {'7 day':>9} {'28 day':>9} {'90 day':>9}")
    print("  " + "─" * 50)

    for _, row in df.tail(tail).iterrows():
        print(
            f"  {str(row['date']):<12}"
            f"  {row['daily']:>8.2f}"
            f"  {row['rolling_7d']:>8.2f}"
            f"  {row['rolling_28d']:>8.2f}"
            f"  {row['rolling_90d']:>8.2f}"
        )

    date_range = (
        f"{str(df['date'].min())} → {str(df['date'].max())}"
        if not df.empty
        else "no data"
    )
    print(f"\n  Showing last {min(tail, len(df))} of {len(df):,} days  ({date_range})")
    print(f"  All values in {unit}.\n")


def print_rolling_mileage_by_sport(unit: str = "mi", tail: int = 30) -> None:
    """Print per-sport rolling mileage (last *tail* rows per sport)."""
    df = rolling_mileage_by_sport(unit=unit)
    if df.empty:
        print("No data found.")
        return

    for sport, group in df.groupby("sport_type"):
        print(f"\n── {sport} ({unit}) ───────────────────────────────────")
        print(f"  {'Date':<12} {'Daily':>9} {'7 day':>9} {'28 day':>9} {'90 day':>9}")
        print("  " + "─" * 50)
        for _, row in group.tail(tail).iterrows():
            print(
                f"  {str(row['date']):<12}"
                f"  {row['daily']:>8.2f}"
                f"  {row['rolling_7d']:>8.2f}"
                f"  {row['rolling_28d']:>8.2f}"
                f"  {row['rolling_90d']:>8.2f}"
            )
        print(f"  ({len(group):,} days total)")


# ── Helpers ───────────────────────────────────────────────────


def _validate(unit: str, sport_types: list[str] | None = None) -> None:
    if unit not in _DIST:
        raise ValueError(f"unit must be 'mi' or 'km', got {unit!r}")
    if sport_types is not None and not isinstance(sport_types, list):
        raise TypeError("sport_types must be a list of strings or None")


def _sport_filter(sport_types: list[str] | None) -> str:
    if not sport_types:
        return ""
    quoted = ", ".join(f"'{s}'" for s in sport_types)
    return f"AND sport_type IN ({quoted})"


# ── CLI ───────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Print rolling mileage from local Strava DB"
    )
    parser.add_argument(
        "--sport",
        nargs="*",
        metavar="SPORT_TYPE",
        help="Filter to specific sport types, e.g. --sport Run TrailRun",
    )
    parser.add_argument(
        "--unit",
        choices=["mi", "km"],
        default="mi",
        help="Distance unit (default: mi)",
    )
    parser.add_argument(
        "--tail",
        type=int,
        default=30,
        metavar="N",
        help="Number of most-recent days to show (default: 30)",
    )
    parser.add_argument(
        "--by-sport",
        action="store_true",
        help="Break results out per sport_type",
    )
    args = parser.parse_args()

    if args.by_sport:
        print_rolling_mileage_by_sport(unit=args.unit, tail=args.tail)
    else:
        print_rolling_mileage(
            sport_types=args.sport,
            unit=args.unit,
            tail=args.tail,
        )
