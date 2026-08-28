# fix_encodings.py
# One-time migration: re-encode any cp1252 JSON files in the raw archive as UTF-8.
# Safe to run multiple times — skips files that are already valid UTF-8.

import json

from storage import RAW_DIR  # data/strava/raw — file-relative, CWD-safe


def fix_encodings(dry_run: bool = False) -> None:
    files = list(RAW_DIR.rglob("*.json"))
    print(f"Scanning {len(files):,} files in {RAW_DIR}…\n")

    converted, skipped, errors = [], [], []

    for path in sorted(files):
        # 1. Try UTF-8 first — if it works, file is already correct
        try:
            path.read_text(encoding="utf-8")
            skipped.append(path)
            continue
        except UnicodeDecodeError:
            pass

        # 2. Fall back to cp1252
        try:
            text = path.read_text(encoding="cp1252")
        except UnicodeDecodeError:
            print(f"  ✗  Cannot decode (neither utf-8 nor cp1252): {path}")
            errors.append(path)
            continue

        # 3. Validate it's actually valid JSON before touching it
        try:
            json.loads(text)
        except json.JSONDecodeError as e:
            print(f"  ✗  Invalid JSON after decode: {path}  ({e})")
            errors.append(path)
            continue

        print(
            f"  {'[dry run] would convert' if dry_run else 'converting'}  {path.relative_to(RAW_DIR)}"
        )
        converted.append(path)

        if not dry_run:
            path.write_text(text, encoding="utf-8")

    print(f"\n{'[dry run] ' if dry_run else ''}Results:")
    print(f"  Already UTF-8 : {len(skipped):,}")
    print(f"  Converted      : {len(converted):,}")
    print(f"  Errors         : {len(errors):,}")
    if errors:
        print("\n  Failed files:")
        for p in errors:
            print(f"    {p}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Re-encode raw JSON files as UTF-8")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would change without writing",
    )
    args = parser.parse_args()
    fix_encodings(dry_run=args.dry_run)
