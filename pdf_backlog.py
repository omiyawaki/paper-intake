"""PDF backlog for glean records that still need readable local PDFs.

The durable JSON file tracks paper_intake fetch attempts. The served
backlog also synthesizes records from glean's SQLite index when no
attachment points to a readable file under the glean library, so older
records and broken attachment metadata are visible too. Reconciled
against glean on every digest run, so manually-attached PDFs drop off
the list.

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

GLEAN_LIBRARY = Path(os.environ.get(
    'GLEAN_LIBRARY',
    str(Path.home() / 'Documents' / 'glean'),
)).expanduser()

MISSING_PDF = 'missing_pdf'
AUTOMATED_FETCH_PENDING = 'automated_fetch_pending'
AUTOMATED_FETCH_FAILED = 'automated_fetch_failed'
MANUAL_RETRIEVAL_NEEDED = 'manual_retrieval_needed'
ATTACHMENT_FILE_MISSING = 'attachment_file_missing'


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


def _entry_key(doi: str = '', citekey: str = '') -> str:
    if doi:
        return doi.lower()
    if citekey:
        return f"citekey:{citekey.lower()}"
    return ''


def _normalize_timestamp(value: str) -> str:
    if not value:
        return '1970-01-01T00:00:00Z'
    if 'T' in value:
        return value
    if len(value) == 10 and value[4] == '-' and value[7] == '-':
        return f'{value}T00:00:00Z'
    return value


def _attachment_path(path: str) -> Path:
    p = Path(path).expanduser()
    return p if p.is_absolute() else GLEAN_LIBRARY / p


def _is_readable_library_file(path: str) -> bool:
    if not path:
        return False
    try:
        library = GLEAN_LIBRARY.resolve(strict=False)
        full = _attachment_path(path).resolve(strict=False)
    except OSError:
        return False
    if full != library and library not in full.parents:
        return False
    return full.is_file() and os.access(full, os.R_OK)


def _state_for_stored_entry(entry: dict) -> str:
    if entry.get('tried'):
        return AUTOMATED_FETCH_FAILED
    if entry.get('last_attempt_at'):
        return AUTOMATED_FETCH_PENDING
    return MANUAL_RETRIEVAL_NEEDED


def _normalize_stored_entry(entry: dict) -> dict:
    normalized = dict(entry)
    normalized.setdefault('doi', '')
    normalized.setdefault('title', '')
    normalized.setdefault('citekey', '')
    normalized.setdefault('tried', [])
    normalized['added_at'] = _normalize_timestamp(
        normalized.get('added_at') or _now()
    )
    normalized.setdefault('last_attempt_at', None)
    normalized.setdefault('state', _state_for_stored_entry(normalized))
    normalized.setdefault('source', 'paper_intake')
    return normalized


def _missing_entries_from_index(tag: Optional[str] = None) -> dict[str, dict]:
    """Return indexed glean records with no readable attachment file."""
    if not GLEAN_INDEX.exists():
        return {}
    q = (
        'SELECT r.citekey, COALESCE(r.doi, \'\'), COALESCE(r.title, \'\'), '
        'COALESCE(r.added_at, \'\'), a.path '
        'FROM records r '
        'LEFT JOIN attachments a ON a.citekey = r.citekey '
        'WHERE (? IS NULL OR EXISTS ('
        '  SELECT 1 FROM tags t '
        '  WHERE t.citekey = r.citekey AND lower(t.tag) = lower(?)'
        ')) '
        'ORDER BY r.added_at, r.citekey, a.path'
    )
    grouped: dict[str, dict] = {}
    try:
        with sqlite3.connect(f'file:{GLEAN_INDEX}?mode=ro', uri=True) as c:
            rows = c.execute(q, (tag, tag))
            for citekey, doi, title, added_at, path in rows:
                item = grouped.setdefault(citekey, {
                    'citekey': citekey or '',
                    'doi': doi or '',
                    'title': title or '',
                    'added_at': added_at or '',
                    'paths': [],
                })
                if path:
                    item['paths'].append(path)
    except sqlite3.Error:
        return {}

    entries: dict[str, dict] = {}
    for item in grouped.values():
        paths = item['paths']
        if any(_is_readable_library_file(path) for path in paths):
            continue
        state = ATTACHMENT_FILE_MISSING if paths else MISSING_PDF
        entry = {
            'doi': item['doi'],
            'title': item['title'],
            'citekey': item['citekey'],
            'tried': [],
            'added_at': _normalize_timestamp(item['added_at']),
            'last_attempt_at': None,
            'state': state,
            'source': 'glean',
        }
        if paths:
            entry['missing_attachment_paths'] = paths
        key = _entry_key(item['doi'], item['citekey'])
        if key:
            entries[key] = entry
    return entries


def _merge_stored_entry(indexed: dict, stored: dict) -> dict:
    merged = dict(indexed)
    stored = _normalize_stored_entry(stored)
    for field in ('doi', 'title', 'citekey'):
        if not merged.get(field) and stored.get(field):
            merged[field] = stored[field]
    merged['tried'] = stored.get('tried') or []
    merged['added_at'] = stored.get('added_at') or merged.get('added_at')
    merged['last_attempt_at'] = stored.get('last_attempt_at')
    merged['state'] = _state_for_stored_entry(stored)
    merged['source'] = 'paper_intake'
    return merged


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


def tried_for(doi: str = '', citekey: str = '') -> list[str]:
    """Return the recorded `tried` candidate labels for a DOI (or citekey)
    from the durable backlog, or [] when no entry exists.

    Lets paper_intake's add path surface the candidates `glean add` already
    attempted (it writes this entry on fetch failure) without re-running the
    fetch itself.
    """
    data = _load()
    for key in (doi.lower() if doi else '',
                f"citekey:{citekey.lower()}" if citekey else ''):
        if key and key in data:
            return list(data[key].get('tried') or [])
    return []


def list_entries(
    tag: Optional[str] = None,
    *,
    include_index_missing: bool = True,
) -> list[dict]:
    """Return backlog entries sorted oldest-first.

    Includes durable paper_intake fetch attempts plus indexed glean
    records that are missing a readable local attachment by default. Set
    include_index_missing=False for the actionable paper_intake backlog
    without the broad all-library missing-attachment inventory. A tag
    filter applies only to records known in the glean index.
    """
    indexed = _missing_entries_from_index(tag) if include_index_missing or tag else {}
    merged = dict(indexed) if include_index_missing else {}
    for entry in _load().values():
        key = _entry_key(entry.get('doi') or '', entry.get('citekey') or '')
        if not key:
            continue
        if key in indexed:
            merged[key] = _merge_stored_entry(indexed[key], entry)
        elif tag is None:
            merged[key] = _normalize_stored_entry(entry)
    return sorted(
        merged.values(),
        key=lambda e: (e.get('added_at', ''), e.get('citekey', ''), e.get('doi', '')),
    )


def count(
    tag: Optional[str] = None,
    *,
    include_index_missing: bool = True,
) -> int:
    return len(list_entries(
        tag=tag,
        include_index_missing=include_index_missing,
    ))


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


def _readable_pdf_dois() -> set[str]:
    """DOIs (lowercased) of glean records with a readable attachment."""
    if not GLEAN_INDEX.exists():
        return set()
    q = (
        'SELECT r.doi, a.path FROM attachments a '
        'JOIN records r ON a.citekey = r.citekey '
        'WHERE r.doi IS NOT NULL'
    )
    try:
        with sqlite3.connect(f'file:{GLEAN_INDEX}?mode=ro', uri=True) as c:
            return {
                doi.lower()
                for doi, path in c.execute(q)
                if doi and _is_readable_library_file(path)
            }
    except sqlite3.Error:
        return set()


def _readable_pdf_citekeys() -> set[str]:
    """Citekeys of glean records with a readable attachment."""
    if not GLEAN_INDEX.exists():
        return set()
    q = 'SELECT citekey, path FROM attachments'
    try:
        with sqlite3.connect(f'file:{GLEAN_INDEX}?mode=ro', uri=True) as c:
            return {
                citekey.lower()
                for citekey, path in c.execute(q)
                if citekey and _is_readable_library_file(path)
            }
    except sqlite3.Error:
        return set()


def reconcile() -> int:
    """Drop entries whose DOI or citekey now has a readable PDF in glean.

    Returns the number removed. Run this on every digest so manually-
    attached PDFs fall off the list without needing explicit hooks.
    """
    data = _load()
    if not data:
        return 0
    have_pdf = _readable_pdf_dois()
    have_pdf_citekeys = _readable_pdf_citekeys()
    removed = 0
    for key, entry in list(data.items()):
        citekey = (entry.get('citekey') or '').lower()
        if key in have_pdf or (citekey and citekey in have_pdf_citekeys):
            del data[key]
            removed += 1
    if removed:
        _save(data)
    return removed
