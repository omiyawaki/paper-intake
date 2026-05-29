#!/usr/bin/env python3
"""
One-off cleanup script for titles that contain leaked HTML/XML markup
such as <scp>, <jats:..., <i>, etc. from Crossref/JATS publisher deposits.

Run this once after deploying the strip_markup fix in resolver.py and
glean/graph/crossref.py. It will:

1. Walk all YAML records in ~/Documents/glean/records/
2. Apply the same strip_markup() logic used at ingest time.
3. Rewrite any record whose title changes (with a .bak backup).
4. Print a summary of affected records.

After running, you should do:
    glean reindex

or let the background web refresher pick it up.
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path
from typing import Optional

# We reuse the exact same logic that the live intake path now uses.
# This guarantees identical behavior.
try:
    from resolver import strip_markup
except ImportError:
    # Fallback if run from a weird cwd — add the paper_intake dir
    import sys
    sys.path.insert(0, str(Path(__file__).parent))
    from resolver import strip_markup


RECORDS_DIR = Path.home() / "Documents" / "glean" / "records"


def clean_record_yaml(path: Path, dry_run: bool = False, backup: bool = True) -> Optional[tuple[str, str, str]]:
    """Return (citekey, old_title, new_title) if the title was changed, else None."""
    import yaml  # standard PyYAML is fine for this one-off; we don't need comment preservation here

    try:
        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text) or {}
    except Exception as e:
        print(f"  [WARN] Could not parse {path.name}: {e}")
        return None

    citekey = data.get("citekey") or path.stem
    raw_title = data.get("title") or ""
    if not raw_title:
        return None

    cleaned = strip_markup(raw_title)
    if cleaned == raw_title:
        return None

    if dry_run:
        return (citekey, raw_title, cleaned)

    # Make a backup
    if backup:
        backup_path = path.with_suffix(path.suffix + ".bak")
        if not backup_path.exists():
            shutil.copy2(path, backup_path)

    # Rewrite with the cleaned title (preserve everything else)
    data["title"] = cleaned

    # Write back with nice formatting
    new_text = yaml.safe_dump(
        data,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=100,
    )
    path.write_text(new_text, encoding="utf-8")

    return (citekey, raw_title, cleaned)


def main() -> None:
    parser = argparse.ArgumentParser(description="Fix <scp> and similar markup pollution in Glean record titles.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would change without modifying any files.")
    parser.add_argument("--no-backup", action="store_true",
                        help="Do not create .bak files next to modified YAMLs.")
    args = parser.parse_args()

    if not RECORDS_DIR.is_dir():
        print(f"ERROR: Records directory not found: {RECORDS_DIR}")
        return

    yaml_files = sorted(RECORDS_DIR.glob("*.yaml"))
    print(f"Scanning {len(yaml_files)} records in {RECORDS_DIR} ...\n")

    changed: list[tuple[str, str, str]] = []

    for yf in yaml_files:
        result = clean_record_yaml(yf, dry_run=args.dry_run, backup=not args.no_backup)
        if result:
            ck, old, new = result
            changed.append((ck, old, new))
            print(f"  {'[DRY] ' if args.dry_run else ''}FIXED {ck}")
            print(f"        before: {old[:120]}{'...' if len(old) > 120 else ''}")
            print(f"        after : {new[:120]}{'...' if len(new) > 120 else ''}\n")

    print("-" * 60)
    if changed:
        print(f"{'Would have fixed' if args.dry_run else 'Fixed'} {len(changed)} record(s) with polluted titles.")
        if not args.dry_run:
            print("\nNext step: run `glean reindex` (or restart the glean web service)")
            print("so the SQLite index and FTS are rebuilt with the clean titles.")
    else:
        print("No polluted titles found. Your library is already clean (or the bad records were added via another path).")

    print("\nDone.")


if __name__ == "__main__":
    main()