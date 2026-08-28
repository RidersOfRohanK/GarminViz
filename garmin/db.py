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

                -- timestamps
                epoch_ms(start_time * 1000) AS start_ts_utc,
                epoch_ms(end_time   * 1000) AS end_ts_utc,
                duration_sec,
                ROUND(duration_sec / 60.0, 2) AS duration_min,

                -- distance
                total_distance_m,
                ROUND(total_distance_m / 1000.0,   3) AS distance_km,
                ROUND(total_distance_m / 1609.344, 3) AS distance_mi,

                -- elevation
                total_ascent_m,
                ROUND(total_ascent_m * 3.28084, 1) AS ascent_ft,

                -- pace (min/km)
                CASE WHEN total_distance_m > 0 AND duration_sec > 0
                     THEN ROUND((duration_sec / 60.0) / (total_distance_m / 1000.0), 4)
                END AS pace_min_per_km,

                -- heart rate & power
                avg_hr,
                max_hr,
                avg_power,
                normalized_power,
                calories,

                source_file_id
            FROM garmin_activities
        """)

        c.execute("""
            CREATE OR REPLACE VIEW garmin_sport_summary AS
            SELECT
                sport,
                COUNT(*)                                   AS activity_count,
                ROUND(SUM(total_distance_m / 1000.0), 1)  AS total_km,
                ROUND(SUM(duration_sec) / 3600.0, 1)      AS total_hours,
                ROUND(AVG(total_distance_m / 1000.0), 2)  AS avg_km,
                ROUND(AVG(avg_hr), 1)                     AS avg_hr,
                epoch_ms(MAX(start_time) * 1000)::DATE    AS last_activity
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
