"""
Rolling training-load analytics.

This replaces `strava/analytics.py`. That module read the Strava lane alone and
took Strava's sport vocabulary; this one reads the unified store by default,
takes one canonical vocabulary, and keeps the Strava-only numbers reachable as
an explicit *scope* rather than a parallel module with its own CLI.

Three things changed in the move, and they are the whole point of it.

**Coverage.** Strava cannot see the 199 Garmin-only activities — 71 of them
runs, concentrated in 2019 (13) and 2020 (45). Load computed from Strava alone
silently understates those two years. `--scope strava` reproduces the old
numbers when that is genuinely the question.

**Day bucketing.** Windows are built on the **local** calendar day. 28% of
activities fall on a different day in UTC than locally, so UTC bucketing
misplaces every evening session onto the next day. This is why the FIT
`activity.local_timestamp` offset had to be extracted first — before that, the
199 Garmin-only activities had no local time at all and 22 of them bucketed to
the wrong day.

**One sport vocabulary.** Canonical names are Garmin's snake_case, so
`--sport running`, never `--sport Run`. The Strava scope maps its own
`sport_type` through `sport_map` on the way in, so the same argument works
against both scopes.

Lifting is excluded by default and the exclusion is **printed**, never silent:
Garmin and Strava both record the same sessions more than an hour apart, so the
unified view keeps both rows flagged `dedupe_pending`.

All queries are DuckDB window functions — no new packages.

Beyond distance, two physiological models (added 2026-10-25, from ideas.txt):

**Fitness / fatigue / form** (CTL / ATL / TSB). Each activity's stress is
Banister TRIMP from duration and average heart rate, so it works on every sport
with HR, not just running. CTL is a 42-day and ATL a 7-day exponentially
weighted mean of daily stress over a *continuous* calendar — rest days count as
zero, which is the whole difference from the rolling distance windows above.
Lifting is included here, deduplicated by ``session_group`` (one row per
probable session, the highest TRIMP wins), because lifting is real fatigue even
though it carries no distance.

**Aerobic decoupling** (Pa:HR) and **efficiency factor** per run, from
``streams_unified``. The first 10 minutes are dropped as warm-up — HR lags pace
there and inflates the first half's efficiency — and the rest is split at the
halfway point of moving time. Only steady outdoor runs feed the trend: a run
whose halves differ in speed by more than 10% is an interval or progression
session, and the ratio stops meaning aerobic drift.

Public API
----------
rolling_load(sports, unit, scope, ...)       daily + 7/28/90-day rolling distance
rolling_load_by_sport(unit, scope, ...)      the same, per canonical sport
training_load_summary(...)                   per-year view of what Garmin adds
compare_scopes(unit, tolerance)              unified vs Strava-only regression
activity_stress(hr_rest, hr_max)             per-activity TRIMP
fitness_fatigue(hr_rest, hr_max, through)    daily CTL / ATL / TSB
aerobic_decoupling(min_moving_sec, ...)      per-run Pa:HR and efficiency factor
last_run(unit)                               the most recent run, summarised

CLI
---
    python unified/analytics.py
    python unified/analytics.py --sport running
    python unified/analytics.py --unit km --tail 60
    python unified/analytics.py --by-sport
    python unified/analytics.py --summary
    python unified/analytics.py --scope strava         # the old Strava-only view
    python unified/analytics.py --include-lifting
    python unified/analytics.py --compare              # regression check
    python unified/analytics.py --fitness              # CTL / ATL / TSB
    python unified/analytics.py --fitness --hr-rest 52
    python unified/analytics.py --decoupling           # Pa:HR per steady run
    python unified/analytics.py --last-run
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

import sport_map  # noqa: E402
from db import conn  # noqa: E402

# ── Constants ──────────────────────────────────────────────────────────────────

_UNITS = {"mi": 1609.344, "km": 1000.0}

# RANGE bounds include the current row, so an N-day window looks back N-1 days:
# a 7-day window is today plus the 6 before it.
_WINDOWS = {
    "rolling_7d": "INTERVAL '6'  DAY",
    "rolling_28d": "INTERVAL '27' DAY",
    "rolling_90d": "INTERVAL '89' DAY",
}

SCOPES = ("unified", "strava")

# Banister TRIMP: minutes × HRr × A·e^(B·HRr). These are the coefficients from
# the original male cohort; the female-cohort values are A=0.86, B=1.67. The
# choice scales every day by roughly the same factor, so it moves the absolute
# numbers but barely the shape of CTL/ATL/TSB.
_TRIMP_A, _TRIMP_B = 0.64, 1.92

# Resting HR is not in either lane — daily monitoring is deliberately not
# ingested — so it is an assumption, overridable with --hr-rest. Max HR is
# measured: the 99th percentile of per-activity max_hr, which ignores the odd
# optical-sensor spike that a plain MAX would take.
DEFAULT_HR_REST = 55.0

_CTL_DAYS, _ATL_DAYS = 42, 7

# Aerobic decoupling thresholds. 5% is the conventional line between a run the
# aerobic system handled and one it did not (Friel, TrainingPeaks).
_WARMUP_SEC = 600
_DECOUPLING_LIMIT_PCT = 5.0
_STEADY_SPEED_DIFF = 0.10
_MOVING_MS = 1.0  # below this the sample is a stop, not slow running


class UnknownSportError(ValueError):
    """A requested sport is not in the canonical vocabulary."""


class UnknownScopeError(ValueError):
    """A requested scope is not recognised."""


# ── Scope normalisation ────────────────────────────────────────────────────────
#
# Each scope is reduced to the same four columns — date, sport_canonical,
# distance_m, source — so every query below is written once and works against
# either. This is what lets the Strava-only baseline live here instead of in a
# separate module that drifts.


def _base_sql(scope: str, exclude_lifting: bool) -> str:
    if scope == "unified":
        lifting_clause = "AND NOT dedupe_pending" if exclude_lifting else ""
        return f"""
            SELECT activity_date AS date,
                   sport_canonical,
                   distance_m,
                   source
            FROM   activities_unified_clean
            WHERE  distance_m > 0
              {lifting_clause}
        """

    if scope == "strava":
        # The old strava/analytics.py behaviour: Strava rows only, bucketed by
        # start_date_local. Its sport_type is mapped to canonical on the way in
        # so callers use one vocabulary regardless of scope.
        #
        # There is no dedupe_pending here, so lifting is excluded by canonical
        # sport instead. Not identical to the unified exclusion — it also drops
        # the 4 lifting activities that linked cleanly — but harmless for
        # distance work, since lifting carries no distance and both sides
        # filter distance > 0.
        lifting = ", ".join(f"'{s}'" for s in sorted(sport_map.LIFTING_CANONICAL))
        lifting_clause = (
            f"WHERE sport_canonical NOT IN ({lifting})" if exclude_lifting else ""
        )
        return f"""
            SELECT * FROM (
                SELECT start_date_local::DATE AS date,
                       {sport_map.strava_case("sport_type")} AS sport_canonical,
                       distance AS distance_m,
                       'strava' AS source
                FROM   strava_activities
                WHERE  distance > 0
            )
            {lifting_clause}
        """

    raise UnknownScopeError(f"scope must be one of {SCOPES}, got {scope!r}")


# ── Core queries ───────────────────────────────────────────────────────────────


def rolling_load(
    sports: list[str] | None = None,
    unit: str = "mi",
    scope: str = "unified",
    exclude_lifting: bool = True,
) -> pd.DataFrame:
    """
    Daily and rolling (7 / 28 / 90 day) distance across the selected sports.

    Parameters
    ----------
    sports
        Canonical sport names — Garmin's vocabulary, so ``["running"]`` not
        ``["Run"]``. None means every sport with distance > 0.
    unit
        ``"mi"`` (default) or ``"km"``.
    scope
        ``"unified"`` (default) reads both lanes; ``"strava"`` reproduces the
        Strava-only numbers.
    exclude_lifting
        Drop lifting, which both sources record separately. Leave True for any
        load question.

    Returns
    -------
    pd.DataFrame
        date, daily, rolling_7d, rolling_28d, rolling_90d — one row per day
        with at least one qualifying activity.
    """
    _validate(unit, sports, scope)

    sql = f"""
        WITH base AS ({_base_sql(scope, exclude_lifting)}),
        daily AS (
            SELECT date, SUM(distance_m / {_UNITS[unit]}) AS daily
            FROM   base
            WHERE  TRUE {_sport_filter(sports)}
            GROUP BY date
        )
        SELECT date, ROUND(daily, 2) AS daily, {_window_cols()}
        FROM daily
        ORDER BY date
    """
    return conn.execute(sql).df()


def rolling_load_by_sport(
    unit: str = "mi",
    scope: str = "unified",
    exclude_lifting: bool = True,
) -> pd.DataFrame:
    """Same windows as :func:`rolling_load`, partitioned by canonical sport."""
    _validate(unit, None, scope)

    sql = f"""
        WITH base AS ({_base_sql(scope, exclude_lifting)}),
        daily AS (
            SELECT date, sport_canonical, SUM(distance_m / {_UNITS[unit]}) AS daily
            FROM   base
            GROUP BY date, sport_canonical
        )
        SELECT date, sport_canonical, ROUND(daily, 2) AS daily,
               {_window_cols(partition="PARTITION BY sport_canonical")}
        FROM daily
        ORDER BY date, sport_canonical
    """
    return conn.execute(sql).df()


def training_load_summary(
    sports: list[str] | None = None,
    unit: str = "mi",
    exclude_lifting: bool = True,
) -> pd.DataFrame:
    """
    Per-year coverage: how much distance only Garmin can account for.

    The table that shows what the move to the unified store bought. The
    ``garmin_only_*`` columns are distance no Strava-based analysis can see.
    """
    _validate(unit, sports, "unified")
    d = f"distance_m / {_UNITS[unit]}"

    sql = f"""
        WITH base AS ({_base_sql("unified", exclude_lifting)})
        SELECT YEAR(date)                                       AS year,
               COUNT(*)                                         AS activities,
               SUM(CASE WHEN source = 'garmin_only' THEN 1 ELSE 0 END)
                                                                AS garmin_only_activities,
               ROUND(SUM({d}), 1)                               AS total_distance,
               ROUND(SUM(CASE WHEN source = 'garmin_only' THEN {d} ELSE 0 END), 1)
                                                                AS garmin_only_distance,
               ROUND(100.0 * SUM(CASE WHEN source = 'garmin_only' THEN {d} ELSE 0 END)
                     / NULLIF(SUM({d}), 0), 1)                  AS pct_unseen_by_strava
        FROM base
        WHERE TRUE {_sport_filter(sports)}
        GROUP BY year
        ORDER BY year
    """
    return conn.execute(sql).df()


def compare_scopes(unit: str = "mi", tolerance: float = 0.001) -> pd.DataFrame:
    """
    Unified vs Strava-only daily distance, per day.

    The regression check behind this port. Where Garmin adds nothing the two
    should agree; where it adds something the unified total should be higher by
    precisely the Garmin-only distance and nothing else should move.

    Returns one row per day whose difference is *not* accounted for, so an
    empty frame is the pass condition.

    Every expected difference is subtracted rather than tolerated
    ----------------------------------------------------------------
    Two things make the scopes disagree legitimately, and both are modelled
    explicitly so the tolerance does not have to absorb them:

    * **Coverage** — ``garmin_only_daily``, distance Strava cannot see.
    * **Distance precedence** — ``precedence_delta``, the per-day sum of
      ``garmin.total_distance_m - strava.distance`` over *linked* activities.
      The unified view prefers Garmin's figure while the Strava scope uses
      Strava's; they agree to a median 0.03 m but diverge up to 148 m on two
      outliers, which is precedence working as intended.

    With both subtracted the residual is zero to floating-point precision, so
    the default tolerance is 0.001 rather than a number large enough to hide a
    148 m difference. A non-empty result means something is actually wrong.
    """
    _validate(unit, None, "unified")
    d = f"distance_m / {_UNITS[unit]}"

    sql = f"""
        WITH u AS (
            SELECT date,
                   SUM({d}) AS unified_daily,
                   SUM(CASE WHEN source = 'garmin_only' THEN {d} ELSE 0 END)
                       AS garmin_only_daily
            FROM ({_base_sql("unified", True)}) GROUP BY date
        ),
        s AS (
            SELECT date, SUM({d}) AS strava_daily
            FROM ({_base_sql("strava", True)}) GROUP BY date
        ),
        -- The distance the unified view gains or loses purely by preferring
        -- Garmin's total_distance_m over Strava's distance on linked pairs.
        p AS (
            SELECT au.activity_date AS date,
                   SUM((g.total_distance_m - sa.distance) / {_UNITS[unit]})
                       AS precedence_delta
            FROM   activities_unified_clean au
            JOIN   garmin_activities g
                     ON g.garmin_activity_id = au.garmin_activity_id
            JOIN   strava_activities sa ON sa.id = au.strava_id
            WHERE  au.source = 'both'
              AND  au.distance_m > 0
              AND  NOT au.dedupe_pending
            GROUP BY au.activity_date
        ),
        j AS (
            SELECT COALESCE(u.date, s.date)         AS date,
                   COALESCE(u.unified_daily, 0)     AS unified_daily,
                   COALESCE(s.strava_daily, 0)      AS strava_daily,
                   COALESCE(u.garmin_only_daily, 0) AS garmin_only_daily,
                   COALESCE(p.precedence_delta, 0)  AS precedence_delta
            FROM u
            FULL OUTER JOIN s ON s.date = u.date
            LEFT JOIN p ON p.date = COALESCE(u.date, s.date)
        )
        SELECT date,
               ROUND(unified_daily, 3)     AS unified_daily,
               ROUND(strava_daily, 3)      AS strava_daily,
               ROUND(garmin_only_daily, 3) AS garmin_only_daily,
               ROUND(precedence_delta, 3)  AS precedence_delta,
               ROUND(unified_daily - strava_daily
                     - garmin_only_daily - precedence_delta, 4) AS unexplained
        FROM j
        WHERE ABS(unified_daily - strava_daily
                  - garmin_only_daily - precedence_delta) > {tolerance}
        ORDER BY ABS(unified_daily - strava_daily
                     - garmin_only_daily - precedence_delta) DESC
    """
    return conn.execute(sql).df()


# ── Physiological load ─────────────────────────────────────────────────────────


def observed_hr_max() -> float:
    """99th percentile of per-activity max HR — the measured ceiling."""
    return float(
        conn.execute(
            "SELECT quantile_cont(max_hr, 0.99) FROM activities_unified_clean"
        ).fetchone()[0]
    )


def activity_stress(
    hr_rest: float = DEFAULT_HR_REST,
    hr_max: float | None = None,
) -> pd.DataFrame:
    """
    Banister TRIMP for every activity with an average heart rate.

    One row per probable *session*: rows sharing a ``session_group`` (the
    cross-source lifting pairs) keep only their highest-TRIMP row, so a session
    recorded by both the watch and Hevy is counted once. Every other activity is
    its own group and passes through.

    Returns
    -------
    pd.DataFrame
        activity_uid, activity_date, sport_canonical, name, moving_sec, avg_hr,
        hrr (heart-rate reserve fraction), trimp.
    """
    hr_max = observed_hr_max() if hr_max is None else hr_max
    if hr_max <= hr_rest:
        raise ValueError(f"hr_max ({hr_max}) must exceed hr_rest ({hr_rest})")

    sql = f"""
        WITH a AS (
            SELECT activity_uid, activity_date, sport_canonical, name,
                   moving_sec, avg_hr,
                   COALESCE(session_group, activity_uid::VARCHAR) AS grp,
                   GREATEST(0.0, LEAST(1.0,
                       (avg_hr - {hr_rest}) / ({hr_max} - {hr_rest}))) AS hrr
            FROM   activities_unified_clean
            WHERE  avg_hr IS NOT NULL AND moving_sec > 0
        ),
        t AS (
            SELECT *, moving_sec / 60.0 * hrr
                      * {_TRIMP_A} * exp({_TRIMP_B} * hrr) AS trimp
            FROM a
        )
        SELECT activity_uid, activity_date, sport_canonical, name,
               moving_sec, avg_hr, ROUND(hrr, 3) AS hrr, ROUND(trimp, 1) AS trimp
        FROM t
        QUALIFY row_number() OVER (PARTITION BY grp ORDER BY trimp DESC) = 1
        ORDER BY activity_date
    """
    return conn.execute(sql).df()


def stress_coverage() -> dict:
    """What TRIMP cannot see: activities with no heart rate, by sport."""
    rows = conn.execute("""
        SELECT sport_canonical, COUNT(*)
        FROM   activities_unified_clean
        WHERE  avg_hr IS NULL
        GROUP BY 1 ORDER BY 2 DESC
    """).fetchall()
    return {s: int(n) for s, n in rows}


def fitness_fatigue(
    hr_rest: float = DEFAULT_HR_REST,
    hr_max: float | None = None,
    through: str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """
    Daily fitness (CTL), fatigue (ATL) and form (TSB) from TRIMP.

    The calendar is continuous from the first activity to *through* (default
    today), with rest days as zero load — that is what makes fitness decay
    through a layoff, and why this cannot reuse the rolling-distance frames,
    which carry only active days.

    Form is yesterday's CTL minus yesterday's ATL, the conventional definition:
    how fresh you are walking into today, before today's session.

    The series starts from zero, so the first ~6 weeks of 2019 understate CTL
    while the 42-day average fills. Nothing after that is affected.

    Returns
    -------
    pd.DataFrame
        date, load, ctl, atl, tsb, ramp_7d (CTL change over the past week).
    """
    st = activity_stress(hr_rest, hr_max)
    if st.empty:
        return pd.DataFrame(columns=["date", "load", "ctl", "atl", "tsb", "ramp_7d"])

    daily = st.groupby(pd.to_datetime(st["activity_date"]))["trimp"].sum()
    end = pd.Timestamp(through) if through is not None else pd.Timestamp.today()
    end = max(end.normalize(), daily.index.max())
    load = daily.reindex(pd.date_range(daily.index.min(), end), fill_value=0.0)

    ctl = load.ewm(alpha=1 / _CTL_DAYS, adjust=False).mean()
    atl = load.ewm(alpha=1 / _ATL_DAYS, adjust=False).mean()
    out = pd.DataFrame(
        {
            "date": load.index.date,
            "load": load.round(1).values,
            "ctl": ctl.round(1).values,
            "atl": atl.round(1).values,
            "tsb": (ctl - atl).shift(1).fillna(0).round(1).values,
            "ramp_7d": (ctl - ctl.shift(7)).round(1).values,
        }
    )
    return out


# ── Aerobic decoupling ─────────────────────────────────────────────────────────


def aerobic_decoupling(
    min_moving_sec: int = 1800,
    warmup_sec: int = _WARMUP_SEC,
) -> pd.DataFrame:
    """
    Per-run Pa:HR decoupling and efficiency factor from the streams.

    For each run of at least *min_moving_sec*:

    1. Per-sample ``dt`` is capped at 10 s, matching the time-weighted HR used
       in the Garmin transform, so a paused watch does not weigh one sample as
       minutes of running.
    2. Samples below 1 m/s (stops) and implausible HR are dropped; speed comes
       from the distance stream, which both lanes carry, rather than the speed
       stream, which 30% of Garmin records lack.
    3. The first *warmup_sec* of moving time is discarded.
    4. The remainder splits at its moving-time midpoint. Each half's efficiency
       factor is its speed (m/min) over its time-weighted mean HR.

    ``decoupling_pct = (EF₁ − EF₂) / EF₁ × 100``. Positive means HR drifted up
    relative to pace. ``steady`` marks runs whose halves are within 10% on
    speed, the only ones where the ratio measures aerobic drift rather than a
    workout's structure; ``indoor`` marks treadmill runs, whose pace comes from
    a wrist or footpod estimate.

    Returns
    -------
    pd.DataFrame
        activity_uid, activity_date, name, moving_sec, avg_speed_ms, avg_hr,
        ef, ef_1, ef_2, decoupling_pct, speed_diff_pct, steady, indoor, coupled.
    """
    sql = f"""
        WITH runs AS (
            SELECT activity_uid, activity_date, name, moving_sec,
                   COALESCE(trainer, FALSE)
                     OR COALESCE(garmin_sub_sport = 'treadmill', FALSE) AS indoor
            FROM   activities_unified_clean
            WHERE  sport_canonical = 'running'
              AND  moving_sec >= {int(min_moving_sec)}
              AND  avg_hr IS NOT NULL
        ),
        s AS (
            SELECT st.activity_uid, st.ts_utc, st.heart_rate,
                   LEAST(epoch(lead(st.ts_utc) OVER w) - epoch(st.ts_utc), 10) AS dt,
                   lead(st.distance) OVER w - st.distance AS dd
            FROM   streams_unified st JOIN runs USING (activity_uid)
            WINDOW w AS (PARTITION BY st.activity_uid ORDER BY st.ts_utc)
        ),
        moving AS (
            SELECT *, SUM(dt) OVER (PARTITION BY activity_uid ORDER BY ts_utc) AS cum
            FROM   s
            WHERE  dt > 0 AND dd / dt >= {_MOVING_MS}
              AND  heart_rate BETWEEN 60 AND 230
        ),
        body AS (
            SELECT *, SUM(dt) OVER (PARTITION BY activity_uid) AS body_sec
            FROM   moving WHERE cum > {int(warmup_sec)}
        ),
        halves AS (
            SELECT activity_uid,
                   (cum - {int(warmup_sec)} > body_sec / 2)::INT AS half,
                   SUM(dd) / SUM(dt)                AS spd,
                   SUM(heart_rate * dt) / SUM(dt)   AS hr,
                   SUM(dd) AS dist, SUM(dt) AS secs,
                   SUM(heart_rate * dt) AS hr_dt
            FROM   body GROUP BY ALL
        ),
        j AS (
            SELECT r.*, a.spd AS spd1, b.spd AS spd2,
                   a.spd * 60 / a.hr AS ef_1, b.spd * 60 / b.hr AS ef_2,
                   (a.dist + b.dist) / (a.secs + b.secs) AS spd,
                   (a.hr_dt + b.hr_dt) / (a.secs + b.secs) AS hr,
                   a.secs + b.secs AS body_sec
            FROM halves a
            JOIN halves b ON b.activity_uid = a.activity_uid AND b.half = 1
            JOIN runs r   ON r.activity_uid = a.activity_uid
            WHERE a.half = 0
        )
        SELECT activity_uid, activity_date, name, moving_sec,
               ROUND(spd, 3)                               AS avg_speed_ms,
               ROUND(hr, 1)                                AS avg_hr,
               ROUND(spd * 60 / hr, 3)                     AS ef,
               ROUND(ef_1, 3) AS ef_1, ROUND(ef_2, 3) AS ef_2,
               ROUND((ef_1 - ef_2) / ef_1 * 100, 2)        AS decoupling_pct,
               ROUND((spd2 - spd1) / spd1 * 100, 1)        AS speed_diff_pct,
               ABS(spd2 - spd1) / spd1 <= {_STEADY_SPEED_DIFF}  AS steady,
               indoor
        FROM j
        -- both halves need real substance, or one stray minute is a "half"
        WHERE body_sec >= {int(min_moving_sec) - int(warmup_sec)} * 0.6
        ORDER BY activity_date
    """
    df = conn.execute(sql).df()
    df["coupled"] = df["decoupling_pct"] <= _DECOUPLING_LIMIT_PCT
    return df


def last_run(unit: str = "mi", hr_rest: float = DEFAULT_HR_REST) -> dict | None:
    """The most recent run with its load, efficiency and the form going into it."""
    _validate(unit, None, "unified")
    row = conn.execute(f"""
        SELECT activity_uid, activity_date, start_local, name, source,
               distance_m / {_UNITS[unit]} AS distance, moving_sec,
               moving_sec / 60.0 / NULLIF(distance_m / {_UNITS[unit]}, 0) AS pace_min,
               avg_hr, max_hr, avg_cadence, elevation_gain_m,
               total_training_effect
        FROM   activities_unified_clean
        WHERE  sport_canonical = 'running' AND distance_m > 0
        ORDER BY start_utc DESC LIMIT 1
    """).df()
    if row.empty:
        return None
    r = row.iloc[0].to_dict()

    st = activity_stress(hr_rest)
    hit = st[st["activity_uid"] == r["activity_uid"]]
    r["trimp"] = float(hit["trimp"].iloc[0]) if not hit.empty else None

    dec = aerobic_decoupling()
    hit = dec[dec["activity_uid"] == r["activity_uid"]]
    r["ef"] = float(hit["ef"].iloc[0]) if not hit.empty else None
    r["decoupling_pct"] = (
        float(hit["decoupling_pct"].iloc[0]) if not hit.empty else None
    )
    r["steady"] = bool(hit["steady"].iloc[0]) if not hit.empty else None

    ff = fitness_fatigue(hr_rest)
    on = ff[ff["date"] == r["activity_date"].date()] if not ff.empty else ff
    for k in ("ctl", "atl", "tsb"):
        r[k] = float(on[k].iloc[0]) if not on.empty else None
    r["unit"] = unit
    return r


# ── Weather ────────────────────────────────────────────────────────────────────

# Runners' dew-point guidance, in °F because that is how it is published and
# quoted: under 50 is comfortable, each 5° above slows you a little more, and
# past 75 the pace hit is large and the risk real.
DEW_BANDS_F = [
    (None, 50, "< 50°F", "comfortable"),
    (50, 55, "50–55°F", "noticeable"),
    (55, 60, "55–60°F", "slightly hard"),
    (60, 65, "60–65°F", "hard"),
    (65, 70, "65–70°F", "very hard"),
    (70, 75, "70–75°F", "extreme"),
    (75, None, "75°F +", "dangerous"),
]

# Efficiency rises with fitness over months, so raw EF against heat mixes the
# two: a fitter summer looks cooler than it was. Each run is compared with the
# median EF of steady runs within ±6 months — long enough to span every season,
# so the seasonal heat effect survives, short enough to follow fitness. A
# 90-day window would mostly hold same-season runs and average the heat away.
_BASELINE_WINDOW = "365D"
_BASELINE_MIN_RUNS = 10


def _c_to_f(c):
    return c * 9 / 5 + 32


def run_weather() -> pd.DataFrame:
    """
    Every outdoor run that has weather, with its efficiency against a baseline.

    Weather comes from `activity_weather` (averaged over 15-minute samples along
    the track). EF comes from `aerobic_decoupling`, so only runs of 30+ minutes
    with HR streams carry it, and ``ef_vs_baseline_pct`` is set only for steady
    ones: on interval or progression runs EF reflects the workout's structure,
    not how the conditions treated you.

    Returns an empty frame when the weather lane has not been run.

    Returns
    -------
    pd.DataFrame
        activity_uid, activity_date, name, distance_m, moving_sec, avg_hr,
        temperature_c, dew_point_c, dew_point_max_c, wet_bulb_c,
        apparent_temperature_c, relative_humidity_pct, wind_speed_ms,
        rain_max_mm, snow_depth_m, sunshine_fraction, weather_code,
        temperature_f, dew_point_f, wet_bulb_f, heat_sum_f, ef, steady,
        ef_baseline, ef_vs_baseline_pct.
    """
    views = {r[0] for r in conn.execute("SHOW TABLES").fetchall()}
    if "activity_weather" not in views:
        return pd.DataFrame()

    df = conn.execute("""
        SELECT a.activity_uid, a.activity_date, a.name, a.distance_m,
               a.moving_sec, a.avg_hr,
               w.temperature_c, w.dew_point_c, w.dew_point_max_c, w.wet_bulb_c,
               w.apparent_temperature_c, w.relative_humidity_pct,
               w.wind_speed_ms, w.rain_max_mm, w.snow_depth_m,
               w.sunshine_fraction, w.weather_code
        FROM   activities_unified_clean a
        JOIN   activity_weather w USING (activity_uid)
        WHERE  a.sport_canonical = 'running'
        ORDER BY a.activity_date, a.activity_uid
    """).df()

    dec = aerobic_decoupling()[["activity_uid", "ef", "steady"]]
    df = df.merge(dec, on="activity_uid", how="left")

    for c in ("temperature", "dew_point", "wet_bulb"):
        df[f"{c}_f"] = _c_to_f(df[f"{c}_c"])
    # The runner's rule of thumb: temperature + dew point in °F. Under ~100 has
    # no effect; past ~150 pace suffers clearly; past ~180 is hard to run in.
    df["heat_sum_f"] = df["temperature_f"] + df["dew_point_f"]

    steady = df[df["ef"].notna() & df["steady"].eq(True)].copy()
    steady["d"] = pd.to_datetime(steady["activity_date"])
    base = (
        steady.set_index("d")["ef"]
        .rolling(_BASELINE_WINDOW, center=True, min_periods=_BASELINE_MIN_RUNS)
        .median()
    )
    steady["ef_baseline"] = base.to_numpy()
    df = df.merge(
        steady[["activity_uid", "ef_baseline"]], on="activity_uid", how="left"
    )
    df["ef_vs_baseline_pct"] = (df["ef"] / df["ef_baseline"] - 1) * 100
    return df


def heat_effect(df: pd.DataFrame | None = None) -> dict:
    """
    How efficiency moves with dew point: a least-squares slope of EF-vs-baseline
    against dew point, as % per 10 °F, plus the per-band medians.
    """
    df = run_weather() if df is None else df
    fit = df.dropna(subset=["ef_vs_baseline_pct", "dew_point_f"])
    slope = None
    if len(fit) >= 20:
        slope = float(np.polyfit(fit["dew_point_f"], fit["ef_vs_baseline_pct"], 1)[0])

    bands = []
    for lo, hi, label, feel in DEW_BANDS_F:
        m = pd.Series(True, index=df.index)
        if lo is not None:
            m &= df["dew_point_f"] >= lo
        if hi is not None:
            m &= df["dew_point_f"] < hi
        sub = df[m]
        rel = sub["ef_vs_baseline_pct"].dropna()
        bands.append(
            {
                "label": label,
                "feel": feel,
                "lo": lo,
                "hi": hi,
                "runs": int(len(sub)),
                "with_ef": int(len(rel)),
                "temperature_f": float(sub["temperature_f"].median())
                if len(sub)
                else None,
                "ef_vs_baseline_pct": float(rel.median()) if len(rel) >= 3 else None,
            }
        )
    return {
        "slope_pct_per_10f": None if slope is None else slope * 10,
        "bands": bands,
        "n": len(fit),
    }


# ── Pretty printers ────────────────────────────────────────────────────────────

_HEAD = f"  {'Date':<12} {'Daily':>9} {'7 day':>9} {'28 day':>9} {'90 day':>9}"


def _rows(df: pd.DataFrame, tail: int) -> None:
    for _, r in df.tail(tail).iterrows():
        print(
            f"  {str(r['date'])[:10]:<12}"
            f"  {r['daily']:>8.2f}"
            f"  {r['rolling_7d']:>8.2f}"
            f"  {r['rolling_28d']:>8.2f}"
            f"  {r['rolling_90d']:>8.2f}"
        )


def print_rolling_load(
    sports: list[str] | None = None,
    unit: str = "mi",
    tail: int = 30,
    scope: str = "unified",
    exclude_lifting: bool = True,
) -> None:
    """Print the last *tail* days of rolling load."""
    df = rolling_load(sports, unit, scope, exclude_lifting)
    label = ", ".join(sports) if sports else "all sports"

    print(f"\n── Rolling load  ({label} · {unit} · {scope}) ──────────────")
    _report_scope(scope)
    _report_exclusions(scope, exclude_lifting)
    print(_HEAD)
    print("  " + "─" * 52)
    _rows(df, tail)

    span = (
        f"{str(df['date'].min())[:10]} → {str(df['date'].max())[:10]}"
        if not df.empty
        else "no data"
    )
    print(f"\n  Showing last {min(tail, len(df))} of {len(df):,} days  ({span})")
    print(f"  Distances in {unit}, bucketed by local calendar day.\n")


def print_rolling_load_by_sport(
    unit: str = "mi",
    tail: int = 30,
    scope: str = "unified",
    exclude_lifting: bool = True,
) -> None:
    """Print per-sport rolling load (last *tail* days per sport)."""
    df = rolling_load_by_sport(unit, scope, exclude_lifting)
    if df.empty:
        print("No data found.")
        return

    _report_scope(scope)
    _report_exclusions(scope, exclude_lifting)
    for sport, group in df.groupby("sport_canonical"):
        print(f"\n── {sport} ({unit}) ──────────────────────────────────")
        print(_HEAD)
        print("  " + "─" * 52)
        _rows(group, tail)
        print(f"  ({len(group):,} days)")
    print()


def print_training_load_summary(
    sports: list[str] | None = None,
    unit: str = "mi",
    exclude_lifting: bool = True,
) -> None:
    """Print the per-year coverage table."""
    df = training_load_summary(sports, unit, exclude_lifting)
    label = ", ".join(sports) if sports else "all sports"

    print(f"\n── Coverage by year  ({label} · {unit}) ───────────────────")
    _report_exclusions("unified", exclude_lifting)
    print(
        f"  {'Year':<6} {'Acts':>6} {'G-only':>8} "
        f"{'Total':>10} {'G-only':>10} {'% unseen':>9}"
    )
    print("  " + "─" * 54)
    for _, r in df.iterrows():
        print(
            f"  {int(r['year']):<6} {int(r['activities']):>6}"
            f" {int(r['garmin_only_activities']):>8}"
            f" {r['total_distance']:>10.1f} {r['garmin_only_distance']:>10.1f}"
            f" {r['pct_unseen_by_strava']:>8.1f}%"
        )
    print(
        f"\n  'G-only' is Garmin-only: distance no Strava analysis can see.\n"
        f"  Distances in {unit}.\n"
    )


def print_fitness(tail: int = 30, hr_rest: float = DEFAULT_HR_REST) -> None:
    """Print the last *tail* days of CTL / ATL / TSB."""
    hr_max = observed_hr_max()
    df = fitness_fatigue(hr_rest, hr_max)
    st = activity_stress(hr_rest, hr_max)
    missing = stress_coverage()

    print("\n── Fitness / fatigue / form (TRIMP) ───────────────────────")
    print(
        f"  HR rest {hr_rest:.0f} (assumed — override with --hr-rest) · "
        f"HR max {hr_max:.0f} (99th pct of observed)"
    )
    print(
        f"  {len(st):,} sessions scored. No heart rate, so no load: "
        f"{sum(missing.values())} activities ("
        + ", ".join(f"{s} {n}" for s, n in list(missing.items())[:4])
        + ")."
    )
    print(f"  {'Date':<12} {'Load':>7} {'CTL':>7} {'ATL':>7} {'TSB':>7} {'Ramp':>7}")
    print("  " + "─" * 50)
    for _, r in df.tail(tail).iterrows():
        print(
            f"  {str(r['date']):<12} {r['load']:>7.1f} {r['ctl']:>7.1f}"
            f" {r['atl']:>7.1f} {r['tsb']:>7.1f} {r['ramp_7d']:>7.1f}"
        )
    print(
        f"\n  CTL = {_CTL_DAYS}-day EWMA of daily TRIMP (fitness), ATL = "
        f"{_ATL_DAYS}-day (fatigue),\n  TSB = yesterday's CTL − ATL (form). "
        f"Rest days count as zero.\n"
    )


def print_decoupling(tail: int = 30) -> None:
    """Print per-run decoupling, most recent last, plus a per-year trend."""
    df = aerobic_decoupling()
    if df.empty:
        print("No qualifying runs.")
        return
    trend = df[df["steady"] & ~df["indoor"]]

    print("\n── Aerobic decoupling (Pa:HR) ─────────────────────────────")
    print(
        f"  {len(df)} runs ≥ 30 min with HR streams · {len(trend)} steady outdoor "
        f"(trend) · first {_WARMUP_SEC // 60} min dropped as warm-up"
    )
    print(f"  {'Date':<12} {'Min':>5} {'EF':>6} {'Decoup':>8} {'ΔSpeed':>8}  Run")
    print("  " + "─" * 66)
    for _, r in df.tail(tail).iterrows():
        tag = "" if r["steady"] else "  (unsteady)"
        tag += "  (indoor)" if r["indoor"] else ""
        print(
            f"  {str(r['activity_date'])[:10]:<12} {r['moving_sec'] / 60:>5.0f}"
            f" {r['ef']:>6.3f} {r['decoupling_pct']:>7.1f}%"
            f" {r['speed_diff_pct']:>7.1f}%  {str(r['name'])[:24]}{tag}"
        )

    by_year = trend.groupby(pd.to_datetime(trend["activity_date"]).dt.year).agg(
        runs=("ef", "size"),
        ef=("ef", "median"),
        decoupling=("decoupling_pct", "median"),
        coupled=("coupled", "mean"),
    )
    print(f"\n  {'Year':<6} {'Runs':>5} {'Med EF':>8} {'Med decoup':>11} {'≤5%':>6}")
    print("  " + "─" * 40)
    for y, r in by_year.iterrows():
        print(
            f"  {y:<6} {int(r['runs']):>5} {r['ef']:>8.3f}"
            f" {r['decoupling']:>10.1f}% {r['coupled'] * 100:>5.0f}%"
        )
    print(
        "\n  EF = speed (m/min) ÷ HR; higher is fitter. Decoupling > 5% means HR\n"
        "  drifted up against pace — the aerobic base was not ready for that run.\n"
    )


def print_last_run(unit: str = "mi", hr_rest: float = DEFAULT_HR_REST) -> None:
    r = last_run(unit, hr_rest)
    if r is None:
        print("No runs found.")
        return

    def f(v, spec=".1f", suffix=""):
        return "—" if v is None or v != v else f"{v:{spec}}{suffix}"

    pace = r["pace_min"]
    pace_s = (
        "—"
        if pace is None or pace != pace
        else f"{int(pace)}:{round(pace % 1 * 60):02d}"
    )
    print(f"\n── Last run · {r['activity_date'].date()} · {r['name']} ──")
    print(f"  Distance   {f(r['distance'], '.2f')} {unit}   pace {pace_s} /{unit}")
    print(f"  Moving     {r['moving_sec'] / 60:.0f} min   source {r['source']}")
    print(f"  HR         avg {f(r['avg_hr'], '.0f')} · max {f(r['max_hr'], '.0f')}")
    print(
        f"  Load       TRIMP {f(r['trimp'])} · training effect {f(r['total_training_effect'])}"
    )
    print(
        f"  Efficiency EF {f(r['ef'], '.3f')} · decoupling {f(r['decoupling_pct'], '.1f', '%')}"
    )
    print(f"  Form       CTL {f(r['ctl'])} · ATL {f(r['atl'])} · TSB {f(r['tsb'])}\n")


def print_weather() -> None:
    """Efficiency against dew point, per runners' dew-point band."""
    df = run_weather()
    if df.empty:
        print("No weather yet — run `python weather/fetch.py` first.")
        return
    h = heat_effect(df)
    print("\n── Running in the heat ────────────────────────────────────")
    print(
        f"  {len(df)} outdoor runs with weather · {h['n']} steady runs of 30+ min\n"
        f"  carry EF, compared with the median of steady runs within ±6 months"
    )
    if h["slope_pct_per_10f"] is not None:
        print(
            f"  Efficiency moves {h['slope_pct_per_10f']:+.1f}% per +10°F of dew point"
        )
    print(
        f"\n  {'Dew point':<10} {'Feels':<14} {'Runs':>5} {'Med °F':>7}"
        f" {'Steady':>7} {'EF vs base':>11}"
    )
    print("  " + "─" * 59)
    for b in h["bands"]:
        t = "—" if b["temperature_f"] is None else f"{b['temperature_f']:.0f}"
        e = (
            "—"
            if b["ef_vs_baseline_pct"] is None
            else f"{b['ef_vs_baseline_pct']:+.1f}%"
        )
        print(
            f"  {b['label']:<10} {b['feel']:<14} {b['runs']:>5} {t:>7}"
            f" {b['with_ef']:>7} {e:>11}"
        )
    print(
        "\n  Med °F is the median air temperature in the band. 'EF vs base' is the\n"
        "  median over the band's steady runs (3+ needed; — means too few). Bands\n"
        "  with few steady runs are noisy — read the slope above first.\n"
    )


# ── Helpers ────────────────────────────────────────────────────────────────────


def _window_cols(partition: str = "") -> str:
    return ",\n               ".join(
        f"ROUND(SUM(daily) OVER ({partition} ORDER BY date"
        f" RANGE BETWEEN {interval} PRECEDING AND CURRENT ROW), 2) AS {name}"
        for name, interval in _WINDOWS.items()
    )


def _validate(unit: str, sports: list[str] | None, scope: str) -> None:
    if unit not in _UNITS:
        raise ValueError(f"unit must be one of {tuple(_UNITS)}, got {unit!r}")
    if scope not in SCOPES:
        raise UnknownScopeError(f"scope must be one of {SCOPES}, got {scope!r}")
    if sports is None:
        return
    if not isinstance(sports, list):
        raise TypeError("sports must be a list of strings or None")
    unknown = [s for s in sports if s not in sport_map.CANONICAL]
    if unknown:
        raise UnknownSportError(
            f"unknown canonical sport(s): {unknown}. This takes Garmin's "
            f"vocabulary — 'running', not 'Run'. "
            f"Valid: {sorted(sport_map.CANONICAL)}"
        )


def _sport_filter(sports: list[str] | None) -> str:
    if not sports:
        return ""
    quoted = ", ".join(f"'{s}'" for s in sports)
    return f"AND sport_canonical IN ({quoted})"


def _report_scope(scope: str) -> None:
    if scope == "strava":
        print(
            "  ⚠ Strava-only scope: the 199 Garmin-only activities are not "
            "counted (71 runs, mostly 2019-20)."
        )


def _report_exclusions(scope: str, exclude: bool) -> None:
    """Say what was left out. An exclusion a reader cannot see is a bug."""
    if not exclude:
        print("  ⚠ Lifting included — double-counted where both sources have it.")
        return
    if scope == "unified":
        n = conn.execute(
            "SELECT COUNT(*) FROM activities_unified WHERE dedupe_pending"
        ).fetchone()[0]
        print(f"  Excluding {n} dedupe_pending lifting rows (see CLAUDE.md).")
    else:
        print("  Excluding lifting by canonical sport.")


# ── CLI ────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Rolling training load over the unified activity store"
    )
    parser.add_argument(
        "--sport",
        nargs="*",
        metavar="SPORT",
        help="Canonical sports, e.g. --sport running cycling "
        "(Garmin vocabulary: 'running', not 'Run')",
    )
    parser.add_argument("--unit", choices=list(_UNITS), default="mi")
    parser.add_argument("--tail", type=int, default=30, metavar="N")
    parser.add_argument(
        "--scope",
        choices=list(SCOPES),
        default="unified",
        help="'unified' (default) reads both lanes; 'strava' reproduces the "
        "old Strava-only numbers",
    )
    parser.add_argument("--by-sport", action="store_true", help="Per canonical sport")
    parser.add_argument("--summary", action="store_true", help="Per-year coverage")
    parser.add_argument(
        "--include-lifting",
        action="store_true",
        help="Keep lifting (double-counts it)",
    )
    parser.add_argument(
        "--compare",
        action="store_true",
        help="Regression check: unified vs Strava-only, per day",
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=0.001,
        metavar="D",
        help="Residual treated as noise by --compare, after coverage and "
        "distance precedence are subtracted. Default 0.001 (float noise).",
    )
    parser.add_argument(
        "--fitness", action="store_true", help="CTL / ATL / TSB from heart rate"
    )
    parser.add_argument(
        "--decoupling", action="store_true", help="Aerobic decoupling per run"
    )
    parser.add_argument("--last-run", action="store_true", help="Most recent run")
    parser.add_argument(
        "--weather", action="store_true", help="Efficiency against dew point"
    )
    parser.add_argument(
        "--hr-rest",
        type=float,
        default=DEFAULT_HR_REST,
        metavar="BPM",
        help=f"Resting HR for TRIMP (default {DEFAULT_HR_REST:.0f}; not in the data)",
    )
    args = parser.parse_args()
    exclude = not args.include_lifting

    if args.fitness:
        print_fitness(args.tail, args.hr_rest)
        sys.exit(0)
    if args.decoupling:
        print_decoupling(args.tail)
        sys.exit(0)
    if args.last_run:
        print_last_run(args.unit, args.hr_rest)
        sys.exit(0)
    if args.weather:
        print_weather()
        sys.exit(0)

    if args.compare:
        df = compare_scopes(unit=args.unit, tolerance=args.tolerance)
        print("\n── Unified vs Strava-only daily distance ──────────────────")
        print(
            f"  Residual after subtracting coverage (Garmin-only distance) and\n"
            f"  distance precedence (Garmin vs Strava on linked pairs), beyond\n"
            f"  {args.tolerance} {args.unit}. An empty table is a pass.\n"
        )
        if df.empty:
            print("  ✓ No unexplained differences.\n")
        else:
            print(df.head(25).to_string(index=False))
            print(f"\n  ✗ {len(df):,} day(s) unexplained.\n")
        sys.exit(1 if not df.empty else 0)

    if args.summary:
        print_training_load_summary(args.sport, args.unit, exclude)
    elif args.by_sport:
        print_rolling_load_by_sport(args.unit, args.tail, args.scope, exclude)
    else:
        print_rolling_load(args.sport, args.unit, args.tail, args.scope, exclude)
