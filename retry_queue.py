"""Pending-verification retry queue + investigate handoff.

When a DOI is extracted successfully but CrossRef 404s on verification
(the paper is real but not yet indexed — common for fresh preprints
and brand-new journal DOIs), we don't want the email to sit in the
inbox forever, re-scanned every tick. Instead we:

  1. Move the paper's metadata into pending_verify.json
  2. Delete the Scholar alert from the inbox (metadata is preserved here)
  3. Retry CrossRef verification on a schedule

Horizons are calibrated against actual observed lag, not a worst-case
guess. Sampling worker.log + digest_events.jsonl across the system's
history showed *zero* queued-retry entries that ever resolved via
CrossRef catching up — every one turned out to be a URL-extraction bug
producing a DOI that doesn't exist anywhere. Public CrossRef SLA puts
typical journal-DOI ingestion at hours to ~2 days; long-tail cases
clear within a few weeks. So the fast 13-day schedule already covers
almost all real lag, and the rest is much more likely to be addressable
via OpenAlex / EuropePMC than by waiting another month.

The lifecycle has three states:

  * fast        — first 6 attempts on a sub-week schedule (1h, 4h, 12h,
                  1d, 3d, 7d, summing to ~12 days). CrossRef DOI lookup
                  only. Each failure shows up in the digest as a
                  queued_retry event.
  * investigate — after fast retries fail, the entry moves to
                  pending_verify_investigate.json and is run through the
                  deeper resolution pass (CrossRef title-search +
                  OpenAlex by DOI + EuropePMC by DOI) on the very next
                  worker tick. If any source confirms the paper — even
                  at a corrected DOI — it's added. If not, the entry
                  keeps polling weekly on the same deeper pass for up
                  to 30 more days, silent in the digest.
  * manual      — after ~45 days total (12 fast + ~30 investigate),
                  the entry moves to pending_verify_manual.json and
                  the user gets a one-shot needs_manual digest event.
                  At this point the paper isn't in any source we
                  query, so it likely needs human eyes.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, asdict
from typing import Optional

from io_lock import atomic_replace, exclusive_file_lock

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
QUEUE_PATH = os.path.join(TOOL_DIR, 'pending_verify.json')
INVESTIGATE_PATH = os.path.join(TOOL_DIR, 'pending_verify_investigate.json')
MANUAL_PATH = os.path.join(TOOL_DIR, 'pending_verify_manual.json')
# Legacy: pre-watchlist code wrote here after 6 failures. Migrated into
# INVESTIGATE_PATH on first worker run; kept as a constant only so the
# migration helper can find it.
LEGACY_GAVEUP_PATH = os.path.join(TOOL_DIR, 'pending_verify_gaveup.json')

# Fast schedule. Index = retry_count (0-based). After retry_count >=
# len(RETRY_DELAYS_S), the entry is moved to the investigate file.
RETRY_DELAYS_S = [
    1 * 3600,    # 1 h
    4 * 3600,    # 4 h
    12 * 3600,   # 12 h
    24 * 3600,   # 1 d
    3 * 86400,   # 3 d
    7 * 86400,   # 7 d
]
FAST_RETRY_COUNT = len(RETRY_DELAYS_S)

# After the deeper investigate pass first misses, retry it weekly. The
# pass is more thorough than the fast schedule's CrossRef-DOI-only check
# (it also queries CrossRef title-search, OpenAlex, EuropePMC), so a
# weekly cadence is roughly the sweet spot — anything that's going to
# resolve usually does within 1-2 of these polls.
INVESTIGATE_INTERVAL_S = 7 * 86400

# Total horizon from first_seen before an entry is escalated to manual.
# ~12 days of fast retries + ~30 days of weekly investigate polls.
# Past ~45 days, the paper isn't in CrossRef, OpenAlex, or EuropePMC —
# a human needs to look at why.
MANUAL_AFTER_S = 45 * 86400


@dataclass
class QueueEntry:
    message_id: str
    doi: str
    method: str               # resolution method, e.g. "url:copernicus-journal"
    title: str
    authors_line: str
    publisher_url: str
    alert_author: str
    subject: str
    first_seen: float
    last_retry: float
    next_retry: float
    retry_count: int
    last_reason: str = ''


def _load(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def _save(path: str, data: dict):
    def writer(tmp):
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=2, sort_keys=True)
    atomic_replace(path, writer)


def _key(message_id: str, doi: str) -> str:
    return f'{message_id}|{doi}'


# Public phase classification ---------------------------------------------

def phase_of(entry: QueueEntry, now: Optional[float] = None) -> str:
    """Phase of an entry in the *active* (pending_verify.json) queue.

    Only 'fast' should ever be returned for entries that come from this
    file under the new design — anything past the fast schedule has been
    moved to the investigate file. The function still returns 'fast' vs
    'overdue' for diagnostic purposes (an 'overdue' result indicates a
    stale entry that should have been moved on the last tick)."""
    if now is None:
        now = time.time()
    if entry.retry_count < FAST_RETRY_COUNT:
        return 'fast'
    return 'overdue'


# Enqueue / dequeue --------------------------------------------------------

def enqueue(message_id: str, doi: str, method: str,
            title: str, authors_line: str, publisher_url: str,
            alert_author: str, subject: str,
            reason: str = '') -> QueueEntry:
    """Add a paper to the retry queue. Idempotent on (message_id, doi)."""
    now = time.time()
    with exclusive_file_lock(QUEUE_PATH):
        q = _load(QUEUE_PATH)
        key = _key(message_id, doi)
        if key in q:
            q[key]['last_reason'] = reason
            _save(QUEUE_PATH, q)
            return QueueEntry(**q[key])
        entry = QueueEntry(
            message_id=message_id, doi=doi, method=method,
            title=title, authors_line=authors_line,
            publisher_url=publisher_url, alert_author=alert_author,
            subject=subject,
            first_seen=now, last_retry=now,
            next_retry=now + RETRY_DELAYS_S[0],
            retry_count=0, last_reason=reason,
        )
        q[key] = asdict(entry)
        _save(QUEUE_PATH, q)
        return entry


def due_entries(now: Optional[float] = None) -> list[QueueEntry]:
    """Entries in the active queue (fast + watchlist) whose next_retry <= now."""
    if now is None:
        now = time.time()
    q = _load(QUEUE_PATH)
    due = [QueueEntry(**v) for v in q.values() if v['next_retry'] <= now]
    due.sort(key=lambda e: e.next_retry)
    return due


def due_investigate_entries(now: Optional[float] = None) -> list[QueueEntry]:
    """Entries flagged for deeper investigation that are ready for a pass."""
    if now is None:
        now = time.time()
    q = _load(INVESTIGATE_PATH)
    due = [QueueEntry(**v) for v in q.values() if v['next_retry'] <= now]
    due.sort(key=lambda e: e.next_retry)
    return due


def all_entries() -> list[QueueEntry]:
    return [QueueEntry(**v) for v in _load(QUEUE_PATH).values()]


def all_investigate_entries() -> list[QueueEntry]:
    return [QueueEntry(**v) for v in _load(INVESTIGATE_PATH).values()]


def all_manual_entries() -> list[QueueEntry]:
    return [QueueEntry(**v) for v in _load(MANUAL_PATH).values()]


def investigate_count() -> int:
    """How many entries are in the investigate file (fresh + watchlist polls)."""
    return len(all_investigate_entries())


def remove(message_id: str, doi: str) -> bool:
    """Remove (message_id, doi) from whichever queue holds it. Returns True
    if anything was removed."""
    key = _key(message_id, doi)
    removed = False
    with exclusive_file_lock(QUEUE_PATH):
        for path in (QUEUE_PATH, INVESTIGATE_PATH, MANUAL_PATH):
            q = _load(path)
            if key in q:
                del q[key]
                _save(path, q)
                removed = True
    return removed


# Failure reschedule -------------------------------------------------------

def reschedule_failure(message_id: str, doi: str,
                       reason: str) -> tuple[str, Optional[QueueEntry]]:
    """Failure callback for the active (fast-retry) queue.

    Returns (phase, entry):
        ('fast',        entry)  — still in fast retry phase, scheduled again
        ('investigate', entry)  — fast schedule exhausted; entry moved to the
                                  investigate file with next_retry=now, so
                                  the next worker tick runs the deeper pass.

    The entry is the post-update QueueEntry in every case.
    """
    now = time.time()
    with exclusive_file_lock(QUEUE_PATH):
        return _reschedule_failure_unlocked(message_id, doi, reason, now)


def _reschedule_failure_unlocked(
    message_id: str, doi: str, reason: str, now: float,
) -> tuple[str, Optional[QueueEntry]]:
    q = _load(QUEUE_PATH)
    key = _key(message_id, doi)
    if key not in q:
        return 'unknown', None
    e = q[key]
    e['retry_count'] = int(e.get('retry_count', 0)) + 1
    e['last_retry'] = now
    e['last_reason'] = reason

    if e['retry_count'] < FAST_RETRY_COUNT:
        e['next_retry'] = now + RETRY_DELAYS_S[e['retry_count']]
        q[key] = e
        _save(QUEUE_PATH, q)
        return 'fast', QueueEntry(**e)

    # Fast schedule done — hand off to investigate immediately. The
    # deeper resolution pass (CrossRef title-search + OpenAlex +
    # EuropePMC) is what actually catches the kinds of cases that
    # remain at this point, so there's no value in extra blind CrossRef
    # DOI polls.
    e['next_retry'] = now
    inv = _load(INVESTIGATE_PATH)
    inv[key] = e
    _save(INVESTIGATE_PATH, inv)
    del q[key]
    _save(QUEUE_PATH, q)
    return 'investigate', QueueEntry(**e)


def reschedule_investigate_failure(message_id: str, doi: str,
                                   reason: str) -> tuple[str, Optional[QueueEntry]]:
    """Failure callback for the investigate queue.

    Returns (phase, entry):
        ('watchlist', entry) — under the manual horizon; rescheduled for
                               a weekly investigate poll. Silent in the
                               digest.
        ('manual',    entry) — past the manual horizon (~45 days from
                               first_seen); entry moved to the manual
                               file. Caller should emit a needs_manual
                               digest event.
    """
    now = time.time()
    with exclusive_file_lock(QUEUE_PATH):
        return _reschedule_investigate_unlocked(message_id, doi, reason, now)


def _reschedule_investigate_unlocked(
    message_id: str, doi: str, reason: str, now: float,
) -> tuple[str, Optional[QueueEntry]]:
    inv = _load(INVESTIGATE_PATH)
    key = _key(message_id, doi)
    if key not in inv:
        return 'unknown', None
    e = inv[key]
    e['retry_count'] = int(e.get('retry_count', 0)) + 1
    e['last_retry'] = now
    e['last_reason'] = reason

    if now - e['first_seen'] >= MANUAL_AFTER_S:
        e['next_retry'] = now
        manual = _load(MANUAL_PATH)
        manual[key] = e
        _save(MANUAL_PATH, manual)
        del inv[key]
        _save(INVESTIGATE_PATH, inv)
        return 'manual', QueueEntry(**e)

    e['next_retry'] = now + INVESTIGATE_INTERVAL_S
    inv[key] = e
    _save(INVESTIGATE_PATH, inv)
    return 'watchlist', QueueEntry(**e)


def mark_success(message_id: str, doi: str):
    """Paper made it into glean; remove from every queue file."""
    remove(message_id, doi)


# Migration ---------------------------------------------------------------

def migrate_legacy_gaveup() -> int:
    """Move pre-watchlist gaveup entries into the investigate queue so the
    new deeper-resolution pass picks them up. Returns the number of
    entries migrated; safe to call repeatedly (no-op once the legacy
    file is gone)."""
    # Canonical order: QUEUE then LEGACY then INVESTIGATE. QUEUE writers
    # (reschedule/remove) hold QUEUE while updating INVESTIGATE, so
    # migration must take QUEUE first or it can lose an investigate write.
    with exclusive_file_lock(QUEUE_PATH):
        with exclusive_file_lock(LEGACY_GAVEUP_PATH):
            with exclusive_file_lock(INVESTIGATE_PATH):
                return _migrate_legacy_gaveup_unlocked()


def _migrate_legacy_gaveup_unlocked() -> int:
    if not os.path.exists(LEGACY_GAVEUP_PATH):
        return 0
    legacy = _load(LEGACY_GAVEUP_PATH)
    if not legacy:
        try:
            os.remove(LEGACY_GAVEUP_PATH)
        except OSError:
            pass
        return 0
    inv = _load(INVESTIGATE_PATH)
    now = time.time()
    moved = 0
    for k, v in legacy.items():
        if k in inv:
            continue
        v['next_retry'] = now  # ready immediately on next investigate sweep
        inv[k] = v
        moved += 1
    _save(INVESTIGATE_PATH, inv)
    try:
        os.remove(LEGACY_GAVEUP_PATH)
    except OSError:
        pass
    return moved
