# sport_map.py
#
# One canonical sport vocabulary for the unified layer.
#
# The two lanes disagree in both case and granularity: Garmin reports lowercase
# snake (`running`, `training`, `racket`) and Strava CamelCase (`Run`,
# `WeightTraining`, `Pickleball`). Neither transforms into the other
# mechanically — `generic` ↔ `Workout` and `racket` ↔ `Pickleball` have to be
# stated.
#
# Canonical form is **Garmin's snake_case**, since it is the device vocabulary
# and reads consistently alongside `sub_sport`.
#
#   Consequence: filters that used Strava's values need the Garmin spelling.
#   The old `strava/analytics.py --sport Run` is now
#   `unified/analytics.py --sport running`, and the Strava-only numbers are
#   reachable as `--scope strava` rather than a separate module.
#
# Canonical is deliberately coarse. Finer detail is not lost — it stays in
# `garmin_sub_sport` (treadmill, strength_training, indoor_rowing, open_water)
# and `strava_sport_type` (TrailRun, Pickleball), both carried on the unified
# view. So `TrailRun` maps to `running` rather than earning its own value.

from __future__ import annotations

# ── Canonical vocabulary ───────────────────────────────────────────────────────
# Garmin's own `sport` values as they occur in this archive, plus `surfing`,
# which only Strava has recorded so far but which is a real FIT sport.

CANONICAL = frozenset(
    {
        "running",
        "cycling",
        "walking",
        "hiking",
        "swimming",
        "rowing",
        "training",
        "generic",
        "basketball",
        "volleyball",
        "soccer",
        "racket",
        "american_football",
        "ice_skating",
        "surfing",
    }
)

# ── Garmin → canonical ─────────────────────────────────────────────────────────
# Identity for everything observed. Listed explicitly rather than passed through
# so that a new sport from a future device fails loudly instead of leaking an
# unmapped value into the unified view.

GARMIN_TO_CANONICAL = {
    "running": "running",
    "cycling": "cycling",
    "walking": "walking",
    "hiking": "hiking",
    "swimming": "swimming",
    "rowing": "rowing",
    "training": "training",
    "generic": "generic",
    "basketball": "basketball",
    "volleyball": "volleyball",
    "soccer": "soccer",
    "racket": "racket",
    "american_football": "american_football",
    "ice_skating": "ice_skating",
    "surfing": "surfing",
}

# ── Strava → canonical ─────────────────────────────────────────────────────────

STRAVA_TO_CANONICAL = {
    "Run": "running",
    # Trail detail survives in strava_sport_type; canonical stays coarse.
    "TrailRun": "running",
    "Ride": "cycling",
    "Walk": "walking",
    "Hike": "hiking",
    "Swim": "swimming",
    "Rowing": "rowing",
    # Garmin records lifting as sport=training, sub_sport=strength_training.
    "WeightTraining": "training",
    # Strava's catch-all. Garmin's equivalent catch-all is `generic`.
    "Workout": "generic",
    "Basketball": "basketball",
    "Volleyball": "volleyball",
    "Soccer": "soccer",
    # Garmin files pickleball as sport=racket, sub_sport=pickleball.
    "Pickleball": "racket",
    "Surfing": "surfing",
}

# Sports counted as weight training: the one overlap the timestamp join cannot
# resolve. 121 Garmin `training` sessions and 167 Strava `WeightTraining`
# entries share 83 calendar days, but on those days the two records sit more
# than an hour apart on the clock because the Strava entries are manual. Both
# rows are kept and flagged rather than guessed at; FitNotes and Hevy will
# become the source of truth.
#
# Note the overlap is partial: of the 288 flagged rows, ~188 are double-covered
# and 100 are single-source singletons. The flag means "not cross-source
# resolved", not "is a duplicate". See CLAUDE.md open to-do.
LIFTING_CANONICAL = frozenset({"training"})


class UnmappedSportError(KeyError):
    """A source sport has no canonical mapping. Add it above, don't guess."""


def from_garmin(sport: str | None) -> str | None:
    if sport is None:
        return None
    try:
        return GARMIN_TO_CANONICAL[sport]
    except KeyError:
        raise UnmappedSportError(
            f"Garmin sport {sport!r} has no canonical mapping. "
            f"Add it to GARMIN_TO_CANONICAL in unified/sport_map.py."
        ) from None


def from_strava(sport_type: str | None) -> str | None:
    if sport_type is None:
        return None
    try:
        return STRAVA_TO_CANONICAL[sport_type]
    except KeyError:
        raise UnmappedSportError(
            f"Strava sport_type {sport_type!r} has no canonical mapping. "
            f"Add it to STRAVA_TO_CANONICAL in unified/sport_map.py."
        ) from None


def as_sql_case(column: str, mapping: dict[str, str]) -> str:
    """
    Render a mapping as a SQL CASE expression.

    An unmapped value resolves to NULL, which the phase 2 assertion treats as a
    hard failure — the same contract as the Python helpers above, so an
    unrecognised sport can never pass silently through either path.
    """
    whens = "\n".join(
        f"            WHEN {column} = '{src}' THEN '{dst}'"
        for src, dst in sorted(mapping.items())
    )
    return f"CASE\n{whens}\n        END"


def garmin_case(column: str = "g.sport") -> str:
    return as_sql_case(column, GARMIN_TO_CANONICAL)


def strava_case(column: str = "s.sport_type") -> str:
    return as_sql_case(column, STRAVA_TO_CANONICAL)


def unmapped_report(garmin_sports, strava_sports) -> list[str]:
    """Source values with no canonical mapping, for a readable error."""
    missing = []
    for v in sorted(set(garmin_sports) - {None}):
        if v not in GARMIN_TO_CANONICAL:
            missing.append(f"garmin.sport = {v!r}")
    for v in sorted(set(strava_sports) - {None}):
        if v not in STRAVA_TO_CANONICAL:
            missing.append(f"strava.sport_type = {v!r}")
    return missing
