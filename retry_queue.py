"""Pending-verification retry queue.

When a DOI is extracted successfully but CrossRef 404s on verification
(the paper is real but not yet indexed — common for fresh preprints
and brand-new journal DOIs), we don't want the email to sit in the
inbox forever, re-scanned every tick. Instead we:

  1. Move the paper's metadata into pending_verify.json
  2. Delete the Scholar alert from the inbox (metadata is preserved here)
  3. Retry CrossRef verification on a schedule with exponential backoff
  4. On success, hand the paper back to the worker's normal add flow
  5. After the final retry fails, move the entry into gaveup.json for
     manual review — it is never silently dropped.

The queue only holds papers that pass publisher resolution but fail
the CrossRef round-trip check. Unknown-publisher breadcrumbs remain
in the inbox (different failure mode, different fix).
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, asdict
from typing import Optional

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
QUEUE_PATH = os.path.join(TOOL_DIR, 'pending_verify.json')
GAVEUP_PATH = os.path.join(TOOL_DIR, 'pending_verify_gaveup.json')

# Exponential-ish retry schedule in seconds. Index = retry_count (0-based).
# First few retries land same-day so CrossRef lag of hours-to-a-day resolves
# quickly; later retries space out to a full week before we give up.
RETRY_DELAYS_S = [
    1 * 3600,    # 1 h
    4 * 3600,    # 4 h
    12 * 3600,   # 12 h
    24 * 3600,   # 1 d
    3 * 86400,   # 3 d
    7 * 86400,   # 7 d
]
MAX_RETRIES = len(RETRY_DELAYS_S)  # give up after this many failures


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


def _load_queue(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return json.load(f)


def _save_queue(path: str, data: dict):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def enqueue(message_id: str, doi: str, method: str,
            title: str, authors_line: str, publisher_url: str,
            alert_author: str, subject: str,
            reason: str = '') -> QueueEntry:
    """Add a paper to the retry queue. Idempotent on (message_id, doi)."""
    now = time.time()
    q = _load_queue(QUEUE_PATH)
    key = f'{message_id}|{doi}'
    if key in q:
        # Already queued — update last_reason but don't reset schedule.
        q[key]['last_reason'] = reason
        _save_queue(QUEUE_PATH, q)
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
    _save_queue(QUEUE_PATH, q)
    return entry


def due_entries(now: Optional[float] = None) -> list[QueueEntry]:
    """Return queue entries whose next_retry <= now, sorted by next_retry."""
    if now is None:
        now = time.time()
    q = _load_queue(QUEUE_PATH)
    due = [QueueEntry(**v) for v in q.values() if v['next_retry'] <= now]
    due.sort(key=lambda e: e.next_retry)
    return due


def all_entries() -> list[QueueEntry]:
    q = _load_queue(QUEUE_PATH)
    return [QueueEntry(**v) for v in q.values()]


def remove(message_id: str, doi: str):
    q = _load_queue(QUEUE_PATH)
    key = f'{message_id}|{doi}'
    if key in q:
        del q[key]
        _save_queue(QUEUE_PATH, q)


def reschedule_failure(message_id: str, doi: str,
                       reason: str) -> Optional[QueueEntry]:
    """Bump retry_count + next_retry. If we've exhausted retries, move the
    entry to the gaveup file and return None (caller can alert the user).
    Otherwise return the updated QueueEntry.
    """
    now = time.time()
    q = _load_queue(QUEUE_PATH)
    key = f'{message_id}|{doi}'
    if key not in q:
        return None
    e = q[key]
    e['retry_count'] = int(e.get('retry_count', 0)) + 1
    e['last_retry'] = now
    e['last_reason'] = reason
    if e['retry_count'] >= MAX_RETRIES:
        # Exhausted — move to gaveup, off the active queue.
        gaveup = _load_queue(GAVEUP_PATH)
        gaveup[key] = e
        _save_queue(GAVEUP_PATH, gaveup)
        del q[key]
        _save_queue(QUEUE_PATH, q)
        return None
    delay = RETRY_DELAYS_S[e['retry_count']]
    e['next_retry'] = now + delay
    q[key] = e
    _save_queue(QUEUE_PATH, q)
    return QueueEntry(**e)


def mark_success(message_id: str, doi: str):
    """Paper made it into Bookends; remove from queue."""
    remove(message_id, doi)
