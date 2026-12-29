"""Parse and mutate review_queue.md.

The RSS poller writes "maybe" verdicts to this Markdown file via
routing.route_maybe. Each entry looks like:

    ## <title>

    - **DOI**: `<doi>` — <<url>>
    - **Authors**: <authors>
    - **Journal**: <journal>
    - **Verdict**: maybe (<confidence>) — <timestamp>
    - **Reasoning**: <reason>

    To accept: `paper-intake add "<doi>"`

This module exposes:
  - parse() -> list[dict] for the backlog server's /api/review-queue
  - remove_by_doi(doi) when the user clicks Add or Skip on the page
  - count() quick stat
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from io_lock import atomic_replace, exclusive_file_lock

TOOL_DIR = Path(__file__).parent
QUEUE_PATH = TOOL_DIR / 'review_queue.md'

_DOI_RE       = re.compile(r'\*\*DOI\*\*:\s*`([^`]+)`(?:\s*—\s*<([^>]+)>)?')
_AUTHORS_RE   = re.compile(r'\*\*Authors\*\*:\s*(.+?)(?=\n- \*\*|\Z)', re.DOTALL)
_JOURNAL_RE   = re.compile(r'\*\*Journal\*\*:\s*(.+)')
_VERDICT_RE   = re.compile(r'\*\*Verdict\*\*:\s*\w+\s*\(([^)]+)\)\s*—\s*(.+)')
_REASONING_RE = re.compile(r'\*\*Reasoning\*\*:\s*(.+?)(?=\n\n|\nTo accept:|\Z)', re.DOTALL)
_DOI_URL_PREFIX_RE = re.compile(r'^https?://(?:dx\.)?doi\.org/', re.IGNORECASE)


def _split_entries(text: str) -> list[str]:
    if not text.strip():
        return []
    parts = re.split(r'(?m)^## ', text)
    return [p for p in parts[1:] if p.strip()]


def _entry_to_dict(chunk: str) -> Optional[dict]:
    title_end = chunk.find('\n')
    title = chunk[:title_end].strip() if title_end > 0 else chunk.strip()
    body = chunk[title_end:] if title_end > 0 else ''

    doi_m = _DOI_RE.search(body)
    if not doi_m:
        return None
    doi = doi_m.group(1).strip()
    url = (doi_m.group(2) or '').strip()

    authors = ''
    a = _AUTHORS_RE.search(body)
    if a:
        authors = re.sub(r'\s+', ' ', a.group(1)).strip().rstrip(',')

    journal = ''
    j = _JOURNAL_RE.search(body)
    if j:
        journal = j.group(1).strip()

    confidence = ''
    queued_at = ''
    v = _VERDICT_RE.search(body)
    if v:
        confidence = v.group(1).strip()
        queued_at = v.group(2).strip()

    reasoning = ''
    r = _REASONING_RE.search(body)
    if r:
        reasoning = re.sub(r'\s+', ' ', r.group(1)).strip()

    return {
        'doi': doi,
        'url': url,
        'title': title,
        'authors': authors,
        'journal': journal,
        'confidence': confidence,
        'queued_at': queued_at,
        'reasoning': reasoning,
    }


def parse() -> list[dict]:
    """Return all maybe entries from the review queue, oldest first."""
    if not QUEUE_PATH.exists():
        return []
    text = QUEUE_PATH.read_text()
    out: list[dict] = []
    for chunk in _split_entries(text):
        d = _entry_to_dict(chunk)
        if d is not None:
            out.append(d)
    return out


def canonicalize_doi(doi: str) -> str:
    """Normalize DOI identity across queue, decision, and library state."""
    value = (doi or '').strip()
    while value and value[0] in '<`':
        value = value[1:].lstrip()
    while value and value[-1] in '>`.,;':
        value = value[:-1].rstrip()
    value = _DOI_URL_PREFIX_RE.sub('', value)
    while value.endswith('/'):
        value = value[:-1].rstrip()
    while value and value[-1] in '>`.,;':
        value = value[:-1].rstrip()
    return value.lower()


def _normalize_doi(doi: str) -> str:
    return canonicalize_doi(doi)


def _load_library_dois() -> set[str]:
    try:
        from glean_backend import glean_all_dois
    except Exception:
        return set()
    try:
        return {_normalize_doi(doi) for doi in glean_all_dois() if doi}
    except Exception:
        return set()


def _load_decision_dois() -> set[str]:
    try:
        from decisions import DECISIONS_PATH
    except Exception:
        return set()
    path = Path(DECISIONS_PATH)
    if not path.exists():
        return set()
    out: set[str] = set()
    try:
        import json
        with path.open() as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                doi = _normalize_doi(entry.get('doi', ''))
                if doi:
                    out.add(doi)
    except Exception:
        return set()
    return out


def _write_chunks(chunks: list[str]) -> None:
    new_text = ''.join('## ' + c.rstrip() + '\n\n' for c in chunks)
    if new_text and not new_text.startswith('\n'):
        new_text = '\n' + new_text
    def writer(tmp):
        Path(tmp).write_text(new_text)
    atomic_replace(QUEUE_PATH, writer)


def reconcile(library_dois: Optional[set[str]] = None,
              decision_dois: Optional[set[str]] = None) -> dict[str, int]:
    """Drop stale maybe entries before exposing the review queue.

    Entries are considered stale when their DOI is already present in the
    Glean library, has already received a user decision, or appears more
    than once in the queue. Matching is case-insensitive by DOI.
    """
    if not QUEUE_PATH.exists():
        return {
            'kept': 0,
            'removed': 0,
            'removed_duplicates': 0,
            'removed_library': 0,
            'removed_decided': 0,
        }

    with exclusive_file_lock(QUEUE_PATH):
        return _reconcile_unlocked(library_dois, decision_dois)


def _reconcile_unlocked(library_dois: Optional[set[str]],
                        decision_dois: Optional[set[str]]) -> dict[str, int]:
    library = {
        _normalize_doi(doi)
        for doi in (library_dois if library_dois is not None
                    else _load_library_dois())
        if doi
    }
    decisions = {
        _normalize_doi(doi)
        for doi in (decision_dois if decision_dois is not None
                    else _load_decision_dois())
        if doi
    }
    chunks = _split_entries(QUEUE_PATH.read_text())
    seen: set[str] = set()
    kept: list[str] = []
    stats = {
        'kept': 0,
        'removed': 0,
        'removed_duplicates': 0,
        'removed_library': 0,
        'removed_decided': 0,
    }

    for chunk in chunks:
        entry = _entry_to_dict(chunk)
        doi = _normalize_doi((entry or {}).get('doi', ''))
        if not doi:
            kept.append(chunk)
            stats['kept'] += 1
            continue
        if doi in library:
            stats['removed'] += 1
            stats['removed_library'] += 1
            continue
        if doi in decisions:
            stats['removed'] += 1
            stats['removed_decided'] += 1
            continue
        if doi in seen:
            stats['removed'] += 1
            stats['removed_duplicates'] += 1
            continue
        seen.add(doi)
        kept.append(chunk)
        stats['kept'] += 1

    if stats['removed']:
        _write_chunks(kept)
    return stats


def count() -> int:
    return len(parse())


def _remove_result(status: str,
                   canonical_doi: str,
                   *,
                   removed: bool = False,
                   matched_doi: str = '') -> dict:
    return {
        'status': status,
        'canonical_doi': canonical_doi,
        'removed': removed,
        'matched_doi': matched_doi,
    }


def remove_by_doi(doi: str,
                  *,
                  decision_dois: Optional[set[str]] = None,
                  library_dois: Optional[set[str]] = None) -> dict:
    """Strip the entry whose DOI matches and return a terminal status."""
    target = canonicalize_doi(doi)
    if not target:
        return _remove_result('missing_doi', target)
    with exclusive_file_lock(QUEUE_PATH):
        return _remove_by_doi_unlocked(
            target, decision_dois=decision_dois, library_dois=library_dois,
        )


def _remove_by_doi_unlocked(
    target: str,
    *,
    decision_dois: Optional[set[str]] = None,
    library_dois: Optional[set[str]] = None,
) -> dict:
    if not QUEUE_PATH.exists():
        decisions = {
            canonicalize_doi(d)
            for d in (decision_dois if decision_dois is not None
                      else _load_decision_dois())
            if d
        }
        if target in decisions:
            return _remove_result('already_decided', target)
        library = {
            canonicalize_doi(d)
            for d in (library_dois if library_dois is not None
                      else _load_library_dois())
            if d
        }
        if target in library:
            return _remove_result('already_removed', target)
        return _remove_result('not_found', target)

    text = QUEUE_PATH.read_text()
    chunks = _split_entries(text)
    kept: list[str] = []
    removed = False
    matched_doi = ''
    for chunk in chunks:
        d = _entry_to_dict(chunk)
        if d is not None and canonicalize_doi(d['doi']) == target:
            removed = True
            matched_doi = d['doi']
            continue
        kept.append(chunk)
    if removed:
        _write_chunks(kept)
        return _remove_result('removed', target, removed=True,
                              matched_doi=matched_doi)

    decisions = {
        canonicalize_doi(d)
        for d in (decision_dois if decision_dois is not None
                  else _load_decision_dois())
        if d
    }
    if target in decisions:
        return _remove_result('already_decided', target)
    library = {
        canonicalize_doi(d)
        for d in (library_dois if library_dois is not None
                  else _load_library_dois())
        if d
    }
    if target in library:
        return _remove_result('already_removed', target)
    return _remove_result('not_found', target)
