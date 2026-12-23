# db.py
#
# The unified database: data/unified/unified.duckdb
#
# This is a view container. It writes no Parquet and owns no data — every view
# reads the two lanes' Parquet outputs directly, so the unified layer is always
# consistent with whatever the lanes last wrote and costs nothing to rebuild.
#
# At 1,027 activities there is no reason to materialise any of this.
#
# Views
# -----
#   Lane passthrough (so one connection sees everything):
#     strava_activities, strava_streams
#     garmin_activities, garmin_sessions, garmin_laps, garmin_records
#
#   Unified:
#     activity_links            one row per activity, matched or not (a TABLE)
#     activities_unified        the merge, in canonical units
#     activities_unified_clean  convenience units, for display and CSV export
#     streams_unified           one row per instant, whichever lane it came from
#     sport_summary_unified     per-sport rollup across both lanes
#
#   Weather (the last three only once weather/fetch.py has run):
#     weather_samples           a point every 15 min along each outdoor track
#     weather_needed            the (cell, UTC day) pairs those samples need
#     weather_hourly            the weather lane's hourly Parquet, unchanged
#     activity_weather_samples  weather at each sample
#     activity_weather          one row per outdoor activity, over its samples
#
# Usage
# -----
#   from db import conn
#   conn.execute("SELECT * FROM activities_unified WHERE sport_canonical='running'")
#
#   python db.py                                    # list views + link summary
#   python db.py "SELECT COUNT(*) FROM activities_unified"
#   python db.py --check                            # run the link invariants

from __future__ import annotations

import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent))

import links  # noqa: E402
import sport_map  # noqa: E402
from paths import (  # noqa: E402
    DB_PATH,
    GARMIN_ACTIVITIES,
    GARMIN_LAPS,
    GARMIN_RECORDS_GLOB,
    GARMIN_SESSIONS,
    STRAVA_ACTIVITIES,
    STRAVA_STREAMS_GLOB,
    WEATHER_HOURLY,
    as_sql,
    sources_present,
)

# Appended, not prepended: the project root only needs to supply `schemas`, and
# must not outrank this lane's own flat modules.
if str(Path(__file__).resolve().parent.parent) not in sys.path:
    sys.path.append(str(Path(__file__).resolve().parent.parent))
from schemas.weather_schemas import GRID_DEG  # noqa: E402


def _open(read_only: bool = False) -> duckdb.DuckDBPyConnection:
    c = duckdb.connect(str(DB_PATH), read_only=read_only)
    if not read_only:
        register_all(c)
    return c


# ── Lane passthrough ──────────────────────────────────────────────────────────


def _register_lanes(c: duckdb.DuckDBPyConnection) -> None:
    """
    Expose both lanes' tables unchanged, under their lane-prefixed names, so a
    single connection can reach every row in the project.
    """
    present = sources_present()

    if present["strava_activities"]:
        c.execute(f"""
            CREATE OR REPLACE VIEW strava_activities AS
            SELECT * FROM read_parquet('{as_sql(STRAVA_ACTIVITIES)}')
        """)
    if present["strava_streams"]:
        c.execute(f"""
            CREATE OR REPLACE VIEW strava_streams AS
            SELECT * FROM read_parquet('{as_sql(STRAVA_STREAMS_GLOB)}')
        """)
    if present["garmin_activities"]:
        c.execute(f"""
            CREATE OR REPLACE VIEW garmin_activities AS
            SELECT * FROM read_parquet('{as_sql(GARMIN_ACTIVITIES)}')
        """)
        for name, path in (
            ("garmin_sessions", GARMIN_SESSIONS),
            ("garmin_laps", GARMIN_LAPS),
        ):
            if path.exists():
                c.execute(f"""
                    CREATE OR REPLACE VIEW {name} AS
                    SELECT * FROM read_parquet('{as_sql(path)}')
                """)
    if present["garmin_records"]:
        c.execute(f"""
            CREATE OR REPLACE VIEW garmin_records AS
            SELECT * FROM read_parquet('{as_sql(GARMIN_RECORDS_GLOB)}',
                                       hive_partitioning=true)
        """)


# ── Geometry fallback for Strava-only activities ──────────────────────────────


def _register_strava_geometry(c: duckdb.DuckDBPyConnection) -> None:
    """
    Start/end point and bounding box for Strava activities, derived from the
    `latlng` *stream*.

    Strava's summary `start_latlng`/`end_latlng` are privacy-zone obfuscated to
    a median ~500 m on 261 of 523 matched activities and are never used. The
    streams are not obfuscated — they match Garmin's records to 0 m even where
    the summary field is half a kilometre out — and they cover 28 activities
    that have a track but no summary coordinates at all.
    """
    if not sources_present()["strava_streams"]:
        return
    c.execute("""
        CREATE OR REPLACE VIEW strava_track_geom AS
        SELECT activity_id,
               MIN_BY(lat, idx) AS start_lat,
               MIN_BY(lng, idx) AS start_lon,
               MAX_BY(lat, idx) AS end_lat,
               MAX_BY(lng, idx) AS end_lon,
               MAX(lat)         AS bbox_north,
               MIN(lat)         AS bbox_south,
               MAX(lng)         AS bbox_east,
               MIN(lng)         AS bbox_west
        FROM   strava_streams
        WHERE  stream_type = 'latlng' AND lat IS NOT NULL
        GROUP BY activity_id
    """)


# ── activities_unified ────────────────────────────────────────────────────────


def _register_activities(c: duckdb.DuckDBPyConnection) -> None:
    """
    The merge. Field precedence follows CLAUDE.md "Table schemas and source
    precedence"; the one-line version is that Strava relays the FIT rather than
    computing over it, so Garmin wins almost everywhere — and Strava wins only
    where it genuinely computes something the FIT cannot reproduce.

    Garmin preferred  distance, durations, HR, cadence, power, calories,
                      training effect, coordinates, sub-sport detail
    Strava preferred  elevation gain / high / low (DEM-corrected) and max_speed
                      (own smoothed velocity stream)
    Strava only       name, description, flags, gear, segment achievements
    """
    has_geom = sources_present()["strava_streams"]
    geom_join = (
        "LEFT JOIN strava_track_geom sg ON sg.activity_id = s.id" if has_geom else ""
    )

    def geom(col: str) -> str:
        """Garmin's track first, then Strava's stream. Never Strava's summary."""
        return f"COALESCE(g.{col}, sg.{col})" if has_geom else f"g.{col}"

    lifting = ", ".join(f"'{s}'" for s in sorted(sport_map.LIFTING_CANONICAL))

    # Garmin is the authority on sport wherever its row exists.
    #
    # This is a CASE on the link column, deliberately, not a COALESCE over the
    # two mappings. COALESCE cannot tell "there is no Garmin row" from "the
    # Garmin sport is not in the map" — both are NULL — so an unmapped Garmin
    # sport on a *linked* activity silently inherited Strava's mapping and the
    # NULL-count assertion never fired. A new sport from a future device would
    # have been mislabelled on every linked activity, then raised confusingly
    # on the first Garmin-only one.
    #
    # Written once and reused, because the same expression also drives
    # dedupe_pending and the two must never diverge.
    sport_expr = f"""CASE
                WHEN l.garmin_activity_id IS NOT NULL
                    THEN {sport_map.garmin_case("g.sport")}
                ELSE {sport_map.strava_case("s.sport_type")}
            END"""

    c.execute(f"""
        CREATE OR REPLACE VIEW activities_unified AS
        SELECT
            l.activity_uid,

            -- ── identity and provenance ───────────────────────────────────
            l.source,
            l.link_method,
            l.strava_id,
            l.garmin_activity_id,
            g.source_file_id,
            s.device_name,

            -- ── time ──────────────────────────────────────────────────────
            -- Garmin's int64 epoch becomes a real timestamp here and never
            -- leaks past this boundary.
            epoch_ms(l.activity_uid * 1000) AT TIME ZONE 'UTC' AS start_utc,
            -- Local wall-clock start. Strava's value first; for Garmin-only
            -- activities, the FIT `activity.local_timestamp` offset applied to
            -- the start.
            --
            -- This matters more than it looks. 28% of activities fall on a
            -- different calendar day in UTC than locally, so bucketing rolling
            -- load by UTC date misplaces every US evening session onto the next
            -- day. Before the offset was extracted, 199 Garmin-only activities
            -- had no local time at all and 22 of them bucketed to the wrong
            -- day.
            COALESCE(
                s.start_date_local,
                (epoch_ms(g.start_local_epoch * 1000) AT TIME ZONE 'UTC')::TIMESTAMP
            ) AS start_local,
            s.timezone,
            COALESCE(s.utc_offset, g.utc_offset_sec) AS utc_offset,
            COALESCE(g.duration_sec,    s.elapsed_time) AS elapsed_sec,
            COALESCE(g.moving_time_sec, s.moving_time)  AS moving_sec,

            -- ── sport ─────────────────────────────────────────────────────
            -- Canonical is Garmin's snake_case vocabulary. Finer detail stays
            -- in the two source columns beside it.
            {sport_expr} AS sport_canonical,
            g.sport     AS garmin_sport,
            g.sub_sport AS garmin_sub_sport,
            s.sport_type AS strava_sport_type,

            -- ── distance and speed ────────────────────────────────────────
            COALESCE(g.total_distance_m, s.distance)      AS distance_m,
            COALESCE(g.avg_speed_ms,     s.average_speed) AS avg_speed_ms,
            -- Strava first: it smooths its own velocity stream, and nothing on
            -- the Garmin side reproduces it (enhanced_max_speed is still p90
            -- 1.7 m/s away; the unenhanced field is unscaled on some files).
            COALESCE(s.max_speed, g.max_speed_ms)         AS max_speed_ms,

            -- ── elevation ─────────────────────────────────────────────────
            -- Strava substitutes DEM elevation, which the FIT cannot
            -- reproduce. Garmin's smoothed derivation is the best of three
            -- methods but still reads ~73 m high and reports ~49 m of phantom
            -- climb on treadmills, so it is the fallback only.
            COALESCE(s.total_elevation_gain, g.total_ascent_m) AS elevation_gain_m,
            g.total_descent_m                                  AS descent_m,
            s.elev_high                                        AS elev_high_m,
            s.elev_low                                         AS elev_low_m,

            -- ── heart rate, cadence, power ────────────────────────────────
            COALESCE(g.avg_hr,      s.average_heartrate) AS avg_hr,
            COALESCE(g.max_hr,      s.max_heartrate)     AS max_hr,
            COALESCE(g.avg_cadence, s.average_cadence)   AS avg_cadence,
            g.max_cadence,
            COALESCE(g.avg_power,        s.average_watts)          AS avg_power,
            g.max_power,
            COALESCE(g.normalized_power, s.weighted_average_watts) AS normalized_power,
            s.kilojoules,

            -- ── Garmin-only metrics ───────────────────────────────────────
            g.calories,
            g.total_training_effect,
            g.total_anaerobic_training_effect,

            -- ── geometry ──────────────────────────────────────────────────
            {geom("start_lat")}  AS start_lat,
            {geom("start_lon")}  AS start_lon,
            {geom("end_lat")}    AS end_lat,
            {geom("end_lon")}    AS end_lon,
            {geom("bbox_north")} AS bbox_north,
            {geom("bbox_south")} AS bbox_south,
            {geom("bbox_east")}  AS bbox_east,
            {geom("bbox_west")}  AS bbox_west,

            -- ── Strava-only metadata ──────────────────────────────────────
            s.name,
            s.description,
            s.trainer,
            s.manual,
            s.private,
            s.gear_id,
            s.pr_count,
            s.achievement_count,

            -- ── dedupe status ─────────────────────────────────────────────
            -- Lifting is the one overlap the timestamp join cannot resolve.
            -- 121 Garmin `training` sessions and 167 Strava `WeightTraining`
            -- entries share 83 calendar days, and on those days the records
            -- sit more than an hour apart because the Strava entries are
            -- manual. Both rows are kept and flagged rather than guessed at;
            -- FitNotes and Hevy become the source of truth later.
            --
            -- This flag means "not cross-source resolved", NOT "is a
            -- duplicate": of the 288 rows it marks, ~188 are double-covered
            -- and 100 are genuine singletons. Filter `WHERE NOT
            -- dedupe_pending` for any volume or load metric — correct there,
            -- but the wrong filter if you want lifting heart rate.
            (l.source <> 'both' AND {sport_expr} IN ({lifting})) AS dedupe_pending

        FROM activity_links l
        LEFT JOIN src_strava s ON s.id = l.strava_id
        LEFT JOIN src_garmin g ON g.garmin_activity_id = l.garmin_activity_id
        {geom_join}
    """)

    # Group same-day lifting rows that are probably one session logged twice.
    #
    # Heuristic, and deliberately conservative. Within a calendar day, the
    # Nth Garmin lifting row is paired with the Nth Strava one; anything beyond
    # the shorter list stays unpaired. That handles the common 1-and-1 case and
    # leaves genuine two-a-days alone — a date with two Strava rows and no
    # Garmin row (e.g. "Legs pt1" / "Legs pt 2") pairs nothing.
    #
    # It cannot be exact: the manual Strava entries carry clock times unrelated
    # to the session, so on a 1-Garmin-plus-2-Strava day there is no way to know
    # which Strava row the watch recording belongs to. Hence `possible_` in the
    # status string and `COUNT(DISTINCT session_group)` as an estimate, not a
    # fact. FitNotes and Hevy replace this entirely.
    c.execute("""
        CREATE OR REPLACE VIEW lifting_session_groups AS
        WITH lift AS (
            SELECT activity_uid, source, start_utc::DATE AS d,
                   ROW_NUMBER() OVER (
                       PARTITION BY start_utc::DATE, source ORDER BY start_utc
                   ) AS rn
            FROM activities_unified
            WHERE dedupe_pending
        ),
        per_day AS (
            SELECT d,
                   COUNT(*) FILTER (WHERE source = 'garmin_only') AS n_garmin,
                   COUNT(*) FILTER (WHERE source = 'strava_only') AS n_strava
            FROM lift GROUP BY d
        )
        SELECT l.activity_uid,
               l.rn <= LEAST(p.n_garmin, p.n_strava) AS cross_source_pair,
               CASE WHEN l.rn <= LEAST(p.n_garmin, p.n_strava)
                    THEN 'lift-' || l.d || '-' || l.rn
                    ELSE 'lift-' || l.d || '-' || l.source || '-' || l.rn
               END AS session_group
        FROM lift l JOIN per_day p USING (d)
    """)

    c.execute("""
        CREATE OR REPLACE VIEW activities_unified_clean AS
        SELECT
            activity_uid,
            source,
            start_utc,
            start_local,
            -- The day a session belongs to, for any daily or rolling metric.
            -- Local where known, UTC as a last resort.
            COALESCE(start_local, start_utc)::DATE AS activity_date,
            sport_canonical,
            garmin_sub_sport,
            name,

            -- time
            elapsed_sec,
            moving_sec,
            ROUND(elapsed_sec / 60.0, 2) AS elapsed_min,
            ROUND(moving_sec  / 60.0, 2) AS moving_min,

            -- distance
            distance_m,
            ROUND(distance_m / 1000.0,   3) AS distance_km,
            ROUND(distance_m / 1609.344, 3) AS distance_mi,

            -- pace, on moving time
            CASE WHEN distance_m > 0 AND moving_sec > 0
                 THEN ROUND((moving_sec / 60.0) / (distance_m / 1000.0), 4)
            END AS pace_min_per_km,

            -- elevation
            elevation_gain_m,
            ROUND(elevation_gain_m * 3.28084, 1) AS elevation_gain_ft,

            -- effort
            avg_hr,
            max_hr,
            avg_cadence,
            avg_power,
            normalized_power,
            calories,
            total_training_effect,

            -- flags and provenance
            trainer,
            manual,

            -- ── Columns that exist for the CSV export ─────────────────────
            -- A CSV has no channel but its column names and values, so these
            -- spell the caveat out in full rather than relying on a reader
            -- knowing what `dedupe_pending` means.
            --
            -- data_note: NULL on every row that needs no caveat.
            CASE
                WHEN NOT u.dedupe_pending THEN NULL
                WHEN lsg.cross_source_pair THEN
                    'possible duplicate: Garmin and Strava both recorded a '
                    || 'lifting session this day; rows sharing session_group '
                    || 'are probably ONE session - do not count twice'
                ELSE
                    'single-source lifting session, no counterpart in the '
                    || 'other source - count once'
            END AS data_note,

            -- session_group: COUNT(DISTINCT session_group) is the honest
            -- session count. Identical on rows that are probably one session.
            COALESCE(lsg.session_group, 'uid-' || u.activity_uid) AS session_group,

            dedupe_pending,
            strava_id,
            garmin_activity_id
        FROM activities_unified u
        LEFT JOIN lifting_session_groups lsg USING (activity_uid)
    """)

    c.execute("""
        CREATE OR REPLACE VIEW sport_summary_unified AS
        SELECT
            sport_canonical,
            COUNT(*)                                        AS activity_count,
            SUM(CASE WHEN source = 'both'        THEN 1 ELSE 0 END) AS in_both,
            SUM(CASE WHEN source = 'strava_only' THEN 1 ELSE 0 END) AS strava_only,
            SUM(CASE WHEN source = 'garmin_only' THEN 1 ELSE 0 END) AS garmin_only,
            ROUND(SUM(distance_m / 1000.0), 1)              AS total_km,
            ROUND(SUM(moving_sec) / 3600.0, 1)              AS total_hours,
            ROUND(AVG(avg_hr), 1)                           AS avg_hr,
            MAX(start_utc)::DATE                            AS last_activity
        FROM activities_unified
        GROUP BY sport_canonical
        ORDER BY total_km DESC
    """)


# ── streams_unified ───────────────────────────────────────────────────────────


def _register_streams(c: duckdb.DuckDBPyConnection) -> None:
    """
    One row per instant, in the wide shape.

    Garmin's records are already this shape and pass straight through. Strava's
    streams are stored long — one row per (activity, stream_type, index) — and
    are pivoted, which is why the wide shape was chosen as canonical: Garmin
    carries in 1.21M rows what Strava stores in 9.5M.

    Strava streams carry an index rather than a timestamp, so the instant is
    derived as `start_utc + time`, using the `time` stream's seconds-from-start.

    The pivot only runs for Strava-only activities. Where both lanes have the
    activity, Garmin's records win — they agreed to 0 m and 0 s on every
    matched pair tested, and 383 of 523 had identical point counts.
    """
    present = sources_present()
    parts = []

    if present["garmin_records"]:
        parts.append("""
        SELECT
            l.activity_uid,
            'garmin'                                   AS stream_source,
            epoch_ms(r.timestamp * 1000) AT TIME ZONE 'UTC' AS ts_utc,
            r.timestamp - l.activity_uid               AS t_offset_sec,
            r.lat, r.lon,
            r.altitude,
            r.heart_rate::DOUBLE                       AS heart_rate,
            r.cadence::DOUBLE                          AS cadence,
            r.power::DOUBLE                            AS power,
            r.speed,
            r.distance,
            NULL::DOUBLE                               AS grade,
            NULL::BOOLEAN                              AS moving
        FROM garmin_records r
        JOIN activity_links l
          ON l.garmin_activity_id = r.garmin_activity_id
        """)

    if present["strava_streams"]:
        parts.append("""
        SELECT
            p.activity_uid,
            'strava'                                               AS stream_source,
            epoch_ms((p.activity_uid + p.t_off::BIGINT) * 1000)
                AT TIME ZONE 'UTC'                                 AS ts_utc,
            p.t_off::BIGINT                                        AS t_offset_sec,
            p.lat, p.lon,
            p.altitude,
            p.heart_rate,
            p.cadence,
            p.power,
            p.speed,
            p.distance,
            p.grade,
            p.moving
        FROM (
            SELECT
                l.activity_uid,
                st.idx,
                MAX(CASE WHEN st.stream_type = 'time'            THEN st.value_float END) AS t_off,
                MAX(CASE WHEN st.stream_type = 'distance'        THEN st.value_float END) AS distance,
                MAX(CASE WHEN st.stream_type = 'altitude'        THEN st.value_float END) AS altitude,
                MAX(CASE WHEN st.stream_type = 'velocity_smooth' THEN st.value_float END) AS speed,
                MAX(CASE WHEN st.stream_type = 'heartrate'       THEN st.value_float END) AS heart_rate,
                MAX(CASE WHEN st.stream_type = 'cadence'         THEN st.value_float END) AS cadence,
                MAX(CASE WHEN st.stream_type = 'watts'           THEN st.value_float END) AS power,
                MAX(CASE WHEN st.stream_type = 'grade_smooth'    THEN st.value_float END) AS grade,
                MAX(CASE WHEN st.stream_type = 'latlng'          THEN st.lat END)         AS lat,
                MAX(CASE WHEN st.stream_type = 'latlng'          THEN st.lng END)         AS lon,
                MAX(CASE WHEN st.stream_type = 'moving'          THEN st.moving END)      AS moving
            FROM strava_streams st
            JOIN activity_links l ON l.strava_id = st.activity_id
            -- Garmin wins wherever both exist, so only pivot what it lacks.
            WHERE l.source = 'strava_only'
            GROUP BY l.activity_uid, st.idx
        ) p
        WHERE p.t_off IS NOT NULL
        """)

    if not parts:
        return

    c.execute(
        "CREATE OR REPLACE VIEW streams_unified AS\n"
        + "\n        UNION ALL\n".join(parts)
    )


# ── Weather ───────────────────────────────────────────────────────────────────

# Outdoor, with coordinates. Coordinates already exclude nearly everything
# indoor (a treadmill has no GPS), but a gym session can carry a session start
# position, so the indoor markers are excluded explicitly too.
_INDOOR_SUB_SPORTS = (
    "treadmill",
    "indoor_rowing",
    "indoor_cycling",
    "strength_training",
)


def _outdoor_predicate() -> str:
    lifting = ", ".join(f"'{s}'" for s in sorted(sport_map.LIFTING_CANONICAL))
    indoor = ", ".join(f"'{s}'" for s in _INDOOR_SUB_SPORTS)
    return f"""start_lat IS NOT NULL
          AND NOT COALESCE(trainer, false)
          AND COALESCE(garmin_sub_sport, '') NOT IN ({indoor})
          AND sport_canonical NOT IN ({lifting})"""


def _cell(col: str) -> str:
    """Grid index, floor(x + 0.5) exactly as wx_archive.cell_index computes it."""
    return f"CAST(floor({col} / {GRID_DEG} + 0.5) AS INTEGER)"


# One weather sample per 15 minutes of track. The weather is hourly and its
# model grid is ~9 km, and a runner covers ~3 km in 15 minutes, so 5-minute
# samples would triple the requests for values that differ only by
# interpolation. Per-second detail that does matter — heading against the wind
# — comes from the track itself at analysis time, joined to these samples.
SAMPLE_INTERVAL_SEC = 900


def _register_weather(c: duckdb.DuckDBPyConnection) -> None:
    """
    Weather is keyed by grid cell and UTC hour, never by activity, so these
    views do the matching. Everything stays in naive UTC: `start_utc` is
    tz-aware and DuckDB would otherwise cast it to a date or hour in the
    session timezone — the same gotcha as the cross-source join.

    weather_samples           where and when each outdoor activity is sampled
    weather_needed            the (cell, UTC day) pairs those samples need
    activity_weather_samples  weather at each sample (needs the weather lane)
    activity_weather          one row per activity, aggregated over samples

    The first two are always registered; weather_needed is what
    weather/fetch.py reads to decide what to request.
    """
    outdoor = _outdoor_predicate()
    present = sources_present()
    has_streams = present["garmin_records"] or present["strava_streams"]

    # Samples: the first GPS point in each 15-minute bucket of the track, plus
    # the last GPS point, so the end of a run is covered however it divides.
    # An outdoor activity with no GPS track at all (none today, but a Garmin
    # session can carry a start position without records) gets one sample at
    # its start location and midpoint time.
    track = (
        f"""
        pts AS (
            SELECT su.activity_uid, su.t_offset_sec::DOUBLE AS t_off, su.lat, su.lon
            FROM streams_unified su
            SEMI JOIN act ON act.activity_uid = su.activity_uid
            WHERE su.lat IS NOT NULL AND su.lon IS NOT NULL
        ),
        track AS (
            SELECT activity_uid, min(t_off) AS t_off,
                   arg_min(lat, t_off) AS lat, arg_min(lon, t_off) AS lon
            FROM pts
            GROUP BY activity_uid, floor(t_off / {SAMPLE_INTERVAL_SEC})
            UNION
            SELECT activity_uid, max(t_off),
                   arg_max(lat, t_off), arg_max(lon, t_off)
            FROM pts
            GROUP BY activity_uid
        ),"""
        if has_streams
        else """
        track AS (
            SELECT NULL::BIGINT AS activity_uid, NULL::DOUBLE AS t_off,
                   NULL::DOUBLE AS lat, NULL::DOUBLE AS lon
            WHERE false
        ),"""
    )
    c.execute(f"""
        CREATE OR REPLACE VIEW weather_samples AS
        WITH act AS (
            SELECT activity_uid, start_utc AT TIME ZONE 'UTC' AS t0,
                   elapsed_sec, start_lat, start_lon
            FROM activities_unified
            WHERE {outdoor}
        ),
        {track}
        s AS (
            SELECT activity_uid, t_off, lat, lon FROM track
            UNION ALL
            SELECT activity_uid, COALESCE(elapsed_sec, 0) / 2.0, start_lat, start_lon
            FROM act
            WHERE activity_uid NOT IN (SELECT activity_uid FROM track)
        )
        SELECT
            s.activity_uid,
            s.t_off AS t_offset_sec,
            act.t0 + to_seconds(s.t_off) AS ts_utc,
            s.lat,
            s.lon,
            {_cell("s.lat")} AS cell_lat,
            {_cell("s.lon")} AS cell_lon
        FROM s
        JOIN act USING (activity_uid)
    """)

    # Both hours around each sample have to be on disk: interpolation uses the
    # hour at or before it and the hour after, so a sample in the last hour of a
    # UTC day needs the next day as well. The day of the hour *before* is
    # fetched too, as a margin — a sample just after midnight then has the
    # previous evening, for wider-window interpolation or "rain in the hour
    # before" — at the cost of some extra requests.
    c.execute("""
        CREATE OR REPLACE VIEW weather_needed AS
        SELECT DISTINCT cell_lat, cell_lon, CAST(ts_utc + o AS DATE) AS day
        FROM weather_samples,
             (VALUES (INTERVAL '-1 hour'), (INTERVAL '0 hour'), (INTERVAL '1 hour')) v(o)
    """)

    if not WEATHER_HOURLY.exists():
        return

    c.execute(f"""
        CREATE OR REPLACE VIEW weather_hourly AS
        SELECT * FROM read_parquet('{as_sql(WEATHER_HOURLY)}')
    """)

    # Weather at each sample: linear between the two surrounding hours for
    # instantaneous quantities, nearest hour for direction, daylight and
    # weather code (a mean of 350° and 10° is not 180°), and the hour
    # *containing* the sample for anything Open-Meteo reports over the
    # preceding hour — rain, snowfall, sunshine and radiation are all labelled
    # at the end of the hour they describe. With no later hour on disk, the
    # earlier one stands alone, and `both_hours` says so.
    def lerp(col: str) -> str:
        return f"lo.{col} + (COALESCE(hi.{col}, lo.{col}) - lo.{col}) * b.frac AS {col}"

    def nearest(col: str) -> str:
        return (
            f"CASE WHEN b.frac >= 0.5 AND hi.{col} IS NOT NULL "
            f"THEN hi.{col} ELSE lo.{col} END AS {col}"
        )

    def containing(col: str) -> str:
        return f"COALESCE(hi.{col}, lo.{col}) AS {col}"

    c.execute(f"""
        CREATE OR REPLACE VIEW activity_weather_samples AS
        WITH b AS (
            SELECT
                *,
                date_trunc('hour', ts_utc) AS h0,
                (epoch(ts_utc) - epoch(date_trunc('hour', ts_utc))) / 3600.0 AS frac
            FROM weather_samples
        )
        SELECT
            b.activity_uid,
            b.t_offset_sec,
            b.ts_utc,
            b.lat,
            b.lon,
            lo.elevation_m,
            hi.time_utc IS NOT NULL AS both_hours,
            {lerp("temperature_c")},
            {lerp("relative_humidity_pct")},
            {lerp("dew_point_c")},
            {lerp("apparent_temperature_c")},
            {lerp("wet_bulb_c")},
            {lerp("vapour_pressure_deficit_kpa")},
            {containing("shortwave_radiation_wm2")},
            {containing("direct_radiation_wm2")},
            {containing("diffuse_radiation_wm2")},
            {containing("sunshine_duration_s")},
            {nearest("is_day")},
            {lerp("cloud_cover_pct")},
            {lerp("wind_speed_ms")},
            {lerp("wind_gusts_ms")},
            {nearest("wind_direction_deg")},
            {lerp("surface_pressure_hpa")},
            {containing("precipitation_mm")},
            {containing("rain_mm")},
            {containing("snowfall_cm")},
            {lerp("snow_depth_m")},
            {lerp("soil_moisture_m3m3")},
            {nearest("weather_code")}
        FROM b
        JOIN weather_hourly lo
          ON lo.cell_lat = b.cell_lat AND lo.cell_lon = b.cell_lon
         AND lo.time_utc = b.h0
        LEFT JOIN weather_hourly hi
          ON hi.cell_lat = b.cell_lat AND hi.cell_lon = b.cell_lon
         AND hi.time_utc = b.h0 + INTERVAL 1 HOUR
    """)

    # One row per activity. Means for the continuous quantities, the range for
    # temperature (a long run can warm up by several degrees), the strongest
    # gust and wettest hour, and a speed-weighted vector mean for wind
    # direction — the arithmetic mean of 350° and 10° is 180°. weather_code
    # takes the max: WMO codes rise roughly with severity, so it reports the
    # worst conditions met. `samples_missing` > 0 means some samples have no
    # weather on disk yet, so the aggregate covers part of the activity, and
    # `samples_one_hour` counts samples that had only the earlier hour to go on.
    # Wet bulb and dew point also keep their max: heat stress is set by the
    # worst stretch of a run, not its average.
    c.execute("""
        CREATE OR REPLACE VIEW activity_weather AS
        SELECT
            s.activity_uid,
            COUNT(*)                                AS samples,
            COUNT(*) - COUNT(w.activity_uid)        AS samples_missing,
            COUNT(*) FILTER (NOT w.both_hours)      AS samples_one_hour,
            avg(w.temperature_c)                    AS temperature_c,
            min(w.temperature_c)                    AS temperature_min_c,
            max(w.temperature_c)                    AS temperature_max_c,
            avg(w.relative_humidity_pct)            AS relative_humidity_pct,
            avg(w.dew_point_c)                      AS dew_point_c,
            max(w.dew_point_c)                      AS dew_point_max_c,
            avg(w.apparent_temperature_c)           AS apparent_temperature_c,
            avg(w.wet_bulb_c)                       AS wet_bulb_c,
            max(w.wet_bulb_c)                       AS wet_bulb_max_c,
            avg(w.vapour_pressure_deficit_kpa)      AS vapour_pressure_deficit_kpa,
            avg(w.shortwave_radiation_wm2)          AS shortwave_radiation_wm2,
            avg(w.direct_radiation_wm2)             AS direct_radiation_wm2,
            avg(w.diffuse_radiation_wm2)            AS diffuse_radiation_wm2,
            avg(w.sunshine_duration_s) / 3600.0     AS sunshine_fraction,
            avg(w.is_day::INTEGER)                  AS daylight_fraction,
            avg(w.cloud_cover_pct)                  AS cloud_cover_pct,
            avg(w.wind_speed_ms)                    AS wind_speed_ms,
            max(w.wind_gusts_ms)                    AS wind_gusts_max_ms,
            (degrees(atan2(
                avg(w.wind_speed_ms * sin(radians(w.wind_direction_deg))),
                avg(w.wind_speed_ms * cos(radians(w.wind_direction_deg)))
            )) + 360) % 360                         AS wind_direction_deg,
            avg(w.surface_pressure_hpa)             AS surface_pressure_hpa,
            max(w.precipitation_mm)                 AS precipitation_max_mm,
            max(w.rain_mm)                          AS rain_max_mm,
            max(w.snowfall_cm)                      AS snowfall_max_cm,
            avg(w.snow_depth_m)                     AS snow_depth_m,
            avg(w.soil_moisture_m3m3)               AS soil_moisture_m3m3,
            max(w.weather_code)                     AS weather_code,
            avg(w.elevation_m)                      AS elevation_m
        FROM weather_samples s
        LEFT JOIN activity_weather_samples w
          ON w.activity_uid = s.activity_uid AND w.t_offset_sec = s.t_offset_sec
        GROUP BY s.activity_uid
        HAVING COUNT(w.activity_uid) > 0
    """)


# ── Registration ──────────────────────────────────────────────────────────────


def register_all(c: duckdb.DuckDBPyConnection) -> None:
    """Rebuild every view. Safe to call repeatedly; cheap."""
    present = sources_present()
    missing = [k for k, v in present.items() if not v]
    if not present["strava_activities"] or not present["garmin_activities"]:
        raise RuntimeError(
            "The unified layer needs both lanes' activities.parquet. Missing: "
            f"{missing}. Run strava/transform.py and garmin/pipeline.py first."
        )

    _register_lanes(c)
    links.build_links(c)
    _register_strava_geometry(c)
    _register_activities(c)
    _register_streams(c)
    _assert_sports_mapped(c)
    _register_weather(c)


def _assert_sports_mapped(c: duckdb.DuckDBPyConnection) -> None:
    """
    An unmapped sport resolves to NULL, which would silently drop rows out of
    every sport filter. Fail loudly instead.

    This check is only sound because `sport_expr` picks its source by whether
    the Garmin row exists rather than by COALESCE — see the comment there. With
    a COALESCE an unmapped Garmin sport on a linked activity resolved to
    Strava's mapping, so there was no NULL for this to count.
    """
    bad = c.execute("""
        SELECT COUNT(*) FROM activities_unified WHERE sport_canonical IS NULL
    """).fetchone()[0]
    if not bad:
        return
    gs = [r[0] for r in c.execute("SELECT DISTINCT sport FROM src_garmin").fetchall()]
    ss = [
        r[0] for r in c.execute("SELECT DISTINCT sport_type FROM src_strava").fetchall()
    ]
    report = sport_map.unmapped_report(gs, ss)
    raise sport_map.UnmappedSportError(
        f"{bad} activities have no canonical sport. Unmapped values: "
        f"{report or 'none found — check the CASE expressions'}. "
        f"Add them to unified/sport_map.py."
    )


conn: duckdb.DuckDBPyConnection = _open()


# ── Query helpers ─────────────────────────────────────────────────────────────


def query(sql: str, as_df: bool = True):
    result = conn.execute(sql)
    return result.df() if as_df else result.arrow()


def show(sql: str, max_rows: int = 20) -> None:
    df = query(sql)
    print(df.to_string(max_rows=max_rows))
    print(f"({len(df):,} rows)")


# Internal plumbing, not part of the public surface: src_* normalise the two
# lanes' time columns for the join, overrides is the loaded CSV, and
# strava_track_geom is the coordinate fallback, and weather_samples /
# weather_needed are the weather lane's fetch plan.
_INTERNAL = {
    "src_strava",
    "src_garmin",
    "overrides",
    "strava_track_geom",
    "weather_samples",
    "weather_needed",
}


def list_views(include_internal: bool = False) -> list[str]:
    names = query("SHOW TABLES")["name"].tolist()
    return names if include_internal else [n for n in names if n not in _INTERNAL]


# ── CLI ───────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    args = sys.argv[1:]

    if args and args[0] == "--check":
        print("── Link invariants ──")
        failures = 0
        for r in links.check_invariants(conn, strict=False):
            mark = "✓" if r["passed"] else "✗"
            print(f"  {mark} {r['check']:38s} {r['value']}")
            if not r["passed"]:
                failures += 1
                print(f"      {r['detail']}")
        s = links.summary(conn)
        print(
            f"\n  {s['total']:,} activities — {s['both']:,} in both, "
            f"{s['strava_only']:,} Strava-only, {s['garmin_only']:,} Garmin-only"
            f" ({s['overridden']} overridden)"
        )
        sys.exit(1 if failures else 0)

    if args:
        show(" ".join(args))
    else:
        s = links.summary(conn)
        print(f"Unified DuckDB → {DB_PATH}")
        print(
            f"  {s['total']:,} activities — {s['both']:,} in both, "
            f"{s['strava_only']:,} Strava-only, {s['garmin_only']:,} Garmin-only"
        )
        print("\nViews:")
        for v in sorted(list_views()):
            print(f"  {v}")
        print("\n  python db.py --check     run the link invariants")
