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
) -> tuple[list[DecodedFit], list[dict]]:
    """
    Decode every FIT file in *paths*.

    Parameters
    ----------
    paths:      FIT file paths to process.
    fail_fast:  If True, re-raise the first decode error instead of isolating it.

    Returns
    -------
    (decoded_fits, error_log) where error_log holds info about corrupt files.
    """
    fits: list[DecodedFit] = []
    error_log: list[dict] = []

    for i, path in enumerate(paths, 1):
        print(f"  [{i:>4}/{len(paths)}]  {path.name}", end="", flush=True)
        try:
            fit = decode_fit(path)

            if fit.errors:
                # SDK surfaced non-fatal errors — log and continue
                for e in fit.errors:
                    print(f"\n    ⚠  SDK warning: {e}", end="")
                error_log.append(
                    {
                        "file": str(path),
                        "activity_id": fit.garmin_activity_id,
                        "sdk_errors": [str(e) for e in fit.errors],
                        "fatal": False,
                    }
                )

            fits.append(fit)
            print(
                f"  ✓  (sessions={len(fit.sessions)}, laps={len(fit.laps)}, records={len(fit.records)})"
            )

        except Exception as exc:
            print(f"  ✗  {exc}")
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

    return fits, error_log


# ── Manifest writer ────────────────────────────────────────────────────────────


def _write_manifest(
    run_id: str,
    input_count: int,
    row_counts: dict,
    error_log: list[dict],
    validation_summary: dict,
    elapsed_sec: float,
    pipeline_version: str = "1.0.0",
) -> None:
    manifest = {
        "run_id": run_id,
        "timestamp": int(time.time()),
        "input_file_count": input_count,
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
    fits, error_log = ingest_fit_files(paths)

    fatal_count = sum(1 for e in error_log if e["fatal"])
    if fatal_count:
        print(
            f"\n  ⚠  {fatal_count} file(s) failed to decode (see manifest for details)"
        )

    print(f"\n  Decoded: {len(fits)} / {len(paths)} files successfully")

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
        _write_manifest(run_id, len(paths), {}, error_log, validation_summary, elapsed)
        return

    # ── Stages 4-5: Build tables + write Parquet ──────────────
    row_counts = build_and_write(fits)

    elapsed = time.perf_counter() - t0

    # ── Stage 6: Manifest ──────────────────────────────────────
    _write_manifest(
        run_id, len(paths), row_counts, error_log, validation_summary, elapsed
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
