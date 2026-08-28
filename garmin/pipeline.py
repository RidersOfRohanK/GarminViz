# pipeline.py
#
# Garmin FIT → Parquet pipeline.  Mirrors the Strava backfill/sync pattern.
#
# Usage:
#   python pipeline.py                    # full run from data/garmin/raw/fit/
#   python pipeline.py --dry-run          # decode + validate only, no writes
#   python pipeline.py --no-validate      # skip validation checks
#   python pipeline.py --fit path/to.fit  # process a single file

from __future__ import annotations

import argparse
import json
from collections import Counter
import time
import traceback
import uuid
from pathlib import Path

from decode import decode_fit, DecodedFit
from storage import iter_fit_files, MANIFEST_PATH
from transform import build_and_write
from validate import validate


# ── Decode stage ───────────────────────────────────────────────────────────────


def ingest_fit_files(
    paths: list[Path],
    fail_fast: bool = False,
) -> tuple[list[DecodedFit], list[dict], Counter]:
    """
    Decode every FIT file in *paths*, keeping only activity files.

    A Garmin bulk export is overwhelmingly *not* activities — roughly 86% are
    monitoring_b (daily steps/HR), plus sleep, HRV and two unidentified numeric
    types. None carry session/lap/record data, so they are counted and dropped
    here rather than flowing into validation, which would otherwise emit a
    spurious "no records" warning for every one of them.

    Parameters
    ----------
    paths:      FIT file paths to process.
    fail_fast:  If True, re-raise the first decode error instead of isolating it.

    Returns
    -------
    (activity_fits, error_log, type_counts) — type_counts covers every decoded
    file, including the non-activity ones that were skipped.
    """
    fits: list[DecodedFit] = []
    error_log: list[dict] = []
    type_counts: Counter = Counter()

    total = len(paths)
    for i, path in enumerate(paths, 1):
        try:
            fit = decode_fit(path)

            if fit.errors:
                # SDK surfaced non-fatal errors — log and continue
                error_log.append(
                    {
                        "file": str(path),
                        "activity_id": fit.garmin_activity_id,
                        "sdk_errors": [str(e) for e in fit.errors],
                        "fatal": False,
                    }
                )

            type_counts[fit.file_type or "unknown"] += 1

            # Only activity files carry session/lap/record data; everything
            # else (monitoring, sleep, HRV, ...) is counted and dropped.
            if fit.file_type == "activity":
                fits.append(fit)

        except Exception as exc:
            print(f"  ✗  {path.name}: {exc}")
            error_log.append(
                {
                    "file": str(path),
                    "activity_id": None,
                    "error": str(exc),
                    "traceback": traceback.format_exc(),
                    "fatal": True,
                }
            )
            if fail_fast:
                raise

        # One line per file is unusable across a 17k-file export, so report
        # progress periodically. Printed last so the running activity count
        # includes the file just processed.
        if i % 500 == 0 or i == total:
            print(f"    …{i:>6,}/{total:,}  ({len(fits):,} activities)", flush=True)

    return fits, error_log, type_counts


# ── Manifest writer ────────────────────────────────────────────────────────────


def _write_manifest(
    run_id: str,
    input_count: int,
    row_counts: dict,
    error_log: list[dict],
    validation_summary: dict,
    elapsed_sec: float,
    type_counts: dict | None = None,
    pipeline_version: str = "1.1.0",
) -> None:
    manifest = {
        "run_id": run_id,
        "timestamp": int(time.time()),
        "input_file_count": input_count,
        # Every file seen, keyed by FIT file_id.type. Only 'activity' files
        # produce output rows; the rest are counted here and skipped.
        "input_file_types": dict(sorted((type_counts or {}).items())),
        "output_row_counts": row_counts,
        "validation": validation_summary,
        "decode_errors": error_log,
        "elapsed_sec": round(elapsed_sec, 2),
        "pipeline_version": pipeline_version,
    }
    MANIFEST_PATH.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"\n  Manifest → {MANIFEST_PATH}")


# ── Entry point ────────────────────────────────────────────────────────────────


def run(
    paths: list[Path],
    dry_run: bool = False,
    run_validation: bool = True,
) -> None:
    run_id = str(uuid.uuid4())
    t0 = time.perf_counter()

    print(f"── Garmin FIT Pipeline  (run_id={run_id}) ──")
    print(f"   Input files : {len(paths)}")
    print(f"   Dry run     : {dry_run}\n")

    if not paths:
        print("No FIT files found.  Place *.fit files in data/garmin/raw/fit/")
        return

    # ── Stage 1-2: Decode ─────────────────────────────────────
    print("Decoding FIT files…")
    fits, error_log, type_counts = ingest_fit_files(paths)

    fatal_count = sum(1 for e in error_log if e["fatal"])
    if fatal_count:
        print(
            f"\n  ⚠  {fatal_count} file(s) failed to decode (see manifest for details)"
        )

    decoded = sum(type_counts.values())
    print(f"\n  Decoded: {decoded:,} / {len(paths):,} files successfully")
    print(f"  Activity files: {len(fits):,}")
    skipped = {k: v for k, v in sorted(type_counts.items()) if k != "activity"}
    if skipped:
        detail = ", ".join(f"{k}={v:,}" for k, v in skipped.items())
        print(f"  Skipped, no session/lap/record data: {detail}")

    # ── Stage 3: Validate ──────────────────────────────────────
    validation_summary: dict = {}
    if run_validation and fits:
        print("\nValidating decoded data…")
        report = validate(fits)
        report.print()
        validation_summary = report.summary()
    else:
        print("\nSkipping validation.")

    if dry_run:
        print("\n[dry-run] Skipping Parquet writes.")
        elapsed = time.perf_counter() - t0
        _write_manifest(
            run_id, len(paths), {}, error_log, validation_summary, elapsed, type_counts
        )
        return

    # ── Stages 4-5: Build tables + write Parquet ──────────────
    row_counts = build_and_write(fits)

    elapsed = time.perf_counter() - t0

    # ── Stage 6: Manifest ──────────────────────────────────────
    _write_manifest(
        run_id,
        len(paths),
        row_counts,
        error_log,
        validation_summary,
        elapsed,
        type_counts,
    )

    # ── Summary ────────────────────────────────────────────────
    print(f"\n── Done  ({elapsed:.1f}s) ──")
    print(f"   Activities : {row_counts.get('activities', 0):,}")
    print(f"   Sessions   : {row_counts.get('sessions', 0):,}")
    print(f"   Laps       : {row_counts.get('laps', 0):,}")
    print(f"   Records    : {row_counts.get('records', 0):,}")
    if fatal_count:
        print(f"   ⚠  {fatal_count} file(s) failed (see manifest)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Garmin FIT → Parquet pipeline")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Decode and validate without writing Parquet",
    )
    parser.add_argument(
        "--no-validate",
        action="store_true",
        help="Skip the validation stage",
    )
    parser.add_argument(
        "--fit",
        metavar="PATH",
        default=None,
        help="Process a single .fit file instead of the full input directory",
    )
    args = parser.parse_args()

    if args.fit:
        paths = [Path(args.fit)]
    else:
        paths = iter_fit_files()

    run(
        paths=paths,
        dry_run=args.dry_run,
        run_validation=not args.no_validate,
    )


if __name__ == "__main__":
    main()
