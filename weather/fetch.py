# fetch.py
#
# The weather lane's single entry point: fetch whatever is missing, then
# rebuild hourly.parquet.
#
#   python weather/fetch.py               fetch missing cell-days, rebuild Parquet
#   python weather/fetch.py --dry-run     show what would be fetched; no requests
#   python weather/fetch.py --limit 20    fetch at most 20 cell-days
#   python weather/fetch.py --rebuild     rebuild Parquet from the raw archive only
#
# What to fetch comes from the unified view `weather_needed`: one (cell, UTC
# day) per day an outdoor activity touches. So this lane sits downstream of
# unified/ — it needs both activity lanes' coordinates — and re-running it
# after a Strava sync or Garmin export picks up exactly the new days.
#
# Days too recent for the reanalysis come back with null hours. They are
# skipped, not archived, and picked up on a later run.

from __future__ import annotations

import argparse
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))

import open_meteo  # noqa: E402
import wx_archive  # noqa: E402
import wx_transform  # noqa: E402

# Free tier allows 600/minute; this stays well under it.
SLEEP_SEC = 0.2


def pending(con) -> list[tuple[int, int, date]]:
    """Cell-days the activities need that the raw archive lacks, oldest first."""
    needed = con.execute(
        "SELECT cell_lat, cell_lon, day FROM weather_needed ORDER BY day, cell_lat, cell_lon"
    ).fetchall()
    have = wx_archive.archived_cell_days()
    return [n for n in needed if n not in have]


def fetch_one(cell_lat: int, cell_lon: int, day: date, session=None) -> bool:
    """Fetch and archive one cell-day. False when the day is not complete yet."""
    lat, lon = wx_archive.cell_centre(cell_lat), wx_archive.cell_centre(cell_lon)
    payload = open_meteo.fetch_day(lat, lon, day, session=session)
    if not open_meteo.is_complete(payload):
        return False
    wx_archive.write_raw(
        cell_lat,
        cell_lon,
        day,
        {
            "request": {
                "url": open_meteo.ARCHIVE_URL,
                "cell_lat": cell_lat,
                "cell_lon": cell_lon,
                "params": open_meteo.request_params(lat, lon, day),
            },
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "response": payload,
        },
    )
    return True


def run(con, limit: int | None = None, dry_run: bool = False, session=None) -> dict:
    todo = pending(con)
    stats = {"pending": len(todo), "fetched": 0, "incomplete": 0, "rate_limited": False}
    if dry_run:
        return stats

    for i, (cl, cn, day) in enumerate(todo[:limit] if limit else todo):
        if i:
            time.sleep(SLEEP_SEC)
        try:
            ok = fetch_one(cl, cn, day, session=session)
        except open_meteo.RateLimitedError:
            # Everything fetched so far is archived; the next run resumes.
            stats["rate_limited"] = True
            break
        stats["fetched" if ok else "incomplete"] += 1
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="count only; no requests")
    ap.add_argument("--limit", type=int, help="fetch at most N cell-days")
    ap.add_argument(
        "--rebuild", action="store_true", help="rebuild Parquet from raw only"
    )
    args = ap.parse_args()

    if not args.rebuild:
        # Imported here: it opens unified.duckdb, which --rebuild does not need.
        sys.path.insert(0, str(_HERE.parent / "unified"))
        import db

        stats = run(db.conn, limit=args.limit, dry_run=args.dry_run)
        cells = len({(c, n) for c, n, _ in pending(db.conn)}) if args.dry_run else None
        print("── Weather fetch ──")
        print(f"  pending cell-days : {stats['pending']:,}")
        if args.dry_run:
            print(f"  distinct cells    : {cells:,}")
            print("  dry run — nothing requested")
            return 0
        print(f"  fetched           : {stats['fetched']:,}")
        if stats["incomplete"]:
            print(
                f"  ⚠ {stats['incomplete']} day(s) not yet in the reanalysis; "
                "skipped, will retry next run"
            )
        if stats["rate_limited"]:
            print("  ⚠ rate limited — stopped early; re-run later to resume")

    rows = wx_transform.rebuild()
    print(f"  hourly.parquet    : {rows:,} rows → {wx_archive.HOURLY_PARQUET}")
    return 1 if not args.rebuild and stats["rate_limited"] else 0


if __name__ == "__main__":
    sys.exit(main())
