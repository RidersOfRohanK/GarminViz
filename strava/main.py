# Show a summary of local Strava data from the database.
# Optionally sync new activities from Strava first.
#
# Usage:
#   python main.py                 # show summary from local DB (no API calls)
#   python main.py --sync          # sync new activities, then show summary
#   python main.py --sync --no-streams   # sync without fetching stream data
#   python main.py --athlete       # re-fetch and cache the athlete profile (no activity sync)

import argparse
from db import conn
from storage import get_athlete as get_cached_athlete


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
            "SELECT start_date_local::DATE AS date, sport_type,name,distance_mi,pace_min_per_km,average_heartrate FROM activities_clean WHERE sport_type = 'Run' ORDER BY start_date_local DESC LIMIT 10;").show()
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


if __name__ == "__main__":
    main()
