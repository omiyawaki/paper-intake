"""Custom RSS poller — alternative to the NNW-driven path.

Polls journal feeds directly with conditional-GET (If-Modified-Since /
If-None-Match), per-feed learned cadence, and natural sleep tolerance.

Usage:
    custom_poller.py --tick               # poll feeds whose next_poll_at is past
    custom_poller.py --bootstrap          # seed feeds.json from NNW DB
    custom_poller.py --status             # show per-feed schedule + last poll
    custom_poller.py --learn-cadence      # rebuild per-feed cadence from history

Sleep tolerance: launchd fires the tick on a frequent schedule (default 5
min). On wake from sleep, launchd coalesces missed firings into a single
fire. The tick polls every feed whose `next_poll_at` is in the past, so a
laptop that slept past several scheduled times catches up on the first wake-
tick — no special-case logic needed.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from cadence import (
    cadence_from_nnw_db, cadence_from_timestamps, humanize,
    DEFAULT_MIN, DEFAULT_MAX, DEFAULT_FALLBACK,
)
from relevance_filter import PaperMeta, Verdict, classify_paper
from resolver import normalize_identifier, crossref_metadata
import digest_state
import pdf_backlog
from nnw_reader import (
    route_save, route_maybe, route_skip, NNW_DB, _journal_from_feed,
)

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
FEEDS_PATH = os.path.join(TOOL_DIR, 'feeds.json')
STATE_PATH = os.path.join(TOOL_DIR, 'feed_state.json')
LOG_PATH = os.path.join(TOOL_DIR, 'custom_poller.log')

USER_AGENT = ('paper-intake/0.1 (academic feed reader; '
              'mailto:omiyawaki@icloud.com)')
SEEN_CAP = 500     # max entry IDs retained per feed
HISTORY_CAP = 500  # max publication timestamps retained per feed
ERROR_BACKOFF_BASE = 2.0


# ---------- log ----------

def _log(msg: str):
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    line = f'[{ts}] {msg}\n'
    sys.stderr.write(line)
    with open(LOG_PATH, 'a') as f:
        f.write(line)


# ---------- feeds + state ----------

def load_feeds() -> list[dict]:
    if not os.path.exists(FEEDS_PATH):
        raise FileNotFoundError(
            f'{FEEDS_PATH} missing. Run with --bootstrap to seed from NNW.')
    with open(FEEDS_PATH) as f:
        return json.load(f)['feeds']


def load_state() -> dict:
    if not os.path.exists(STATE_PATH):
        return {}
    with open(STATE_PATH) as f:
        return json.load(f)


def save_state(state: dict):
    tmp = STATE_PATH + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, STATE_PATH)


# ---------- bootstrap from NNW ----------

def bootstrap_from_nnw():
    """Seed feeds.json from feeds present in NNW's iCloud DB."""
    import sqlite3
    conn = sqlite3.connect(f'file:{NNW_DB}?mode=ro&immutable=1', uri=True)
    rows = conn.execute(
        'SELECT DISTINCT feedID FROM articles ORDER BY feedID').fetchall()
    conn.close()
    feeds = []
    for (url,) in rows:
        feeds.append({
            'url': url,
            'journal': _journal_from_feed(url) or '',
            # Bounds (override per feed if you have specific knowledge)
            'min_poll_interval_s': DEFAULT_MIN,
            'max_poll_interval_s': DEFAULT_MAX,
        })
    payload = {
        'description': ('List of journal RSS/Atom feeds the custom poller '
                        'monitors. Edit freely; one entry per feed.'),
        'feeds': feeds,
    }
    with open(FEEDS_PATH, 'w') as f:
        json.dump(payload, f, indent=2)
    print(f'Wrote {FEEDS_PATH} with {len(feeds)} feeds (seeded from NNW).')


def learn_cadence_for(feed: dict, fs: dict) -> float:
    """Choose cadence for next poll. Prefer our own observation history;
    fall back to NNW's snapshot for cold start."""
    min_s = feed.get('min_poll_interval_s', DEFAULT_MIN)
    max_s = feed.get('max_poll_interval_s', DEFAULT_MAX)
    history = fs.get('publication_timestamps') or []
    if len(history) >= 4:
        return cadence_from_timestamps(
            history, min_s=min_s, max_s=max_s, fallback_s=DEFAULT_FALLBACK)
    return cadence_from_nnw_db(
        feed['url'], NNW_DB, min_s=min_s, max_s=max_s,
        fallback_s=DEFAULT_FALLBACK)


# ---------- HTTP poll ----------

def _conditional_get(url: str, fs: dict, timeout: float = 30.0):
    headers = {'User-Agent': USER_AGENT, 'Accept': 'application/rss+xml, '
               'application/atom+xml, application/xml, text/xml, */*'}
    if fs.get('etag'):
        headers['If-None-Match'] = fs['etag']
    if fs.get('last_modified'):
        headers['If-Modified-Since'] = fs['last_modified']
    req = urllib.request.Request(url, headers=headers)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        return e.code, b'', dict(getattr(e, 'headers', {}) or {})
    body = resp.read()
    return resp.status, body, dict(resp.headers)


# ---------- entry → PaperMeta ----------

_DOI_RE = re.compile(r'(?:dx\.)?doi\.org/(10\.\d{4,9}/[^\s"<>]+)')
_BARE_DOI_RE = re.compile(r'\b(10\.\d{4,9}/[^\s"<>]+)')


def extract_doi_from_entry(entry) -> Optional[str]:
    candidates: list[str] = []
    for k in ('link', 'id'):
        v = entry.get(k)
        if v:
            candidates.append(v)
    for k in ('summary', 'description'):
        v = entry.get(k)
        if v:
            candidates.append(v)
    for c in entry.get('content', []) or []:
        if isinstance(c, dict) and c.get('value'):
            candidates.append(c['value'])
    for src in candidates:
        if not src:
            continue
        if src.startswith('http'):
            d = normalize_identifier(src)
            if d:
                return d
        m = _DOI_RE.search(src)
        if m:
            return m.group(1).rstrip('.,;)>')
        m = _BARE_DOI_RE.search(src)
        if m:
            return m.group(1).rstrip('.,;)>')
    return None


def entry_to_paper_meta(entry, feed_meta: dict,
                        enrich: bool = True) -> tuple[PaperMeta, Optional[str]]:
    title = entry.get('title') or ''
    authors_list = []
    for a in entry.get('authors', []) or []:
        n = a.get('name') if isinstance(a, dict) else str(a)
        if n:
            authors_list.append(n)
    authors = ', '.join(authors_list)
    # Abstract: try summary then content
    abstract = entry.get('summary') or ''
    if not abstract:
        for c in entry.get('content', []) or []:
            if isinstance(c, dict) and c.get('value'):
                abstract = c['value']
                break
    # Strip HTML
    abstract = re.sub(r'<[^>]+>', ' ', abstract)
    abstract = re.sub(r'\s+', ' ', abstract).strip()

    doi = extract_doi_from_entry(entry)
    journal = feed_meta.get('journal') or _journal_from_feed(feed_meta['url'])

    if enrich and doi and (not abstract or not authors or not journal):
        cr = crossref_metadata(doi)
        if cr:
            if not abstract:
                abstract = cr.get('abstract', '')
            if not authors:
                authors = cr.get('authors', '').replace('\n', ', ')
            if not journal:
                journal = cr.get('journal', '')

    return PaperMeta(title=title, authors=authors, journal=journal,
                     abstract=abstract, doi=doi or ''), doi


def _entry_pub_ts(entry) -> Optional[float]:
    for k in ('published_parsed', 'updated_parsed', 'created_parsed'):
        ts = entry.get(k)
        if ts:
            try:
                return time.mktime(ts)
            except Exception:
                continue
    return None


# ---------- routing (reuses nnw_reader's helpers) ----------

def _digest_rss(meta: PaperMeta, doi: str, status: str, art_url: str,
                verdict: Optional[Verdict] = None, detail: str = '') -> None:
    """Append one RSS-side digest event. Never raises — digest is best-effort."""
    try:
        d = detail
        if not d and verdict is not None:
            d = f'{verdict.decision} ({verdict.confidence}): {verdict.reason or ""}'
        digest_state.append(
            kind='rss',
            status=status,
            title=getattr(meta, 'title', '') or '',
            doi=doi or '',
            method='rss',
            detail=d[:240],
            publisher_url=art_url or '',
        )
    except Exception as e:
        _log(f'WARN: digest_state.append failed: {e}')


def _route(meta: PaperMeta, doi: str, verdict: Verdict, art_url: str,
           dry_run: bool) -> str:
    if dry_run:
        _log(f'[DRY RUN] {verdict.decision.upper()} ({verdict.confidence}) '
             f'{doi} — {meta.title[:60]}')
        return verdict.decision
    if verdict.decision == 'save':
        ok = route_save(meta, doi, verdict)
        _digest_rss(meta, doi, 'added' if ok else 'save_failed', art_url, verdict)
        if ok:
            # route_save shells out to `worker.py --add`, which runs its
            # own PDF-fetch. Rather than parse subprocess output, just
            # ask glean after the fact: if no attachment for this DOI,
            # queue into the backlog. Look up the citekey too so the
            # per-entry drop-zone on the backlog page can force-attach
            # via sidecar (without it the entry has no data-citekey).
            try:
                have_pdf = doi.lower() in pdf_backlog._attachment_dois()
                if not have_pdf:
                    ck = pdf_backlog.citekey_for_doi(doi)
                    pdf_backlog.add(doi, title=meta.title or '', citekey=ck)
            except Exception as e:
                _log(f'WARN: pdf_backlog.add (rss) failed: {e}')
        return 'save' if ok else 'save_failed'
    if verdict.decision == 'maybe':
        # route_maybe wants a NNWArticle-shaped object — we synthesize a
        # minimal one with just the fields the function reads.
        class _Stub: pass
        stub = _Stub()
        stub.url = art_url
        stub.external_url = art_url
        route_maybe(stub, meta, verdict)
        _digest_rss(meta, doi, 'maybe', art_url, verdict)
        return 'maybe'
    route_skip(meta, verdict)
    _digest_rss(meta, doi, 'skip', art_url, verdict)
    return 'skip'


# ---------- main tick ----------

def poll_one_feed(feed: dict, state: dict, dry_run: bool,
                  backend: str = 'consensus') -> dict:
    import feedparser
    url = feed['url']
    fs = state.setdefault(url, {})
    now = time.time()
    if fs.get('next_poll_at', 0) > now and not dry_run:
        return {'status': 'not_due',
                'wait': int(fs['next_poll_at'] - now)}

    status, body, headers = _conditional_get(url, fs)
    counts = {'304': 0, 'new': 0, 'save': 0, 'maybe': 0, 'skip': 0,
              'no_doi': 0, 'duplicate': 0, 'error': 0}

    if status == 304:
        counts['304'] += 1
        cadence = learn_cadence_for(feed, fs)
        fs.update({'last_polled_at': now,
                   'next_poll_at': now + cadence,
                   'cadence_s': cadence,
                   'consecutive_errors': 0})
        _log(f'304 {url} (next in {humanize(cadence)})')
        return {'status': '304', 'cadence': cadence, **counts}

    if status >= 400 or not body:
        fs['consecutive_errors'] = fs.get('consecutive_errors', 0) + 1
        cadence = learn_cadence_for(feed, fs)
        backoff = min(DEFAULT_MAX,
                      cadence * (ERROR_BACKOFF_BASE ** fs['consecutive_errors']))
        fs.update({'last_polled_at': now,
                   'next_poll_at': now + backoff,
                   'last_error_status': status})
        _log(f'HTTP {status} {url} (retry in {humanize(backoff)}, '
             f'errors={fs["consecutive_errors"]})')
        counts['error'] = 1
        return {'status': f'http_{status}', **counts}

    parsed = feedparser.parse(body)
    seen_set = set(fs.get('seen_entry_ids', []))
    seen_list = list(fs.get('seen_entry_ids', []))
    history = list(fs.get('publication_timestamps', []))

    for entry in parsed.entries:
        eid = entry.get('id') or entry.get('link') or ''
        if not eid or eid in seen_set:
            continue
        seen_set.add(eid)
        seen_list.append(eid)
        counts['new'] += 1
        ts = _entry_pub_ts(entry)
        if ts:
            history.append(ts)
        meta, doi = entry_to_paper_meta(entry, feed)
        if not doi:
            counts['no_doi'] += 1
            title = entry.get('title') or ''
            entry_url = entry.get('link') or url
            _log(f'NO_DOI {url} entry: {title[:80]}')
            try:
                digest_state.append(kind='rss', status='no_doi',
                                    title=title, method='rss',
                                    publisher_url=entry_url)
            except Exception as e:
                _log(f'WARN: digest_state.append failed: {e}')
            continue
        try:
            verdict = classify_paper(meta, backend=backend)
        except Exception as e:
            counts['error'] += 1
            _log(f'FILTER_FAIL {doi}: {e}')
            _digest_rss(meta, doi, 'filter_failed',
                        entry.get('link') or url, detail=str(e))
            continue
        outcome = _route(meta, doi, verdict, entry.get('link') or url, dry_run)
        if outcome.startswith('save'):
            counts['save'] += 1
        elif outcome == 'maybe':
            counts['maybe'] += 1
        else:
            counts['skip'] += 1

    # Update state
    fs['seen_entry_ids'] = seen_list[-SEEN_CAP:]
    fs['publication_timestamps'] = history[-HISTORY_CAP:]
    fs['etag'] = headers.get('ETag') or fs.get('etag')
    fs['last_modified'] = headers.get('Last-Modified') or fs.get('last_modified')
    cadence = learn_cadence_for(feed, fs)
    fs.update({
        'last_polled_at': now,
        'last_succeeded_at': now,
        'next_poll_at': now + cadence,
        'cadence_s': cadence,
        'consecutive_errors': 0,
    })
    _log(f'POLLED {url}: {counts["new"]} new, {counts["save"]} save, '
         f'{counts["maybe"]} maybe, {counts["skip"]} skip, '
         f'next in {humanize(cadence)}')
    return {'status': 'ok', 'cadence': cadence, **counts}


LOCK_PATH = os.path.join(TOOL_DIR, '.custom_poller.lock')


def _acquire_lock():
    """Single-instance lock so overlapping launchd firings don't pile up.
    Returns the open lock-file (keep it around to hold the lock)."""
    import fcntl
    f = open(LOCK_PATH, 'w')
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    f.write(str(os.getpid()))
    f.flush()
    return f


def _scan_scholar_alerts_imap(dry_run: bool):
    """Run the Scholar-alert IMAP scan as part of the tick."""
    try:
        # worker.run_scan() is the canonical implementation.
        from worker import run_scan as _scholar_scan
    except Exception as e:
        _log(f'WARN: cannot import worker.run_scan: {e}')
        return
    try:
        _scholar_scan(dry_run=dry_run)
    except Exception as e:
        _log(f'WARN: Scholar IMAP scan raised: {e}')


def run_tick(dry_run: bool, force: bool = False, backend: str = 'consensus',
             max_feeds: Optional[int] = None,
             scan_mail: bool = True):
    lock = _acquire_lock() if not dry_run else True
    if not lock:
        _log('TICK: another tick is already running; exiting')
        return
    try:
        feeds = load_feeds()
        state = load_state()
        now = time.time()
        due = []
        for f in feeds:
            fs = state.get(f['url'], {})
            if force or fs.get('next_poll_at', 0) <= now:
                due.append(f)
        # Sort due feeds by how overdue they are, so the most-stale go first.
        due.sort(key=lambda f: state.get(f['url'], {}).get('next_poll_at', 0))
        if max_feeds and len(due) > max_feeds:
            _log(f'TICK: {len(due)} due, capping at {max_feeds} this tick')
            due = due[:max_feeds]
        else:
            _log(f'TICK: {len(due)}/{len(feeds)} feeds due')
        grand = {'304': 0, 'new': 0, 'save': 0, 'maybe': 0, 'skip': 0,
                 'no_doi': 0, 'duplicate': 0, 'error': 0}
        for f in due:
            try:
                res = poll_one_feed(f, state, dry_run=dry_run, backend=backend)
            except Exception as e:
                _log(f'EXCEPTION on {f["url"]}: {e}')
                continue
            for k in grand:
                if k in res:
                    grand[k] += res[k]
            if not dry_run:
                save_state(state)
        _log(f'TICK COMPLETE (RSS): {grand}')

        # Same-tick: scan the iCloud INBOX via IMAP for Scholar alerts.
        # Symmetric with RSS — both intake sources run on every tick.
        if scan_mail:
            _scan_scholar_alerts_imap(dry_run=dry_run)

        print(f'\nTotals: {grand}')
    finally:
        if not dry_run and lock and lock is not True:
            try:
                lock.close()
                os.unlink(LOCK_PATH)
            except Exception:
                pass


def show_status():
    feeds = load_feeds()
    state = load_state()
    now = time.time()
    rows = []
    for f in feeds:
        fs = state.get(f['url'], {})
        next_at = fs.get('next_poll_at', 0)
        last_at = fs.get('last_polled_at', 0)
        cad = fs.get('cadence_s', 0)
        rows.append((next_at - now, f['url'], cad, last_at,
                     fs.get('consecutive_errors', 0)))
    rows.sort()
    for due_in, url, cad, last, errs in rows:
        due_str = (f'in {humanize(due_in)}' if due_in > 0
                   else f'{humanize(-due_in)} OVERDUE')
        last_str = (datetime.fromtimestamp(last).strftime('%m-%d %H:%M')
                    if last else 'never')
        print(f'  cadence={humanize(cad):>5}  next: {due_str:>14}  '
              f'last: {last_str}  err={errs}  {url[:60]}')


def cmd_learn_cadence(args):
    """Recompute cadence for every feed from observation history."""
    feeds = load_feeds()
    state = load_state()
    for f in feeds:
        fs = state.setdefault(f['url'], {})
        cad = learn_cadence_for(f, fs)
        fs['cadence_s'] = cad
        print(f'  {humanize(cad):>5}  {f["url"]}')
    save_state(state)
    print(f'Updated cadence for {len(feeds)} feeds.')


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--tick', action='store_true',
                   help='poll any feed whose next_poll_at is past')
    g.add_argument('--bootstrap', action='store_true',
                   help='seed feeds.json from NNW DB')
    g.add_argument('--status', action='store_true',
                   help='show per-feed schedule')
    g.add_argument('--learn-cadence', action='store_true',
                   help='recompute cadence for every feed')
    ap.add_argument('--force', action='store_true',
                    help='ignore next_poll_at; poll all feeds now')
    ap.add_argument('--dry-run', action='store_true',
                    help='do not write state, do not invoke worker')
    ap.add_argument('--backend', default='consensus')
    ap.add_argument('--max-feeds', type=int, default=2,
                    help='cap on feeds processed per tick (default 2). '
                         'Higher values drain the initial backlog faster '
                         'but extend tick duration. Lower values keep '
                         'individual ticks short.')
    ap.add_argument('--no-mail', action='store_true',
                    help='skip the Scholar-alert IMAP scan this tick '
                         '(useful when only debugging RSS).')
    args = ap.parse_args()

    if args.bootstrap:
        bootstrap_from_nnw()
    elif args.status:
        show_status()
    elif args.learn_cadence:
        cmd_learn_cadence(args)
    elif args.tick:
        run_tick(dry_run=args.dry_run, force=args.force,
                 backend=args.backend, max_feeds=args.max_feeds,
                 scan_mail=not args.no_mail)


if __name__ == '__main__':
    main()
