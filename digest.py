#!/usr/bin/env python3
"""Mail the paper_intake daily digest.

Reads digest_events.jsonl, formats a grouped summary (HTML + plain-text
fallback), pipes through msmtp to omiyawaki@icloud.com as
multipart/alternative, and archives the pending file.

No mail is sent if the pending file is empty. Safe to run manually at
any time; also invoked by the com.miyawaki.paper-intake-digest
LaunchAgent (default 08:00 local daily).

Mail transport mirrors ~/.local/bin/llm-heartbeat-watch.sh:
  - msmtp account 'icloud' (smtp.mail.me.com, STARTTLS)
  - From/To: omiyawaki@icloud.com
  - Password in Keychain via passwordeval; Aqua session must be active
"""
from __future__ import annotations

import argparse
import html
import os
import socket
import subprocess
import sys
from datetime import datetime
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import digest_state
import pdf_backlog
import retry_queue
from io_lock import exclusive_file_lock

# Digest emails may be read on any machine, so link to fractus's Tailnet
# address rather than the colocated loopback endpoint. The tailnet IP is used
# (not the MagicDNS name) so the link survives the mini -> fractus rename.
BACKLOG_URL = os.environ.get(
    'PAPER_INTAKE_BACKLOG_URL',
    'http://100.87.52.13:8765/',
)

MAIL_TO = 'omiyawaki@icloud.com'
MAIL_FROM = 'omiyawaki@icloud.com'
MSMTP = '/opt/homebrew/bin/msmtp'

# Ordering for per-bucket detail sections — noteworthy stuff first.
PRIORITY = [
    ('scholar', 'needs_manual'),
    ('scholar', 'added'),
    ('rss', 'added'),
    ('scholar', 'failed_unknown_publisher'),
    ('scholar', 'failed_error'),
    ('scholar', 'failed_verify'),
    ('rss', 'save_failed'),
    ('rss', 'filter_failed'),
    ('scholar', 'queued_retry'),
    ('scholar', 'queued_investigate'),
    ('rss', 'maybe'),
    ('scholar', 'duplicate'),
    ('rss', 'skip'),
    ('rss', 'no_doi'),
    ('scholar', 'skipped_abstract'),
    ('scholar', 'skipped_nonpub'),
    ('scholar', 'skipped_work_type'),
    ('scholar', 'skipped_preprint'),
]

# Status → (semantic_class, glyph, summary-label). The semantic class
# maps onto Apple's system color palette with light/dark variants; the
# actual hex values live in _THEME_CSS below. Glyph + label are shared
# across modes.
STATUS_STYLE = {
    'added':                     ('ok',    '✓', 'added'),
    'failed_unknown_publisher':  ('bad',   '✗', 'unknown pub'),
    'failed_error':              ('bad',   '✗', 'error'),
    'failed_verify':             ('bad',   '✗', 'verify fail'),
    'needs_manual':              ('bad',   '🔍', 'needs review'),
    'save_failed':               ('bad',   '✗', 'save fail'),
    'filter_failed':             ('warn',  '!', 'filter err'),
    'queued_retry':              ('warn',  '⏳', 'queued'),
    'queued_investigate':        ('warn',  '⏳', 'investigating'),
    'maybe':                     ('warn',  '?', 'maybe'),
    'duplicate':                 ('muted', '=', 'dup'),
    'skip':                      ('muted', '·', 'skip'),
    'skipped_abstract':          ('muted', '·', 'abstract'),
    'skipped_nonpub':            ('muted', '·', 'nonpub'),
    'skipped_work_type':         ('muted', '·', 'work type'),
    'skipped_preprint':          ('muted', '·', 'preprint'),
    'no_doi':                    ('muted', '?', 'no-doi'),
}
DEFAULT_STYLE = ('muted', '·', '')


def _style_for(status: str) -> tuple[str, str, str]:
    return STATUS_STYLE.get(status, DEFAULT_STYLE)


def _doi_link(doi: str) -> str:
    """Return a canonical resolver URL for a DOI-shaped identifier,
    or empty string if we can't confidently build one."""
    if not doi:
        return ''
    if doi.startswith('10.'):
        return f'https://doi.org/{doi}'
    return ''


# ---------- plain-text fallback ----------

def _watchlist_stats() -> dict:
    """Snapshot of the verification-queue state. We surface counts (not
    individual papers) so the user notices growth without re-reading the
    same titles every day."""
    fast = len(retry_queue.all_entries())
    investigate = len(retry_queue.all_investigate_entries())
    manual = len(retry_queue.all_manual_entries())
    return {'fast': fast, 'investigate': investigate, 'manual': manual}


def _fmt_text(events: list[dict]) -> str:
    buckets: dict[tuple, list[dict]] = {}
    for e in events:
        key = (e.get('kind', '?'), e.get('status', '?'))
        buckets.setdefault(key, []).append(e)

    lines: list[str] = []
    lines.append(f'paper_intake digest — {len(events)} event(s) since last digest')
    lines.append(f'Host: {socket.gethostname()}')
    if events:
        span = f'{events[0].get("ts", "?")} → {events[-1].get("ts", "?")}'
        lines.append(f'Span: {span}')
    lines.append('')

    wl = _watchlist_stats()
    if wl['fast'] or wl['investigate'] or wl['manual']:
        lines.append('Verification queue:')
        if wl['fast']:
            lines.append(f'  fast retry      {wl["fast"]:3} '
                         f'(within first ~12d, hourly to weekly CrossRef checks)')
        if wl['investigate']:
            lines.append(f'  investigate     {wl["investigate"]:3} '
                         f'(deeper pass: CrossRef title-search + OpenAlex '
                         f'+ EuropePMC, weekly silent polls up to ~45d)')
        if wl['manual']:
            lines.append(f'  needs your eyes {wl["manual"]:3} '
                         f'(see pending_verify_manual.json)')
        lines.append('')

    lines.append('Summary:')
    for key in sorted(buckets):
        kind, status = key
        lines.append(f'  {kind:8} {status:28} {len(buckets[key])}')
    lines.append('')

    ordered = [k for k in PRIORITY if k in buckets]
    ordered += [k for k in sorted(buckets) if k not in ordered]

    for key in ordered:
        kind, status = key
        items = buckets[key]
        lines.append(f'=== {kind} / {status} ({len(items)}) ===')
        for e in items:
            title = e.get('title') or '(no title)'
            lines.append(f'- {title[:100]}')
            doi = e.get('doi') or ''
            alert = e.get('alert_author') or ''
            method = e.get('method') or ''
            pub_url = e.get('publisher_url') or ''
            detail = e.get('detail') or ''
            if doi:
                lines.append(f'    doi: {doi}')
            if alert:
                lines.append(f'    alert: {alert}')
            if method:
                lines.append(f'    method: {method}')
            if pub_url and status == 'failed_unknown_publisher':
                lines.append(f'    url: {pub_url}')
            if detail:
                lines.append(f'    detail: {detail[:240]}')
        lines.append('')

    return '\n'.join(lines)


# ---------- HTML ----------

def _esc(s: str) -> str:
    return html.escape(s or '', quote=True)


def _summary_strip(buckets: dict[tuple, list[dict]]) -> str:
    """One-line colored badges summarizing counts. Status order follows
    PRIORITY so the eye lands on the important ones first."""
    # Collapse across kind: one badge per status, summing scholar+rss.
    per_status: dict[str, int] = {}
    for (_, status), items in buckets.items():
        per_status[status] = per_status.get(status, 0) + len(items)

    priority_statuses = [s for (_, s) in PRIORITY]
    ordered = [s for s in priority_statuses if s in per_status]
    ordered += [s for s in per_status if s not in ordered]
    # Dedup while preserving order.
    seen = set()
    ordered = [s for s in ordered if not (s in seen or seen.add(s))]

    parts = []
    for status in ordered:
        cls, glyph, label = _style_for(status)
        if not label:
            label = status
        count = per_status[status]
        parts.append(
            f'<span class="pill pill-{cls}" '
            f'style="display:inline-block;padding:3px 10px;margin:2px 4px 2px 0;'
            f'color:#ffffff;border-radius:12px;'
            f'font-size:12px;font-weight:600;white-space:nowrap;">'
            f'{_esc(glyph)} {count} {_esc(label)}</span>'
        )
    return ''.join(parts)


def _entry_html(e: dict, status: str) -> str:
    title = _esc(e.get('title') or '(no title)')
    doi = e.get('doi') or ''
    alert = e.get('alert_author') or ''
    method = e.get('method') or ''
    pub_url = e.get('publisher_url') or ''
    detail = e.get('detail') or ''
    kind = e.get('kind') or ''

    link = _doi_link(doi) or pub_url
    title_html = (
        f'<a href="{_esc(link)}" class="t-title">{title}</a>'
        if link else f'<span class="t-default">{title}</span>'
    )

    chips = []
    if doi:
        resolver = _doi_link(doi)
        doi_inner = (
            f'<a href="{_esc(resolver)}" class="link">{_esc(doi)}</a>'
            if resolver else f'<span class="t-default">{_esc(doi)}</span>'
        )
        chips.append(
            f'<span class="chip" style="display:inline-block;font-family:\'SF Mono\',Monaco,Consolas,monospace;'
            f'font-size:11px;padding:1px 6px;margin-right:6px;border-radius:4px;">{doi_inner}</span>'
        )
    if alert and kind == 'scholar':
        chips.append(
            f'<span class="t-muted" style="font-size:11px;margin-right:6px;">'
            f'alert: {_esc(alert)}</span>'
        )
    if method and method != 'rss':
        chips.append(
            f'<span class="t-muted" style="font-size:11px;margin-right:6px;">'
            f'via {_esc(method)}</span>'
        )

    meta_line = ''.join(chips)

    # Special: for unknown-publisher entries, the publisher URL IS the
    # useful action (to extend publishers.json), so surface it prominently.
    extra = ''
    if status == 'failed_unknown_publisher' and pub_url:
        extra = (
            f'<div style="font-size:11px;margin-top:3px;">'
            f'<a href="{_esc(pub_url)}" class="link" style="word-break:break-all;">'
            f'{_esc(pub_url)}</a></div>'
        )

    detail_html = ''
    if detail:
        detail_html = (
            f'<div class="t-muted" style="font-size:11px;margin-top:3px;">'
            f'{_esc(detail[:240])}</div>'
        )

    meta_html = (
        f'<div style="margin-top:4px;">{meta_line}</div>' if meta_line else ''
    )
    return (
        f'<div class="entry" style="padding:8px 0;">'
        f'<div style="font-weight:600;font-size:14px;line-height:1.35;">{title_html}</div>'
        f'{meta_html}'
        f'{extra}'
        f'{detail_html}'
        f'</div>'
    )


def _section_html(key: tuple, items: list[dict]) -> str:
    kind, status = key
    cls, glyph, _ = _style_for(status)
    header = (
        f'<h2 class="accent accent-{cls}" '
        f'style="font-size:13px;font-weight:600;margin:24px 0 6px 0;'
        f'padding:4px 10px;border-left-style:solid;border-left-width:4px;'
        f'text-transform:uppercase;letter-spacing:0.05em;">'
        f'{_esc(glyph)} {_esc(kind)} · {_esc(status)} · {len(items)}</h2>'
    )
    body = ''.join(_entry_html(e, status) for e in items)
    return header + body


# Theme-aware colors live in a <style> block. Apple Mail preserves
# <style> and honors prefers-color-scheme when color-scheme meta is set.
#
# Semantic palette comes from Apple's system color tokens:
#   - light mode uses the "accessible" (darker) variants so white text
#     on a filled pill meets readable contrast
#   - dark mode uses systemColor dark variants for the expected pop on
#     a dark background (brighter green/red/orange)
# Source: Apple Human Interface Guidelines → Color → System colors.
_THEME_CSS = """
  body, .t-default, .t-title {
    color: #1f1f1f;
    background-color: transparent;
  }
  .t-muted { color: #6e6e73; }
  .t-title { text-decoration: none; }
  .link, a.link { color: #0066cc; text-decoration: none; }
  .chip { background: rgba(127,127,127,0.12); }
  .entry { border-bottom: 1px solid rgba(127,127,127,0.18); }

  .pill-ok    { background: #1f883d; }
  .pill-bad   { background: #c72c1c; }
  .pill-warn  { background: #b8570f; }
  .pill-muted { background: #6e6e73; }

  .accent-ok    { color: #1f883d; border-left-color: #1f883d; }
  .accent-bad   { color: #c72c1c; border-left-color: #c72c1c; }
  .accent-warn  { color: #b8570f; border-left-color: #b8570f; }
  .accent-muted { color: #6e6e73; border-left-color: #6e6e73; }

  @media (prefers-color-scheme: dark) {
    body, .t-default, .t-title { color: #e8eaed !important; }
    .t-muted { color: #aeaeb2 !important; }
    .link, a.link { color: #0a84ff !important; }
    .chip { background: rgba(200,200,200,0.18) !important; }
    .entry { border-bottom-color: rgba(200,200,200,0.18) !important; }

    .pill-ok    { background: #30d158 !important; }
    .pill-bad   { background: #ff453a !important; }
    .pill-warn  { background: #ff9f0a !important; }
    .pill-muted { background: #98989f !important; }

    .accent-ok    { color: #30d158 !important; border-left-color: #30d158 !important; }
    .accent-bad   { color: #ff453a !important; border-left-color: #ff453a !important; }
    .accent-warn  { color: #ff9f0a !important; border-left-color: #ff9f0a !important; }
    .accent-muted { color: #98989f !important; border-left-color: #98989f !important; }
  }
"""


def _backlog_line_html() -> str:
    """One-line prompt below the summary pills: '⚠ N papers need PDFs — view backlog →'.
    Returns empty string when the backlog is empty."""
    n = pdf_backlog.count()
    if n == 0:
        return ''
    return (
        f'<div style="margin:10px 0 6px 0;">'
        f'<span class="accent-warn" style="font-weight:600;">'
        f'⚠ {n} paper{"s" if n != 1 else ""} need PDF{"s" if n != 1 else ""}</span>'
        f'<span class="t-muted"> — </span>'
        f'<a href="{_esc(BACKLOG_URL)}" class="link" style="font-weight:600;">'
        f'view backlog →</a>'
        f'</div>'
    )


def _watchlist_line_html() -> str:
    """One-line snapshot of the verification-queue state. Empty if the
    queue is empty across all phases."""
    wl = _watchlist_stats()
    total = wl['fast'] + wl['investigate'] + wl['manual']
    if total == 0:
        return ''
    parts = []
    if wl['fast']:
        parts.append(f'<span class="t-muted">⏳ {wl["fast"]} fast</span>')
    if wl['investigate']:
        parts.append(
            f'<span class="accent-warn" style="font-weight:600;">'
            f'🔍 {wl["investigate"]} investigating</span>'
        )
    if wl['manual']:
        parts.append(
            f'<span class="accent-bad" style="font-weight:600;">'
            f'⚠ {wl["manual"]} need{"s" if wl["manual"] == 1 else ""} your eyes</span>'
        )
    return (
        f'<div style="margin:6px 0 6px 0;font-size:12px;">'
        f'<span class="t-muted">verification queue: </span>'
        + ' &middot; '.join(parts)
        + '</div>'
    )


def _fmt_html(events: list[dict]) -> str:
    buckets: dict[tuple, list[dict]] = {}
    for e in events:
        key = (e.get('kind', '?'), e.get('status', '?'))
        buckets.setdefault(key, []).append(e)

    span = ''
    if events:
        span = f'{events[0].get("ts", "?")} → {events[-1].get("ts", "?")}'

    ordered = [k for k in PRIORITY if k in buckets]
    ordered += [k for k in sorted(buckets) if k not in ordered]

    sections = ''.join(_section_html(k, buckets[k]) for k in ordered)
    summary = _summary_strip(buckets) if buckets else ''
    backlog_line = _backlog_line_html()
    watchlist_line = _watchlist_line_html()

    host = _esc(socket.gethostname())

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<title>paper_intake digest</title>
<style>{_THEME_CSS}</style>
</head>
<body style="margin:0;padding:16px 14px;font-family:-apple-system,BlinkMacSystemFont,'SF Pro Text','Helvetica Neue',Arial,sans-serif;font-size:14px;line-height:1.5;">
<div style="max-width:720px;margin:0 auto;">
  <h1 style="font-size:18px;font-weight:600;margin:0 0 2px 0;">paper_intake digest</h1>
  <div class="t-muted" style="font-size:12px;margin-bottom:14px;">
    {len(events)} event(s) · host {host} · {_esc(span)}
  </div>
  <div style="margin-bottom:6px;">{summary}</div>
  {backlog_line}
  {watchlist_line}
  {sections}
  <div class="t-muted" style="margin-top:32px;font-size:11px;">
    Sent by digest.py on {host}. Pending events archived to
    <code style="font-family:'SF Mono',Monaco,Consolas,monospace;">digest_archive/</code>.
  </div>
</div>
</body>
</html>
"""


# ---------- transport ----------

def _send(subject: str, text_body: str, html_body: str) -> None:
    msg = MIMEMultipart('alternative')
    msg['Subject'] = subject
    msg['From'] = MAIL_FROM
    msg['To'] = MAIL_TO
    msg.attach(MIMEText(text_body, 'plain', 'utf-8'))
    msg.attach(MIMEText(html_body, 'html', 'utf-8'))

    try:
        r = subprocess.run(
            [MSMTP, '-a', 'icloud', MAIL_TO],
            input=msg.as_string(), text=True, capture_output=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f'msmtp timed out after 120s: {exc}') from exc
    if r.returncode != 0:
        raise RuntimeError(
            f'msmtp failed rc={r.returncode}: {r.stderr.strip()[:300]}'
        )


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument('--dry-run', action='store_true',
                    help='print plain-text body to stdout; do not send or rotate')
    ap.add_argument('--dry-run-html', action='store_true',
                    help='print HTML body to stdout; do not send or rotate')
    ap.add_argument('--force-empty', action='store_true',
                    help='send even if there are zero events (smoke test)')
    args = ap.parse_args(argv)

    if args.dry_run or args.dry_run_html:
        events = digest_state.read_pending()
        if not events:
            print('(no pending events)')
            return 0
        print(_fmt_html(events) if args.dry_run_html else _fmt_text(events))
        return 0

    # Reconcile the PDF backlog against glean before we count/render it,
    # so manually-attached PDFs drop off today's digest.
    try:
        pdf_backlog.reconcile()
    except Exception:
        pass

    with exclusive_file_lock(digest_state.DIGEST_PATH):
        events = digest_state.read_pending()
        backlog_n = pdf_backlog.count()

        # Skip the send only if there's nothing of interest at all — no new
        # events AND no outstanding backlog. --force-empty overrides this for
        # smoke tests.
        if not events and backlog_n == 0 and not args.force_empty:
            return 0

        # Always render the full skeleton so the backlog section + summary
        # show up even when no events fired since the last digest. With a
        # backfilled backlog (e.g. after a one-time glean sweep), this is
        # the whole point of sending.
        text_body = _fmt_text(events)
        html_body = _fmt_html(events)
        host = socket.gethostname().split('.')[0]

        subject_bits = []
        if events:
            subject_bits.append(f'{len(events)} event(s)')
        if backlog_n:
            subject_bits.append(f'{backlog_n} PDFs needed')
        if not subject_bits:
            subject_bits.append('no activity')
        subject = (
            f'[{host}-intake] {" · ".join(subject_bits)} — '
            f'{datetime.now().strftime("%Y-%m-%d")}'
        )

        fingerprint = digest_state.pending_fingerprint()
        already_sent = (
            bool(fingerprint)
            and fingerprint == digest_state.sent_fingerprint()
        )
        if not already_sent:
            _send(subject, text_body, html_body)
            digest_state.mark_sent(fingerprint)
        archive = digest_state.rotate_unlocked()
        if archive:
            print(f'Sent digest ({len(events)} events). Archived to {archive}')
        else:
            print(f'Sent digest ({len(events)} events). Nothing to archive.')
        return 0


if __name__ == '__main__':
    sys.exit(main())
