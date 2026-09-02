#!/usr/bin/env python3
"""One-shot: route age-eligible backlog entries to archive_pending.

Run on mini after deploying the archive handoff code so the existing
publisher-failed pile is drained by mini without waiting for another
Chromium miss.

  paper-intake migrate_archive_pending.py
  paper-intake migrate_archive_pending.py --dry-run
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import pdf_backlog


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)

    if args.dry_run:
        n = 0
        for entry in pdf_backlog._load().values():
            if entry.get("archive_state"):
                continue
            year = pdf_backlog.resolve_year(
                year=entry.get("year"),
                citekey=entry.get("citekey") or "",
                doi=entry.get("doi") or "",
            )
            if pdf_backlog.is_archive_age_eligible(year):
                form = pdf_backlog.classify_form(
                    doi=entry.get("doi") or "",
                    record_type=entry.get("record_type") or "",
                    isbn=entry.get("isbn") or "",
                    title=entry.get("title") or "",
                )
                print(
                    f"would route {entry.get('citekey')} year={year} "
                    f"form={form} doi={entry.get('doi')}"
                )
                n += 1
        print(f"dry-run: {n} entr(y/ies) would be routed")
        return 0

    n = pdf_backlog.migrate_age_eligible_to_archive()
    print(f"routed {n} entr(y/ies) to archive_pending")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
