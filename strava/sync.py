import time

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

DETAIL_PAUSE = 0.5
STREAM_PAUSE = 0.5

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


# ── Sync ──────────────────────────────────────────────────────


def sync(
    client: StravaClient,
    fetch_streams: bool = True,
    fetch_athlete: bool = False,
) -> int:
    """
    Pull any activities not yet in the local archive.

    Parameters
    ----------
    client:        Authenticated StravaClient.
    fetch_streams: Also fetch time-series stream data for new activities.
    fetch_athlete: Re-fetch and overwrite the cached athlete profile.

    Returns the number of new activities fetched.
    """
    purge_zero_byte_files()
    print("── Syncing ──────────────────────────────────────────")

    # ── Athlete profile (optional, overwrites) ─────────────────
    if fetch_athlete:
        print("Fetching athlete profile…")
        athlete = client.get_athlete()
        save_athlete(athlete)
        print(
            f"  Updated: {athlete['firstname']} {athlete['lastname']} (id={athlete['id']})"
        )

    # ── Activity list → diff against local archive ─────────────
    print("\nFetching activity list from Strava…")
    all_activities = client.get_all_activities()
    already_have = archived_detail_ids()
    new_activities = [a for a in all_activities if a["id"] not in already_have]

    if not new_activities:
        print("  No new activities — already up to date.")
        return 0

    print(f"  Found {len(new_activities)} new activity/activities to fetch")

    for i, summary in enumerate(new_activities, 1):
        aid = summary["id"]
        date = summary.get("start_date_local", "")[:10]
        name = summary.get("name", "")
        print(f"  [{i}/{len(new_activities)}]  {date}  {name[:40]}", end="", flush=True)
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

        eligible, ineligible = [], []
        for a in new_activities:
            if a["id"] in already_resolved:
                continue
            if can_have_streams(a):
                eligible.append(a["id"])
            else:
                ineligible.append(a["id"])

        # Permanently skip activities with no sensor/GPS data
        for aid in ineligible:
            mark_no_streams(aid)
        if ineligible:
            print(
                f"\n  Skipped stream fetch for {len(ineligible)} "
                f"activit{'y' if len(ineligible) == 1 else 'ies'} "
                f"(no GPS / HR / power data)"
            )

        if eligible:
            print(
                f"\n  Fetching streams for {len(eligible)} activit{'y' if len(eligible) == 1 else 'ies'}…"
            )
            for aid in eligible:
                try:
                    streams = client.get_activity_streams(aid, keys=_STREAM_KEYS)
                    if streams:
                        save_streams(aid, streams)
                        print(f"    streams {aid}  ✓")
                    else:
                        # API returned empty — won't improve on retry
                        mark_no_streams(aid)
                        print(
                            f"    streams {aid}  — (empty response, marked as no-stream)"
                        )
                except Exception as e:
                    print(f"    streams {aid}  ✗  {e}")
                time.sleep(STREAM_PAUSE)

    # ── Rebuild Parquet + DuckDB views ─────────────────────────
    print()
    build_all()

    return len(new_activities)
