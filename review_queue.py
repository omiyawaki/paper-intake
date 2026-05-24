"""Parse and mutate review_queue.md.

The RSS poller writes "maybe" verdicts to this Markdown file via
routing.route_maybe. Each entry looks like:

    ## <title>

    - **DOI**: `<doi>` — <<url>>
    - **Authors**: <authors>
    - **Journal**: <journal>
    - **Verdict**: maybe (<confidence>) — <timestamp>
    - **Reasoning**: <reason>

    To accept: `python3 ~/tools/paper_intake/worker.py --add "<doi>"`

This module exposes:
  - parse() → list[dict]  for the backlog server's /api/review-queue
  - remove_by_doi(doi)    when the user clicks Add or Skip on the page
  - count()               quick stat
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

TOOL_DIR = Path(__file__).parent
QUEUE_PATH = TOOL_DIR / 'review_queue.md'

_DOI_RE       = re.compile(r'\*\*DOI\*\*:\s*`([^`]+)`(?:\s*—\s*<([^>]+)>)?')
_AUTHORS_RE   = re.compile(r'\*\*Authors\*\*:\s*(.+?)(?=\n- \*\*|\Z)', re.DOTALL)
_JOURNAL_RE   = re.compile(r'\*\*Journal\*\*:\s*(.+)')
_VERDICT_RE   = re.compile(r'\*\*Verdict\*\*:\s*\w+\s*\(([^)]+)\)\s*—\s*(.+)')
_REASONING_RE = re.compile(r'\*\*Reasoning\*\*:\s*(.+?)(?=\n\n|\nTo accept:|\Z)', re.DOTALL)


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


def _normalize_doi(doi: str) -> str:
    return (doi or '').strip().lower()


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
    tmp = QUEUE_PATH.with_suffix('.tmp')
    tmp.write_text(new_text)
    tmp.replace(QUEUE_PATH)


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


def remove_by_doi(doi: str) -> bool:
    """Strip the entry whose DOI matches (case-insensitive). Returns
    True if an entry was removed."""
    if not doi or not QUEUE_PATH.exists():
        return False
    text = QUEUE_PATH.read_text()
    chunks = _split_entries(text)
    target_lower = doi.lower()
    kept: list[str] = []
    removed = False
    for chunk in chunks:
        d = _entry_to_dict(chunk)
        if d is not None and d['doi'].lower() == target_lower:
            removed = True
            continue
        kept.append(chunk)
    if not removed:
        return False
    _write_chunks(kept)
    return True
