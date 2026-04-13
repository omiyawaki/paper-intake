"""Read new articles from NetNewsWire's local SQLite DB, run them through
the relevance filter, and route the verdicts:

    save  -> invoke worker.py --add <doi>
    maybe -> append to review_queue.md with the LLM's reasoning
    skip  -> log briefly and forget

Tracks processed article IDs in a local state file so subsequent runs don't
re-evaluate the same papers. Never writes to NNW's DB — leaves read-state
control to the user.

Usage:
    nnw_reader.py --scan [--limit N] [--dry-run]
    nnw_reader.py --doi 10.xxx/...    # one-off, bypassing NNW

Requires NetNewsWire installed and synced.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from relevance_filter import PaperMeta, Verdict, classify_paper
from resolver import crossref_metadata, normalize_identifier

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
NNW_DB = os.path.expanduser(
    '~/Library/Containers/com.ranchero.NetNewsWire-Evergreen/'
    'Data/Library/Application Support/NetNewsWire/'
    'Accounts/2_iCloud/DB.sqlite3'
)
WORKER_PATH = os.path.join(TOOL_DIR, 'worker.py')

STATE_PATH = os.path.join(TOOL_DIR, 'nnw_processed.json')
REVIEW_QUEUE_PATH = os.path.join(TOOL_DIR, 'review_queue.md')
NNW_LOG_PATH = os.path.join(TOOL_DIR, 'nnw_reader.log')


# ---------- NNW article model ----------

@dataclass
class NNWArticle:
    article_id: str   # local DB primary key (used in statuses table)
    unique_id: str    # what NNW's AppleScript `id of article` returns
    feed_id: str
    title: str
    url: str
    external_url: str
    content_html: str
    summary: str
    date_published: int  # unix seconds
    authors_db: list[str] = field(default_factory=list)


# ---------- DB read ----------

def read_unread_articles(limit: Optional[int] = None) -> list[NNWArticle]:
    """Pull unread articles from NNW. Open the DB read-only via URI to avoid
    blocking NNW if it's running."""
    uri = f'file:{NNW_DB}?mode=ro&immutable=1'
    conn = sqlite3.connect(uri, uri=True)
    try:
        cur = conn.cursor()
        sql = '''
            SELECT a.articleID, a.uniqueID, a.feedID, a.title, a.url,
                   a.externalURL, a.contentHTML, a.summary, a.datePublished
            FROM articles a
            JOIN statuses s ON a.articleID = s.articleID
            WHERE s.read = 0
            ORDER BY a.datePublished DESC
        '''
        if limit:
            sql += f' LIMIT {int(limit)}'
        cur.execute(sql)
        articles = []
        for row in cur.fetchall():
            articles.append(NNWArticle(
                article_id=row[0], unique_id=row[1], feed_id=row[2],
                title=row[3] or '', url=row[4] or '', external_url=row[5] or '',
                content_html=row[6] or '', summary=row[7] or '',
                date_published=row[8] or 0,
            ))
        # Pull authors
        for art in articles:
            cur.execute('''
                SELECT au.name FROM authorsLookup al
                JOIN authors au ON au.authorID = al.authorID
                WHERE al.articleID = ?
            ''', (art.article_id,))
            art.authors_db = [r[0] for r in cur.fetchall() if r[0]]
        return articles
    finally:
        conn.close()


# ---------- DOI / metadata extraction ----------

def extract_doi(art: NNWArticle) -> Optional[str]:
    for source in (art.url, art.external_url, art.content_html, art.summary):
        if not source:
            continue
        d = normalize_identifier(source) if source.startswith('http') else None
        if d:
            return d
        # Generic doi.org match anywhere
        m = re.search(r'(?:dx\.)?doi\.org/(10\.\d{4,9}/[^\s"<]+)', source)
        if m:
            return m.group(1).rstrip('.,;)>')
        m = re.search(r'\b(10\.\d{4,9}/[^\s"<]+)', source)
        if m:
            return m.group(1).rstrip('.,;)>')
    return None


_TAG_RE = re.compile(r'<[^>]+>')
_WS_RE = re.compile(r'\s+')


def html_to_text(html: str) -> str:
    return _WS_RE.sub(' ', _TAG_RE.sub(' ', html or '')).strip()


def to_paper_meta(art: NNWArticle, enrich: bool = True) -> tuple[PaperMeta, Optional[str]]:
    """Convert NNW article to PaperMeta. Returns (meta, doi).

    enrich=True hits CrossRef when contentHTML lacks an abstract — common for
    AMS RSS feeds, which only carry journal/volume metadata.
    """
    doi = extract_doi(art)

    # Authors: prefer NNW DB authors table; fall back to parsing contentHTML.
    authors = ', '.join(art.authors_db) if art.authors_db else ''

    # Abstract: contentHTML often has the abstract inline.
    body = html_to_text(art.content_html)
    abstract = body
    # If body is suspiciously short / looks like just journal+volume, treat
    # as missing.
    looks_like_journal_meta = bool(
        re.match(r'(?i)journal name:.*volume:.*pages:', body or '')
    )
    if looks_like_journal_meta or len(body) < 100:
        abstract = ''

    # Journal name: derive from feed URL host or known patterns.
    journal = _journal_from_feed(art.feed_id)

    if enrich and doi and (not abstract or not authors):
        cr = crossref_metadata(doi)
        if cr:
            if not abstract:
                abstract = cr.get('abstract', '')
            if not authors:
                authors = cr.get('authors', '').replace('\n', ', ')
            if not journal:
                journal = cr.get('journal', '')

    return PaperMeta(
        title=art.title, authors=authors, journal=journal,
        abstract=abstract, doi=doi or '',
    ), doi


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


def _journal_from_feed(feed_id: str) -> str:
    for needle, name in _FEED_TO_JOURNAL:
        if needle in feed_id:
            return name
    return ''


# ---------- state tracking ----------

def _load_state() -> dict:
    if not os.path.exists(STATE_PATH):
        return {'processed': {}}  # article_id -> {decision, ts, doi}
    with open(STATE_PATH) as f:
        return json.load(f)


def _save_state(state: dict):
    tmp = STATE_PATH + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, STATE_PATH)


# ---------- routing ----------

def mark_articles_read(article_ids: list[str]) -> int:
    """Mark NNW articles as read via NNW's AppleScript API (which routes
    through NNW's own iCloud sync rather than writing the SQLite directly).

    Returns the number successfully marked. Articles not found in NNW are
    silently skipped (e.g. if NNW has since pruned them).
    """
    if not article_ids:
        return 0
    # Build a list literal: {"id1", "id2", ...}
    quoted = ', '.join(f'"{a}"' for a in article_ids)
    script = f'''
    tell application "NetNewsWire"
        set targetIDs to {{{quoted}}}
        set hits to 0
        repeat with acc in accounts
            try
                repeat with f in feeds of acc
                    try
                        repeat with tid in targetIDs
                            try
                                set matches to (articles of f whose id is (tid as string))
                                repeat with a in matches
                                    if (read of a) is false then
                                        set read of a to true
                                        set hits to hits + 1
                                    end if
                                end repeat
                            end try
                        end repeat
                    end try
                end repeat
            end try
        end repeat
        return hits
    end tell
    '''
    try:
        r = subprocess.run(['osascript', '-e', script],
                           capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            _log(f'mark-read AppleScript failed: {r.stderr.strip()[:200]}')
            return 0
        return int(r.stdout.strip() or 0)
    except Exception as e:
        _log(f'mark-read exception: {e}')
        return 0


def _log(line: str):
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    msg = f'[{ts}] {line}\n'
    sys.stderr.write(msg)
    with open(NNW_LOG_PATH, 'a') as f:
        f.write(msg)


def route_save(meta: PaperMeta, doi: str, verdict: Verdict) -> bool:
    """Invoke worker.py --add. Returns True on success."""
    cmd = ['/usr/bin/python3', WORKER_PATH, '--add', doi]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except Exception as e:
        _log(f'WORKER FAILED: {doi}: {e}')
        return False
    if r.returncode != 0:
        _log(f'WORKER FAILED ({r.returncode}): {doi}: {r.stderr.strip()[:300]}')
        return False
    _log(f'SAVED: {doi} ({verdict.confidence})')
    return True


def route_maybe(art: NNWArticle, meta: PaperMeta, verdict: Verdict):
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
    entry = (
        f'\n## {meta.title}\n\n'
        f'- **DOI**: `{meta.doi}` — <{art.url or art.external_url}>\n'
        f'- **Authors**: {meta.authors[:200]}\n'
        f'- **Journal**: {meta.journal}\n'
        f'- **Verdict**: maybe ({verdict.confidence}) — {ts}\n'
        f'- **Reasoning**: {verdict.reason}\n'
        f'\nTo accept: `python3 ~/Documents/Work/tools/paper_intake/worker.py '
        f'--add "{meta.doi}"`\n'
    )
    with open(REVIEW_QUEUE_PATH, 'a') as f:
        f.write(entry)
    _log(f'QUEUED for review: {meta.doi or "(no doi)"} — {meta.title[:60]}')


def route_skip(meta: PaperMeta, verdict: Verdict):
    _log(f'SKIPPED: {meta.doi or "(no doi)"} ({verdict.confidence}) — '
         f'{verdict.reason[:120]}')


# ---------- main loop ----------

def process_one(art: NNWArticle, dry_run: bool, state: dict,
                backend: str = 'consensus') -> dict:
    if art.article_id in state['processed']:
        return {'skipped_already': True}

    meta, doi = to_paper_meta(art)
    if not doi:
        _log(f'NO DOI extracted from article — title: {art.title[:80]}')
        return {'no_doi': True}

    try:
        verdict = classify_paper(meta, backend=backend)
    except Exception as e:
        _log(f'FILTER FAILED for {doi}: {e}')
        return {'filter_failed': str(e)}

    record = {
        'decision': verdict.decision,
        'confidence': verdict.confidence,
        'doi': doi,
        'title': art.title[:120],
        'unique_id': art.unique_id,
        'ts': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'reason': verdict.reason[:600],
    }

    if dry_run:
        _log(f'[DRY RUN] {verdict.decision.upper()} ({verdict.confidence}) '
             f'{doi} — {art.title[:60]}')
        return record

    if verdict.decision == 'save':
        ok = route_save(meta, doi, verdict)
        record['action'] = 'add_attempted' + ('_ok' if ok else '_fail')
    elif verdict.decision == 'maybe':
        route_maybe(art, meta, verdict)
        record['action'] = 'queued'
    else:
        route_skip(meta, verdict)
        record['action'] = 'skipped'

    state['processed'][art.article_id] = record
    return record


def run_scan(limit: Optional[int], dry_run: bool,
             backend: str = 'consensus',
             mark_read: set[str] = frozenset({'save', 'skip'})):
    """mark_read is the set of decision strings whose source articles should
    be marked as read in NNW after processing. Default: save + skip. Maybe
    is left unread so it stays visible in NNW UI alongside review_queue.md.
    """
    state = _load_state()
    arts = read_unread_articles(limit=limit)
    _log(f'NNW SCAN: {len(arts)} unread articles')
    n_skipped = sum(1 for a in arts if a.article_id in state['processed'])
    if n_skipped:
        _log(f'  ({n_skipped} already processed in prior runs)')
    counts: dict[str, int] = {}
    to_mark: list[str] = []
    for i, art in enumerate(arts, 1):
        rec = process_one(art, dry_run=dry_run, state=state, backend=backend)
        for k in ('decision', 'no_doi', 'filter_failed', 'skipped_already'):
            if k in rec:
                key = (rec.get('decision') if k == 'decision' else k)
                counts[key] = counts.get(key, 0) + 1
        if rec.get('decision') in mark_read:
            to_mark.append(art.unique_id)
        if not dry_run:
            _save_state(state)
    if to_mark and not dry_run:
        n = mark_articles_read(to_mark)
        _log(f'MARKED READ in NNW: {n}/{len(to_mark)} (decisions in {sorted(mark_read)})')
    _log(f'SCAN COMPLETE: {counts}')
    print(f'\nTotals: {counts}')


# ---------- CLI ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--scan', action='store_true',
                   help='process all unread NNW articles')
    g.add_argument('--show-feeds', action='store_true',
                   help='list NNW feeds and exit')
    ap.add_argument('--limit', type=int, default=None,
                    help='process at most N articles (most recent first)')
    ap.add_argument('--dry-run', action='store_true',
                    help='do not write state, do not invoke worker')
    ap.add_argument('--backend', default='consensus')
    ap.add_argument('--mark-read', default='save,skip',
                    help='comma-separated decisions whose articles get '
                         'marked as read in NNW. Default: save,skip. '
                         'Use "" to disable, or "save,maybe,skip" for all.')
    args = ap.parse_args()
    mark_set = {s.strip() for s in args.mark_read.split(',') if s.strip()}

    if args.show_feeds:
        conn = sqlite3.connect(f'file:{NNW_DB}?mode=ro&immutable=1', uri=True)
        cur = conn.execute(
            'SELECT feedID, COUNT(*) FROM articles GROUP BY feedID '
            'ORDER BY 2 DESC')
        for fid, n in cur:
            print(f'  {n:>5}  {fid}')
        return

    run_scan(limit=args.limit, dry_run=args.dry_run, backend=args.backend,
             mark_read=mark_set)


if __name__ == '__main__':
    main()
