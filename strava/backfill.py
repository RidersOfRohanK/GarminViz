# Run once to pull your entire Strava history into raw JSON and then Parquet.
#
# Usage:
#   python backfill.py
#   python backfill.py --no-streams        # skip stream data (faster, fewer API calls)
#   python backfill.py --athlete           # fetch/overwrite the athlete profile
#   python backfill.py --after 2024-01-01  # only backfill after a date

import argparse
import time
from datetime import datetime, timezone

from strava_client import StravaClient
from storage import (
    save_athlete,
    save_activity_detail,
    save_streams,
    archived_detail_ids,
    archived_stream_ids,
    can_have_streams,
    mark_no_streams,
    purge_zero_byte_files,
)
from transform import build_all
from db import ensure_db


# Strava rate limits: 100 requests / 15 min, 1000 requests / day.
DETAIL_PAUSE = 2.5
STREAM_PAUSE = 2.5

_STREAM_KEYS = [
    "time",
    "distance",
    "latlng",
    "altitude",
    "velocity_smooth",
    "heartrate",
    "cadence",
    "watts",
    "moving",
    "grade_smooth",
]


def _parse_date(s: str) -> int:
    """Convert a YYYY-MM-DD string to a UTC epoch int for Strava's `after` param."""
    dt = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def backfill(
    fetch_streams: bool = True,
    fetch_athlete: bool = False,
    after: int | None = None,
) -> None:
    purge_zero_byte_files()
    client = StravaClient()

    # ── Athlete profile (optional, overwrites existing file) ───
    if fetch_athlete:
        print("Fetching athlete profile…")
        athlete = client.get_athlete()
        save_athlete(athlete)
        print(
            f"  Updated: {athlete['firstname']} {athlete['lastname']} (id={athlete['id']})"
        )

    # ── Activity list ──────────────────────────────────────────
    print("\nFetching full activity list from Strava…")
    all_activities = client.get_all_activities(after=after)
    print(f"Strava API returned: {len(all_activities):,} activities")
    print(f"Files on disk:       {len(archived_detail_ids()):,} activities")

    # ── Activity details (skip already archived) ───────────────
    already_have = archived_detail_ids()
    need_detail = [a for a in all_activities if a["id"] not in already_have]

    print(f"\nActivity details already on disk : {len(already_have):,}")
    print(f"Activity details to fetch        : {len(need_detail):,}")

    for i, summary in enumerate(need_detail, 1):
        aid = summary["id"]
        date = summary.get("start_date_local", "")[:10]
        name = summary.get("name", "")
        print(f"  [{i:>4}/{len(need_detail)}]  {date}  {name[:40]}", end="", flush=True)
        try:
            detail = client.get_activity(aid)
            save_activity_detail(detail)
            print("  ✓")
        except Exception as e:
            print(f"  ✗  {e}")
        time.sleep(DETAIL_PAUSE)

    # ── Streams (optional) ─────────────────────────────────────
    if fetch_streams:
        already_resolved = archived_stream_ids()
        # Build a lookup so we can call can_have_streams() on the summary object
        activity_by_id = {a["id"]: a for a in all_activities}
        all_ids = set(activity_by_id)
        pending = all_ids - already_resolved

        eligible = sorted(
            aid for aid in pending if can_have_streams(activity_by_id[aid])
        )
        ineligible = sorted(
            aid for aid in pending if not can_have_streams(activity_by_id[aid])
        )

        # Permanently mark activities that can never produce stream data
        for aid in ineligible:
            mark_no_streams(aid)

        print(f"\nStream files / sentinels on disk  : {len(already_resolved):,}")
        print(
            f"Ineligible (no GPS/HR/power)      : {len(ineligible):,}  → marked, won't retry"
        )
        print(f"Streams to fetch                  : {len(eligible):,}")

        for i, aid in enumerate(eligible, 1):
            a = activity_by_id[aid]
            date = a.get("start_date_local", "")[:10]
            name = a.get("name", "")
            print(
                f"  [{i:>4}/{len(eligible)}]  {date}  {name[:30]:<30}  streams {aid}",
                end="",
                flush=True,
            )
            try:
                streams = client.get_activity_streams(aid, keys=_STREAM_KEYS)
                if streams:
                    save_streams(aid, streams)
                    print("  ✓")
                else:
                    # Empty response — won't improve on retry
                    mark_no_streams(aid)
                    print("  — (empty response, marked as no-stream)")
            except Exception as e:
                print(f"  ✗  {e}")
            time.sleep(STREAM_PAUSE)
    else:
        print("\nSkipping streams (--no-streams flag set)")

    # ── Transform raw JSON → Parquet ───────────────────────────
    print("\n" + "─" * 55)
    build_all()
    print("─" * 55)
    print("\nBackfill complete.")
    ensure_db()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="One-time Strava history backfill")
    parser.add_argument(
        "--no-streams",
        action="store_true",
        help="Skip fetching time-series stream data (saves ~10× API calls)",
    )
    parser.add_argument(
        "--after",
        metavar="YYYY-MM-DD",
        default=None,
        help="Only import activities after this date",
    )
    parser.add_argument(
        "--athlete",
        action="store_true",
        help="Fetch and overwrite the cached athlete profile",
    )
    args = parser.parse_args()

    after_ts = _parse_date(args.after) if args.after else None
    backfill(
        fetch_streams=not args.no_streams,
        fetch_athlete=args.athlete,
        after=after_ts,
    )
