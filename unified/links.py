# links.py
#
# The cross-source link layer: one row per real-world activity.
#
# Why the join key is the start timestamp and not any ID
# ------------------------------------------------------
# Strava ingests the FIT file itself and inherits `session.start_time` verbatim,
# so UTC start times agree to the exact second on every matched pair. Exact
# equality is the whole signal: widening the window to ±120s adds 5 links out of
# 558 and never produces an ambiguous candidate.
#
# IDs look like they should work and do not. Strava's `external_id` carries
# `garmin_ping_<n>` / `garmin_push_<n>`, and Garmin filenames embed a real
# Garmin Connect activity ID — but they are different namespaces and match 0 of
# 639. The ping/push number is a Garmin Health API webhook ID.
#
# The spine
# ---------
# `activity_links` holds one row per unified activity, matched or not, so the
# unified views can join both lanes onto it rather than re-deriving the match:
#
#   both         a Strava activity and a FIT file for the same instant
#   strava_only  no FIT file (phone upload, manual entry, Hevy, or newer than
#                the last Garmin bulk export)
#   garmin_only  on the watch but not on Strava
#
# See CLAUDE.md "Cross-source matching" for the measurements behind all of this.

from __future__ import annotations

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from paths import (  # noqa: E402
    GARMIN_ACTIVITIES,
    OVERRIDES_PATH,
    STRAVA_ACTIVITIES,
    as_sql,
)

# Override actions. The timestamp join is deterministic, so it is not persisted;
# only the exceptions it cannot resolve are, in a hand-editable CSV.
#
#   link         force a link the timestamp join did not make
#   unlink       suppress a timestamp link that is wrong
#   acknowledge  this Garmin-origin Strava activity legitimately has no FIT
#                counterpart, so the provenance assertion should not flag it
ACTIONS = ("link", "unlink", "acknowledge")

OVERRIDE_HEADER = ["action", "strava_id", "garmin_activity_id", "note"]

_SEED = [
    {
        "action": "acknowledge",
        "strava_id": "5364985167",
        "garmin_activity_id": "",
        "note": (
            "2021-05-27 Garmin Forerunner 235 upload with no FIT file in the "
            "bulk export and no export-cutoff excuse. The only unexplained "
            "Garmin-origin activity of 639."
        ),
    },
]


def ensure_overrides_file() -> Path:
    """Create the override CSV with its seed row if it does not exist yet."""
    if OVERRIDES_PATH.exists():
        return OVERRIDES_PATH
    with OVERRIDES_PATH.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=OVERRIDE_HEADER)
        writer.writeheader()
        writer.writerows(_SEED)
    return OVERRIDES_PATH


def load_overrides() -> list[dict]:
    """
    Read the override CSV. Blank lines and `#` comment rows are skipped so the
    file can carry explanatory notes.
    """
    ensure_overrides_file()
    out = []
    with OVERRIDES_PATH.open(encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            action = (row.get("action") or "").strip()
            if not action or action.startswith("#"):
                continue
            if action not in ACTIONS:
                raise ValueError(
                    f"{OVERRIDES_PATH.name}: unknown action {action!r}; "
                    f"expected one of {ACTIONS}"
                )
            out.append(
                {
                    "action": action,
                    "strava_id": (row.get("strava_id") or "").strip() or None,
                    "garmin_activity_id": (row.get("garmin_activity_id") or "").strip()
                    or None,
                    "note": (row.get("note") or "").strip(),
                }
            )
    return out


def register_sources(con) -> None:
    """Register the two lanes' activity tables, normalising the time columns."""
    con.execute("SET timezone = 'UTC'")

    # start_epoch: the join key. Strava stores a tz-aware timestamp and Garmin
    # an int64 epoch; both reduce to the same UTC second. Compare on the integer
    # and never on the timestamp — DuckDB renders a tz-aware column in the
    # session timezone, which makes a naive timestamp comparison silently empty.
    con.execute(f"""
        CREATE OR REPLACE VIEW src_strava AS
        SELECT *, epoch(start_date)::BIGINT AS start_epoch
        FROM read_parquet('{as_sql(STRAVA_ACTIVITIES)}')
    """)
    con.execute(f"""
        CREATE OR REPLACE VIEW src_garmin AS
        SELECT *, start_time AS start_epoch
        FROM read_parquet('{as_sql(GARMIN_ACTIVITIES)}')
    """)


def _assert_link_overrides_resolve(con) -> None:
    """
    A `link` override must name an activity that exists on both sides.

    `manual` LEFT JOINs the sources, so a mistyped id would otherwise produce a
    'both' row with no data behind one half. Downstream that surfaces as a NULL
    sport and an UnmappedSportError pointing at the sport map, which is the
    wrong place to look. Fail here, naming the override, instead.
    """
    bad = con.execute("""
        SELECT o.strava_id, o.garmin_activity_id,
               s.id IS NULL AS strava_missing,
               g.garmin_activity_id IS NULL AS garmin_missing
        FROM   overrides o
        LEFT JOIN src_strava s ON s.id = o.strava_id
        LEFT JOIN src_garmin g ON g.garmin_activity_id = o.garmin_activity_id
        WHERE  o.action = 'link'
          AND  (s.id IS NULL OR g.garmin_activity_id IS NULL)
    """).fetchall()
    if bad:
        detail = "; ".join(
            f"strava_id={sid}{' (not found)' if s_miss else ''}, "
            f"garmin_activity_id={gid}{' (not found)' if g_miss else ''}"
            for sid, gid, s_miss, g_miss in bad
        )
        raise ValueError(
            f"{OVERRIDES_PATH.name}: {len(bad)} `link` override(s) name an "
            f"activity that is not in the lanes: {detail}"
        )


def build_links(con) -> None:
    """
    Create the `activity_links` table: one row per unified activity.

    Columns
    -------
    activity_uid        UTC start second — stable, source-independent, and
                        proven collision-free across both lanes
    strava_id           nullable
    garmin_activity_id  nullable
    source              'both' | 'strava_only' | 'garmin_only'
    link_method         'exact_time' | 'override' | 'single_source'
    """
    register_sources(con)
    overrides = load_overrides()

    con.execute("""
        CREATE OR REPLACE TEMP TABLE overrides (
            action VARCHAR, strava_id BIGINT, garmin_activity_id VARCHAR, note VARCHAR
        )
    """)
    for o in overrides:
        con.execute(
            "INSERT INTO overrides VALUES (?, ?, ?, ?)",
            [o["action"], o["strava_id"], o["garmin_activity_id"], o["note"]],
        )
    _assert_link_overrides_resolve(con)

    con.execute("""
        CREATE OR REPLACE TABLE activity_links AS
        WITH forced_unlink AS (
            SELECT strava_id, garmin_activity_id FROM overrides WHERE action = 'unlink'
        ),
        forced_link AS (
            SELECT strava_id, garmin_activity_id FROM overrides WHERE action = 'link'
        ),
        -- The matcher: exact UTC second, minus anything explicitly unlinked.
        auto AS (
            SELECT s.id AS strava_id, g.garmin_activity_id, s.start_epoch AS activity_uid
            FROM   src_strava s
            JOIN   src_garmin g ON g.start_epoch = s.start_epoch
            WHERE  NOT EXISTS (
                SELECT 1 FROM forced_unlink u
                WHERE u.strava_id = s.id
                  AND u.garmin_activity_id = g.garmin_activity_id
            )
        ),
        manual AS (
            SELECT f.strava_id, f.garmin_activity_id,
                   COALESCE(s.start_epoch, g.start_epoch) AS activity_uid
            FROM   forced_link f
            LEFT JOIN src_strava s ON s.id = f.strava_id
            LEFT JOIN src_garmin  g ON g.garmin_activity_id = f.garmin_activity_id
        ),
        -- A `link` override naming a pair the timestamp join already matched
        -- must be a no-op, not a duplicate row. Without the NOT EXISTS the
        -- union emitted both and tripped four invariants at once, which is
        -- loud but useless — the override is redundant, not wrong.
        matched AS (
            SELECT strava_id, garmin_activity_id, activity_uid, 'exact_time' AS link_method
            FROM auto
            UNION ALL
            SELECT m.strava_id, m.garmin_activity_id, m.activity_uid,
                   'override' AS link_method
            FROM manual m
            WHERE NOT EXISTS (
                SELECT 1 FROM auto a
                WHERE a.strava_id = m.strava_id
                  AND a.garmin_activity_id = m.garmin_activity_id
            )
        )
        SELECT activity_uid, strava_id, garmin_activity_id,
               'both' AS source, link_method
        FROM matched

        UNION ALL
        SELECT s.start_epoch, s.id, NULL, 'strava_only', 'single_source'
        FROM   src_strava s
        WHERE  s.id NOT IN (SELECT strava_id FROM matched WHERE strava_id IS NOT NULL)

        UNION ALL
        SELECT g.start_epoch, NULL, g.garmin_activity_id, 'garmin_only', 'single_source'
        FROM   src_garmin g
        WHERE  g.garmin_activity_id NOT IN (
                   SELECT garmin_activity_id FROM matched
                   WHERE garmin_activity_id IS NOT NULL
               )
    """)


# ── Invariants ─────────────────────────────────────────────────────────────────
#
# These are the point of the module. The join is three lines; what keeps it
# trustworthy after every sync is failing loudly when it degrades.


class LinkAssertionError(AssertionError):
    """Raised when the link layer violates a documented invariant."""


def check_invariants(con, *, strict: bool = True) -> list[dict]:
    """
    Verify the link layer. Returns a list of check results; raises
    LinkAssertionError on the first failure when *strict*.
    """
    results: list[dict] = []

    def check(name: str, sql: str, ok, detail: str = "") -> None:
        value = con.execute(sql).fetchone()[0]
        passed = ok(value)
        results.append(
            {"check": name, "value": value, "passed": passed, "detail": detail}
        )
        if strict and not passed:
            raise LinkAssertionError(f"{name}: got {value!r}. {detail}")

    # 1. No double claims. A Garmin activity must not be linked to two Strava
    #    activities, or vice versa. Held at every tolerance tested up to ±120s.
    check(
        "no_garmin_claimed_twice",
        """SELECT COUNT(*) FROM (
               SELECT garmin_activity_id FROM activity_links
               WHERE source = 'both' GROUP BY 1 HAVING COUNT(*) > 1)""",
        lambda v: v == 0,
        "A Garmin activity is linked to more than one Strava activity.",
    )
    check(
        "no_strava_claimed_twice",
        """SELECT COUNT(*) FROM (
               SELECT strava_id FROM activity_links
               WHERE source = 'both' GROUP BY 1 HAVING COUNT(*) > 1)""",
        lambda v: v == 0,
        "A Strava activity is linked to more than one Garmin activity.",
    )

    # 2. The spine is one row per activity.
    check(
        "activity_uid_unique",
        """SELECT COUNT(*) FROM (
               SELECT activity_uid FROM activity_links GROUP BY 1 HAVING COUNT(*) > 1)""",
        lambda v: v == 0,
        "activity_uid is the UTC start second and must be unique. A forced "
        "'unlink' of two activities that genuinely share a start second would "
        "break this; it needs a different uid scheme if that ever happens.",
    )

    # 3. Every row accounts for itself.
    check(
        "row_count_is_sum_minus_links",
        """SELECT (SELECT COUNT(*) FROM src_strava)
                + (SELECT COUNT(*) FROM src_garmin)
                - (SELECT COUNT(*) FROM activity_links WHERE source = 'both')
                - (SELECT COUNT(*) FROM activity_links)""",
        lambda v: v == 0,
        "Link row count must equal strava + garmin - matched.",
    )

    # 4. Provenance is fully explained. Every Strava activity whose device_name
    #    says it came from a Garmin watch should either link to a FIT file, or
    #    post-date the last activity in the Garmin bulk export, or be explicitly
    #    acknowledged in the override file. Measured 2026-10-23: 639 such
    #    activities, 1 unexplained — which is the seeded acknowledge row.
    check(
        "garmin_origin_unexplained",
        """SELECT COUNT(*) FROM src_strava s
           WHERE s.device_name LIKE 'Garmin%'
             AND s.id NOT IN (SELECT strava_id FROM activity_links
                              WHERE strava_id IS NOT NULL AND source = 'both')
             AND s.start_epoch <= (SELECT MAX(start_epoch) FROM src_garmin)
             AND s.id NOT IN (SELECT strava_id FROM overrides
                              WHERE action = 'acknowledge' AND strava_id IS NOT NULL)""",
        lambda v: v == 0,
        "A Strava activity from a Garmin device has no FIT counterpart, is not "
        "newer than the Garmin export, and is not acknowledged in "
        "link_overrides.csv. Either the export is incomplete or the join broke.",
    )

    # 5. Distance corroborates the match. Independent of the timestamp, so a
    #    spurious link shows up here. Median was 0.03 m on 558 pairs.
    check(
        "linked_distance_median_under_1m",
        """SELECT COALESCE(MEDIAN(ABS(g.total_distance_m - s.distance)), 0)
           FROM activity_links l
           JOIN src_strava s ON s.id = l.strava_id
           JOIN src_garmin  g ON g.garmin_activity_id = l.garmin_activity_id
           WHERE l.source = 'both'""",
        lambda v: v < 1.0,
        "Linked pairs should agree on distance to well under a metre.",
    )
    check(
        "linked_distance_max_under_200m",
        """SELECT COALESCE(MAX(ABS(g.total_distance_m - s.distance)), 0)
           FROM activity_links l
           JOIN src_strava s ON s.id = l.strava_id
           JOIN src_garmin  g ON g.garmin_activity_id = l.garmin_activity_id
           WHERE l.source = 'both'""",
        lambda v: v < 200.0,
        "A linked pair disagrees on distance by more than 200 m, which "
        "suggests the timestamp collision is coincidental rather than a match.",
    )

    # 6. The link count must not silently collapse. A schema change that broke
    #    the timestamp comparison would otherwise look like 'no matches found'.
    check(
        "link_count_at_least_558",
        "SELECT COUNT(*) FROM activity_links WHERE source = 'both'",
        lambda v: v >= 558,
        "Measured 558 links on 2026-10-23 and the number only grows as the "
        "Garmin export is refreshed. A drop means the join broke.",
    )

    return results


def summary(con) -> dict:
    """Counts for the manifest and the CLI."""
    row = con.execute("""
        SELECT COUNT(*)                                             AS total,
               SUM(CASE WHEN source = 'both'        THEN 1 ELSE 0 END) AS both,
               SUM(CASE WHEN source = 'strava_only' THEN 1 ELSE 0 END) AS strava_only,
               SUM(CASE WHEN source = 'garmin_only' THEN 1 ELSE 0 END) AS garmin_only,
               SUM(CASE WHEN link_method = 'override' THEN 1 ELSE 0 END) AS overridden
        FROM activity_links
    """).fetchone()
    return dict(zip(["total", "both", "strava_only", "garmin_only", "overridden"], row))
