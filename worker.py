"""Scholar alert worker.

Modes:
    worker.py --eml <path>            # process a single .eml fixture (no Mail interaction)
    worker.py --scan                  # scan iCloud INBOX for all Scholar alerts, process each
    worker.py --dry-run               # do not modify Bookends or delete email; log only

Per email: parse -> classify -> resolve DOI -> dedup -> Bookends check -> add
-> strip abstract + bogus pages. Delete the email only if every paper was
handled cleanly (added / already present / skipped as preprint or abstract).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from resolver import (
    Paper, parse_alert, classify, resolve_doi, log_unknown_publisher,
    is_preprint_doi, crossref_metadata, normalize_identifier,
)
from pdf_fetch import PdfFetcher, fetch_pdf, BOOKENDS_ATTACHMENTS_DIR
from supersession import (
    evaluate_pair, last_names, SupersessionVerdict,
)
import inventory as _inventory

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(TOOL_DIR, 'worker.log')
FAILURES_PATH = os.path.join(TOOL_DIR, 'failures.log')

# ---------- logging ----------

def log(msg: str, path: str = LOG_PATH):
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    line = f'[{ts}] {msg}\n'
    sys.stderr.write(line)
    with open(path, 'a') as f:
        f.write(line)


# ---------- AppleScript helpers (Bookends only — Mail intake is via IMAP) ----

def _osa(script: str) -> str:
    r = subprocess.run(['osascript', '-e', script],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f'osascript failed: {r.stderr.strip()}\n{script}')
    return r.stdout.rstrip('\n')


# ---------- Bookends helpers ----------

def _escape_re_for_applescript(s: str) -> str:
    """Escape regex metachars, then double backslashes for AppleScript string literal."""
    escaped = re.sub(r'([.^$+?|(){}\[\]\\])', r'\\\1', s)
    return escaped.replace('\\', '\\\\')


def bookends_get_doi(pub_id: str) -> str:
    script = f'''
    tell application "Bookends"
        tell front library window
            set p to (first publication item whose id is {pub_id})
            return doi of p
        end tell
    end tell
    '''
    return _osa(script).strip()


def bookends_find_by_title_and_doi(title: str, doi: str) -> Optional[str]:
    """Return pub id of the publication matching title prefix AND exact DOI.

    Bookends' SQL `doi REGEX` doesn't work reliably, but `title REGEX` does.
    So we search by a distinctive title prefix, then iterate matches and
    compare DOI properties exactly.
    """
    # Build a title prefix safe for regex: take leading alphanumeric words.
    words = re.findall(r'[A-Za-z0-9]+', title)
    if not words:
        return None
    prefix_words = words[:6]  # 6 leading words is plenty distinctive
    # Use non-word-char separator to handle hyphens, punctuation, whitespace
    # alike (e.g. "Time-Dependent", "well-mixed", "co-author").
    pattern = r'[^A-Za-z0-9]+'.join(prefix_words)
    # Escape AppleScript string
    pat_esc = pattern.replace('\\', '\\\\').replace('"', '\\"').replace("'", "\\'")
    script = f'''
    tell application "Bookends"
        tell front library window
            set out to ""
            try
                set pubs to sql search "title REGEX '(?i){pat_esc}'"
                repeat with p in pubs
                    set out to out & ((id of p) as string) & "|" & (doi of p) & linefeed
                end repeat
            end try
            return out
        end tell
    end tell
    '''
    out = _osa(script)
    target = doi.lower()
    for line in out.splitlines():
        if '|' not in line:
            continue
        pid, d = line.split('|', 1)
        if d.strip().lower() == target:
            return pid.strip()
    return None


def bookends_find_by_title_only(title: str) -> list[str]:
    """Return all pub ids whose title matches the prefix of `title`.
    Used as a fallback when find-by-title-AND-doi misses because Bookends
    didn't populate the doi field on add (notably arxiv imports, which
    end up with the URL field set and the doi field blank)."""
    words = re.findall(r'[A-Za-z0-9]+', title)
    if not words:
        return []
    pattern = r'[^A-Za-z0-9]+'.join(words[:6])
    pat_esc = pattern.replace('\\', '\\\\').replace('"', '\\"').replace("'", "\\'")
    script = f'''
    tell application "Bookends"
        tell front library window
            set out to ""
            try
                set pubs to sql search "title REGEX '(?i){pat_esc}'"
                repeat with p in pubs
                    set out to out & ((id of p) as string) & linefeed
                end repeat
            end try
            return out
        end tell
    end tell
    '''
    return [line.strip() for line in _osa(script).splitlines() if line.strip()]


def bookends_set_doi(pub_id: str, doi: str):
    esc = doi.replace('\\', '\\\\').replace('"', '\\"')
    script = f'''
    tell application "Bookends"
        tell front library window
            set p to (first publication item whose id is {pub_id})
            set doi of p to "{esc}"
        end tell
    end tell
    '''
    _osa(script)


def bookends_get_url(pub_id: str) -> str:
    script = (f'tell application "Bookends" to tell front library window '
              f'to URL of (first publication item whose id is {pub_id})')
    return _osa(script).strip()


def bookends_quick_add(doi: str, title: str) -> tuple[Optional[str], bool]:
    """Add by DOI. Return (pub_id, was_newly_added).

    Bookends' quick add behavior is unreliable in two ways:
      - For duplicates it sometimes returns empty, sometimes returns a
        reference to an unrelated publication. Workaround: do our own
        find-by-title-and-doi before and after the call.
      - For arxiv adds (where we pass `arXiv:<id>`), Bookends populates
        the `url` field with the arxiv URL but leaves the `doi` field
        empty. Workaround: after add, find the new entry by title only,
        match by arxiv-id-in-url, and set the doi field ourselves.
    """
    pre_id = bookends_find_by_title_and_doi(title, doi)
    if pre_id is not None:
        return pre_id, False

    # arXiv DOIs go through Bookends' arxiv path, which is more reliable
    # than waiting for CrossRef to ingest a brand-new paper.
    arxiv_match = re.match(r'10\.48550/arXiv\.(.+)$', doi, re.IGNORECASE)
    add_token = f'arXiv:{arxiv_match.group(1)}' if arxiv_match else doi
    script = f'tell application "Bookends" to quick add {{"{add_token}"}}'
    try:
        _osa(script)
    except RuntimeError:
        # AppleEvent timeout (-1712): Bookends may have created the entry
        # before the timeout. Check before propagating the error — otherwise
        # the caller retries quick_add next tick, creating duplicates.
        post_id = bookends_find_by_title_and_doi(title, doi)
        if post_id is not None:
            return post_id, True
        raise

    # Standard post-add lookup
    post_id = bookends_find_by_title_and_doi(title, doi)
    if post_id is not None:
        return post_id, True

    # arxiv fallback: Bookends often leaves doi empty. Find by title alone,
    # match the new entry by arxiv id in the URL field, then set doi.
    if arxiv_match:
        arxiv_id = arxiv_match.group(1)
        for cid in bookends_find_by_title_only(title):
            try:
                url = bookends_get_url(cid)
            except Exception:
                continue
            if arxiv_id in url:
                # Only set the doi if it's currently empty (don't overwrite
                # a different doi the entry might already carry).
                try:
                    existing = bookends_get_doi(cid)
                except Exception:
                    existing = ''
                if not existing:
                    bookends_set_doi(cid, doi)
                return cid, True

    return None, False


def bookends_get_pages(pub_id: str) -> str:
    script = f'''
    tell application "Bookends"
        tell front library window
            set p to (first publication item whose id is {pub_id})
            return pages of p
        end tell
    end tell
    '''
    return _osa(script)


def bookends_set_attachment(pub_id: str, filename: str):
    # filename is the basename inside the Bookends attachments folder.
    # AppleScript string literal: escape quotes and backslashes.
    esc = filename.replace('\\', '\\\\').replace('"', '\\"')
    script = f'''
    tell application "Bookends"
        tell front library window
            set p to (first publication item whose id is {pub_id})
            set attachments of p to "{esc}"
        end tell
    end tell
    '''
    _osa(script)


def bookends_get_title(pub_id: str) -> str:
    script = f'''
    tell application "Bookends"
        tell front library window
            set p to (first publication item whose id is {pub_id})
            return title of p
        end tell
    end tell
    '''
    return _osa(script)


def bookends_clear_fields(pub_id: str, clear_abstract: bool, clear_pages: bool):
    stmts = []
    if clear_abstract:
        stmts.append('set abstract of p to ""')
    if clear_pages:
        stmts.append('set pages of p to ""')
    if not stmts:
        return
    body = '\n            '.join(stmts)
    script = f'''
    tell application "Bookends"
        tell front library window
            set p to (first publication item whose id is {pub_id})
            {body}
        end tell
    end tell
    '''
    _osa(script)


def bookends_get_minimal_bulk(pub_ids: list[str]) -> list[dict]:
    """Read (id, title, authors, doi, attachments) for many publications in
    ONE osascript call. ~150x faster than calling bookends_get_full_metadata
    in a loop because each osascript invocation has ~0.5s of fixed overhead.
    """
    if not pub_ids:
        return []
    ids_list = ', '.join(pub_ids)
    script = f'''
    tell application "Bookends"
        tell front library window
            set out to ""
            repeat with pid in {{{ids_list}}}
                try
                    set p to (first publication item whose id is pid)
                    set out to out & (id of p as string) & "<<F>>" & ¬
                                     (title of p) & "<<F>>" & ¬
                                     (authors of p) & "<<F>>" & ¬
                                     (doi of p) & "<<F>>" & ¬
                                     (attachments of p) & "<<R>>"
                end try
            end repeat
            return out
        end tell
    end tell
    '''
    raw = _osa(script)
    rows = []
    for record in raw.split('<<R>>'):
        if not record.strip():
            continue
        parts = record.split('<<F>>')
        while len(parts) < 5:
            parts.append('')
        rows.append({
            'id': parts[0].strip(),
            'title': parts[1],
            'authors': parts[2],
            'doi': parts[3],
            'attachments': parts[4],
        })
    return rows


def bookends_get_full_metadata(pub_id: str) -> dict:
    """Read every field needed for an in-place merge."""
    script = f'''
    tell application "Bookends"
        tell front library window
            set p to (first publication item whose id is {pub_id})
            return (title of p) & "<<|>>" & ¬
                   (authors of p) & "<<|>>" & ¬
                   (journal of p) & "<<|>>" & ¬
                   (volume of p) & "<<|>>" & ¬
                   (pages of p) & "<<|>>" & ¬
                   (publication date string of p) & "<<|>>" & ¬
                   (doi of p) & "<<|>>" & ¬
                   (URL of p) & "<<|>>" & ¬
                   (attachments of p)
        end tell
    end tell
    '''
    out = _osa(script)
    parts = out.split('<<|>>')
    while len(parts) < 9:
        parts.append('')
    return {
        'title': parts[0], 'authors': parts[1], 'journal': parts[2],
        'volume': parts[3], 'pages': parts[4], 'date': parts[5],
        'doi': parts[6], 'url': parts[7], 'attachments': parts[8],
    }


BIBMATCH_INDEX_PATH = '/Users/miyawaki/Documents/Work/reviews/tools/library_index.json'

_BIBMATCH_INDEX_CACHE: Optional[list[dict]] = None


def _load_bibmatch_index() -> Optional[list[dict]]:
    """Load the bibmatch library index (cached). Returns None if unavailable.

    The index is a JSON snapshot of every Bookends publication's id, authors,
    title, doi, and attachment. Iterating it in Python (microseconds) is
    drastically faster than reading the same fields via AppleScript (~0.5s
    per record). The trade-off: the index can be stale, missing very recent
    Bookends additions. For supersession this is acceptable because we're
    looking for an OLDER version of the just-added paper.
    """
    global _BIBMATCH_INDEX_CACHE
    if _BIBMATCH_INDEX_CACHE is not None:
        return _BIBMATCH_INDEX_CACHE
    try:
        with open(BIBMATCH_INDEX_PATH) as f:
            data = json.load(f)
        _BIBMATCH_INDEX_CACHE = data.get('entries', [])
        # Warn if the index is stale (>30 days) — supersession may miss
        # recently-added preprints. User can rebuild via:
        #   python3 /Users/miyawaki/Documents/Work/reviews/tools/bibmatch.py index
        from datetime import datetime as _dt
        updated = data.get('updated')
        if updated:
            try:
                age_days = (_dt.utcnow() - _dt.fromisoformat(updated)).days
                if age_days > 30:
                    log(f'WARN: bibmatch index is {age_days} days old. '
                        f'Supersession may miss recent additions. Rebuild: '
                        f'python3 /Users/miyawaki/Documents/Work/reviews/'
                        f'tools/bibmatch.py index')
            except Exception:
                pass
    except Exception:
        _BIBMATCH_INDEX_CACHE = []
    return _BIBMATCH_INDEX_CACHE


def bookends_search_by_authors(surnames: set[str], exclude_id: str) -> list[str]:
    """Return Bookends pub ids whose authors field matches ANY of the surnames.

    Used to find candidates for supersession matching. Excludes the just-added
    entry itself.
    """
    if not surnames:
        return []
    # Build regex alternation, escape each name (all alphabetic so no escaping
    # needed beyond word boundaries).
    pattern = '|'.join(sorted(surnames))
    script = f'''
    tell application "Bookends"
        tell front library window
            set out to ""
            try
                set pubs to sql search "authors REGEX '(?i)\\\\b({pattern})\\\\b'"
                repeat with p in pubs
                    set out to out & ((id of p) as string) & linefeed
                end repeat
            end try
            return out
        end tell
    end tell
    '''
    ids = []
    for line in _osa(script).splitlines():
        line = line.strip()
        if line and line != exclude_id:
            ids.append(line)
    return ids


def bookends_overwrite_metadata(pub_id: str, src: dict, new_attachment: Optional[str]):
    """Rewrite an existing publication's fields with metadata from `src`.

    Used when a newly-added entry supersedes an existing preprint: we keep the
    existing entry's id (preserving any user-attached citekey, notes, group
    memberships) but rewrite its bibliographic fields with the journal version.

    Uses `set properties of p to {...}` record syntax — needed because some
    Bookends property names (e.g. `volume`) collide with reserved AppleScript
    keywords when used in `set X of p to ...` form.
    """
    def lit(s: str) -> str:
        """AppleScript expression evaluating to s. Multi-line values are
        emitted as `"line1" & linefeed & "line2" ...` because AppleScript
        string literals can't span lines."""
        if not s:
            return '""'
        s = s.replace('\r', '')
        parts = s.split('\n')
        escaped = ['"' + p.replace('\\', '\\\\').replace('"', '\\"') + '"'
                   for p in parts]
        return ' & linefeed & '.join(escaped)

    fields = [
        ('title',                   lit(src['title'])),
        ('authors',                 lit(src['authors'])),
        ('journal',                 lit(src['journal'])),
        ('volume',                  lit(src['volume'])),
        ('pages',                   lit(src['pages'])),
        ('publication date string', lit(src['date'])),
        ('doi',                     lit(src['doi'])),
        ('URL',                     lit(src['url'])),
    ]
    if new_attachment is not None:
        fields.append(('attachments', lit(new_attachment)))
    record = ', '.join(f'{k}:{v}' for k, v in fields)
    script = f'''
    tell application "Bookends"
        tell front library window
            set p to (first publication item whose id is {pub_id})
            set properties of p to {{{record}}}
        end tell
    end tell
    '''
    _osa(script)


def bookends_delete(pub_id: str):
    script = (
        f'tell application "Bookends" to tell front library window '
        f'to delete (first publication item whose id is {pub_id})'
    )
    _osa(script)


def is_bogus_pages(pages: str) -> bool:
    """Return True if `pages` should be stripped.

    Stripped:
      - purely numeric and ≤ 3 digits ('0', '1', '99')
      - arxiv-id-shaped (YYMM.NNNNN, optional vN suffix). Bookends'
        arxiv-API import path stuffs the arxiv ID into the pages field;
        pages don't apply to preprints.

    Preserved (treated as legitimate identifiers):
      - hyphenated ranges ('123-145')
      - 4+ digit numeric IDs (e.g. Nature Comms numeric article IDs)
      - alphanumeric article IDs ('e2024GL104000')
    """
    s = pages.strip()
    if re.fullmatch(r'\d{1,3}', s):
        return True
    if re.fullmatch(r'\d{4}\.\d{4,5}(v\d+)?', s):  # arxiv id
        return True
    return False


# ---------- per-email processing ----------

@dataclass
class PaperOutcome:
    paper: Paper
    status: str  # 'added' | 'duplicate' | 'skipped_preprint' | 'skipped_abstract' | 'skipped_nonpub'
                 # | 'failed_unknown_publisher' | 'failed_verify' | 'failed_error'
    doi: Optional[str] = None
    method: str = ''
    detail: str = ''
    pdf_filename: Optional[str] = None  # attached filename if PDF fetch succeeded
    pdf_tried: list = field(default_factory=list)  # candidate labels tried
    supersession: Optional[str] = None  # human-readable supersession outcome


@dataclass
class EmailOutcome:
    message_id: Optional[str]
    eml_path: Optional[str]
    subject: str
    paper_outcomes: list[PaperOutcome] = field(default_factory=list)

    @property
    def all_clean(self) -> bool:
        clean = {'added', 'duplicate', 'skipped_preprint',
                 'skipped_abstract', 'skipped_nonpub'}
        return bool(self.paper_outcomes) and all(
            o.status in clean for o in self.paper_outcomes
        )


def process_eml(eml_path: str, already_added_dois: set[str],
                dry_run: bool = False,
                fetcher: Optional[PdfFetcher] = None) -> EmailOutcome:
    papers = parse_alert(eml_path)
    subject = papers[0].alert_author if papers else ''
    outcome = EmailOutcome(message_id=None, eml_path=eml_path, subject=subject)

    for paper in papers:
        po = _process_paper(paper, already_added_dois, dry_run, fetcher)
        outcome.paper_outcomes.append(po)
    return outcome


def _heal_existing_entry(pub_id: str, doi: str, paper: Paper,
                         fetcher: Optional[PdfFetcher], dry_run: bool,
                        ) -> tuple[Optional[str], list]:
    """Apply our cleanup standards to an existing (duplicate) Bookends entry.

    Specifically:
      - Clear abstract if non-empty
      - Strip bogus pages (single-int) if applicable
      - Backfill PDF if attachment is empty

    Always live-checks the entry against Bookends — never trusts a stale
    bibmatch index. Returns (pdf_filename_if_attached, pdf_candidates_tried)
    so the caller can surface the backfill in the per-paper outcome.

    Why this exists: standards (no abstract, no bogus pages, PDF attached)
    are applied at first-add only. Without this self-heal step, any entry
    that pre-dates our standards — older library entries, manual adds,
    transient failures, arxiv quick_add quirks — never gets cleaned up.
    Running it on every duplicate re-encounter trickles fixes in as
    Scholar alerts re-surface old entries.
    """
    if dry_run:
        return None, []
    # Live state — bibmatch index can be stale.
    try:
        att = _osa(
            f'tell application "Bookends" to tell front library window '
            f'to attachments of (first publication item whose id is {pub_id})'
        ).strip()
        abs_text = _osa(
            f'tell application "Bookends" to tell front library window '
            f'to abstract of (first publication item whose id is {pub_id})'
        )
        pages = bookends_get_pages(pub_id)
    except Exception as e:
        log(f'WARN: heal live-check failed for {pub_id}: {e}')
        return None, []

    # Field cleanup (abstract + pages) — same rule as first-add path.
    clear_pages = is_bogus_pages(pages)
    if abs_text or clear_pages:
        try:
            bookends_clear_fields(pub_id,
                                  clear_abstract=bool(abs_text),
                                  clear_pages=clear_pages)
            actions = []
            if abs_text:
                actions.append('abstract')
            if clear_pages:
                actions.append(f'pages="{pages}"')
            log(f'HEALED fields for {doi} (id={pub_id}): cleared {", ".join(actions)}')
        except Exception as e:
            log(f'WARN: heal field-clear failed for {doi}: {e}')

    # PDF backfill if missing
    if att:
        return None, []
    title = ''
    try:
        title = bookends_get_title(pub_id) or paper.title
    except Exception:
        title = paper.title
    try:
        pf = fetch_pdf(doi, paper.publisher_url, title, fetcher=fetcher)
    except Exception as e:
        log(f'WARN: heal PDF fetch raised for {doi}: {e}')
        return None, []
    if pf.filename:
        try:
            bookends_set_attachment(pub_id, pf.filename)
            log(f'PDF BACKFILLED for {doi}: "{pf.filename}" via {pf.candidate_label}')
            return pf.filename, pf.tried
        except Exception as e:
            log(f'WARN: heal set-attachment failed for {doi}: {e}')
    else:
        log(f'PDF backfill skipped for {doi}: tried={pf.tried} ({pf.reason})')
    return None, pf.tried


def _process_paper(paper: Paper, already_added_dois: set[str],
                   dry_run: bool,
                   fetcher: Optional[PdfFetcher] = None) -> PaperOutcome:
    cls = classify(paper)
    if cls == 'abstract':
        return PaperOutcome(paper, 'skipped_abstract')
    if cls == 'nonpub':
        log(f'SKIPPED (non-publication): {paper.publisher_url}')
        return PaperOutcome(paper, 'skipped_nonpub',
                            detail=paper.publisher_url)
    # cls is 'add_journal' or 'add_preprint' — both flow through processing.
    # The distinction matters only for downstream supersession logic, which
    # uses the resolved DOI prefix rather than the URL host.

    res = resolve_doi(paper)

    if res.method == 'unknown_publisher':
        prompt = log_unknown_publisher(paper)
        log(f'UNKNOWN PUBLISHER: {paper.publisher_url} — breadcrumb written. '
            f'Email will remain in inbox. Copy-paste prompt from unknown_publishers.log')
        return PaperOutcome(paper, 'failed_unknown_publisher',
                            detail=paper.publisher_url)

    if res.doi and not res.verified:
        log(f'DOI VERIFY FAILED: {res.doi} — {res.reason}. Skipping to be safe.')
        return PaperOutcome(paper, 'failed_verify', doi=res.doi,
                            detail=res.reason)

    doi = res.doi
    doi_lc = doi.lower()

    if doi_lc in already_added_dois:
        log(f'DUPLICATE in batch: {doi} — already processed from earlier email')
        return PaperOutcome(paper, 'duplicate', doi=doi, method='batch')

    # Fast DOI-based pre-check via bibmatch index — catches duplicates whose
    # stored title differs from the alert/CrossRef title (so the title-based
    # find-by-title-and-doi inside bookends_quick_add would miss them).
    bm_index = _load_bibmatch_index()
    if bm_index:
        for entry in bm_index:
            if (entry.get('doi') or '').lower() == doi_lc:
                already_added_dois.add(doi_lc)
                eid = entry.get('id', '')
                cid = eid.split(':', 1)[1] if ':' in eid else eid
                log(f'DUPLICATE in Bookends: {doi} (id={cid}, found via bibmatch index)')
                # Self-heal: clear abstract, strip bogus pages, backfill PDF
                pdf_filename, pdf_tried = _heal_existing_entry(
                    cid, doi, paper, fetcher, dry_run)
                return PaperOutcome(paper, 'duplicate', doi=doi,
                                    method='bibmatch',
                                    pdf_filename=pdf_filename,
                                    pdf_tried=pdf_tried)

    if dry_run:
        already_added_dois.add(doi_lc)
        log(f'[DRY RUN] would add {doi} via {res.method}')
        return PaperOutcome(paper, 'added', doi=doi, method=res.method,
                            detail='dry-run')

    try:
        pub_id, was_added = bookends_quick_add(doi, paper.title)
    except Exception as e:
        log(f'BOOKENDS ADD FAILED: {doi}: {e}')
        return PaperOutcome(paper, 'failed_error', doi=doi, detail=str(e))

    if pub_id is None:
        log(f'BOOKENDS ADD FAILED: {doi}: quick_add returned no usable id')
        return PaperOutcome(paper, 'failed_error', doi=doi,
                            detail='quick_add returned no usable id')

    if not was_added:
        already_added_dois.add(doi_lc)
        log(f'DUPLICATE in Bookends: {doi} (id={pub_id})')
        # Self-heal: clear abstract, strip bogus pages, backfill PDF
        pdf_filename, pdf_tried = _heal_existing_entry(
            pub_id, doi, paper, fetcher, dry_run)
        return PaperOutcome(paper, 'duplicate', doi=doi, method='bookends',
                            pdf_filename=pdf_filename, pdf_tried=pdf_tried)

    try:
        pages = bookends_get_pages(pub_id)
        clear_pages = is_bogus_pages(pages)
        bookends_clear_fields(pub_id, clear_abstract=True, clear_pages=clear_pages)
        log(f'ADDED {doi} (id={pub_id}, via {res.method}, '
            f'pages_before="{pages}", pages_cleared={clear_pages})')
    except Exception as e:
        log(f'WARN: added {doi} (id={pub_id}) but field cleanup failed: {e}')

    already_added_dois.add(doi_lc)

    # PDF fetch. Use the Bookends-stored title so the filename matches the
    # library's convention (CrossRef-normalized, Unicode-safe). Fetch failures
    # are non-fatal — the reference is already added; the email can still be
    # deleted. User is instructed to fetch manually via Bookends' menu.
    pdf_filename: Optional[str] = None
    pdf_tried: list[str] = []
    try:
        be_title = bookends_get_title(pub_id) or paper.title
        pf = fetch_pdf(doi, paper.publisher_url, be_title, fetcher=fetcher)
        pdf_tried = pf.tried
        if pf.filename:
            pdf_filename = pf.filename
            bookends_set_attachment(pub_id, pdf_filename)
            log(f'PDF FETCHED for {doi}: "{pdf_filename}" via {pf.candidate_label}')
        else:
            log(f'PDF NOT FETCHED for {doi}: tried={pf.tried} ({pf.reason}). '
                f'Fetch manually via Bookends > Get PDF > From Internet.')
    except Exception as e:
        log(f'WARN: PDF fetch raised for {doi}: {e}')

    # Supersession check: did we just add a journal version of an existing
    # preprint, or a redundant preprint of an existing paper?
    supersession_msg: Optional[str] = None
    surviving_id: Optional[str] = pub_id
    try:
        supersession_msg = _check_supersession(pub_id, doi, pdf_filename)
        if supersession_msg:
            if 'merged into existing entry id=' in supersession_msg:
                # The existing entry survived with new metadata.
                surviving_id = supersession_msg.split('id=', 1)[1].split(' ', 1)[0]
            elif supersession_msg.startswith('dropped'):
                # Our new entry was deleted; nothing for us to sync.
                surviving_id = None
    except Exception as e:
        log(f'WARN: supersession check raised for {doi}: {e}')

    # Sync the canonical surviving entry into the bibmatch index so future
    # supersession lookups see it without waiting for a full bibmatch rebuild.
    if surviving_id:
        try:
            _bibmatch_index_append(surviving_id, pdf_filename)
        except Exception as e:
            log(f'WARN: bibmatch index sync failed for {surviving_id}: {e}')

    return PaperOutcome(paper, 'added', doi=doi, method=res.method,
                        pdf_filename=pdf_filename, pdf_tried=pdf_tried,
                        supersession=supersession_msg)


def _pdf_path_for(filename: Optional[str]) -> Optional[str]:
    if not filename:
        return None
    p = os.path.join(BOOKENDS_ATTACHMENTS_DIR, filename)
    return p if os.path.exists(p) else None


def _check_supersession(new_pid: str, new_doi: str,
                        new_pdf_filename: Optional[str]) -> Optional[str]:
    """Look for an existing entry the new addition supersedes (or vice versa).

    Returns a human-readable summary, or None if no candidate matched.
    Side effect: in-place merges + deletes the redundant entry.

    Performance: candidates are filtered in tiers from cheapest to most
    expensive. The bulk metadata read is one AppleScript call regardless of
    candidate count; the per-candidate Python filters then prune ~95% before
    we ever read PDFs or invoke `evaluate_pair`.
    """
    new_meta = bookends_get_full_metadata(new_pid)
    new_authors = new_meta['authors']
    new_surnames = last_names(new_authors)
    if not new_surnames:
        return None

    # Use the bibmatch JSON index as the candidate source — iterating in
    # Python over 5500 records is ~10ms vs minutes via AppleScript.
    index = _load_bibmatch_index()
    if not index:
        log('SUPERSESSION: bibmatch index unavailable; skipping check.')
        return None

    new_pdf_path = _pdf_path_for(new_pdf_filename)
    new_is_preprint = is_preprint_doi(new_doi)
    new_doi_lc = new_doi.lower()

    for entry in index:
        # Bibmatch index id format: 'be:<bookends_id>'
        eid = entry.get('id', '')
        cid = eid.split(':', 1)[1] if ':' in eid else eid
        if cid == new_pid:
            continue
        old_doi = entry.get('doi') or ''
        if not old_doi or old_doi.lower() == new_doi_lc:
            continue

        # Bibmatch stores authors as a list — join for last_names() compat.
        authors_list = entry.get('authors') or []
        if isinstance(authors_list, list):
            authors_str = '\n'.join(authors_list)
        else:
            authors_str = authors_list
        old_surnames = last_names(authors_str)
        if not old_surnames:
            continue
        # Cheap filter: at least one shared surname (cuts ~95% of library).
        if not old_surnames & new_surnames:
            continue

        old_is_preprint = is_preprint_doi(old_doi)
        if new_is_preprint and not old_is_preprint:
            older_set, newer_set = new_surnames, old_surnames
        else:
            older_set, newer_set = old_surnames, new_surnames
        if not older_set.issubset(newer_set):
            continue

        # Past all cheap filters. Resolve PDFs and run the full verdict.
        attachment = entry.get('attachment') or ''
        old_pdf_path = _pdf_path_for(attachment.split('\n')[0]
                                     if attachment else None)
        c = {'id': cid, 'title': entry.get('title') or '',
             'authors': authors_str, 'doi': old_doi}
        verdict = evaluate_pair(
            new_title=new_meta['title'], new_authors=new_authors,
            new_doi=new_doi, new_pdf_path=new_pdf_path,
            old_title=c['title'], old_authors=c['authors'],
            old_doi=old_doi, old_pdf_path=old_pdf_path,
        )
        if not verdict.same_paper:
            if verdict.confidence == 'review':
                log(f'SUPERSESSION REVIEW: new={new_doi} vs existing={old_doi} '
                    f'(id={cid}). {verdict.reason}. No action taken.')
            continue

        # Decide who wins. Prefer the journal version. If both same kind,
        # existing wins (don't churn).
        if new_is_preprint and not old_is_preprint:
            # New (preprint) is redundant — existing journal version wins.
            log(f'SUPERSESSION: dropping new preprint {new_doi} (id={new_pid}); '
                f'journal version {old_doi} (id={cid}) already in library. '
                f'Match: {verdict.confidence} ({verdict.reason}).')
            bookends_delete(new_pid)
            return f'dropped (existing journal version {old_doi} wins)'
        elif old_is_preprint and not new_is_preprint:
            # New journal version supersedes existing preprint. In-place merge
            # to preserve user data on existing entry.
            new_attach = (new_meta['attachments'] or None)
            log(f'SUPERSESSION: in-place update — existing preprint {old_doi} '
                f'(id={cid}) overwritten with journal metadata from {new_doi}. '
                f'Match: {verdict.confidence} ({verdict.reason}).')
            bookends_overwrite_metadata(cid, new_meta, new_attach)
            bookends_delete(new_pid)
            return f'merged into existing entry id={cid} (was {old_doi})'
        else:
            # Same kind. Treat as duplicate; existing wins.
            log(f'DUPLICATE (by content match): new {new_doi} (id={new_pid}) '
                f'matches existing {old_doi} (id={cid}). Dropping new. '
                f'{verdict.confidence}: {verdict.reason}.')
            bookends_delete(new_pid)
            return f'dropped (existing duplicate id={cid})'
    return None


# ---------- orchestrators for each mode ----------

def run_add(identifier: str, dry_run: bool):
    """Add a single paper given an identifier (DOI, arXiv ID, or URL).

    Goes through the same pipeline as the email-triggered flow:
      classify -> dedup -> quick_add -> field cleanup -> PDF fetch ->
      supersession check -> bibmatch sync -> inventory regen.
    """
    doi = normalize_identifier(identifier)
    if not doi:
        log(f'ADD FAILED: could not parse identifier "{identifier}" as DOI/arxiv/URL')
        print(f'Could not parse "{identifier}" as DOI, arXiv ID, or URL.',
              file=sys.stderr)
        sys.exit(2)

    # CrossRef gives us title + authors (needed for the title-based dedup
    # search and for filename construction). For arxiv-only papers CrossRef
    # may have minimal metadata but title is usually present.
    meta = crossref_metadata(doi)
    if not meta:
        log(f'ADD FAILED: CrossRef has no metadata for {doi}')
        print(f'CrossRef has no metadata for {doi}. Aborting; verify the '
              f'identifier is correct.', file=sys.stderr)
        sys.exit(2)

    # Build a synthetic Paper. publisher_url is the doi.org redirect — this
    # routes the PDF candidate chain through doi-prefix-based patterns
    # (arxiv, Wiley, PNAS, Nature, egusphere, etc.). AMS xml->pdf swap
    # specifically requires the AMS landing URL; add-by-DOI calls won't
    # benefit from that — falls through to "fetch manually via Bookends".
    paper = Paper(
        title=meta['title'],
        authors_line=meta['authors'].replace('\n', ', '),
        publisher_url=f'https://doi.org/{doi}',
        source_eml='<cli add>',
        alert_author='<cli add>',
    )

    added_dois: set[str] = set()
    fetcher = None if dry_run else PdfFetcher()
    try:
        outcome = EmailOutcome(message_id=None, eml_path='<cli add>',
                               subject=f'CLI add {identifier}')
        po = _process_paper(paper, added_dois, dry_run, fetcher)
        outcome.paper_outcomes.append(po)
    finally:
        if fetcher:
            fetcher.close()
    _maybe_regen_inventory([outcome])
    if not dry_run and any(o.status == 'added' for o in outcome.paper_outcomes):
        try:
            from decisions import lookup_filter_verdict, log_decision
            prior = lookup_filter_verdict(doi)
            # Capture only when the filter had previously seen this paper and
            # NOT recommended save (so the accept is meaningful learning).
            if prior and prior.get('decision') != 'save':
                log_decision(
                    doi=doi, user_decision='save',
                    title=paper.title or prior.get('title', ''),
                    filter_decision=prior.get('decision', ''),
                    filter_reason=prior.get('reason', ''),
                    source='worker-add',
                )
                log(f'DECISION CAPTURED: user accepted {doi} '
                    f'(filter had said {prior.get("decision")})')
        except Exception as e:
            log(f'WARN: decision capture failed: {e}')
    _report([outcome])


def run_eml(eml_path: str, dry_run: bool):
    added_dois: set[str] = set()
    fetcher = None if dry_run else PdfFetcher()
    try:
        outcome = process_eml(eml_path, added_dois, dry_run, fetcher)
    finally:
        if fetcher:
            fetcher.close()
    _maybe_regen_inventory([outcome])
    _report([outcome])



def run_scan(dry_run: bool):
    """Pull Scholar alerts via IMAP from INBOX + Junk, route each through
    the intake pipeline, and move handled messages to the iCloud Deleted
    Messages folder on the server. No dependency on Mail.app or AppleScript.
    """
    from mail_imap import fetch_unread_scholar_alerts, move_messages_to_trash

    try:
        messages = fetch_unread_scholar_alerts()
    except Exception as e:
        log(f'IMAP SCAN FAILED: {e}')
        print(f'IMAP scan failed: {e}', file=sys.stderr)
        return

    log(f'SCAN: {len(messages)} Scholar alerts via IMAP '
        f'({sum(1 for m in messages if m.source_folder != "INBOX")} '
        f'in non-INBOX folders)')
    added_dois: set[str] = set()
    outcomes = []
    clean_messages = []  # full ImapMessage objects, source_folder preserved
    fetcher = None if dry_run else PdfFetcher()
    try:
        for m in messages:
            with tempfile.NamedTemporaryFile('w', suffix='.eml', delete=False) as f:
                f.write(m.source)
                tmp_path = f.name
            try:
                outcome = process_eml(tmp_path, added_dois, dry_run, fetcher)
                outcome.message_id = m.message_id
                outcomes.append(outcome)
                if outcome.all_clean and not dry_run:
                    clean_messages.append(m)
                elif not outcome.all_clean:
                    _write_failure(outcome)
            finally:
                os.unlink(tmp_path)
    finally:
        if fetcher:
            fetcher.close()

    if clean_messages:
        try:
            n = move_messages_to_trash(clean_messages)
            log(f'IMAP TRASH: moved {n}/{len(clean_messages)} handled '
                f'messages to Deleted Messages')
        except Exception as e:
            log(f'WARN: IMAP trash move failed: {e}')

    _maybe_regen_inventory(outcomes)
    _report(outcomes)


# ---------- reporting ----------

def _write_failure(outcome: EmailOutcome):
    lines = [
        f'\n{"=" * 80}',
        f'[{datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")}] EMAIL RETAINED',
        f'  message_id: {outcome.message_id}',
        f'  subject:    {outcome.subject}',
    ]
    for o in outcome.paper_outcomes:
        if not o.status.startswith('failed'):
            continue
        lines += [
            f'  -- paper: {o.paper.title[:80]}',
            f'     status: {o.status}',
            f'     doi:    {o.doi}',
            f'     detail: {o.detail}',
        ]
    with open(FAILURES_PATH, 'a') as f:
        f.write('\n'.join(lines) + '\n')


def _bibmatch_first_author_last(authors_str: str) -> str:
    """Match bibmatch's first_author_last extraction (lowercase, alpha-only)."""
    first = authors_str.split('\n', 1)[0].strip()
    if ',' in first:
        surname = first.split(',', 1)[0].strip()
    else:
        parts = first.split()
        surname = parts[-1] if parts else ''
    import unicodedata
    n = unicodedata.normalize('NFKD', surname)
    n = ''.join(c for c in n if not unicodedata.combining(c))
    return re.sub(r'[^a-z]', '', n.lower())


def _bibmatch_index_append(pub_id: str, attachment_filename: Optional[str]):
    """Append the just-added Bookends entry to the bibmatch JSON index.

    Keeps the index current for supersession lookups without a full rebuild
    (which would re-scan all 5500 publications via AppleScript). Also updates
    our in-process cache so subsequent supersession checks see the new entry.
    """
    try:
        meta = bookends_get_full_metadata(pub_id)
    except Exception as e:
        log(f'WARN: bibmatch index append failed reading metadata for {pub_id}: {e}')
        return
    authors_list = [a.strip() for a in meta['authors'].split('\n') if a.strip()]
    new_entry = {
        'id': f'be:{pub_id}',
        'authors': authors_list,
        'first_author_last': _bibmatch_first_author_last(meta['authors']),
        'year': meta['date'],
        'title': meta['title'],
        'journal': meta['journal'],
        'volume': meta['volume'],
        'pages': meta['pages'],
        'doi': meta['doi'],
        'attachment': attachment_filename or '',
        'source': 'bookends',
    }
    try:
        with open(BIBMATCH_INDEX_PATH) as f:
            index = json.load(f)
    except Exception as e:
        log(f'WARN: bibmatch index append failed reading index: {e}')
        return
    # If the entry's id is already present (e.g. user re-runs worker on a
    # paper already in library), replace rather than duplicate.
    entries = index.get('entries', [])
    target_id = new_entry['id']
    replaced = False
    for i, e in enumerate(entries):
        if e.get('id') == target_id:
            entries[i] = new_entry
            replaced = True
            break
    if not replaced:
        entries.append(new_entry)
    index['entries'] = entries
    index['count'] = len(entries)
    index['updated'] = datetime.now().isoformat(timespec='seconds')
    tmp = BIBMATCH_INDEX_PATH + '.tmp'
    try:
        with open(tmp, 'w') as f:
            json.dump(index, f, ensure_ascii=False, indent=None,
                      separators=(',', ':'))
        os.replace(tmp, BIBMATCH_INDEX_PATH)
    except Exception as e:
        log(f'WARN: bibmatch index append failed writing: {e}')
        return
    # Sync in-process cache too.
    global _BIBMATCH_INDEX_CACHE
    if _BIBMATCH_INDEX_CACHE is not None:
        if replaced:
            for i, e in enumerate(_BIBMATCH_INDEX_CACHE):
                if e.get('id') == target_id:
                    _BIBMATCH_INDEX_CACHE[i] = new_entry
                    break
        else:
            _BIBMATCH_INDEX_CACHE.append(new_entry)
    log(f'BIBMATCH INDEX: {"updated" if replaced else "appended"} entry {target_id}')


def _maybe_regen_inventory(outcomes: list[EmailOutcome]):
    """Regenerate library_publishers.md if any paper was added this run.

    Cheap thanks to inventory.py's CrossRef cache — a re-run hits the network
    only for prefixes never seen before.
    """
    any_added = any(o.status == 'added'
                    for oc in outcomes for o in oc.paper_outcomes)
    if not any_added:
        return
    try:
        _inventory.regenerate(verbose=False)
        log('INVENTORY: regenerated library_publishers.md')
    except Exception as e:
        log(f'WARN: inventory regeneration failed: {e}')


def _report(outcomes: list[EmailOutcome]):
    tally: dict[str, int] = {}
    for oc in outcomes:
        for p in oc.paper_outcomes:
            tally[p.status] = tally.get(p.status, 0) + 1
    print('\n=== Scholar alerts worker summary ===')
    for oc in outcomes:
        print(f'\n[msg={oc.message_id or oc.eml_path}] {oc.subject} '
              f'({"clean" if oc.all_clean else "RETAINED"})')
        for p in oc.paper_outcomes:
            tag = p.status.upper()
            print(f'  {tag:26} {p.doi or "-":32} {p.paper.title[:70]}')
            if p.status == 'added':
                if p.pdf_filename:
                    print(f'    pdf: {p.pdf_filename}')
                elif p.pdf_tried:
                    print(f'    pdf: NOT FETCHED — tried {p.pdf_tried}; fetch manually via Bookends')
                if p.supersession:
                    print(f'    supersession: {p.supersession}')
    print(f'\nTotals: {tally}')


# ---------- CLI ----------

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument('--eml', help='process a single .eml file (no Mail interaction)')
    g.add_argument('--scan', action='store_true',
                   help='IMAP-scan iCloud INBOX for unhandled Scholar alerts')
    g.add_argument('--add', metavar='IDENTIFIER',
                   help='add one paper by DOI, arXiv ID, or publisher URL')
    ap.add_argument('--dry-run', action='store_true',
                    help='do not modify Bookends or delete mail; log decisions only')
    args = ap.parse_args()

    if args.eml:
        run_eml(args.eml, args.dry_run)
    elif args.scan:
        run_scan(args.dry_run)
    elif args.add:
        run_add(args.add, args.dry_run)


if __name__ == '__main__':
    main()
