# DuckDB views over Parquet — the query engine for the stack.
#
# Usage
# -----
#   from db import conn
#   df = conn.execute("SELECT * FROM activities WHERE sport_type = 'Run'").df()
#
# Or from the command line:
#   python db.py                          # launches interactive DuckDB shell
#   python db.py "SELECT COUNT(*) FROM activities"

from __future__ import annotations

import sys

import duckdb

from storage import DATA_DIR, PARQUET_DIR

# Lives inside the Strava data lane: data/strava/strava.duckdb
DB_PATH = DATA_DIR / "strava.duckdb"

# ── Connection ────────────────────────────────────────────────


def _open(read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """Open (or create) the DuckDB database and register views over Parquet."""
    c = duckdb.connect(str(DB_PATH), read_only=read_only)
    _register_views(c)
    return c


def _parquet(name: str) -> str:
    """Path to a Parquet file expressed for DuckDB."""
    return str(PARQUET_DIR / f"{name}.parquet")


def _register_views(c: duckdb.DuckDBPyConnection) -> None:
    """Create or replace views so queries always reflect the latest Parquet."""
    activities_path = PARQUET_DIR / "activities.parquet"
    if activities_path.exists():
        c.execute(f"""
            CREATE OR REPLACE VIEW activities AS
            SELECT * FROM read_parquet('{_parquet("activities")}')
        """)

    # streams — glob across monthly files
    streams_glob = str(PARQUET_DIR / "streams" / "*.parquet")
    streams_files = list((PARQUET_DIR / "streams").glob("*.parquet"))
    if streams_files:
        c.execute(f"""
            CREATE OR REPLACE VIEW streams AS
            SELECT * FROM read_parquet('{streams_glob}')
        """)

    # ── Convenience derived views ──────────────────────────────

    if activities_path.exists():
        c.execute("""
            CREATE OR REPLACE VIEW activities_clean AS
            SELECT
                id,
                athlete_id,
                name,
                sport_type,
                start_date,
                start_date_local,
                timezone,

                -- time
                elapsed_time,
                moving_time,
                ROUND(elapsed_time / 60.0, 2) AS elapsed_min,
                ROUND(moving_time  / 60.0, 2) AS moving_min,

                -- distance
                distance,
                ROUND(distance / 1000.0, 3)   AS distance_km,
                ROUND(distance / 1609.344, 3) AS distance_mi,

                -- pace (min/km) — null for non-moving sports
                CASE WHEN distance > 0 AND moving_time > 0
                     THEN ROUND((moving_time / 60.0) / (distance / 1000.0), 4)
                END AS pace_min_per_km,

                -- elevation
                total_elevation_gain                     AS elevation_gain_m,
                ROUND(total_elevation_gain * 3.28084, 1) AS elevation_gain_ft,

                -- heart rate / power
                average_heartrate,
                max_heartrate,
                average_watts,
                weighted_average_watts,
                kilojoules,

                -- flags
                trainer, commute, manual, private,
                gear_id,

                -- location
                start_lat, start_lng,
                location_city, location_state, location_country,

                -- social
                kudos_count, pr_count, achievement_count
            FROM activities
        """)

        c.execute("""
            CREATE OR REPLACE VIEW sport_summary AS
            SELECT
                sport_type,
                COUNT(*)                              AS activity_count,
                ROUND(SUM(distance / 1000.0), 1)      AS total_km,
                ROUND(SUM(moving_time) / 3600.0, 1)   AS total_hours,
                ROUND(AVG(distance / 1000.0), 2)      AS avg_km,
                ROUND(AVG(average_heartrate), 1)      AS avg_hr,
                MAX(start_date_local)::DATE            AS last_activity
            FROM activities
            GROUP BY sport_type
            ORDER BY total_km DESC
        """)


# ── Module-level connection (import and use directly) ─────────

conn: duckdb.DuckDBPyConnection = _open()


# ── Query helpers ─────────────────────────────────────────────


def query(sql: str, as_df: bool = True):
    """Run *sql* and return a DataFrame (default) or Arrow Table."""
    result = conn.execute(sql)
    return result.df() if as_df else result.arrow()


def show(sql: str, max_rows: int = 20) -> None:
    """Pretty-print query results to stdout."""
    df = query(sql)
    print(df.to_string(max_rows=max_rows))
    print(f"({len(df):,} rows)")


def ensure_db() -> None:
    """Register all views. Safe to call multiple times."""
    _register_views(conn)


def list_views() -> list[str]:
    """Return names of all views registered in the database."""
    df = query("SHOW TABLES")
    return df["name"].tolist()


# ── CLI ───────────────────────────────────────────────────────
if __name__ == "__main__":
    if len(sys.argv) > 1:
        sql = " ".join(sys.argv[1:])
        show(sql)
    else:
        print("Strava DuckDB — available views:")
        for v in list_views():
            print(f"  {v}")
        print("\nEntering interactive shell (Ctrl-D to exit)…")
        import subprocess

        subprocess.run(["duckdb", str(DB_PATH)])
