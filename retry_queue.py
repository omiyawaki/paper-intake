"""Pending-verification retry queue + watchlist.

When a DOI is extracted successfully but CrossRef 404s on verification
(the paper is real but not yet indexed — common for fresh preprints
and brand-new journal DOIs), we don't want the email to sit in the
inbox forever, re-scanned every tick. Instead we:

  1. Move the paper's metadata into pending_verify.json
  2. Delete the Scholar alert from the inbox (metadata is preserved here)
  3. Retry CrossRef verification on a schedule

The lifecycle has three phases:

  * fast        — first 6 attempts on a sub-week schedule (1h, 4h, 12h,
                  1d, 3d, 7d). Catches typical CrossRef-lag of hours
                  to a day. Each failure shows up in the digest as a
                  queued_retry event.
  * watchlist   — after the fast schedule, the entry keeps polling on a
                  slow cadence (weekly) until either CrossRef resolves
                  it or 6 months elapse since first_seen. These polls
                  are silent — no digest event per poll, just a weekly
                  summary count.
  * investigate — at the 6-month mark, the entry moves to
                  pending_verify_investigate.json. The worker runs a
                  deeper resolution attempt (broader CrossRef title
                  query, OpenAlex by DOI, EuropePMC by DOI). If any of
                  those confirms the paper, it's added. If not, the
                  entry moves to pending_verify_manual.json and the
                  user is notified once via the digest. After 6 months
                  without a match, the metadata is likely wrong (not
                  just CrossRef-lag), so this state is where a human
                  should look.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, asdict
from typing import Optional

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
QUEUE_PATH = os.path.join(TOOL_DIR, 'pending_verify.json')
INVESTIGATE_PATH = os.path.join(TOOL_DIR, 'pending_verify_investigate.json')
MANUAL_PATH = os.path.join(TOOL_DIR, 'pending_verify_manual.json')
# Legacy: pre-watchlist code wrote here after 6 failures. Migrated into
# INVESTIGATE_PATH on first worker run; kept as a constant only so the
# migration helper can find it.
LEGACY_GAVEUP_PATH = os.path.join(TOOL_DIR, 'pending_verify_gaveup.json')

# Fast schedule. Index = retry_count (0-based). After retry_count >=
# len(RETRY_DELAYS_S), the entry is in watchlist phase.
RETRY_DELAYS_S = [
    1 * 3600,    # 1 h
    4 * 3600,    # 4 h
    12 * 3600,   # 12 h
    24 * 3600,   # 1 d
    3 * 86400,   # 3 d
    7 * 86400,   # 7 d
]
FAST_RETRY_COUNT = len(RETRY_DELAYS_S)

# Watchlist cadence: poll silently every week once fast retries are done.
WATCHLIST_INTERVAL_S = 7 * 86400

# Hand off to investigate after 6 months since first_seen, regardless of
# how many polls have occurred. Crossref lag rarely exceeds weeks; past
# this horizon the metadata itself is suspect.
INVESTIGATE_AFTER_S = 180 * 86400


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
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _key(message_id: str, doi: str) -> str:
    return f'{message_id}|{doi}'


# Public phase classification ---------------------------------------------

def phase_of(entry: QueueEntry, now: Optional[float] = None) -> str:
    """Return 'fast' | 'watchlist' | 'investigate' for a queue entry."""
    if now is None:
        now = time.time()
    if entry.retry_count < FAST_RETRY_COUNT:
        return 'fast'
    if now - entry.first_seen >= INVESTIGATE_AFTER_S:
        return 'investigate'
    return 'watchlist'


# Enqueue / dequeue --------------------------------------------------------

def enqueue(message_id: str, doi: str, method: str,
            title: str, authors_line: str, publisher_url: str,
            alert_author: str, subject: str,
            reason: str = '') -> QueueEntry:
    """Add a paper to the retry queue. Idempotent on (message_id, doi)."""
    now = time.time()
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


def watchlist_count(now: Optional[float] = None) -> int:
    """How many active entries are past the fast schedule (silent polling)."""
    if now is None:
        now = time.time()
    return sum(1 for e in all_entries() if phase_of(e, now) == 'watchlist')


def remove(message_id: str, doi: str) -> bool:
    """Remove (message_id, doi) from whichever queue holds it. Returns True
    if anything was removed."""
    key = _key(message_id, doi)
    removed = False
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
    """Failure callback for the active queue.

    Returns (phase, entry):
        ('fast',        entry)  — still in fast retry phase, scheduled again
        ('watchlist',   entry)  — moved into / still in watchlist (silent poll)
        ('investigate', entry)  — crossed the 6-month mark, moved to investigate

    The entry is the post-update QueueEntry in every case.
    """
    now = time.time()
    q = _load(QUEUE_PATH)
    key = _key(message_id, doi)
    if key not in q:
        return 'unknown', None
    e = q[key]
    e['retry_count'] = int(e.get('retry_count', 0)) + 1
    e['last_retry'] = now
    e['last_reason'] = reason

    # Past the 6-month horizon: hand off to investigate, no more polls here.
    if now - e['first_seen'] >= INVESTIGATE_AFTER_S:
        e['next_retry'] = now  # ready for the next investigate sweep
        inv = _load(INVESTIGATE_PATH)
        inv[key] = e
        _save(INVESTIGATE_PATH, inv)
        del q[key]
        _save(QUEUE_PATH, q)
        return 'investigate', QueueEntry(**e)

    if e['retry_count'] < FAST_RETRY_COUNT:
        delay = RETRY_DELAYS_S[e['retry_count']]
        next_phase = 'fast'
    else:
        delay = WATCHLIST_INTERVAL_S
        next_phase = 'watchlist'
    e['next_retry'] = now + delay
    q[key] = e
    _save(QUEUE_PATH, q)
    return next_phase, QueueEntry(**e)


def reschedule_investigate_failure(message_id: str, doi: str,
                                   reason: str) -> Optional[QueueEntry]:
    """Failure callback for the investigate queue: the deeper resolution
    pass failed too. Move the entry to the manual file (one-shot user
    notification) and return the post-move entry."""
    now = time.time()
    inv = _load(INVESTIGATE_PATH)
    key = _key(message_id, doi)
    if key not in inv:
        return None
    e = inv[key]
    e['retry_count'] = int(e.get('retry_count', 0)) + 1
    e['last_retry'] = now
    e['last_reason'] = reason
    e['next_retry'] = now  # not used in manual file but keep the field valid
    manual = _load(MANUAL_PATH)
    manual[key] = e
    _save(MANUAL_PATH, manual)
    del inv[key]
    _save(INVESTIGATE_PATH, inv)
    return QueueEntry(**e)


def mark_success(message_id: str, doi: str):
    """Paper made it into glean; remove from every queue file."""
    remove(message_id, doi)


# Migration ---------------------------------------------------------------

def migrate_legacy_gaveup() -> int:
    """Move pre-watchlist gaveup entries into the investigate queue so the
    new deeper-resolution pass picks them up. Returns the number of
    entries migrated; safe to call repeatedly (no-op once the legacy
    file is gone)."""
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
