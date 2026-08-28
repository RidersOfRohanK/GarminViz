# census.py
#
# Classify the raw FIT files by their FIT file_id.type, without writing anything.
#
# A Garmin bulk export is mostly *not* activities. Run this after dropping a new
# export into data/garmin/raw/fit/ to see what you actually got before spending
# time on a full pipeline run.
#
# Usage:
#   python census.py                 # full census over every *.fit file
#   python census.py --limit 200     # random sample, for a fast estimate
#   python census.py --json out.json # also write machine-readable results
#
# Reuses decode.decode_fit so the counts reflect exactly what the pipeline sees.

from __future__ import annotations

import argparse
import json
import random
import time
from collections import Counter
from pathlib import Path

from decode import decode_fit
from storage import iter_fit_files


def census(paths: list[Path]) -> dict:
    """Decode each path and tally files, sessions, and record rows by file type."""
    by_type: Counter = Counter()
    with_session: Counter = Counter()
    record_rows: Counter = Counter()
    total_bytes: Counter = Counter()
    failures: list[dict] = []

    total = len(paths)
    t0 = time.perf_counter()

    for i, path in enumerate(paths, 1):
        if i % 500 == 0 or i == total:
            print(f"    …{i:>6}/{total}", flush=True)
        try:
            fit = decode_fit(path)
        except Exception as exc:
            failures.append({"file": path.name, "error": str(exc)[:120]})
            continue

        ftype = fit.file_type or "unknown"
        by_type[ftype] += 1
        total_bytes[ftype] += path.stat().st_size
        if fit.sessions:
            with_session[ftype] += 1
        record_rows[ftype] += len(fit.records)

    return {
        "elapsed_sec": round(time.perf_counter() - t0, 1),
        "files_scanned": total,
        "by_type": dict(by_type),
        "with_session": dict(with_session),
        "record_rows": dict(record_rows),
        "bytes": dict(total_bytes),
        "failures": failures,
        "fail_count": len(failures),
    }


def print_report(result: dict) -> None:
    by_type = result["by_type"]
    total = sum(by_type.values()) or 1

    print(
        f"\n── FIT census  ({result['files_scanned']:,} files, {result['elapsed_sec']}s) ──\n"
    )
    print(
        f"  {'file_id.type':<16}{'files':>8}{'share':>8}{'w/session':>11}{'record rows':>14}{'MB':>8}"
    )
    print("  " + "─" * 65)

    for ftype, n in sorted(by_type.items(), key=lambda kv: -kv[1]):
        print(
            f"  {ftype:<16}{n:>8,}{100 * n / total:>7.1f}%"
            f"{result['with_session'].get(ftype, 0):>11,}"
            f"{result['record_rows'].get(ftype, 0):>14,}"
            f"{result['bytes'].get(ftype, 0) / 1e6:>8.1f}"
        )

    activities = by_type.get("activity", 0)
    print("\n  Only 'activity' files carry session/lap/record data.")
    print(
        f"  The pipeline will ingest {activities:,} file(s); the other {total - activities:,} are skipped."
    )
    if result["fail_count"]:
        print(f"\n  ⚠  {result['fail_count']} file(s) failed to decode:")
        for f in result["failures"][:10]:
            print(f"     {f['file']}: {f['error']}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Classify raw FIT files by file_id.type"
    )
    parser.add_argument(
        "--limit",
        type=int,
        metavar="N",
        default=None,
        help="Randomly sample N files instead of scanning all of them",
    )
    parser.add_argument(
        "--seed", type=int, default=42, help="Random seed used by --limit (default: 42)"
    )
    parser.add_argument(
        "--json", metavar="PATH", default=None, help="Also write results as JSON"
    )
    args = parser.parse_args()

    paths = iter_fit_files()
    if not paths:
        print("No FIT files found in data/garmin/raw/fit/")
        return

    if args.limit and args.limit < len(paths):
        random.seed(args.seed)
        paths = sorted(random.sample(paths, args.limit))
        print(
            f"Sampling {len(paths):,} of {len(iter_fit_files()):,} files (seed={args.seed})"
        )

    result = census(paths)
    print_report(result)

    if args.json:
        Path(args.json).write_text(json.dumps(result, indent=2), encoding="utf-8")
        print(f"\n  JSON → {args.json}")


if __name__ == "__main__":
    main()
