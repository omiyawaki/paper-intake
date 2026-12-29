"""Scholar alert worker.

Modes:
    worker.py --eml <path>            # process a single .eml fixture (no Mail interaction)
    worker.py --scan                  # scan iCloud INBOX for all Scholar alerts, process each
    worker.py --dry-run               # do not modify glean or delete email; log only

Per email: parse -> classify -> resolve DOI -> dedup -> glean check -> add ->
strip abstract + bogus pages. Delete the email only if every paper was
handled cleanly (added / already present / skipped as preprint or abstract).
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from resolver import (
    Paper, parse_alert, classify, resolve_doi, log_unknown_publisher,
    is_preprint_doi, crossref_metadata, normalize_identifier, verify_doi,
    investigate_doi, blacklisted_work_type_reason,
)
from io_lock import KeyedLocks
from pdf_fetch import PdfFetcher, fetch_pdf, resolve_ams_landing_url
from supersession import (
    evaluate_pair, last_names, SupersessionVerdict,
)
import inventory as _inventory
import retry_queue
import digest_state
import pdf_backlog

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.path.join(TOOL_DIR, 'worker.log')
LOCK_PATH = os.path.join(TOOL_DIR, '.worker_scan.lock')
_DOI_LOCKS = KeyedLocks()

# ---------- logging ----------

def log(msg: str, path: str = LOG_PATH):
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    line = f'[{ts}] {msg}\n'
    sys.stderr.write(line)
    with open(path, 'a') as f:
        f.write(line)


# ---------- Storage backend (glean) ----------
# The old Bookends AppleScript layer was swapped out in 2026-04. Function
# names below live in glean_backend.py and mirror the previous bookends_*
# surface; call sites throughout worker.py just use the glean_* names.

from glean_backend import (
    GLEAN_LIBRARY,
    glean_get_doi, glean_get_title, glean_get_url, glean_get_pages,
    glean_get_full_metadata, glean_get_minimal_bulk,
    glean_find_by_title_and_doi, glean_find_by_title_only,
    glean_search_by_authors,
    glean_quick_add, glean_manual_add, glean_set_doi, glean_set_attachment,
    glean_clear_fields, glean_overwrite_metadata, glean_delete,
)


def _glean_authors_str(authors_list) -> str:
    """Flatten glean's [{family, given}, ...] into 'Family, Given\\nFamily, Given'
    that evaluate_pair / last_names expect."""
    if not authors_list:
        return ""
    lines = []
    for a in authors_list:
        fam = a.get("family") if isinstance(a, dict) else ""
        giv = a.get("given") if isinstance(a, dict) else ""
        if fam and giv:
            lines.append(f"{fam}, {giv}")
        elif fam:
            lines.append(fam)
    return "\n".join(lines)


def _glean_main_attachment_path(citekey: str) -> Optional[str]:
    """Return the filesystem path to the main attachment PDF, or None."""
    meta = glean_get_full_metadata(citekey)
    for a in (meta.get("attachments") or []):
        if a.get("kind") == "main":
            p = os.path.join(str(GLEAN_LIBRARY), a.get("path") or "")
            return p if os.path.exists(p) else None
    return None


def is_bogus_pages(pages: str) -> bool:
    """Return True if `pages` should be stripped.

    Stripped:
      - purely numeric and ≤ 3 digits ('0', '1', '99')
      - arxiv-id-shaped (YYMM.NNNNN, optional vN suffix). The old Bookends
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
                 # | 'skipped_work_type'
                 # | 'queued_retry' | 'failed_unknown_publisher' | 'failed_verify' | 'failed_error'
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
                 'skipped_abstract', 'skipped_nonpub', 'skipped_work_type',
                 'queued_retry'}
        return bool(self.paper_outcomes) and all(
            o.status in clean for o in self.paper_outcomes
        )


def process_eml(eml_path: str, already_added_dois: set[str],
                dry_run: bool = False,
                fetcher: Optional[PdfFetcher] = None,
                message_id: Optional[str] = None) -> EmailOutcome:
    papers = parse_alert(eml_path)
    subject = papers[0].alert_author if papers else ''
    outcome = EmailOutcome(message_id=message_id, eml_path=eml_path,
                           subject=subject)

    for paper in papers:
        po = _process_paper(paper, already_added_dois, dry_run, fetcher,
                            message_id=message_id, subject=subject)
        outcome.paper_outcomes.append(po)
    return outcome


def _heal_existing_entry(pub_id: str, doi: str, paper: Paper,
                         fetcher: Optional[PdfFetcher], dry_run: bool,
                        ) -> tuple[Optional[str], list]:
    """Apply our cleanup standards to an existing duplicate glean record.

    Specifically:
      - Clear abstract if non-empty
      - Strip bogus pages (single-int) if applicable
      - Backfill PDF if attachment is empty

    Always live-checks the record against glean — never trusts a stale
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
    # Live state — read from glean.
    try:
        meta = glean_get_full_metadata(pub_id)
        att_list = meta.get("attachments") or []
        att = "yes" if any(a.get("kind") == "main" for a in att_list) else ""
        abs_text = meta.get("abstract") or ""
        pages = meta.get("pages") or ""
    except Exception as e:
        log(f'WARN: heal live-check failed for {pub_id}: {e}')
        return None, []

    # Field cleanup (abstract + pages) — same rule as first-add path.
    clear_pages = is_bogus_pages(pages)
    if abs_text or clear_pages:
        try:
            glean_clear_fields(pub_id,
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
        title = glean_get_title(pub_id) or paper.title
    except Exception:
        title = paper.title
    staging = tempfile.mkdtemp(prefix="paper_intake_pdf_")
    try:
        try:
            pf = fetch_pdf(doi, paper.publisher_url, title, fetcher=fetcher,
                           dir_path=staging)
        except Exception as e:
            log(f'WARN: heal PDF fetch raised for {doi}: {e}')
            return None, []
        if pf.filename:
            try:
                src = os.path.join(staging, pf.filename)
                if glean_set_attachment(pub_id, src, move=True):
                    log(f'PDF BACKFILLED for {doi}: "{pf.filename}" via {pf.candidate_label}')
                    return pf.filename, pf.tried
                log(f'WARN: heal set-attachment returned false for {doi}')
            except Exception as e:
                log(f'WARN: heal set-attachment failed for {doi}: {e}')
        else:
            log(f'PDF backfill skipped for {doi}: tried={pf.tried} ({pf.reason})')
        return None, pf.tried
    finally:
        try: os.rmdir(staging)
        except OSError: pass


def _process_paper(paper: Paper, already_added_dois: set[str],
                   dry_run: bool,
                   fetcher: Optional[PdfFetcher] = None,
                   message_id: Optional[str] = None,
                   subject: str = '') -> PaperOutcome:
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
        # CrossRef 404: DOI is valid-looking but not yet indexed (fresh
        # preprints, brand-new journal DOIs). Queue for later retry and
        # let the email leave the inbox — metadata is safely persisted
        # in pending_verify.json and will be rechecked on a backoff.
        if not dry_run and message_id:
            retry_queue.enqueue(
                message_id=message_id, doi=res.doi, method=res.method,
                title=paper.title, authors_line=paper.authors_line,
                publisher_url=paper.publisher_url,
                alert_author=paper.alert_author, subject=subject,
                reason=res.reason,
            )
            log(f'QUEUED RETRY: {res.doi} — {res.reason}. '
                f'Will recheck CrossRef on backoff schedule.')
            return PaperOutcome(paper, 'queued_retry', doi=res.doi,
                                method=res.method, detail=res.reason)
        log(f'DOI VERIFY FAILED: {res.doi} — {res.reason}. Skipping to be safe.')
        return PaperOutcome(paper, 'failed_verify', doi=res.doi,
                            detail=res.reason)

    return _process_verified_paper(paper, res.doi, res.method,
                                   already_added_dois, dry_run, fetcher)


def _process_verified_paper(paper: Paper, doi: str, method: str,
                             already_added_dois: set[str],
                             dry_run: bool,
                             fetcher: Optional[PdfFetcher],
                             manual_meta: Optional[dict] = None,
                             *,
                             apply_work_type_blacklist: bool = True,
                             ) -> PaperOutcome:
    """Post-verify pipeline: dedup -> add -> cleanup -> PDF -> supersession.

    Callers are `_process_paper` (after CrossRef round-trip passes) and
    the retry-queue processor (after a previously-404ing DOI resolves).
    Both enter here with a DOI that publishers.json accepted and CrossRef
    now confirms. Automatic intake applies the work-type blacklist.
    ``run_add`` does not: an identifier the user named is written even
    when Crossref calls it a proceedings article or a book review.
    """
    doi_lc = doi.lower()
    with _DOI_LOCKS.locked(doi_lc):
        return _process_verified_paper_unlocked(
            paper, doi, method, already_added_dois, dry_run, fetcher,
            manual_meta, apply_work_type_blacklist=apply_work_type_blacklist,
        )


def _process_verified_paper_unlocked(
    paper: Paper, doi: str, method: str,
    already_added_dois: set[str],
    dry_run: bool,
    fetcher: Optional[PdfFetcher],
    manual_meta: Optional[dict] = None,
    *,
    apply_work_type_blacklist: bool = True,
) -> PaperOutcome:
    doi_lc = doi.lower()
    type_meta = manual_meta if manual_meta is not None else crossref_metadata(doi)
    type_payload = dict(type_meta or {})
    type_payload.setdefault('title', paper.title)
    type_payload.setdefault('doi', doi)
    if apply_work_type_blacklist:
        skip_reason = blacklisted_work_type_reason(type_payload)
        if skip_reason:
            log(f'SKIPPED (work type): {doi} — {skip_reason}')
            return PaperOutcome(paper, 'skipped_work_type', doi=doi,
                                method=method, detail=skip_reason)

    if doi_lc in already_added_dois:
        log(f'DUPLICATE in batch: {doi} — already processed from earlier email')
        return PaperOutcome(paper, 'duplicate', doi=doi, method='batch')

    # Fast DOI-based pre-check via glean's SQLite index (O(1) DOI lookup).
    existing_ck = glean_find_by_title_and_doi(paper.title, doi)
    if existing_ck:
        already_added_dois.add(doi_lc)
        log(f'DUPLICATE in glean: {doi} (citekey={existing_ck})')
        pdf_filename, pdf_tried = _heal_existing_entry(
            existing_ck, doi, paper, fetcher, dry_run)
        return PaperOutcome(paper, 'duplicate', doi=doi,
                            method='glean',
                            pdf_filename=pdf_filename,
                            pdf_tried=pdf_tried)

    if dry_run:
        already_added_dois.add(doi_lc)
        log(f'[DRY RUN] would add {doi} via {method}')
        return PaperOutcome(paper, 'added', doi=doi, method=method,
                            detail='dry-run')

    try:
        if manual_meta:
            pub_id, was_added = glean_manual_add(
                doi,
                title=paper.title,
                authors_line=paper.authors_line,
                year=int(manual_meta['year']),
                journal=manual_meta.get('journal') or '',
                url=manual_meta.get('url') or paper.publisher_url,
            )
        else:
            pub_id, was_added = glean_quick_add(doi, paper.title)
    except Exception as e:
        log(f'GLEAN ADD FAILED: {doi}: {e}')
        return PaperOutcome(paper, 'failed_error', doi=doi, detail=str(e))

    if pub_id is None:
        add_mode = 'manual_add' if manual_meta else 'quick_add'
        log(f'GLEAN ADD FAILED: {doi}: {add_mode} returned no usable id')
        return PaperOutcome(paper, 'failed_error', doi=doi,
                            detail=f'{add_mode} returned no usable id')

    if not was_added:
        already_added_dois.add(doi_lc)
        log(f'DUPLICATE in glean: {doi} (id={pub_id})')
        # Self-heal: clear abstract, strip bogus pages, backfill PDF
        pdf_filename, pdf_tried = _heal_existing_entry(
            pub_id, doi, paper, fetcher, dry_run)
        return PaperOutcome(paper, 'duplicate', doi=doi, method='bookends',
                            pdf_filename=pdf_filename, pdf_tried=pdf_tried)

    try:
        pages = glean_get_pages(pub_id)
        clear_pages = is_bogus_pages(pages)
        glean_clear_fields(pub_id, clear_abstract=True, clear_pages=clear_pages)
        log(f'ADDED {doi} (id={pub_id}, via {method}, '
            f'pages_before="{pages}", pages_cleared={clear_pages})')
    except Exception as e:
        log(f'WARN: added {doi} (id={pub_id}) but field cleanup failed: {e}')

    already_added_dois.add(doi_lc)

    # PDF handling. The quick_add path shells out to `glean add`, which since
    # glean cf0dfc1 already does a best-effort PDF fetch and queues pdf_backlog
    # on failure — so re-fetching here would launch a second headless browser
    # for the same record. Instead we read the resulting state: an attached PDF
    # means the add fetched it; no attachment means the add already queued the
    # backlog, and we surface the candidates it tried from that entry. The
    # manual_add path (review-queue fallback) bypasses `glean add` and never
    # fetches, so we still fetch inline there. Failures are non-fatal — the
    # reference is added and the email can still be deleted.
    pdf_filename: Optional[str] = None
    pdf_tried: list[str] = []
    existing_pdf = _glean_main_attachment_path(pub_id)
    if existing_pdf:
        pdf_filename = os.path.basename(existing_pdf)
        log(f'PDF ATTACHED for {doi}: "{pdf_filename}"')
    elif manual_meta:
        # manual_add saved the record without a PDF fetch; do it inline here.
        # Use the glean-stored title so the filename matches the library's
        # convention (CrossRef-normalized, Unicode-safe).
        staging = tempfile.mkdtemp(prefix="paper_intake_pdf_")
        try:
            be_title = glean_get_title(pub_id) or paper.title
            pf = fetch_pdf(doi, paper.publisher_url, be_title, fetcher=fetcher,
                           dir_path=staging)
            pdf_tried = pf.tried
            if pf.filename:
                pdf_filename = pf.filename
                src = os.path.join(staging, pdf_filename)
                if glean_set_attachment(pub_id, src, move=True):
                    log(f'PDF FETCHED for {doi}: "{pdf_filename}" via {pf.candidate_label}')
                else:
                    log(f'WARN: set-attachment returned false for {doi}')
            else:
                log(f'PDF NOT FETCHED for {doi}: tried={pf.tried} ({pf.reason}). '
                    f'Fetch manually via `glean add --quiet <doi>` + `glean attach`.')
        except Exception as e:
            log(f'WARN: PDF fetch raised for {doi}: {e}')
        finally:
            try: os.rmdir(staging)
            except OSError: pass
    else:
        # quick_add path: `glean add` already fetched-or-queued. Surface the
        # candidates it tried (from the backlog entry it wrote) for the outcome
        # and report; never re-fetch.
        pdf_tried = pdf_backlog.tried_for(doi=doi, citekey=pub_id)
        log(f'PDF NOT ATTACHED by `glean add` for {doi}: '
            f'tried={pdf_tried}; tracked in pdf_backlog.')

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
                try:
                    pdf_backlog.remove(doi)
                    pdf_backlog.remove(pub_id)
                except Exception as e:
                    log(f'WARN: pdf_backlog.remove failed after duplicate drop: {e}')
    except Exception as e:
        log(f'WARN: supersession check raised for {doi}: {e}')

    # Bibmatch sync is no longer needed: bibmatch reads live from glean
    # (`glean export --format json --all`). The new record is already
    # indexed by glean at this point.

    return PaperOutcome(paper, 'added', doi=doi, method=method,
                        pdf_filename=pdf_filename, pdf_tried=pdf_tried,
                        supersession=supersession_msg)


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
    new_meta = glean_get_full_metadata(new_pid)
    # glean stores authors as [{family, given}, ...]; evaluate_pair/last_names
    # expect a 'Family, Given\n...' string. Flatten once.
    new_authors_str = _glean_authors_str(new_meta.get('authors') or [])
    new_surnames = last_names(new_authors_str)
    if not new_surnames:
        return None

    # Candidate set: records sharing at least one surname with the new paper
    # (cuts ~95% of the library). This replaces the old bibmatch-index scan.
    candidate_ckeys = glean_search_by_authors(new_surnames, exclude_id=new_pid)
    if not candidate_ckeys:
        return None

    new_pdf_path = _glean_main_attachment_path(new_pid)
    new_is_preprint = is_preprint_doi(new_doi)
    new_doi_lc = new_doi.lower()

    # Bulk-read (title, doi, authors, year) for the candidates.
    bulk = {row['id']: row for row in glean_get_minimal_bulk(candidate_ckeys)}

    for cid in candidate_ckeys:
        entry = bulk.get(cid)
        if not entry:
            continue
        old_doi = entry.get('doi') or ''
        if not old_doi or old_doi.lower() == new_doi_lc:
            continue

        # authors_flat is "Family Given; Family Given"; convert to the
        # "Family, Given\n..." shape last_names/evaluate_pair expect.
        authors_flat = entry.get('authors') or ''
        authors_lines = []
        for piece in authors_flat.split(';'):
            piece = piece.strip()
            if not piece:
                continue
            parts = piece.split(None, 1)
            if len(parts) == 2:
                authors_lines.append(f"{parts[0]}, {parts[1]}")
            else:
                authors_lines.append(parts[0])
        authors_str = '\n'.join(authors_lines)
        old_surnames = last_names(authors_str)
        if not old_surnames:
            continue

        old_is_preprint = is_preprint_doi(old_doi)
        if new_is_preprint and not old_is_preprint:
            older_set, newer_set = new_surnames, old_surnames
        else:
            older_set, newer_set = old_surnames, new_surnames
        if not older_set.issubset(newer_set):
            continue

        # Past all cheap filters. Resolve PDFs and run the full verdict.
        old_pdf_path = _glean_main_attachment_path(cid)
        verdict = evaluate_pair(
            new_title=new_meta.get('title') or '', new_authors=new_authors_str,
            new_doi=new_doi, new_pdf_path=new_pdf_path,
            old_title=entry.get('title') or '', old_authors=authors_str,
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
            log(f'SUPERSESSION: dropping new preprint {new_doi} (id={new_pid}); '
                f'journal version {old_doi} (id={cid}) already in library. '
                f'Match: {verdict.confidence} ({verdict.reason}).')
            glean_delete(new_pid)
            return f'dropped (existing journal version {old_doi} wins)'
        elif old_is_preprint and not new_is_preprint:
            # In-place merge into the existing preprint entry, preserving
            # any user data (tags, notes). The new entry is then dropped.
            # glean_overwrite_metadata takes a flat dict; translate the
            # journal version's metadata from glean's format.
            src = {
                'title': new_meta.get('title') or '',
                'doi': new_doi,
                'journal': new_meta.get('journal') or '',
                'volume': new_meta.get('volume') or '',
                'issue': new_meta.get('issue') or '',
                'pages': new_meta.get('pages') or '',
                'publisher': new_meta.get('publisher') or '',
                'url': new_meta.get('url') or '',
                'year': new_meta.get('year') or '',
            }
            log(f'SUPERSESSION: in-place update — existing preprint {old_doi} '
                f'(id={cid}) overwritten with journal metadata from {new_doi}. '
                f'Match: {verdict.confidence} ({verdict.reason}).')
            glean_overwrite_metadata(cid, src,
                                     new_attachment=new_pdf_path)
            glean_delete(new_pid)
            return f'merged into existing entry id={cid} (was {old_doi})'
        else:
            log(f'DUPLICATE (by content match): new {new_doi} (id={new_pid}) '
                f'matches existing {old_doi} (id={cid}). Dropping new. '
                f'{verdict.confidence}: {verdict.reason}.')
            glean_delete(new_pid)
            return f'dropped (existing duplicate id={cid})'
    return None


# ---------- orchestrators for each mode ----------

def _explicit_add_succeeded(outcome: EmailOutcome) -> bool:
    """An explicit add succeeds only when the record was written or was already there.

    Automatic intake treats a work-type skip as a clean outcome. ``--add``
    must not: the caller asked for that DOI, and a skip leaves the library
    unchanged.
    """
    return bool(outcome.paper_outcomes) and all(
        o.status in {'added', 'duplicate'} for o in outcome.paper_outcomes
    )


def run_add(identifier: str, dry_run: bool):
    """Add a single paper given an identifier (DOI, arXiv ID, or URL).

    The identifier is normalized to a DOI before any landing-page lookup.
    Dedup, quick_add, field cleanup, PDF fetch, and supersession then run
    on that DOI. The landing URL is kept only so PDF fetch can find the file.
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
        review_meta = _review_queue_manual_metadata(doi)
        if not review_meta:
            log(f'ADD FAILED: CrossRef has no metadata for {doi}')
            print(f'CrossRef has no metadata for {doi}. Aborting; verify the '
                  f'identifier is correct.', file=sys.stderr)
            sys.exit(2)
        log(f'ADD FALLBACK: CrossRef has no metadata for {doi}; '
            f'using review_queue metadata')
        paper = Paper(
            title=review_meta['title'],
            authors_line=review_meta['authors'],
            publisher_url=review_meta.get('url') or f'https://doi.org/{doi}',
            source_eml='<review queue>',
            alert_author='<review queue>',
        )
        added_dois: set[str] = set()
        fetcher = None if dry_run else PdfFetcher()
        try:
            outcome = EmailOutcome(message_id=None, eml_path='<review queue>',
                                   subject=f'Review add {identifier}')
            po = _process_verified_paper(
                paper, doi, 'review-queue', added_dois, dry_run, fetcher,
                manual_meta=review_meta,
                apply_work_type_blacklist=False)
            outcome.paper_outcomes.append(po)
        finally:
            if fetcher:
                fetcher.close()
        if not dry_run:
            _emit_digest_events([outcome])
        _maybe_regen_inventory([outcome])
        _report([outcome])
        if not _explicit_add_succeeded(outcome):
            sys.exit(2)
        return

    # The landing URL is for PDF fetch only. Legacy AMS links include an
    # explicit :443 and a SICI slug that publishers.json cannot turn back
    # into a DOI, so do not re-resolve a DOI Crossref already confirmed.
    publisher_url = resolve_ams_landing_url(doi) or f'https://doi.org/{doi}'
    paper = Paper(
        title=meta['title'],
        authors_line=meta['authors'].replace('\n', ', '),
        publisher_url=publisher_url,
        source_eml='<cli add>',
        alert_author='<cli add>',
    )

    added_dois: set[str] = set()
    fetcher = None if dry_run else PdfFetcher()
    try:
        outcome = EmailOutcome(message_id=None, eml_path='<cli add>',
                               subject=f'CLI add {identifier}')
        po = _process_verified_paper(
            paper, doi, 'identifier', added_dois, dry_run, fetcher,
            apply_work_type_blacklist=False)
        outcome.paper_outcomes.append(po)
    finally:
        if fetcher:
            fetcher.close()
    if not dry_run:
        _emit_digest_events([outcome])
    _maybe_regen_inventory([outcome])
    if not dry_run and any(o.status == 'added' for o in outcome.paper_outcomes):
        # Decision capture for learning happens via the review queue flow
        # or explicit decisions.py CLI for cases where the filter was consulted.
        pass
    _report([outcome])
    if not _explicit_add_succeeded(outcome):
        sys.exit(2)


def _review_queue_manual_metadata(doi: str) -> Optional[dict]:
    """Return queued metadata for a DOI when CrossRef has not caught up."""
    try:
        import review_queue
        entries = review_queue.parse()
    except Exception as e:
        log(f'WARN: review_queue fallback lookup failed for {doi}: {e}')
        return None
    target = doi.lower()
    for entry in entries:
        if (entry.get('doi') or '').lower() != target:
            continue
        title = (entry.get('title') or '').strip()
        authors = (entry.get('authors') or '').strip()
        if not title or not authors:
            return None
        queued_at = entry.get('queued_at') or ''
        m = re.search(r'\b(19|20)\d{2}\b', queued_at)
        year = int(m.group(0)) if m else datetime.now(timezone.utc).year
        return {
            'title': title,
            'authors': authors,
            'journal': entry.get('journal') or '',
            'url': entry.get('url') or '',
            'year': year,
        }
    return None


def run_eml(eml_path: str, dry_run: bool):
    added_dois: set[str] = set()
    fetcher = None if dry_run else PdfFetcher()
    try:
        outcome = process_eml(eml_path, added_dois, dry_run, fetcher)
    finally:
        if fetcher:
            fetcher.close()
    if not dry_run:
        _emit_digest_events([outcome])
    _maybe_regen_inventory([outcome])
    _report([outcome])



def _process_retry_queue(already_added_dois: set[str], dry_run: bool,
                         fetcher: Optional[PdfFetcher]) -> list[EmailOutcome]:
    """Walk due entries of pending_verify.json. For each, re-run CrossRef
    verification. If the DOI is now indexed, feed the paper into the
    post-verify pipeline and remove it from the queue. On failure inside
    the fast window, reschedule per RETRY_DELAYS_S. On the final fast
    failure (retry_count >= FAST_RETRY_COUNT), the entry is handed off
    to the investigate file and the next worker tick will run the deeper
    resolution pass on it.

    Returns synthetic EmailOutcome objects (one per due entry) so the
    tick summary and report include retry activity.
    """
    due = retry_queue.due_entries()
    if due:
        log(f'RETRY QUEUE: {len(due)} entries due this tick '
            f'({len(retry_queue.all_entries())} fast, '
            f'{retry_queue.investigate_count()} on investigate)')
    else:
        return []

    outcomes: list[EmailOutcome] = []
    for e in due:
        paper = Paper(
            title=e.title, authors_line=e.authors_line,
            publisher_url=e.publisher_url,
            source_eml='<retry queue>', alert_author=e.alert_author,
        )
        outcome = EmailOutcome(
            message_id=e.message_id,
            eml_path='<retry queue>',
            subject=f'RETRY: {e.subject}',
        )

        ok, cr_title = verify_doi(e.doi, e.title)
        if not ok:
            reason = (f'still 404 / title mismatch: "{cr_title[:80]}"'
                      if cr_title else 'still 404')
            if dry_run:
                outcome.paper_outcomes.append(PaperOutcome(
                    paper, 'queued_retry', doi=e.doi, method=e.method,
                    detail=f'[dry-run] {reason}'))
                outcomes.append(outcome)
                continue

            new_phase, updated = retry_queue.reschedule_failure(
                e.message_id, e.doi, reason)

            if new_phase == 'investigate':
                # Fast schedule done. Drop straight into the investigate
                # file — the deeper pass runs next tick. The transition
                # itself isn't a digest event; if next tick's investigate
                # sweep resolves the paper the user sees that 'added'
                # event, and if it doesn't, watchlist polling stays
                # silent.
                log(f'FAST EXHAUSTED: {e.doi} ({e.title[:60]}). Moved to '
                    f'pending_verify_investigate.json; deeper pass runs '
                    f'next tick.')
                outcome.paper_outcomes.append(PaperOutcome(
                    paper, 'queued_investigate', doi=e.doi, method=e.method,
                    detail='fast retries exhausted; handed off to investigate'))
            else:
                next_delay_h = retry_queue.RETRY_DELAYS_S[
                    updated.retry_count] // 3600
                log(f'RETRY {updated.retry_count}/'
                    f'{retry_queue.FAST_RETRY_COUNT} failed for {e.doi}: '
                    f'{reason}. Next retry in {next_delay_h}h.')
                outcome.paper_outcomes.append(PaperOutcome(
                    paper, 'queued_retry', doi=e.doi, method=e.method,
                    detail=reason))
            outcomes.append(outcome)
            continue

        # Verified this time. Run the standard post-verify pipeline.
        log(f'RETRY SUCCESS: {e.doi} now verifies '
            f'(after {e.retry_count} prior attempts). Processing as normal add.')
        po = _process_verified_paper(
            paper, e.doi, e.method, already_added_dois, dry_run, fetcher)
        outcome.paper_outcomes.append(po)
        if not dry_run and po.status in {'added', 'duplicate',
                                         'skipped_work_type'}:
            retry_queue.mark_success(e.message_id, e.doi)
        outcomes.append(outcome)

    return outcomes


def _process_investigate_queue(already_added_dois: set[str], dry_run: bool,
                               fetcher: Optional[PdfFetcher]
                               ) -> list[EmailOutcome]:
    """Run the deeper resolution pass on entries in the investigate file.

    Entries land here from two paths:
      1. Fast schedule exhausted (~12 days after first_seen) — first
         investigate pass runs on the very next tick.
      2. Prior investigate pass already missed — weekly silent re-poll
         using the same deeper pass.

    For each due entry, try CrossRef DOI, CrossRef title-search,
    OpenAlex by DOI, and EuropePMC by DOI (via resolver.investigate_doi).
    On a confirmed match — even at a corrected DOI — feed the paper into
    the standard post-verify pipeline. On a miss within the manual
    horizon, silently reschedule for next week. On a miss past the
    horizon (~45 days from first_seen), move the entry to
    pending_verify_manual.json and emit a single needs_manual digest
    event.
    """
    due = retry_queue.due_investigate_entries()
    if not due:
        return []
    log(f'INVESTIGATE QUEUE: {len(due)} entries due '
        f'({len(retry_queue.all_investigate_entries())} total in investigate)')

    outcomes: list[EmailOutcome] = []
    for e in due:
        paper = Paper(
            title=e.title, authors_line=e.authors_line,
            publisher_url=e.publisher_url,
            source_eml='<investigate queue>', alert_author=e.alert_author,
        )
        outcome = EmailOutcome(
            message_id=e.message_id,
            eml_path='<investigate queue>',
            subject=f'INVESTIGATE: {e.subject}',
        )

        if dry_run:
            outcome.paper_outcomes.append(PaperOutcome(
                paper, 'queued_investigate', doi=e.doi, method=e.method,
                detail='[dry-run] would run deeper resolution pass'))
            outcomes.append(outcome)
            continue

        result = investigate_doi(e.doi, e.title, e.authors_line)
        if result.doi:
            log(f'INVESTIGATE SUCCESS: {e.doi} resolved via {result.source} '
                f'(matched title: "{result.matched_title[:60]}"). '
                f'{result.notes}')
            method = e.method
            if result.doi.lower() != e.doi.lower():
                method = f'{e.method}+{result.source}'
                log(f'INVESTIGATE NOTE: DOI corrected '
                    f'{e.doi} -> {result.doi} via {result.source}')
            po = _process_verified_paper(
                paper, result.doi, method,
                already_added_dois, dry_run, fetcher)
            outcome.paper_outcomes.append(po)
            if po.status in {'added', 'duplicate', 'skipped_work_type'}:
                retry_queue.mark_success(e.message_id, e.doi)
            outcomes.append(outcome)
            continue

        next_phase, updated = retry_queue.reschedule_investigate_failure(
            e.message_id, e.doi, result.notes)

        if next_phase == 'manual':
            log(f'INVESTIGATE EXHAUSTED: {e.doi} ({e.title[:60]}) '
                f'unresolved after ~{retry_queue.MANUAL_AFTER_S // 86400}d. '
                f'Moved to pending_verify_manual.json — needs human review.')
            outcome.paper_outcomes.append(PaperOutcome(
                paper, 'needs_manual', doi=e.doi, method=e.method,
                detail=result.notes))
        else:
            log(f'INVESTIGATE: {e.doi} still unresolved '
                f'(age={(time.time() - e.first_seen) / 86400:.0f}d). '
                f'Next deeper pass in '
                f'{retry_queue.INVESTIGATE_INTERVAL_S // 86400}d.')
            # Silent reschedule — no digest event. The watchlist count
            # in the digest queue summary surfaces these in aggregate.
        outcomes.append(outcome)

    return outcomes


def _acquire_scan_lock():
    """Single-instance lock so overlapping launchd firings don't double-scan."""
    fh = open(LOCK_PATH, 'w')
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        return None
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


def run_scan(dry_run: bool):
    """Pull Scholar alerts via IMAP from INBOX + Junk, route each through
    the intake pipeline, and move handled messages to the iCloud Deleted
    Messages folder on the server. No dependency on Mail.app or AppleScript.
    """
    lock = _acquire_scan_lock() if not dry_run else True
    if not lock:
        log('SCAN: another scan is already running; exiting')
        return
    try:
        _run_scan_unlocked(dry_run)
    finally:
        if not dry_run and lock and lock is not True:
            try:
                lock.close()
                os.unlink(LOCK_PATH)
            except Exception:
                pass


def _run_scan_unlocked(dry_run: bool):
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
    handled_messages = []  # every scanned message, moved to Trash regardless of outcome
    fetcher = None if dry_run else PdfFetcher()
    if not dry_run:
        # One-shot legacy migration: pre-watchlist gaveup entries are now
        # handled by the investigate sweep. Safe to call every tick — it's
        # a no-op once the legacy file is gone.
        moved = retry_queue.migrate_legacy_gaveup()
        if moved:
            log(f'MIGRATION: moved {moved} legacy gaveup entries into '
                f'pending_verify_investigate.json')
    try:
        # Retry previously-queued DOIs before the fresh IMAP scan. Running
        # first means any just-indexed DOI is seen by the batch-dedup set
        # before a new alert for the same paper would ask us to add it twice.
        retry_outcomes = _process_retry_queue(added_dois, dry_run, fetcher)
        outcomes.extend(retry_outcomes)
        investigate_outcomes = _process_investigate_queue(
            added_dois, dry_run, fetcher)
        outcomes.extend(investigate_outcomes)

        for m in messages:
            with tempfile.NamedTemporaryFile('w', suffix='.eml', delete=False) as f:
                f.write(m.source)
                tmp_path = f.name
            try:
                outcome = process_eml(tmp_path, added_dois, dry_run, fetcher,
                                       message_id=m.message_id)
                outcomes.append(outcome)
                if not dry_run:
                    handled_messages.append(m)
            finally:
                os.unlink(tmp_path)
    finally:
        if fetcher:
            fetcher.close()

    if not dry_run:
        _emit_digest_events(outcomes)

    if handled_messages:
        try:
            n = move_messages_to_trash(handled_messages)
            log(f'IMAP TRASH: moved {n}/{len(handled_messages)} scanned '
                f'messages to Deleted Messages')
        except Exception as e:
            log(f'WARN: IMAP trash move failed: {e}')

    _maybe_regen_inventory(outcomes)
    _report(outcomes)


# ---------- reporting ----------

def _emit_digest_events(outcomes: list['EmailOutcome']):
    """Record one digest event per paper outcome, and track freshly-
    added papers that still lack a PDF attachment in the backlog.

    The digest replaces the old `failures.log` + retain-in-INBOX signal:
    every scanned email leaves the inbox, and the user learns what intake
    did via a daily digest email. See digest.py.
    """
    for oc in outcomes:
        # Investigate-phase polls that miss intentionally produce an
        # EmailOutcome with no paper_outcomes — the digest count line
        # in digest.py surfaces them in aggregate, so we don't want a
        # per-poll digest event. Anything else gets recorded normally.
        for p in oc.paper_outcomes:
            try:
                digest_state.append(
                    kind='scholar',
                    status=p.status,
                    title=p.paper.title or '',
                    doi=p.doi or '',
                    method=p.method or '',
                    detail=p.detail or '',
                    message_id=oc.message_id,
                    alert_author=oc.subject or '',
                    publisher_url=p.paper.publisher_url or '',
                )
            except Exception as e:
                log(f'WARN: digest_state.append failed: {e}')

            # Track papers that were added (or recognized as duplicates)
            # but still have no attached PDF — either we tried and failed,
            # or we had no candidate URL to try. Reconciliation in digest.py
            # drops entries whose PDFs get attached manually later.
            if (p.status == 'added' and p.doi and not p.pdf_filename
                    and not (p.supersession or '').startswith('dropped')):
                try:
                    ck = pdf_backlog.citekey_for_doi(p.doi)
                    pdf_backlog.add(
                        p.doi,
                        title=p.paper.title or '',
                        citekey=ck,
                        tried=p.pdf_tried or [],
                    )
                except Exception as e:
                    log(f'WARN: pdf_backlog.add failed: {e}')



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
        # Investigate-watchlist misses produce empty paper_outcomes
        # (they're silent by design). Skip those rather than printing
        # an empty per-email block.
        if not oc.paper_outcomes:
            continue
        print(f'\n[msg={oc.message_id or oc.eml_path}] {oc.subject} '
              f'({"clean" if oc.all_clean else "RETAINED"})')
        for p in oc.paper_outcomes:
            tag = p.status.upper()
            print(f'  {tag:26} {p.doi or "-":32} {p.paper.title[:70]}')
            if p.status == 'added':
                if p.pdf_filename:
                    print(f'    pdf: {p.pdf_filename}')
                elif p.pdf_tried:
                    print(f'    pdf: NOT FETCHED — tried {p.pdf_tried}; fetch manually and `glean attach`')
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
                    help='do not modify glean or delete mail; log decisions only')
    args = ap.parse_args()

    if args.eml:
        run_eml(args.eml, args.dry_run)
    elif args.scan:
        run_scan(args.dry_run)
    elif args.add:
        run_add(args.add, args.dry_run)


if __name__ == '__main__':
    main()
