"""PDF backlog for glean records that still need readable local PDFs.

The durable JSON file tracks paper_intake fetch attempts. The served
backlog also synthesizes records from glean's SQLite index when no
attachment points to a readable file under the glean library, so older
records and broken attachment metadata are visible too. Reconciled
against glean on every digest run, so manually-attached PDFs drop off
the list.

Older papers (publication year ≤ current_year − 1) that miss the
publisher fetch are routed to archive_pending so the mini archive worker
can try Sci-Hub / LibGen / Anna's Archive.

Surfaced via:
  - a count + link in the daily digest email
  - an HTTP page rendered by pdf_backlog_server.py
  - GET /api/archive-queue for the mini archive worker
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from io_lock import atomic_replace, exclusive_file_lock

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
ARCHIVE_PENDING = 'archive_pending'
ARCHIVE_FETCH_FAILED = 'archive_fetch_failed'

# Archive retry cooldown after a full mini-side attempt (seconds).
ARCHIVE_RETRY_S = 6 * 60 * 60

FORM_ARTICLE = 'article'
FORM_BOOK = 'book'
LANE_SCIHUB = 'scihub'
LANE_LIBGEN = 'libgen'


class LibraryUnavailableError(RuntimeError):
    """The protected Glean library cannot currently be inspected."""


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
    def writer(tmp):
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=2, ensure_ascii=False, sort_keys=True)
    atomic_replace(BACKLOG_PATH, writer)


def add(doi: str, *, title: str = '', citekey: str = '',
        tried: Optional[list] = None,
        route_archive: bool = True) -> None:
    """Insert or update a backlog entry. Merges `tried` labels on
    re-entry so repeated attempts accumulate history rather than
    overwriting it.

    When route_archive is True (default), age-eligible publisher misses
    that actually tried a candidate are marked archive_pending for the
    mini archive worker. Entries with an empty `tried` list stay on the
    publisher/OA lane so a public PDF is not sent to Sci-Hub untried.
    """
    if not doi and not citekey:
        return
    with exclusive_file_lock(BACKLOG_PATH):
        entry = _add_unlocked(doi, title=title, citekey=citekey, tried=tried)
    if route_archive and entry is not None:
        maybe_route_to_archive(
            entry.get('doi') or '',
            title=entry.get('title') or '',
            citekey=entry.get('citekey') or '',
            tried=entry.get('tried') or [],
            year=entry.get('year'),
            form=entry.get('form'),
            record_type=entry.get('record_type') or '',
            isbn=entry.get('isbn') or '',
        )


def _add_unlocked(doi: str, *, title: str = '', citekey: str = '',
                  tried: Optional[list] = None) -> dict:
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
    _enrich_entry_metadata(entry)
    data[key] = entry
    _save(data)
    return entry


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


def library_access_status() -> tuple[bool, str]:
    """Probe the protected library root without classifying its contents."""
    try:
        root_stat = GLEAN_LIBRARY.stat()
        if not stat.S_ISDIR(root_stat.st_mode):
            return False, f'Glean library is not a directory: {GLEAN_LIBRARY}'
        with os.scandir(GLEAN_LIBRARY) as entries:
            next(entries, None)
        attachments = GLEAN_LIBRARY / 'attachments'
        try:
            attachments_stat = attachments.stat()
        except FileNotFoundError:
            attachments_stat = None
        if attachments_stat is not None:
            if not stat.S_ISDIR(attachments_stat.st_mode):
                return False, f'Glean attachments is not a directory: {attachments}'
            with os.scandir(attachments) as entries:
                next(entries, None)
    except OSError as exc:
        return False, f'{GLEAN_LIBRARY}: {exc}'
    return True, ''


def _require_library_access() -> None:
    accessible, detail = library_access_status()
    if not accessible:
        raise LibraryUnavailableError(detail)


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
    archive_state = entry.get('archive_state') or ''
    if archive_state == 'pending':
        return ARCHIVE_PENDING
    if archive_state == 'failed':
        return ARCHIVE_FETCH_FAILED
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
    normalized.setdefault('year', None)
    normalized.setdefault('form', '')
    normalized.setdefault('archive_lane', '')
    normalized.setdefault('archive_state', '')
    normalized.setdefault('archive_tried', [])
    normalized.setdefault('archive_last_attempt_at', None)
    normalized.setdefault('archive_last_error', '')
    # Prefer explicit archive routing over raw tried-list heuristics.
    if not normalized.get('year') or not normalized.get('form'):
        _enrich_entry_metadata(normalized)
    normalized['state'] = _state_for_stored_entry(normalized)
    normalized.setdefault('source', 'paper_intake')
    return normalized


def _missing_entries_from_index(tag: Optional[str] = None) -> dict[str, dict]:
    """Return indexed glean records with no readable attachment file."""
    if not GLEAN_INDEX.exists():
        return {}
    # year/type/isbn may be absent on older indexes; fall back gracefully.
    q = (
        'SELECT r.citekey, COALESCE(r.doi, \'\'), COALESCE(r.title, \'\'), '
        'COALESCE(r.added_at, \'\'), a.path, r.year, '
        'COALESCE(r.type, \'\'), COALESCE(r.isbn, \'\') '
        'FROM records r '
        'LEFT JOIN attachments a ON a.citekey = r.citekey '
        'WHERE (? IS NULL OR EXISTS ('
        '  SELECT 1 FROM tags t '
        '  WHERE t.citekey = r.citekey AND lower(t.tag) = lower(?)'
        ')) '
        'ORDER BY r.added_at, r.citekey, a.path'
    )
    q_legacy = (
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
            try:
                rows = list(c.execute(q, (tag, tag)))
                has_meta = True
            except sqlite3.Error:
                rows = list(c.execute(q_legacy, (tag, tag)))
                has_meta = False
            for row in rows:
                if has_meta:
                    citekey, doi, title, added_at, path, year, rtype, isbn = row
                else:
                    citekey, doi, title, added_at, path = row
                    year, rtype, isbn = None, '', ''
                item = grouped.setdefault(citekey, {
                    'citekey': citekey or '',
                    'doi': doi or '',
                    'title': title or '',
                    'added_at': added_at or '',
                    'year': year,
                    'record_type': rtype or '',
                    'isbn': isbn or '',
                    'paths': [],
                })
                if path:
                    item['paths'].append(path)
    except sqlite3.Error:
        return {}

    if any(item['paths'] for item in grouped.values()):
        _require_library_access()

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
            'year': item.get('year'),
            'record_type': item.get('record_type') or '',
            'isbn': item.get('isbn') or '',
            'state': state,
            'source': 'glean',
        }
        _enrich_entry_metadata(entry)
        if paths:
            entry['missing_attachment_paths'] = paths
        key = _entry_key(item['doi'], item['citekey'])
        if key:
            entries[key] = entry
    return entries


def _merge_stored_entry(indexed: dict, stored: dict) -> dict:
    merged = dict(indexed)
    stored = _normalize_stored_entry(stored)
    for field in ('doi', 'title', 'citekey', 'year', 'form', 'archive_lane',
                  'record_type', 'isbn'):
        if not merged.get(field) and stored.get(field):
            merged[field] = stored[field]
    merged['tried'] = stored.get('tried') or []
    merged['added_at'] = stored.get('added_at') or merged.get('added_at')
    merged['last_attempt_at'] = stored.get('last_attempt_at')
    for field in ('archive_state', 'archive_tried', 'archive_last_attempt_at',
                  'archive_last_error'):
        if stored.get(field) not in (None, '', []):
            merged[field] = stored[field]
    merged['state'] = _state_for_stored_entry(stored)
    merged['source'] = 'paper_intake'
    return merged


def remove(identifier: str) -> bool:
    if not identifier:
        return False
    with exclusive_file_lock(BACKLOG_PATH):
        return _remove_unlocked(identifier)


def _remove_unlocked(identifier: str) -> bool:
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
            rows = list(c.execute(q))
            if rows:
                _require_library_access()
            return {
                doi.lower()
                for doi, path in rows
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
            rows = list(c.execute(q))
            if rows:
                _require_library_access()
            return {
                citekey.lower()
                for citekey, path in rows
                if citekey and _is_readable_library_file(path)
            }
    except sqlite3.Error:
        return set()


def reconcile() -> int:
    """Drop entries whose DOI or citekey now has a readable PDF in glean.

    Returns the number removed. Run this on every digest so manually-
    attached PDFs fall off the list without needing explicit hooks.
    """
    with exclusive_file_lock(BACKLOG_PATH):
        return _reconcile_unlocked()


def _reconcile_unlocked() -> int:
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


# ---------- archive routing (fractus Sci-Hub / LibGen / Anna's Archive) ----------


def _citekey_year(citekey: str) -> Optional[int]:
    """Extract a 4-digit publication year from AuthorYYYYTitle citekeys."""
    if not citekey:
        return None
    m = re.search(r'(?:^|[^0-9])((?:19|20)\d{2})(?:[^0-9]|$)', citekey)
    if not m:
        return None
    year = int(m.group(1))
    if 1800 <= year <= datetime.now(timezone.utc).year + 1:
        return year
    return None


def lookup_record_meta(doi: str = '', citekey: str = '') -> dict:
    """Return {year, type, isbn, title, citekey, doi} from the glean index."""
    out = {
        'year': None,
        'type': '',
        'isbn': '',
        'title': '',
        'citekey': citekey or '',
        'doi': doi or '',
    }
    if not GLEAN_INDEX.exists():
        return out
    try:
        with sqlite3.connect(f'file:{GLEAN_INDEX}?mode=ro', uri=True) as c:
            row = None
            if doi:
                try:
                    row = c.execute(
                        'SELECT citekey, doi, title, year, type, isbn '
                        'FROM records WHERE lower(doi) = lower(?)',
                        (doi,),
                    ).fetchone()
                except sqlite3.Error:
                    row = c.execute(
                        'SELECT citekey, doi, title '
                        'FROM records WHERE lower(doi) = lower(?)',
                        (doi,),
                    ).fetchone()
                    if row:
                        row = (row[0], row[1], row[2], None, '', '')
            if row is None and citekey:
                try:
                    row = c.execute(
                        'SELECT citekey, doi, title, year, type, isbn '
                        'FROM records WHERE lower(citekey) = lower(?)',
                        (citekey,),
                    ).fetchone()
                except sqlite3.Error:
                    row = c.execute(
                        'SELECT citekey, doi, title '
                        'FROM records WHERE lower(citekey) = lower(?)',
                        (citekey,),
                    ).fetchone()
                    if row:
                        row = (row[0], row[1], row[2], None, '', '')
            if row:
                out['citekey'] = row[0] or citekey or ''
                out['doi'] = row[1] or doi or ''
                out['title'] = row[2] or ''
                out['year'] = row[3]
                out['type'] = row[4] or ''
                out['isbn'] = row[5] or ''
    except sqlite3.Error:
        pass
    return out


def resolve_year(
    *,
    year: Optional[int] = None,
    citekey: str = '',
    doi: str = '',
) -> Optional[int]:
    """Best-effort publication year for archive age gating."""
    if year is not None:
        try:
            y = int(year)
            if 1800 <= y <= datetime.now(timezone.utc).year + 1:
                return y
        except (TypeError, ValueError):
            pass
    meta = lookup_record_meta(doi=doi, citekey=citekey)
    if meta.get('year') is not None:
        try:
            return int(meta['year'])
        except (TypeError, ValueError):
            pass
    return _citekey_year(citekey or meta.get('citekey') or '')


def is_archive_age_eligible(year: Optional[int]) -> bool:
    """True when publication year is known and ≤ current_year − 1."""
    if year is None:
        return False
    try:
        y = int(year)
    except (TypeError, ValueError):
        return False
    return y <= datetime.now(timezone.utc).year - 1


def classify_form(
    *,
    doi: str = '',
    record_type: str = '',
    isbn: str = '',
    title: str = '',
) -> str:
    """Return FORM_BOOK or FORM_ARTICLE for archive lane selection."""
    rtype = (record_type or '').lower().strip()
    if rtype in ('book', 'chapter', 'incollection', 'inbook', 'phdthesis',
                 'mastersthesis', 'proceedings'):
        return FORM_BOOK
    if isbn:
        return FORM_BOOK
    d = (doi or '').lower()
    # Book / chapter DOI patterns (Springer monographs, Cambridge books, …).
    book_patterns = (
        r'^10\.1007/978-',
        r'^10\.1007/1-',
        r'^10\.1007/\d+-\d+-\d+-\d+-\d+$',  # SpringerLink book ISBN-style
        r'cbo978',
        r'bf978',
        r'/b978-',
        r'^10\.1016/b978-',
        r'^10\.1016/s\d{4}-\d{4}\(\d{2}\)',  # sometimes book series; keep article default
        r'^10\.1017/cbo',
        r'^10\.1017/978',
        r'^10\.1201/978',
        r'^10\.4324/978',
        r'^10\.4135/978',
    )
    for pat in book_patterns:
        if re.search(pat, d):
            # Exclude the loose Elsevier series pattern from forcing book.
            if pat.startswith(r'^10\.1016/s'):
                continue
            return FORM_BOOK
    # Springer chapter DOIs often look like 10.1007/978-..._N (underscore chapter).
    if re.match(r'^10\.1007/.+_\d+$', d) and '978' in d:
        return FORM_BOOK
    _ = title  # reserved for future title heuristics
    return FORM_ARTICLE


def archive_lane_for_form(form: str) -> str:
    return LANE_LIBGEN if form == FORM_BOOK else LANE_SCIHUB


def _enrich_entry_metadata(entry: dict) -> None:
    """Fill year / form / archive_lane on an entry in place when missing."""
    doi = entry.get('doi') or ''
    citekey = entry.get('citekey') or ''
    meta = lookup_record_meta(doi=doi, citekey=citekey)
    if not entry.get('title') and meta.get('title'):
        entry['title'] = meta['title']
    if not entry.get('citekey') and meta.get('citekey'):
        entry['citekey'] = meta['citekey']
    if not entry.get('doi') and meta.get('doi'):
        entry['doi'] = meta['doi']
    if not entry.get('record_type') and meta.get('type'):
        entry['record_type'] = meta['type']
    if not entry.get('isbn') and meta.get('isbn'):
        entry['isbn'] = meta['isbn']
    year = entry.get('year')
    if year is None:
        year = resolve_year(
            year=meta.get('year'),
            citekey=entry.get('citekey') or '',
            doi=entry.get('doi') or '',
        )
        if year is not None:
            entry['year'] = year
    form = entry.get('form') or ''
    if not form:
        form = classify_form(
            doi=entry.get('doi') or '',
            record_type=entry.get('record_type') or meta.get('type') or '',
            isbn=entry.get('isbn') or meta.get('isbn') or '',
            title=entry.get('title') or '',
        )
        entry['form'] = form
    if not entry.get('archive_lane'):
        entry['archive_lane'] = archive_lane_for_form(form)


def is_archive_routed(entry: dict) -> bool:
    """True when publisher backfill must skip this archive-owned entry."""
    return bool(entry.get('archive_state'))


def mark_archive_pending(
    doi: str = '',
    *,
    citekey: str = '',
    title: str = '',
    year: Optional[int] = None,
    form: str = '',
    record_type: str = '',
    isbn: str = '',
) -> bool:
    """Mark an existing (or new) entry as archive_pending. Returns True if set."""
    if not doi and not citekey:
        return False
    with exclusive_file_lock(BACKLOG_PATH):
        return _mark_archive_pending_unlocked(
            doi, citekey=citekey, title=title, year=year, form=form,
            record_type=record_type, isbn=isbn,
        )


def _mark_archive_pending_unlocked(
    doi: str = '',
    *,
    citekey: str = '',
    title: str = '',
    year: Optional[int] = None,
    form: str = '',
    record_type: str = '',
    isbn: str = '',
) -> bool:
    data = _load()
    key = _entry_key(doi, citekey)
    if not key:
        return False
    entry = data.get(key, {})
    entry['doi'] = doi or entry.get('doi', '')
    entry['citekey'] = citekey or entry.get('citekey', '')
    entry['title'] = title or entry.get('title', '')
    if year is not None:
        entry['year'] = year
    if record_type:
        entry['record_type'] = record_type
    if isbn:
        entry['isbn'] = isbn
    if form:
        entry['form'] = form
    if 'added_at' not in entry:
        entry['added_at'] = _now()
    entry.setdefault('tried', entry.get('tried') or [])
    _enrich_entry_metadata(entry)
    if not is_archive_age_eligible(entry.get('year')):
        return False
    entry['archive_state'] = 'pending'
    entry['archive_lane'] = archive_lane_for_form(
        entry.get('form') or FORM_ARTICLE
    )
    entry.setdefault('archive_tried', entry.get('archive_tried') or [])
    data[key] = entry
    _save(data)
    return True


def maybe_route_to_archive(
    doi: str = '',
    *,
    title: str = '',
    citekey: str = '',
    tried: Optional[list] = None,
    year: Optional[int] = None,
    form: str = '',
    record_type: str = '',
    isbn: str = '',
) -> str:
    """After a publisher miss, optionally hand off to the mini archive queue.

    Returns 'archive_pending' when routed, else 'publisher_failed'.
    Does not clear existing archive_state=failed (mini reports that).
    Does not route when no publisher candidate was actually tried — a
    public AMS/Copernicus PDF should not wait on Sci-Hub for that.
    """
    resolved_year = resolve_year(year=year, citekey=citekey, doi=doi)
    if not is_archive_age_eligible(resolved_year):
        return 'publisher_failed'
    labels = list(tried or [])
    data = _load()
    key = _entry_key(doi, citekey)
    existing = data.get(key) if key else None
    if existing:
        labels = sorted(set(labels) | set(existing.get('tried') or []))
    if not labels:
        return 'publisher_failed'
    # Don't re-open a failed archive entry into pending just because the
    # publisher lane re-queued tried labels; the archive lane owns retries.
    if existing and existing.get('archive_state') == 'failed':
        return ARCHIVE_FETCH_FAILED
    if existing and existing.get('archive_state') == 'pending':
        return ARCHIVE_PENDING
    ok = mark_archive_pending(
        doi,
        citekey=citekey,
        title=title,
        year=resolved_year,
        form=form,
        record_type=record_type,
        isbn=isbn,
    )
    return ARCHIVE_PENDING if ok else 'publisher_failed'


def record_archive_attempt(
    doi: str = '',
    *,
    citekey: str = '',
    ok: bool = False,
    tried_labels: Optional[list] = None,
    error: str = '',
) -> bool:
    """Update archive_* fields after a mini worker attempt.

    On ok=True the attach path usually already remove()d the entry; this
    is a no-op if the key is gone. On failure, sets archive_state=failed
    and records labels + timestamp for the cooldown.
    """
    if not doi and not citekey:
        return False
    with exclusive_file_lock(BACKLOG_PATH):
        data = _load()
        key = _entry_key(doi, citekey)
        if not key or key not in data:
            # Success path often already removed the entry.
            return ok
        entry = data[key]
        labels = list(tried_labels or [])
        prior = entry.get('archive_tried') or []
        entry['archive_tried'] = sorted(set(prior) | set(labels))
        entry['archive_last_attempt_at'] = _now()
        entry['archive_last_error'] = (error or '') if not ok else ''
        if ok:
            # Attach should have removed us; if not, leave pending so reconcile
            # can drop once the PDF is readable.
            entry['archive_state'] = 'pending'
        else:
            entry['archive_state'] = 'failed'
        data[key] = entry
        _save(data)
        return True


def _archive_due(entry: dict, *, now: Optional[float] = None) -> bool:
    state = entry.get('archive_state') or ''
    if state == 'pending':
        # Fresh handoffs are immediately due for the fractus worker.
        return True
    if state == 'failed':
        last = entry.get('archive_last_attempt_at') or ''
        if not last:
            return True
        try:
            ts = datetime.fromisoformat(last.replace('Z', '+00:00')).timestamp()
        except Exception:
            return True
        tnow = now if now is not None else datetime.now(timezone.utc).timestamp()
        return (tnow - ts) >= ARCHIVE_RETRY_S
    return False


def list_archive_queue(*, now: Optional[float] = None) -> list[dict]:
    """Entries the mini archive worker should attempt (due + age-eligible)."""
    out: list[dict] = []
    for entry in _load().values():
        if not entry.get('archive_state'):
            continue
        _enrich_entry_metadata(entry)
        if not is_archive_age_eligible(entry.get('year')):
            continue
        if not _archive_due(entry, now=now):
            continue
        out.append(_normalize_stored_entry(entry))
    # Prefer journal articles (Sci-Hub DOI path is usually faster/cleaner)
    # before books/chapters, then least-recently archive-attempted.
    return sorted(
        out,
        key=lambda e: (
            0 if (e.get('form') or FORM_ARTICLE) == FORM_ARTICLE else 1,
            e.get('archive_last_attempt_at') or '',
            e.get('added_at') or '',
            e.get('citekey') or '',
        ),
    )


def migrate_age_eligible_to_archive() -> int:
    """One-shot: mark stored publisher-failed entries archive_pending.

    Used after deploy so the existing backlog drains via mini without
    waiting for another publisher miss. Returns number newly routed.
    """
    with exclusive_file_lock(BACKLOG_PATH):
        return _migrate_age_eligible_to_archive_unlocked()


def _migrate_age_eligible_to_archive_unlocked() -> int:
    data = _load()
    routed = 0
    for key, entry in list(data.items()):
        if entry.get('archive_state'):
            continue
        _enrich_entry_metadata(entry)
        if not is_archive_age_eligible(entry.get('year')):
            data[key] = entry
            continue
        entry['archive_state'] = 'pending'
        entry['archive_lane'] = archive_lane_for_form(
            entry.get('form') or FORM_ARTICLE
        )
        entry.setdefault('archive_tried', [])
        data[key] = entry
        routed += 1
    if routed:
        _save(data)
    else:
        # Still persist enriched year/form for visibility.
        _save(data)
    return routed
