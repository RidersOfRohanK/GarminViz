# db.py
#
# DuckDB views over the Garmin Parquet outputs.
# Mirrors the pattern from the Strava db.py so both datasets
# can eventually be queried side-by-side with the same ergonomics.
#
# Usage
# -----
#   from db import conn
#   df = conn.execute("SELECT * FROM garmin_activities WHERE sport = 'running'").df()
#
# CLI
#   python db.py                                   # list views
#   python db.py "SELECT COUNT(*) FROM garmin_records"

from __future__ import annotations

import sys

import duckdb

from storage import GARMIN_DIR, ACTIVITIES_PATH, SESSIONS_PATH, LAPS_PATH, RECORDS_DIR

# Lives inside the Garmin data lane: data/garmin/garmin.duckdb
DB_PATH = GARMIN_DIR / "garmin.duckdb"


def _open(read_only: bool = False) -> duckdb.DuckDBPyConnection:
    c = duckdb.connect(str(DB_PATH), read_only=read_only)
    _register_views(c)
    return c


def _register_views(c: duckdb.DuckDBPyConnection) -> None:
    if ACTIVITIES_PATH.exists():
        c.execute(f"""
            CREATE OR REPLACE VIEW garmin_activities AS
            SELECT * FROM read_parquet('{ACTIVITIES_PATH}')
        """)

    if SESSIONS_PATH.exists():
        c.execute(f"""
            CREATE OR REPLACE VIEW garmin_sessions AS
            SELECT * FROM read_parquet('{SESSIONS_PATH}')
        """)

    if LAPS_PATH.exists():
        c.execute(f"""
            CREATE OR REPLACE VIEW garmin_laps AS
            SELECT * FROM read_parquet('{LAPS_PATH}')
        """)

    records_glob = str(RECORDS_DIR / "**" / "*.parquet")
    records_files = list(RECORDS_DIR.glob("**/*.parquet"))
    if records_files:
        c.execute(f"""
            CREATE OR REPLACE VIEW garmin_records AS
            SELECT * FROM read_parquet('{records_glob}', hive_partitioning=true)
        """)

    # ── Derived convenience views ──────────────────────────────────────────────

    if ACTIVITIES_PATH.exists():
        c.execute("""
            CREATE OR REPLACE VIEW garmin_activities_clean AS
            SELECT
                garmin_activity_id,
                sport,
                sub_sport,

                -- timestamps
                epoch_ms(start_time * 1000) AS start_ts_utc,
                epoch_ms(end_time   * 1000) AS end_ts_utc,
                duration_sec,
                moving_time_sec,
                ROUND(duration_sec    / 60.0, 2) AS duration_min,
                ROUND(moving_time_sec / 60.0, 2) AS moving_min,

                -- distance
                total_distance_m,
                ROUND(total_distance_m / 1000.0,   3) AS distance_km,
                ROUND(total_distance_m / 1609.344, 3) AS distance_mi,

                -- elevation. Smoothed from the record stream; still reads
                -- ~73 m high against Strava, which DEM-corrects. Prefer
                -- Strava's figure wherever a cross-source link exists.
                total_ascent_m,
                total_descent_m,
                ROUND(total_ascent_m * 3.28084, 1) AS ascent_ft,

                -- pace: moving time, to match the Strava lane's definition
                CASE WHEN total_distance_m > 0 AND moving_time_sec > 0
                     THEN ROUND((moving_time_sec / 60.0) / (total_distance_m / 1000.0), 4)
                END AS pace_min_per_km,

                -- speed
                avg_speed_ms,
                max_speed_ms,

                -- heart rate, cadence & power
                avg_hr,
                max_hr,
                avg_cadence,
                max_cadence,
                avg_power,
                max_power,
                normalized_power,
                calories,

                -- Garmin-only load metrics (no Strava equivalent)
                total_training_effect,
                total_anaerobic_training_effect,

                -- geometry, derived from the record stream. Never from
                -- Strava, whose summary coordinates are privacy-obfuscated
                -- to ~500 m on about half of all activities.
                start_lat, start_lon,
                end_lat,   end_lon,
                bbox_north, bbox_south, bbox_east, bbox_west,

                source_file_id
            FROM garmin_activities
        """)

        c.execute("""
            CREATE OR REPLACE VIEW garmin_sport_summary AS
            SELECT
                sport,
                COUNT(*)                                     AS activity_count,
                ROUND(SUM(total_distance_m / 1000.0), 1)     AS total_km,
                ROUND(SUM(moving_time_sec) / 3600.0, 1)      AS total_hours,
                ROUND(AVG(total_distance_m / 1000.0), 2)     AS avg_km,
                ROUND(AVG(avg_hr), 1)                        AS avg_hr,
                ROUND(AVG(total_training_effect), 2)         AS avg_training_effect,
                epoch_ms(MAX(start_time) * 1000)::DATE       AS last_activity
            FROM garmin_activities
            GROUP BY sport
            ORDER BY total_km DESC
        """)


conn: duckdb.DuckDBPyConnection = _open()


def query(sql: str, as_df: bool = True):
    result = conn.execute(sql)
    return result.df() if as_df else result.arrow()


def show(sql: str, max_rows: int = 20) -> None:
    df = query(sql)
    print(df.to_string(max_rows=max_rows))
    print(f"({len(df):,} rows)")


def list_views() -> list[str]:
    df = query("SHOW TABLES")
    return df["name"].tolist()


if __name__ == "__main__":
    if len(sys.argv) > 1:
        sql = " ".join(sys.argv[1:])
        show(sql)
    else:
        print("Garmin DuckDB — available views:")
        for v in list_views():
            print(f"  {v}")
        print("\nEntering interactive shell (Ctrl-D to exit)…")
        import subprocess

        subprocess.run(["duckdb", str(DB_PATH)])
