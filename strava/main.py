# Show a summary of local Strava data from the database.
# Optionally sync new activities from Strava first.
#
# Usage:
#   python main.py                 # show summary, export CSV for Claude
#   python main.py --sync          # sync new activities, then show summary + export
#   python main.py --sync --no-streams   # sync without fetching stream data
#   python main.py --athlete       # re-fetch and cache the athlete profile (no activity sync)
#   python main.py --no-export     # skip writing the CSV export
#   python main.py --export-path other/folder/activities.csv   # custom export location

import argparse
import os
from db import conn
from storage import PROJECT_ROOT, get_athlete as get_cached_athlete


# ── Claude export ─────────────────────────────────────────────

# Anchored to the repo root so the export lands in the same place no matter
# which directory you invoke from.
DEFAULT_EXPORT_PATH = str(PROJECT_ROOT / "claude_export" / "activities.csv")
DEFAULT_STREAMS_EXPORT_PATH = str(PROJECT_ROOT / "claude_export" / "streams.csv")


def export_for_claude(path: str = DEFAULT_EXPORT_PATH) -> None:
    """Write a flat CSV of all activities to disk.

    CSV is plain text, so it survives upload/chat-attach intact — unlike the
    .duckdb file, which is binary and gets mangled if anything along the way
    treats it as text. Pulls from activities_clean, which already has
    distance/pace/HR/elevation in convenient units (mi, km, min/km, ft),
    so no further transformation is needed on the receiving end.
    """
    out_dir = os.path.dirname(path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    try:
        conn.sql(
            "COPY (SELECT * FROM activities_clean ORDER BY start_date_local) "
            f"TO '{path}' (HEADER, DELIMITER ',')"
        )
        print(f"  Exported activities for Claude -> {path}")
    except Exception as e:
        print(f"  (could not export activities for Claude: {e})")


def export_streams_for_claude(
    activity_ids: list[int], path: str = DEFAULT_STREAMS_EXPORT_PATH
) -> None:
    """Optional: export per-second stream data for a specific set of activities.

    Only use this for deep-dive analysis on a handful of runs (e.g. a hard
    effort or an easy run you want HR-drift analyzed) — streams data is large
    and not needed for weekly-load / frequency questions.
    """
    if not activity_ids:
        print("  No activity_ids given, skipping streams export.")
        return
    out_dir = os.path.dirname(path)
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
    ids_sql = ", ".join(str(i) for i in activity_ids)
    try:
        conn.sql(
            f"COPY (SELECT * FROM streams WHERE activity_id IN ({ids_sql})) "
            f"TO '{path}' (HEADER, DELIMITER ',')"
        )
        print(f"  Exported streams for {len(activity_ids)} activities -> {path}")
    except Exception as e:
        print(f"  (could not export streams for Claude: {e})")


# ── Display helpers ───────────────────────────────────────────


def format_activities(activities: list[dict]) -> str:
    """Format a list of activity dicts as a plain-text table."""
    if not activities:
        return "No activities found."
    lines = []
    for act in activities:
        distance_mi = act.get("distance", 0) / 1609.344
        lines.append(
            f"[{act['id']}]  {act['start_date_local'][:10]}  "
            f"{act['sport_type']:<20}  "
            f"{act['name']:<30}  "
            f"{distance_mi:.2f} mi"
        )
    return "\n".join(lines)


def print_activities(activities: list[dict]) -> None:
    print(format_activities(activities))


# ── Summary display ───────────────────────────────────────────


def print_summary(athlete: dict) -> None:
    name = f"{athlete.get('firstname', '')} {athlete.get('lastname', '')}".strip()
    print(f"\n── Hello, {name or 'athlete'}! ─────────────────")

    # Per-sport totals from the DB
    try:
        conn.sql("SELECT * FROM sport_summary").show()
    except Exception as e:
        print(f"  (could not load sport summary: {e})")

    # Last 10 activities
    print("\n── Last 10 activities ────────────────────────────────")
    try:
        conn.sql(
            "SELECT start_date_local::DATE AS date, sport_type,name,distance_mi,pace_min_per_km,average_heartrate FROM activities_clean WHERE sport_type = 'Run' ORDER BY start_date_local DESC LIMIT 10;"
        ).show()
    except Exception as e:
        print(f"  (could not load recent activities: {e})")


# ── Entry point ───────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Show Strava summary from local DB; optionally sync first"
    )
    parser.add_argument(
        "--sync",
        action="store_true",
        help="Fetch new activities from Strava before showing summary",
    )
    parser.add_argument(
        "--no-streams",
        action="store_true",
        help="When syncing, skip fetching stream data for new activities",
    )
    parser.add_argument(
        "--athlete",
        action="store_true",
        help="Re-fetch and overwrite the cached athlete profile",
    )
    parser.add_argument(
        "--no-export",
        action="store_true",
        help="Skip writing the CSV export for Claude",
    )
    parser.add_argument(
        "--export-path",
        default=DEFAULT_EXPORT_PATH,
        help=f"Where to write the Claude CSV export (default: {DEFAULT_EXPORT_PATH})",
    )
    args = parser.parse_args()

    if args.sync:
        from strava_client import StravaClient
        from sync import sync

        client = StravaClient()
        sync(
            client,
            fetch_streams=not args.no_streams,
            fetch_athlete=args.athlete,
        )
    elif args.athlete:
        # Refresh profile without touching activities
        from strava_client import StravaClient
        from storage import save_athlete

        print("Fetching athlete profile…")
        client = StravaClient()
        athlete_data = client.get_athlete()
        save_athlete(athlete_data)
        print(f"  Updated: {athlete_data['firstname']} {athlete_data['lastname']}")

    athlete = get_cached_athlete()
    if athlete is None:
        print("\nNo cached athlete profile found. Run with --athlete to fetch it.\n")
        athlete = {}

    print_summary(athlete)

    if not args.no_export:
        export_for_claude(args.export_path)


if __name__ == "__main__":
    main()
