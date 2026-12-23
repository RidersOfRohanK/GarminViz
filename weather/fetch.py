# fetch.py
#
# The weather lane's single entry point: fetch whatever is missing, then
# rebuild hourly.parquet.
#
#   python weather/fetch.py               fetch missing cell-days, rebuild Parquet
#   python weather/fetch.py --dry-run     show what would be fetched; no requests
#   python weather/fetch.py --limit 20    make at most 20 requests
#   python weather/fetch.py --rebuild     rebuild Parquet from the raw archive only
#
# What to fetch comes from the unified view `weather_needed`: one (cell, UTC
# day) for every place and day the 15-minute track samples touch. So this lane
# sits downstream of unified/ — it needs both activity lanes' tracks — and
# re-running it after a Strava sync or Garmin export picks up exactly the new
# days. Each request covers one UTC day and every cell needed on it.
#
# Days too recent for the reanalysis come back with null hours. They are
# skipped, not archived, and picked up on a later run.

from __future__ import annotations

import argparse
import sys
import time
from collections import defaultdict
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


def batches(
    todo: list[tuple[int, int, date]],
) -> list[tuple[date, list[tuple[int, int]]]]:
    """Group pending cell-days into one request per day, split at MAX_LOCATIONS."""
    by_day: dict[date, list[tuple[int, int]]] = defaultdict(list)
    for cl, cn, day in todo:
        by_day[day].append((cl, cn))
    out = []
    for day in sorted(by_day):
        cells = by_day[day]
        for i in range(0, len(cells), open_meteo.MAX_LOCATIONS):
            out.append((day, cells[i : i + open_meteo.MAX_LOCATIONS]))
    return out


def fetch_batch(
    day: date, cells: list[tuple[int, int]], session=None
) -> tuple[int, int]:
    """
    Fetch one day for several cells and archive each complete one in its own
    raw file. Returns (archived, incomplete).
    """
    points = [(wx_archive.cell_centre(a), wx_archive.cell_centre(b)) for a, b in cells]
    payloads = open_meteo.fetch_day(points, day, session=session)
    params = open_meteo.request_params(points, day)
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    archived = incomplete = 0
    for i, ((cl, cn), payload) in enumerate(zip(cells, payloads)):
        if not open_meteo.is_complete(payload):
            incomplete += 1
            continue
        wx_archive.write_raw(
            cl,
            cn,
            day,
            {
                # The request as actually sent, and which of its locations
                # this file holds.
                "request": {
                    "url": open_meteo.ARCHIVE_URL,
                    "cell_lat": cl,
                    "cell_lon": cn,
                    "location_index": i,
                    "params": params,
                },
                "fetched_at": fetched_at,
                "response": payload,
            },
        )
        archived += 1
    return archived, incomplete


def run(con, limit: int | None = None, dry_run: bool = False, session=None) -> dict:
    todo = pending(con)
    plan = batches(todo)
    stats = {
        "pending": len(todo),
        "requests": len(plan),
        "fetched": 0,
        "incomplete": 0,
        "rate_limited": False,
    }
    if dry_run:
        return stats

    for i, (day, cells) in enumerate(plan[:limit] if limit else plan):
        if i:
            time.sleep(SLEEP_SEC)
        try:
            archived, incomplete = fetch_batch(day, cells, session=session)
        except open_meteo.RateLimitedError:
            # Everything fetched so far is archived; the next run resumes.
            stats["rate_limited"] = True
            break
        stats["fetched"] += archived
        stats["incomplete"] += incomplete
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--dry-run", action="store_true", help="count only; no requests")
    ap.add_argument("--limit", type=int, help="make at most N requests")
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
        print(f"  requests          : {stats['requests']:,} (one per UTC day)")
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

    if not args.rebuild:
        db.register_all(db.conn)  # pick up the Parquet just written
        c = coverage(db.conn)
        print(
            f"  samples           : {c['samples']:,} — {c['with_weather']:,} with "
            f"weather, {c['both_hours']:,} with both surrounding hours"
        )
    return 1 if not args.rebuild and stats["rate_limited"] else 0


def coverage(con) -> dict:
    """How many samples have weather, and how many had both hours around them."""
    total = con.execute("SELECT COUNT(*) FROM weather_samples").fetchone()[0]
    with_wx, both = con.execute(
        "SELECT COUNT(*), COUNT(*) FILTER (both_hours) FROM activity_weather_samples"
    ).fetchone()
    return {"samples": total, "with_weather": with_wx, "both_hours": both}


if __name__ == "__main__":
    sys.exit(main())
