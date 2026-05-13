"""Persistent backlog of papers whose records exist in glean but whose
PDFs paper_intake was unable to fetch automatically.

Populated by worker.py / custom_poller.py when a paper is added but no
attachment is recorded in glean. Reconciled against glean's SQLite
index on every digest run, so manually-attached PDFs drop off the list.

Surfaced via:
  - a count + link in the daily digest email
  - an HTTP page rendered by pdf_backlog_server.py
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

TOOL_DIR = Path(__file__).parent
BACKLOG_PATH = TOOL_DIR / 'pdf_backlog.json'

GLEAN_INDEX = Path(os.environ.get(
    'GLEAN_INDEX',
    str(Path.home() / 'Library' / 'Caches' / 'glean' / 'index.sqlite'),
)).expanduser()


def _now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _load() -> dict:
    if not BACKLOG_PATH.exists():
        return {}
    try:
        with open(BACKLOG_PATH) as f:
            return json.load(f)
    except json.JSONDecodeError:
        return {}


def _save(data: dict) -> None:
    tmp = BACKLOG_PATH.with_suffix('.tmp')
    with open(tmp, 'w') as f:
        json.dump(data, f, indent=2, ensure_ascii=False, sort_keys=True)
    tmp.replace(BACKLOG_PATH)


def add(doi: str, *, title: str = '', citekey: str = '',
        tried: Optional[list] = None) -> None:
    """Insert or update a backlog entry. Merges `tried` labels on
    re-entry so repeated attempts accumulate history rather than
    overwriting it."""
    if not doi and not citekey:
        return
    data = _load()
    key = doi.lower() if doi else f"citekey:{citekey.lower()}"
    entry = data.get(key, {})
    entry['doi'] = doi or entry.get('doi', '')
    entry['title'] = title or entry.get('title', '')
    entry['citekey'] = citekey or entry.get('citekey', '')
    prior_tried = entry.get('tried') or []
    new_tried = list(tried or [])
    entry['tried'] = sorted(set(prior_tried) | set(new_tried))
    if 'added_at' not in entry:
        entry['added_at'] = _now()
    entry['last_attempt_at'] = _now()
    data[key] = entry
    _save(data)


def remove(identifier: str) -> bool:
    if not identifier:
        return False
    data = _load()
    key = identifier.lower()
    citekey_key = f"citekey:{key}"
    remove_key = ''
    if key in data:
        remove_key = key
    elif citekey_key in data:
        remove_key = citekey_key
    else:
        for candidate_key, entry in data.items():
            if (entry.get('doi') or '').lower() == key:
                remove_key = candidate_key
                break
            if (entry.get('citekey') or '').lower() == key:
                remove_key = candidate_key
                break
    if remove_key:
        del data[remove_key]
        _save(data)
        return True
    return False


def list_entries() -> list[dict]:
    """Return backlog entries sorted oldest-first."""
    return sorted(_load().values(), key=lambda e: e.get('added_at', ''))


def count() -> int:
    return len(_load())


def citekey_for_doi(doi: str) -> str:
    """Look up the citekey of a glean record by DOI. Empty string if
    the DOI isn't in the index. Useful when adding to the backlog from
    an RSS-side path that has the DOI but not the citekey yet."""
    if not doi or not GLEAN_INDEX.exists():
        return ''
    try:
        with sqlite3.connect(f'file:{GLEAN_INDEX}?mode=ro', uri=True) as c:
            row = c.execute(
                'SELECT citekey FROM records WHERE lower(doi) = lower(?)',
                (doi,),
            ).fetchone()
            return row[0] if row else ''
    except sqlite3.Error:
        return ''


def _attachment_dois() -> set[str]:
    """DOIs (lowercased) of glean records that have at least one
    attachment. Empty set if the index is missing."""
    if not GLEAN_INDEX.exists():
        return set()
    q = (
        'SELECT DISTINCT lower(r.doi) FROM attachments a '
        'JOIN records r ON a.citekey = r.citekey '
        'WHERE r.doi IS NOT NULL'
    )
    try:
        with sqlite3.connect(f'file:{GLEAN_INDEX}?mode=ro', uri=True) as c:
            return {row[0] for row in c.execute(q) if row[0]}
    except sqlite3.Error:
        return set()


def _attachment_citekeys() -> set[str]:
    """Citekeys of glean records that have at least one attachment.
    Empty set if the index is missing."""
    if not GLEAN_INDEX.exists():
        return set()
    q = 'SELECT DISTINCT citekey FROM attachments'
    try:
        with sqlite3.connect(f'file:{GLEAN_INDEX}?mode=ro', uri=True) as c:
            return {row[0].lower() for row in c.execute(q) if row[0]}
    except sqlite3.Error:
        return set()


def reconcile() -> int:
    """Drop entries whose DOI or citekey now has an attachment in glean.

    Returns the number removed. Run this on every digest so manually-
    attached PDFs fall off the list without needing explicit hooks.
    """
    data = _load()
    if not data:
        return 0
    have_pdf = _attachment_dois()
    have_pdf_citekeys = _attachment_citekeys()
    removed = 0
    for key, entry in list(data.items()):
        citekey = (entry.get('citekey') or '').lower()
        if key in have_pdf or (citekey and citekey in have_pdf_citekeys):
            del data[key]
            removed += 1
    if removed:
        _save(data)
    return removed
