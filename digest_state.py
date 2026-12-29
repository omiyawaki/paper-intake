"""Append-only event log for the paper_intake daily digest.

Every outcome worth surfacing to the user — email processed, paper added,
publisher unknown, transient failure — is appended here as one JSON line.
`digest.py` reads the file, formats a plain-text summary, mails it via
msmtp, and rotates the pending file into `digest_archive/`.

Rationale: the INBOX is no longer used as an "unhandled" signal. Every
scanned Scholar alert is moved to Deleted Messages regardless of outcome,
and the user finds out what intake actually did via the digest instead
of staring at a stale unread count.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from io_lock import atomic_replace, exclusive_file_lock

TOOL_DIR = Path(__file__).parent
DIGEST_PATH = TOOL_DIR / 'digest_events.jsonl'
ARCHIVE_DIR = TOOL_DIR / 'digest_archive'


def append(kind: str, status: str, *,
           title: str = '',
           doi: str = '',
           method: str = '',
           detail: str = '',
           message_id: Optional[str] = None,
           alert_author: str = '',
           publisher_url: str = '') -> None:
    """Append one event line.

    kind: 'scholar' for IMAP-driven Scholar alerts, 'rss' for RSS feed items.
    status: the per-paper outcome string already used by worker / RSS paths
            (e.g. 'added', 'duplicate', 'failed_unknown_publisher',
            'queued_retry', 'save', 'maybe', 'skip', ...).
    """
    rec = {
        'ts': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'kind': kind,
        'status': status,
        'title': (title or '')[:300],
        'doi': doi or '',
        'method': method or '',
        'detail': (detail or '')[:500],
        'message_id': message_id or '',
        'alert_author': alert_author or '',
        'publisher_url': publisher_url or '',
    }
    with exclusive_file_lock(DIGEST_PATH):
        with open(DIGEST_PATH, 'a') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')


def read_pending() -> list[dict]:
    """Read all pending events without rotating. Used for dry-run."""
    if not DIGEST_PATH.exists():
        return []
    out = []
    with open(DIGEST_PATH) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def sent_marker_path() -> Path:
    path = Path(DIGEST_PATH)
    return path.with_name(path.name + '.sent')


def pending_fingerprint() -> str:
    path = Path(DIGEST_PATH)
    if not path.exists():
        return ''
    return hashlib.sha256(path.read_bytes()).hexdigest()


def mark_sent(fingerprint: str) -> None:
    if not fingerprint:
        return
    dest = sent_marker_path()

    def writer(tmp):
        Path(tmp).write_text(fingerprint)

    atomic_replace(dest, writer)


def sent_fingerprint() -> str:
    path = sent_marker_path()
    if not path.exists():
        return ''
    return path.read_text().strip()


def clear_sent() -> None:
    try:
        sent_marker_path().unlink()
    except FileNotFoundError:
        pass


def rotate() -> Optional[Path]:
    """Atomically move the pending file into the archive and return its
    new path. Returns None if there was nothing to rotate.

    POSIX rename is atomic within the same filesystem, so a concurrent
    worker writing to DIGEST_PATH lands either in the old inode (archive)
    or the new file — never lost.
    """
    with exclusive_file_lock(DIGEST_PATH):
        return rotate_unlocked()


def rotate_unlocked() -> Optional[Path]:
    if not DIGEST_PATH.exists():
        return None
    ARCHIVE_DIR.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y-%m-%d-%H%M%S')
    dest = ARCHIVE_DIR / f'{stamp}.{uuid.uuid4().hex[:8]}.jsonl'
    while dest.exists():
        dest = ARCHIVE_DIR / f'{stamp}.{uuid.uuid4().hex[:8]}.jsonl'
    DIGEST_PATH.rename(dest)
    clear_sent()
    return dest
