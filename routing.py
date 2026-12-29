"""Shared verdict routing for paper intake (save / maybe / skip).

Used by the RSS poller (custom_poller.py). Pure side-effect helpers with
no dependency on any particular feed source.

The three route_* functions perform the side effects:
  - save   → shell out to worker.py --add
  - maybe  → append human-readable block to review_queue.md
  - skip   → (currently just a log line)

journal_from_feed is a small helper used during metadata extraction.
"""

import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from relevance_filter import PaperMeta, Verdict
import review_queue
from glean_backend import GLEAN_RUNNER
from io_lock import exclusive_file_lock

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
WORKER_PATH = os.path.join(TOOL_DIR, 'worker.py')
REVIEW_QUEUE_PATH = os.path.join(TOOL_DIR, 'review_queue.md')


_FEED_TO_JOURNAL = [
    ('19448007', 'Geophysical Research Letters'),
    ('1477870x', 'Quarterly Journal of the Royal Meteorological Society'),
    ('clim-overview', 'Journal of Climate'),
    ('mwre-overview', 'Monthly Weather Review'),
    ('atsc-overview', 'Journal of the Atmospheric Sciences'),
    ('aies-overview', 'AI for Earth Systems'),
    ('bams-overview', 'Bulletin of the American Meteorological Society'),
    ('19422466', 'Journal of Advances in Modeling Earth Systems'),
    ('esd.copernicus', 'Earth System Dynamics'),
    ('wcd.copernicus', 'Weather and Climate Dynamics'),
    ('acp.copernicus', 'Atmospheric Chemistry and Physics'),
    ('gmd.copernicus', 'Geoscientific Model Development'),
    ('iopscience.iop.org/journal/rss/2752-5295', 'Environmental Research: Climate'),
    ('pnas.org', 'PNAS'),
]


def journal_from_feed(feed_id: str) -> str:
    """Return a nice journal name for a known feed URL or feed_id, or ''."""
    for needle, name in _FEED_TO_JOURNAL:
        if needle in feed_id:
            return name
    return ''


def _ts() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')


def route_save(meta: PaperMeta, doi: str, verdict: Verdict) -> bool:
    """Invoke worker.py --add <doi>. Returns True on success."""
    cmd = [GLEAN_RUNNER, 'paper-add', doi]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except Exception as e:
        sys.stderr.write(f'[{_ts()}] WORKER FAILED: {doi}: {e}\n')
        return False
    if r.returncode != 0:
        sys.stderr.write(
            f'[{_ts()}] WORKER FAILED ({r.returncode}): {doi}: {r.stderr.strip()[:300]}\n'
        )
        return False
    sys.stderr.write(f'[{_ts()}] SAVED: {doi} ({verdict.confidence})\n')
    return True


def route_maybe(meta: PaperMeta, verdict: Verdict, link: str = ""):
    """Append a review-queue entry for a 'maybe' verdict.

    link: the best URL for the paper (used in the markdown block).
    """
    canonical = review_queue.canonicalize_doi(meta.doi)
    queue_path = Path(REVIEW_QUEUE_PATH)
    old_queue_path = review_queue.QUEUE_PATH
    review_queue.QUEUE_PATH = queue_path
    try:
        with exclusive_file_lock(queue_path):
            queued_dois = {
                review_queue.canonicalize_doi(entry.get('doi', ''))
                for entry in review_queue.parse()
            }
            if canonical and canonical in queued_dois:
                sys.stderr.write(
                    f'[{_ts()}] NOT QUEUED already-queued: '
                    f'{meta.doi or "(no doi)"} — {meta.title[:60]}\n'
                )
                return False
            if canonical and canonical in review_queue._load_decision_dois():
                sys.stderr.write(
                    f'[{_ts()}] NOT QUEUED already-decided: '
                    f'{meta.doi or "(no doi)"} — {meta.title[:60]}\n'
                )
                return False
            if canonical and canonical in review_queue._load_library_dois():
                sys.stderr.write(
                    f'[{_ts()}] NOT QUEUED already-library: '
                    f'{meta.doi or "(no doi)"} — {meta.title[:60]}\n'
                )
                return False

            ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
            url = link or ''
            entry = (
                f'\n## {meta.title}\n\n'
                f'- **DOI**: `{meta.doi}` — <{url}>\n'
                f'- **Authors**: {meta.authors[:200]}\n'
                f'- **Journal**: {meta.journal}\n'
                f'- **Verdict**: maybe ({verdict.confidence}) — {ts}\n'
                f'- **Reasoning**: {verdict.reason}\n'
                f'\nTo accept: `paper-intake add "{meta.doi}"`\n'
            )
            with open(REVIEW_QUEUE_PATH, 'a') as f:
                f.write(entry)
    finally:
        review_queue.QUEUE_PATH = old_queue_path
    sys.stderr.write(
        f'[{_ts()}] QUEUED for review: {meta.doi or "(no doi)"} — {meta.title[:60]}\n'
    )
    return True


def route_skip(meta: PaperMeta, verdict: Verdict):
    sys.stderr.write(
        f'[{_ts()}] SKIPPED: {meta.doi or "(no doi)"} ({verdict.confidence}) — '
        f'{verdict.reason[:120]}\n'
    )
