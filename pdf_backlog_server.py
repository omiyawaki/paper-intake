#!/usr/bin/env python3
"""HTTP server that renders the paper_intake PDF backlog and accepts
drag-and-drop uploads to attach PDFs.

Runs as a KeepAlive LaunchAgent on mini. Binds 0.0.0.0:8765 so the email
link works from any host reachable over Tailscale. Also exposes
/api/archive-queue for the mini archive worker (Sci-Hub/LibGen/AA).

Routes:
  GET  /             — rendered HTML list + drop zones
  GET  /pdf-backlog  — alias
  GET  /health       — liveness probe
  POST /attach       — multipart form: file=<pdf>, citekey=<optional>
                       If citekey present: force-attach to that entry.
                       Else: extract DOI from first pages, match against
                       backlog, attach if matched.
  POST /api/library/delete — form: citekey=<required>, doi=<optional>,
                             title=<optional>. Runs `glean rm`, drops the
                             matching pdf_backlog entry, and logs a skip
                             decision when a DOI is present.

Security posture: read-only listing + upload endpoint. No auth. Binds
to all interfaces, but mini is reachable only through the user's LAN and
Tailnet, and the backlog JSON has no secrets. Uploads are capped at 200 MB and must
pass a %PDF- magic-byte check before we'll run them through pdftotext
or glean.
"""
from __future__ import annotations

import html as _html
import http.server
import gzip
import hashlib
import json
import os
import queue as _queue
import re
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs as _parse_qs, urlparse as _urlparse

sys.path.insert(0, str(Path(__file__).parent))
import pdf_backlog
import review_queue
import decisions as decisions_log
import author_proposals
from glean_backend import GLEAN_LIBRARY, GLEAN_RUNNER, glean_delete, glean_subprocess_env
from io_lock import KeyedLocks, OnceGuard, OperationGate

WORKER_PY = str(Path(__file__).parent / 'worker.py')
REVIEW_ADD_WORKER_TIMEOUT_S = 600


def _entry_for_doi(doi: str) -> dict:
    """Find the review-queue entry for a DOI (case-insensitive). Returns
    {} if not present — used to source title + filter reasoning when
    logging the user's decision."""
    if not doi:
        return {}
    target = review_queue.canonicalize_doi(doi)
    for e in review_queue.parse():
        if review_queue.canonicalize_doi(e.get('doi', '')) == target:
            return e
    return {}

PORT = 8765
BIND = '0.0.0.0'

MAX_UPLOAD_BYTES = 200 * 1024 * 1024  # 200 MB ceiling — matches frontend.py.
# Rare-but-legitimate uploads (e.g., NCA4 ~190 MB once Wayback is mirrored,
# IPCC AR6 WG1 ~250 MB) need a higher cap. /attach?large=1 lifts the ceiling
# to 2 GiB; deliberate operator override, not exposed to the in-app uploader.
MAX_UPLOAD_BYTES_LARGE = 2 * 1024 * 1024 * 1024
# Some Wiley-distributed articles bundle source code or supplementary data
# inside the PDF and routinely exceed 100 MB (Redelsperger 2026 in QJ was
# 177 MB this session); the old 50 MB ceiling 413'd them.
UPLOAD_DIR = Path('/tmp/paper_intake_uploads')
UPLOAD_DIR.mkdir(exist_ok=True)

PDFTOTEXT = '/opt/homebrew/bin/pdftotext'
PDFINFO = '/opt/homebrew/bin/pdfinfo'

DOI_REGEX = re.compile(r'\b10\.\d{4,9}/[-._;()/:A-Z0-9]+', re.IGNORECASE)

# Repository / data DOI prefixes that occasionally appear in article PDFs
# (cited datasets, deposited code, software releases). They are valid DOIs
# but are never the host article's own DOI, so anchoring an /attach match
# to one drops the wrong PDF on the wrong record. Keep the list focused on
# prefixes we've actually seen mis-extract; broaden as needed.
_DATASET_DOI_PREFIXES: set[str] = {
    '10.5281',   # Zenodo
    '10.24381',  # Copernicus Climate Data Store
    '10.7289',   # NOAA NCEI
    '10.6084',   # figshare
    '10.17605',  # OSF
    '10.5061',   # Dryad
    '10.7910',   # Harvard Dataverse
    '10.1594',   # PANGAEA
    '10.5067',   # NASA EOSDIS DAACs
}


# ---------- CSS ----------

THEME_CSS = """
  body {
    margin: 0; padding: 24px 16px;
    font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Text',
                 'Helvetica Neue', Arial, sans-serif;
    font-size: 14px; line-height: 1.5;
  }
  .wrap { max-width: 900px; margin: 0 auto; }
  h1 { font-size: 20px; font-weight: 600; margin: 0 0 4px 0; }
  .t-default { color: #1f1f1f; }
  .t-muted { color: #6e6e73; }
  .link, a.link { color: #0066cc; text-decoration: none; }
  .link:hover, a.link:hover { text-decoration: underline; }
  .chip { background: rgba(127,127,127,0.12); border-radius: 4px; }

  .pill-warn { background: #b8570f; color: #fff;
               display: inline-block; padding: 3px 10px;
               border-radius: 12px; font-size: 12px; font-weight: 600; }
  .pill-ok { background: #1f883d; color: #fff;
             display: inline-block; padding: 3px 10px;
             border-radius: 12px; font-size: 12px; font-weight: 600; }

  .dropzone {
    border: 2px dashed rgba(127,127,127,0.4);
    border-radius: 10px;
    padding: 24px 16px;
    margin: 18px 0;
    text-align: center;
    transition: all 0.12s ease;
    color: #6e6e73;
    font-size: 13px;
  }
  .dropzone.drag-over {
    border-color: #1f883d;
    background: rgba(31,136,61,0.08);
    color: #1f883d;
  }

  .entry {
    padding: 14px 12px;
    border: 1px solid rgba(127,127,127,0.18);
    border-radius: 8px;
    margin: 8px 0;
    transition: all 0.12s ease;
  }
  .entry.drag-over {
    border-color: #1f883d;
    background: rgba(31,136,61,0.08);
  }
  .title { font-weight: 600; font-size: 15px; line-height: 1.3; }
  .meta { margin-top: 6px; font-size: 12px; }
  .mono { font-family: 'SF Mono', Monaco, Consolas, monospace; }
  .mono-small {
    font-family: 'SF Mono', Monaco, Consolas, monospace;
    font-size: 11px; padding: 1px 6px;
  }
  code.cmd {
    display: block; padding: 8px 10px; margin-top: 6px;
    font-family: 'SF Mono', Monaco, Consolas, monospace;
    font-size: 12px; background: rgba(127,127,127,0.10);
    border-radius: 6px; white-space: pre-wrap; word-break: break-all;
  }

  #toast {
    position: fixed; top: 16px; right: 16px;
    min-width: 260px; max-width: 480px;
    padding: 10px 14px;
    border-radius: 8px;
    font-size: 13px; font-weight: 500;
    box-shadow: 0 4px 14px rgba(0,0,0,0.15);
    opacity: 0; transform: translateY(-6px);
    transition: opacity 0.18s ease, transform 0.18s ease;
    pointer-events: none;
    z-index: 100;
  }
  #toast.show { opacity: 1; transform: translateY(0); }
  #toast.ok   { background: #1f883d; color: #fff; }
  #toast.err  { background: #c72c1c; color: #fff; }
  #toast.info { background: #5f6368; color: #fff; }

  .progress {
    margin-top: 10px;
    height: 22px;
    background: rgba(127,127,127,0.18);
    border-radius: 11px;
    overflow: hidden;
    position: relative;
  }
  .progress-bar {
    height: 100%;
    background: #0066cc;
    width: 0%;
    transition: width 0.12s linear;
  }
  .progress-bar.indeterminate {
    width: 100% !important;
    background: linear-gradient(90deg,
      rgba(0,102,204,0.55) 0%,
      #0066cc 50%,
      rgba(0,102,204,0.55) 100%);
    background-size: 200% 100%;
    animation: indet-slide 1.1s linear infinite;
  }
  .progress-bar.ok   { background: #1f883d !important; }
  .progress-bar.err  { background: #c72c1c !important; }
  .progress-text {
    position: absolute; inset: 0;
    display: flex; align-items: center; justify-content: center;
    font-size: 11px; font-weight: 600;
    color: #fff;
    text-shadow: 0 1px 2px rgba(0,0,0,0.35);
    letter-spacing: 0.02em;
    white-space: nowrap;
    padding: 0 8px;
    pointer-events: none;
  }
  @keyframes indet-slide {
    0%   { background-position: 200% 0; }
    100% { background-position: -200% 0; }
  }

  @media (prefers-color-scheme: dark) {
    body { background: #1c1c1e; }
    .t-default { color: #e8eaed !important; }
    .t-muted { color: #aeaeb2 !important; }
    .link, a.link { color: #0a84ff !important; }
    .chip { background: rgba(200,200,200,0.18) !important; }
    .entry { border-color: rgba(200,200,200,0.18) !important; }
    .dropzone { border-color: rgba(200,200,200,0.3) !important; color: #aeaeb2 !important; }
    code.cmd { background: rgba(200,200,200,0.10) !important; }

    .pill-warn { background: #ff9f0a !important; color: #1c1c1e !important; }
    .pill-ok   { background: #30d158 !important; color: #1c1c1e !important; }

    .dropzone.drag-over {
      border-color: #30d158 !important;
      background: rgba(48,209,88,0.12) !important;
      color: #30d158 !important;
    }
    .entry.drag-over {
      border-color: #30d158 !important;
      background: rgba(48,209,88,0.10) !important;
    }

    #toast.ok  { background: #30d158 !important; color: #1c1c1e !important; }
    #toast.err { background: #ff453a !important; color: #ffffff !important; }
    #toast.info { background: #8e8e93 !important; color: #1c1c1e !important; }

    .progress { background: rgba(200,200,200,0.18) !important; }
    .progress-bar { background: #0a84ff !important; }
    .progress-bar.indeterminate {
      background: linear-gradient(90deg,
        rgba(10,132,255,0.55) 0%,
        #0a84ff 50%,
        rgba(10,132,255,0.55) 100%) !important;
      background-size: 200% 100% !important;
    }
    .progress-bar.ok  { background: #30d158 !important; }
    .progress-bar.err { background: #ff453a !important; }
  }
"""

DROP_JS = """
(function() {
  const toast = document.getElementById('toast');
  function showToast(msg, kind) {
    toast.textContent = msg;
    toast.className = 'show ' + (kind || 'info');
    setTimeout(() => { toast.className = (kind || 'info'); }, 4200);
  }
  function prevent(e) { e.preventDefault(); e.stopPropagation(); }

  function humanBytes(n) {
    if (n < 1024) return n + ' B';
    if (n < 1024*1024) return (n / 1024).toFixed(0) + ' KB';
    return (n / 1048576).toFixed(1) + ' MB';
  }

  // Create (or reuse) a progress bar inside the given target element.
  function ensureProgressEl(targetEl) {
    let p = targetEl.querySelector('.progress');
    if (p) return p;
    p = document.createElement('div');
    p.className = 'progress';
    p.innerHTML = '<div class="progress-bar"></div><div class="progress-text"></div>';
    targetEl.appendChild(p);
    return p;
  }
  function setProgress(p, pct, text, klass) {
    const bar = p.querySelector('.progress-bar');
    const txt = p.querySelector('.progress-text');
    bar.className = 'progress-bar' + (klass ? ' ' + klass : '');
    if (pct != null) bar.style.width = pct + '%';
    txt.textContent = text || '';
  }
  function clearProgress(p) {
    if (p && p.parentNode) p.parentNode.removeChild(p);
  }

  function upload(file, citekey, targetEl) {
    if (!file || !/\\.pdf$/i.test(file.name)) {
      showToast('Not a PDF: ' + (file ? file.name : '(no file)'), 'err');
      return;
    }
    const progressEl = ensureProgressEl(targetEl);
    setProgress(progressEl, 0, 'Uploading ' + humanBytes(file.size) + '…');

    const fd = new FormData();
    fd.append('file', file);
    if (citekey) fd.append('citekey', citekey);

    const xhr = new XMLHttpRequest();
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      const pct = (e.loaded / e.total) * 100;
      setProgress(progressEl, pct,
        'Uploading ' + Math.round(pct) + '% · ' +
        humanBytes(e.loaded) + ' / ' + humanBytes(e.total));
    };
    xhr.upload.onload = () => {
      // Body sent; server is now extracting DOI + attaching.
      setProgress(progressEl, 100, 'Processing…', 'indeterminate');
    };
    xhr.onload = () => {
      let j = {};
      try { j = JSON.parse(xhr.responseText); } catch (_) {}
      if (j.ok) {
        setProgress(progressEl, 100, 'Attached to ' + j.citekey + ' ✓', 'ok');
        showToast('Attached to ' + j.citekey + ' ✓', 'ok');
        setTimeout(() => location.reload(), 900);
        return;
      }
      let msg;
      if (j.error === 'unmatched' && j.extracted_doi) {
        msg = 'No backlog entry matches DOI ' + j.extracted_doi +
              '. Drop on a specific entry to force-attach.';
      } else if (j.error === 'no_doi') {
        msg = 'No DOI found in this PDF. Drop on a specific entry to attach manually.';
      } else if (j.error === 'truncated_upload') {
        msg = 'Upload truncated (' + j.detail + '). Retry — probably a stall.';
      } else if (j.error === 'incomplete_multipart') {
        msg = 'Upload incomplete. Retry — the browser closed the request early.';
      } else if (j.error === 'not_a_pdf') {
        msg = 'File is not a valid PDF.';
      } else {
        msg = 'Attach failed: ' + (j.detail || j.error || 'unknown');
      }
      setProgress(progressEl, 100, msg, 'err');
      showToast(msg, 'err');
      setTimeout(() => clearProgress(progressEl), 6000);
    };
    xhr.onerror = () => {
      setProgress(progressEl, 100, 'Upload failed (network)', 'err');
      showToast('Upload failed: network error', 'err');
      setTimeout(() => clearProgress(progressEl), 6000);
    };
    xhr.onabort = () => {
      setProgress(progressEl, 100, 'Upload aborted', 'err');
      setTimeout(() => clearProgress(progressEl), 4000);
    };
    xhr.open('POST', '/attach');
    xhr.send(fd);
  }

  // Global dropzone: auto-match by DOI
  const gz = document.getElementById('drop-global');
  if (gz) {
    ['dragenter','dragover'].forEach(evt => gz.addEventListener(evt, e => {
      prevent(e); gz.classList.add('drag-over');
    }));
    ['dragleave','dragend','drop'].forEach(evt => gz.addEventListener(evt, e => {
      gz.classList.remove('drag-over');
    }));
    gz.addEventListener('drop', e => {
      prevent(e);
      const f = e.dataTransfer.files[0];
      upload(f, null, gz);
    });
  }

  // Per-entry dropzones: force attach to that citekey
  document.querySelectorAll('.entry').forEach(el => {
    const ck = el.dataset.citekey;
    if (!ck) return;
    ['dragenter','dragover'].forEach(evt => el.addEventListener(evt, e => {
      prevent(e); el.classList.add('drag-over');
    }));
    ['dragleave','dragend','drop'].forEach(evt => el.addEventListener(evt, e => {
      el.classList.remove('drag-over');
    }));
    el.addEventListener('drop', e => {
      prevent(e);
      const f = e.dataTransfer.files[0];
      upload(f, ck, el);
    });
  });

  // Swallow drops landing anywhere else so the browser doesn't navigate.
  window.addEventListener('dragover', e => e.preventDefault());
  window.addEventListener('drop', e => e.preventDefault());
})();
"""


# ---------- rendering ----------

def _esc(s: str) -> str:
    return _html.escape(s or '', quote=True)


def _doi_link(doi: str) -> str:
    if not doi:
        return ''
    if doi.startswith('10.'):
        return f'https://doi.org/{doi}'
    return ''


def _format_age(iso_ts: str) -> str:
    if not iso_ts:
        return ''
    try:
        dt = datetime.strptime(iso_ts, '%Y-%m-%dT%H:%M:%SZ').replace(
            tzinfo=timezone.utc)
    except ValueError:
        return ''
    delta = datetime.now(timezone.utc) - dt
    days = delta.days
    if days <= 0:
        hours = delta.seconds // 3600
        return f'{hours}h ago' if hours else 'just now'
    if days < 7:
        return f'{days}d ago'
    if days < 60:
        return f'{days // 7}w ago'
    return f'{days // 30}mo ago'


def _entry_html(e: dict) -> str:
    title = _esc(e.get('title') or '(no title)')
    doi = e.get('doi') or ''
    citekey = e.get('citekey') or ''
    tried = e.get('tried') or []
    added_at = e.get('added_at') or ''

    doi_url = _doi_link(doi)
    title_html = (
        f'<a href="{_esc(doi_url)}" target="_blank" class="link t-default">{title}</a>'
        if doi_url else title
    )

    chips = []
    if doi:
        chips.append(
            f'<span class="chip mono-small">'
            f'<a href="{_esc(doi_url)}" target="_blank" class="link">'
            f'{_esc(doi)}</a></span>'
        )
    if citekey:
        chips.append(
            f'<span class="t-muted" style="margin-left:10px;">'
            f'citekey <span class="mono">{_esc(citekey)}</span></span>'
        )
    if added_at:
        chips.append(
            f'<span class="t-muted" style="margin-left:10px;">'
            f'queued {_esc(_format_age(added_at))}</span>'
        )
    if tried:
        chips.append(
            f'<span class="t-muted" style="margin-left:10px;">'
            f'tried: {_esc(", ".join(tried))}</span>'
        )

    return (
        f'<div class="entry" data-citekey="{_esc(citekey)}" data-doi="{_esc(doi)}">'
        f'<div class="title">{title_html}</div>'
        f'<div class="meta">{"".join(chips)}</div>'
        f'<div class="t-muted" style="margin-top:6px;font-size:11px;">'
        f'Drop a PDF here to attach it to this entry.</div>'
        f'</div>'
    )


def render_page() -> str:
    entries = pdf_backlog.list_entries()
    n = len(entries)
    host = _esc('mini')

    if n == 0:
        body_inner = (
            '<div style="margin-top:24px;">'
            '<span class="pill-ok">✓ 0</span>'
            '<span class="t-muted" style="margin-left:10px;">'
            'Backlog is empty. Every indexed Glean record has a readable PDF.'
            '</span></div>'
        )
    else:
        pill = f'<span class="pill-warn">⚠ {n}</span>'
        intro = (
            f'<div style="margin-top:6px;margin-bottom:6px;">'
            f'{pill}'
            f'<span class="t-muted" style="margin-left:10px;">'
            f'paper(s) added to glean but still need a PDF. Drop on the '
            f'zone below for auto-match by DOI, or on a specific entry '
            f'to force-attach.'
            f'</span></div>'
        )
        global_zone = (
            '<div id="drop-global" class="dropzone">'
            'Drop a PDF here — we\'ll extract the DOI and attach it to the '
            'matching backlog entry.'
            '</div>'
        )
        body_inner = intro + global_zone + ''.join(_entry_html(e) for e in entries)

    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>paper_intake — PDF backlog</title>
<style>{THEME_CSS}</style>
</head>
<body>
<div id="toast"></div>
<div class="wrap">
  <h1 class="t-default">paper_intake — PDF backlog</h1>
  <div class="t-muted" style="font-size:12px;">
    Host {host} · rendered {_esc(now)} · served by pdf_backlog_server.py
  </div>
  {body_inner}
  <div class="t-muted" style="margin-top:40px;font-size:11px;">
    Data source: glean index plus <span class="mono">~/tools/paper_intake/pdf_backlog.json</span>.
    Page reloads from disk on every request. Reconciled against readable local PDF files.
  </div>
</div>
<script>{DROP_JS}</script>
</body>
</html>
"""


# ---------- upload handling ----------

def _parse_multipart_file(body: bytes, boundary: str) -> tuple[bytes, str, str]:
    """Extract the first file part from a multipart/form-data body and
    any 'citekey' form field. Returns (file_bytes, filename, citekey).

    Minimal parser tuned for this server's single-file upload shape —
    not a general multipart implementation. Raises ValueError on
    malformed input.
    """
    boundary_bytes = ('--' + boundary).encode('utf-8')
    parts = body.split(boundary_bytes)
    file_bytes = b''
    filename = ''
    citekey = ''
    for p in parts:
        if not p or p in (b'--\r\n', b'--'):
            continue
        # Each part: CRLF headers CRLF CRLF body CRLF
        if p.startswith(b'\r\n'):
            p = p[2:]
        hdr_end = p.find(b'\r\n\r\n')
        if hdr_end < 0:
            continue
        headers_raw = p[:hdr_end].decode('utf-8', errors='replace')
        part_body = p[hdr_end + 4:]
        # Strip trailing CRLF before the next boundary.
        if part_body.endswith(b'\r\n'):
            part_body = part_body[:-2]
        # Identify part by Content-Disposition.
        cd = ''
        for line in headers_raw.splitlines():
            if line.lower().startswith('content-disposition:'):
                cd = line
                break
        if not cd:
            continue
        name_m = re.search(r'name="([^"]+)"', cd)
        fn_m = re.search(r'filename="([^"]*)"', cd)
        if not name_m:
            continue
        name = name_m.group(1)
        if name == 'file' and fn_m:
            file_bytes = part_body
            filename = fn_m.group(1)
        elif name == 'citekey':
            citekey = part_body.decode('utf-8', errors='replace').strip()
    if not file_bytes:
        raise ValueError('no file part in multipart body')
    return file_bytes, filename, citekey


def _pick_doi(text: str) -> str:
    """Return the first DOI in `text` that survives the dataset-prefix
    and truncation filters; on no match, return the first raw match
    (matching the legacy fall-through behavior). Empty on no match at
    all. Shared by `_doi_from_pdf_metadata` and `_extract_doi`."""
    for m in DOI_REGEX.finditer(text):
        candidate = m.group(0).rstrip('.,;)')
        prefix, _, suffix = candidate.partition('/')
        if not suffix:
            continue
        if prefix.lower() in _DATASET_DOI_PREFIXES:
            continue
        # Truncation guard: real article DOIs have ≥ 5 chars after the
        # slash and always contain at least one digit (the article ID).
        # "10.1073/pnas" — the PNAS line-wrap truncation — fails both.
        if len(suffix) < 5 or not any(c.isdigit() for c in suffix):
            continue
        return candidate
    m = DOI_REGEX.search(text)
    return m.group(0).rstrip('.,;)') if m else ''


def _doi_from_pdf_metadata(pdf_path: Path) -> str:
    """Read the DOI from the PDF's Info dictionary and XMP metadata
    stream via `pdfinfo`. Returns '' if no plausible DOI is present.

    Most major publishers stamp the DOI into PDF metadata: Nature puts
    it in the Subject (Info dict) and the XMP `dc:identifier`; Wiley
    and Springer write it to XMP `prism:doi`; AMS, Copernicus, and AGU
    put it in the Subject too. Reading this is ~100× faster than
    pdftotext over the whole document and it survives PDFs whose
    visible text was rasterized (the case that originally falls
    through to OCR).
    """
    parts: list[str] = []
    for args in (
        [PDFINFO, str(pdf_path)],
        [PDFINFO, '-meta', str(pdf_path)],
    ):
        try:
            r = subprocess.run(args, capture_output=True, text=True,
                               timeout=15)
        except Exception:
            continue
        if r.returncode == 0 and r.stdout:
            parts.append(r.stdout)
    return _pick_doi('\n'.join(parts)) if parts else ''


def _extract_doi(pdf_path: Path) -> str:
    """Return the first plausible article DOI in the PDF. Tries the
    cheap PDF-metadata path first (Info dict + XMP via pdfinfo); on
    miss, falls back to pdftotext over the whole document.

    Scanning every page rather than just the front matter is necessary
    in the fallback because publishers tuck the DOI in different
    places — AMS journals sometimes bury it below a long abstract;
    others put it only in the footer of page 1; a few only show it on
    the last page.

    Two edge cases the naïve "first regex match wins" version got
    wrong, handled by `_pick_doi`:

    1. PNAS cover-page footers print the DOI with the article-ID
       portion wrapped onto the next line, so the first regex match
       comes back as "10.1073/pnas" — a prefix-only stub that matches
       no backlog entry.

    2. Some article PDFs cite a deposited dataset/code release before
       printing their own DOI. The regex finds the dataset DOI first
       and we attach the article PDF to nothing.
    """
    if doi := _doi_from_pdf_metadata(pdf_path):
        return doi
    try:
        r = subprocess.run(
            [PDFTOTEXT, '-raw', str(pdf_path), '-'],
            capture_output=True, text=True, timeout=30,
        )
    except Exception:
        return ''
    if r.returncode != 0:
        return ''
    # pdftotext's default mode silently strips end-of-line hyphens it
    # decides are word-wrap artifacts, breaking DOIs whose suffix wraps
    # at a hyphen (Annual Reviews' `annurev-environ-112321-081911` came
    # back as `annurev-environ-112321081911`). The `-raw` mode preserves
    # the hyphen but leaves the newline that breaks the regex match.
    # Rejoin "<hyphen><newline>" → "<hyphen>" so the regex can walk
    # straight through. Only joining at a literal hyphen is safe: the
    # DOI character class includes "-" so a wrap there is the only
    # case where the next-line continuation is part of the same DOI.
    text = re.sub(r'-\n', '-', r.stdout)
    return _pick_doi(text)


def _glean_attach(citekey: str, pdf_path: Path) -> tuple[bool, str]:
    """Attach a PDF to a glean record. Uses --move so the temp file is
    deleted after a successful copy. Returns (ok, detail)."""
    try:
        r = subprocess.run(
            [GLEAN_RUNNER, 'glean-cli', 'attach', '--move', citekey,
             str(pdf_path)],
            capture_output=True, text=True, timeout=60,
            env=glean_subprocess_env(),
        )
    except Exception as e:
        return False, f'subprocess error: {e}'
    if r.returncode == 0:
        return True, (r.stdout.strip() or 'ok')
    return False, (r.stderr.strip() or f'glean rc={r.returncode}')


# ---------- SSE pub/sub ----------
#
# Push model so the native UI can drop manual polling. The
# watcher thread checks a small set of state-file mtimes every
# WATCH_INTERVAL_S; on any change it fans an event out to every
# connected SSE subscriber. Each subscriber owns a bounded Queue —
# bounded because a slow client must never block the watcher; if the
# client falls behind we drop oldest events for it.

WATCH_INTERVAL_S = 0.5
SSE_KEEPALIVE_S = 25  # under any reasonable proxy idle-timeout

_subscribers: list[_queue.Queue] = []
_subscribers_lock = threading.Lock()


def _sse_subscribe() -> _queue.Queue:
    q: _queue.Queue = _queue.Queue(maxsize=8)
    with _subscribers_lock:
        _subscribers.append(q)
    return q


def _sse_unsubscribe(q: _queue.Queue) -> None:
    with _subscribers_lock:
        try:
            _subscribers.remove(q)
        except ValueError:
            pass


def _sse_broadcast(event: str) -> None:
    with _subscribers_lock:
        targets = list(_subscribers)
    for q in targets:
        try:
            q.put_nowait(event)
        except _queue.Full:
            # Slow consumer — drop one and try again. Doesn't matter
            # which event the client sees first; any event triggers a
            # refetch on the client side.
            try:
                q.get_nowait()
                q.put_nowait(event)
            except (_queue.Empty, _queue.Full):
                pass


def library_changed_paths(index_path: Path | None = None) -> list[Path]:
    """Files whose mtime means the library list may have a new row.

    ``glean add`` commits into ``index.sqlite-wal``. The main database
    file often keeps its old mtime until a checkpoint, which is why a
    watcher that only stats ``index.sqlite`` misses the add.
    """
    configured = index_path
    if configured is None and os.environ.get('GLEAN_INDEX'):
        configured = Path(os.environ['GLEAN_INDEX'])
    candidates = [
        Path.home() / 'Library' / 'Caches' / 'glean' / 'index.sqlite',
    ]
    if configured is not None:
        candidates.append(configured)
    paths: list[Path] = []
    for candidate in candidates:
        for path in (candidate, Path(str(candidate) + '-wal')):
            if path not in paths:
                paths.append(path)
    return paths


def _start_state_watcher(on_state_change=None) -> None:
    """Spawn a daemon thread that polls mtimes of the files driving the
    UI and broadcasts a typed event whenever any of them ticks.

    Paths are partitioned into 'intake-changed' (state files mutated by
    paper_intake itself) and 'library-changed' (glean's SQLite index
    and its WAL). The Mac client refreshes only the relevant store on
    each event, avoiding a library refetch on every backlog tick."""
    buckets: dict[str, list[Path]] = {
        'intake-changed': [
            pdf_backlog.BACKLOG_PATH,
            Path(__file__).parent / 'review_queue.md',
            Path(__file__).parent / 'decisions.jsonl',
            Path(__file__).parent / 'author_proposals.json',
        ],
        'library-changed': library_changed_paths(),
    }
    last: dict[Path, float] = {}

    def loop() -> None:
        # Seed mtimes so the first real change registers (and we don't
        # broadcast immediately on startup).
        for paths in buckets.values():
            for p in paths:
                try:
                    last[p] = p.stat().st_mtime
                except FileNotFoundError:
                    last[p] = 0.0
        while True:
            try:
                for event, paths in buckets.items():
                    fired = False
                    for p in paths:
                        try:
                            mtime = p.stat().st_mtime
                        except FileNotFoundError:
                            mtime = 0.0
                        if last.get(p, 0.0) != mtime:
                            last[p] = mtime
                            fired = True
                    if fired:
                        _sse_broadcast(event)
                        if on_state_change is not None:
                            on_state_change()
            except Exception:
                pass
            time.sleep(WATCH_INTERVAL_S)

    threading.Thread(target=loop, daemon=True, name='state-watcher').start()


# ---------- background backfill ----------
#
# The backlog is supposed to drain itself: records synthesized from the
# glean index and durable entries in pdf_backlog.json both get a chance
# at automated Version-of-Record PDF fetches. That work belongs on the
# always-on fractus backend, not on whichever Mac happens to have the
# Glean app open. The loop below polls the backlog every
# BACKFILL_TICK_S, picks up any DOI-bearing entry that hasn't been
# retried in the last BACKFILL_RETRY_S seconds, and runs
# `glean backfill-pdfs --citekey <ck>` as a subprocess.
# Single-threaded, so Playwright (sync API, not thread-safe) only ever
# has one Chromium context alive at a time. Successful attaches drop
# the entry out of the backlog via pdf_backlog.remove(); failed attempts
# update last_attempt_at via pdf_backlog.add(), giving us the retry
# cooldown automatically.
#
# Why not subscribe to the existing SSE 'intake-changed' fan-out instead
# of polling: the SSE broadcaster is internal-only (it pushes to client
# HTTP responses, not to in-process listeners), and polling at 60 s is
# already cheaper than the cost of one Chromium launch.

BACKFILL_TICK_S = 60
BACKFILL_RETRY_S = 30 * 60   # don't retry the same entry more than once / 30 min
BACKFILL_PER_RUN_TIMEOUT_S = 180
BACKFILL_PDF_TIMEOUT_MS = 20000
BACKFILL_PDF_LANDING_WAIT_MS = 1000


def _parse_backfill_iso(ts: str) -> float:
    if not ts:
        return 0.0
    try:
        return datetime.fromisoformat(
            ts.replace('Z', '+00:00')
        ).timestamp()
    except Exception:
        return 0.0


def _backfill_entry_due(entry: dict, *, now: float) -> bool:
    tried = list(entry.get('tried') or [])
    # Archive-routed entries are owned by the archive worker (Sci-Hub /
    # LibGen / Anna's Archive) once the publisher lane has actually
    # tried a candidate. Untried entries stay here so a public PDF is
    # not stranded until mini/Sci-Hub come back.
    if pdf_backlog.is_archive_routed(entry) and tried:
        return False
    if set(tried) == {'no-candidates'}:
        # Still hand age-eligible no-candidate entries to archive once.
        year = entry.get('year')
        if year is None:
            year = pdf_backlog.resolve_year(
                citekey=entry.get('citekey') or '',
                doi=entry.get('doi') or '',
            )
        if pdf_backlog.is_archive_age_eligible(year):
            pdf_backlog.maybe_route_to_archive(
                entry.get('doi') or '',
                title=entry.get('title') or '',
                citekey=entry.get('citekey') or '',
                tried=tried,
                year=year,
            )
        return False
    if not tried:
        return True
    last_at = _parse_backfill_iso(entry.get('last_attempt_at') or '')
    return not last_at or (now - last_at) >= BACKFILL_RETRY_S


def _next_backfill_entry(entries: list[dict], *, now: float) -> dict | None:
    """Choose the least-recently-attempted eligible backlog entry."""
    eligible = [
        entry for entry in entries
        if entry.get('citekey')
        and entry.get('doi')
        and _backfill_entry_due(entry, now=now)
    ]
    if not eligible:
        return None
    return min(
        eligible,
        key=lambda entry: (
            0 if not (entry.get('tried') or []) else 1,
            _parse_backfill_iso(entry.get('last_attempt_at') or ''),
            entry.get('added_at') or '',
            entry.get('citekey') or '',
        ),
    )


def _backfill_outcome(
    citekey: str,
    returncode: int,
    stdout: str,
    stderr: str,
) -> tuple[str, str]:
    """Summarize one `glean backfill-pdfs --citekey` subprocess."""
    outcome = 'unknown'
    for line in stdout.splitlines():
        if line.startswith(('attached\t', 'queued\t', 'failed\t', 'skipped\t')):
            outcome = line.split('\t', 1)[0]
    if returncode != 0:
        detail = (stderr or stdout or '').strip().splitlines()
        first_line = detail[0] if detail else 'no subprocess output'
        return 'failed', f'rc={returncode} {first_line}'
    return outcome, (stdout or '').strip()


def _mark_backfill_subprocess_failure(entry: dict, detail: str) -> None:
    doi = entry.get('doi') or ''
    citekey = entry.get('citekey') or ''
    if not doi and not citekey:
        return
    pdf_backlog.add(
        doi,
        title=entry.get('title') or '',
        citekey=citekey,
        tried=['backfill-subprocess'],
    )


def _record_backfill_attempt_result(
    entry: dict,
    *,
    outcome: str,
    detail: str,
    returncode: int,
) -> None:
    if returncode != 0:
        _mark_backfill_subprocess_failure(entry, detail)
        return
    if outcome in {'attached', 'queued', 'skipped'}:
        return
    doi = entry.get('doi') or ''
    citekey = entry.get('citekey') or ''
    if not doi and not citekey:
        return
    pdf_backlog.add(
        doi,
        title=entry.get('title') or '',
        citekey=citekey,
        tried=['backfill-failed'],
    )


def _bounded_pdf_subprocess_env() -> dict[str, str]:
    """Env for a subprocess that does a best-effort Playwright PDF fetch.

    Caps the per-candidate browser timeout so a slow/blocked publisher can't
    run the fetch long enough to blow the parent subprocess budget. Used by
    both the backlog backfill worker and the interactive review-add path
    (which spawns worker.py --add, and that in turn shells out to glean add —
    both do a PDF fetch). setdefault so an operator override still wins.
    """
    env = os.environ.copy()
    env.setdefault('PAPER_INTAKE_PDF_TIMEOUT_MS', str(BACKFILL_PDF_TIMEOUT_MS))
    env.setdefault(
        'PAPER_INTAKE_PDF_LANDING_WAIT_MS',
        str(BACKFILL_PDF_LANDING_WAIT_MS),
    )
    return env


def _resolve_backfill_entry(entry: dict) -> dict | None:
    """Return an entry with a live Glean citekey, or remove stale backlog.

    Durable backlog entries can outlive the record that first queued them when
    the worker later drops that new record as a duplicate. Retrying those by
    stale citekey cannot succeed, so remove them instead of launching
    `glean backfill-pdfs` forever. If the DOI still exists under a renamed or
    disambiguated citekey, refresh the stored citekey and continue.
    """
    doi = entry.get('doi') or ''
    citekey = entry.get('citekey') or ''
    if not doi:
        return None
    try:
        live_citekey = pdf_backlog.citekey_for_doi(doi)
    except Exception:
        return entry
    if not live_citekey:
        pdf_backlog.remove(doi)
        print(
            f'[backfill] {citekey or doi}: removed stale backlog entry '
            f'(record not in glean for {doi})',
            flush=True,
        )
        return None
    if live_citekey != citekey:
        updated = dict(entry)
        updated['citekey'] = live_citekey
        pdf_backlog.add(
            doi,
            title=entry.get('title') or '',
            citekey=live_citekey,
            tried=entry.get('tried') or [],
        )
        print(
            f'[backfill] {citekey}: refreshed citekey -> {live_citekey}',
            flush=True,
        )
        return updated
    return entry


def _start_backfill_worker() -> None:
    """Spawn a daemon thread that automatically drains the backlog.

    For each DOI-bearing entry whose last_attempt_at is older than
    BACKFILL_RETRY_S, invoke `glean backfill-pdfs --citekey <ck>` in a
    subprocess and let glean drive paper_intake's PdfFetcher. Logs a
    one-liner per attempt; full subprocess output is suppressed unless
    BACKFILL_VERBOSE=1 is set in the environment."""
    import os
    verbose = bool(os.environ.get('BACKFILL_VERBOSE'))

    def _run_one(entry: dict) -> None:
        citekey = entry.get('citekey') or ''
        try:
            r = subprocess.run(
                [GLEAN_RUNNER, 'glean-cli', 'backfill-pdfs', '--citekey',
                 citekey],
                capture_output=True, text=True,
                env=glean_subprocess_env(_bounded_pdf_subprocess_env()),
                timeout=BACKFILL_PER_RUN_TIMEOUT_S,
            )
        except Exception as e:
            detail = f'subprocess error: {e}'
            _mark_backfill_subprocess_failure(entry, detail)
            print(f'[backfill] {citekey}: failed ({detail})', flush=True)
            return
        out = (r.stdout or '').strip()
        outcome, detail = _backfill_outcome(
            citekey,
            r.returncode,
            r.stdout or '',
            r.stderr or '',
        )
        _record_backfill_attempt_result(
            entry,
            outcome=outcome,
            detail=detail,
            returncode=r.returncode,
        )
        suffix = f' ({detail})' if r.returncode != 0 else ''
        print(f'[backfill] {citekey}: {outcome}{suffix}', flush=True)
        if verbose:
            print(out, flush=True)
            if r.stderr:
                print(r.stderr, flush=True)

    def loop() -> None:
        # Don't fire immediately on startup; let the state-watcher seed
        # itself first, and let any in-flight /attach uploads finish.
        time.sleep(15)
        while True:
            try:
                data = pdf_backlog.list_entries()
                now = time.time()
                entry = _next_backfill_entry(data, now=now)
                if entry is not None:
                    entry = _resolve_backfill_entry(entry)
                    if entry is not None:
                        _run_one(entry)
                # Process one entry per tick so we never launch several
                # Chromium instances in parallel.
            except Exception as e:
                print(f'[backfill] loop error: {e}', flush=True)
            time.sleep(BACKFILL_TICK_S)

    threading.Thread(target=loop, daemon=True, name='backfill-worker').start()


# ---------- HTTP ----------

OPERATION_ID_HEADER = 'X-Glean-Operation-ID'
_OPERATION_GATE = OperationGate()
_DOI_LOCKS = KeyedLocks(prefix='doi')
_DOI_HTTP_LOCKS = KeyedLocks(prefix='doi-http', cross_process=False)
_CITEKEY_LOCKS = KeyedLocks(prefix='citekey')
_ATTACH_ONCE = OnceGuard()
# Kept as a clear() alias so existing tests can reset the gate.
_OPERATION_RESPONSE_CACHE = _OPERATION_GATE

_BACKLOG_RECONCILE_TTL_S = 5.0
_BACKLOG_RECONCILE_LOCK = threading.Lock()
_BACKLOG_RECONCILE_LAST_OK = 0.0
_BACKLOG_RECONCILE_RUNNING = False

BACKLOG_SNAPSHOT_REFRESH_INTERVAL_S = 60.0


@dataclass(frozen=True)
class PublishedBacklogSnapshot:
    body: dict
    identity_body: bytes
    gzip_body: bytes
    etag: str
    completed_at: float


def _global_backlog_body() -> dict:
    pdf_backlog.reconcile()
    entries = pdf_backlog.list_entries(include_index_missing=True)
    return {
        'count': len(entries),
        'entries': entries,
        'scope': 'global',
        'tag': '',
    }


class BacklogSnapshotCache:
    """Thread-safe last-complete global backlog response."""

    def __init__(self, builder=None, *, clock=time.time) -> None:
        self._builder = builder or _global_backlog_body
        self._clock = clock
        self._lock = threading.RLock()
        self._snapshot: PublishedBacklogSnapshot | None = None
        self._last_error = ''
        self._refreshing = False
        self._refresh_requested = False
        self._worker_running = False
        self._started = False

    def _refresh_once(self) -> bool:
        try:
            body = self._builder()
            identity = json.dumps(
                body,
                ensure_ascii=False,
                sort_keys=True,
                separators=(',', ':'),
            ).encode('utf-8')
            published = PublishedBacklogSnapshot(
                body=body,
                identity_body=identity,
                gzip_body=gzip.compress(identity, mtime=0),
                etag='"' + hashlib.sha256(identity).hexdigest() + '"',
                completed_at=self._clock(),
            )
        except Exception as exc:
            with self._lock:
                self._last_error = str(exc)
            sys.stderr.write(f'WARN: backlog snapshot refresh failed: {exc}\n')
            sys.stderr.flush()
            return False
        with self._lock:
            self._snapshot = published
            self._last_error = ''
        return True

    def refresh_now(self) -> bool:
        """Synchronously build one snapshot (primarily startup/tests)."""
        with self._lock:
            self._refreshing = True
        try:
            return self._refresh_once()
        finally:
            with self._lock:
                self._refreshing = False

    def request_refresh(self) -> None:
        """Coalesce requests while retaining one trailing refresh."""
        with self._lock:
            self._refresh_requested = True
            if self._worker_running:
                return
            self._worker_running = True
        threading.Thread(
            target=self._drain_refresh_requests,
            daemon=True,
            name='backlog-snapshot-refresh',
        ).start()

    def _drain_refresh_requests(self) -> None:
        while True:
            with self._lock:
                if not self._refresh_requested:
                    self._worker_running = False
                    self._refreshing = False
                    return
                self._refresh_requested = False
                self._refreshing = True
            self._refresh_once()
            with self._lock:
                self._refreshing = False

    def start(self, interval: float = BACKLOG_SNAPSHOT_REFRESH_INTERVAL_S) -> None:
        with self._lock:
            if self._started:
                return
            self._started = True
        self.request_refresh()

        def fallback() -> None:
            while True:
                time.sleep(interval)
                self.request_refresh()

        threading.Thread(
            target=fallback,
            daemon=True,
            name='backlog-snapshot-fallback',
        ).start()

    def response(
        self,
        *,
        accept_encoding: str = '',
        if_none_match: str = '',
    ) -> tuple[int, dict[str, str], bytes] | None:
        with self._lock:
            snapshot = self._snapshot
        if snapshot is None:
            return None
        headers = {
            'Content-Type': 'application/json; charset=utf-8',
            'Cache-Control': 'no-cache',
            'Vary': 'Accept-Encoding',
            'ETag': snapshot.etag,
        }
        if if_none_match == snapshot.etag:
            headers['Content-Length'] = '0'
            return 304, headers, b''
        accepts_gzip = 'gzip' in {
            item.split(';', 1)[0].strip().lower()
            for item in accept_encoding.split(',')
        }
        payload = snapshot.gzip_body if accepts_gzip else snapshot.identity_body
        if accepts_gzip:
            headers['Content-Encoding'] = 'gzip'
        headers['Content-Length'] = str(len(payload))
        return 200, headers, payload

    def health(self) -> tuple[int, dict]:
        accessible, access_error = pdf_backlog.library_access_status()
        with self._lock:
            snapshot = self._snapshot
            refreshing = self._refreshing
            last_error = self._last_error
        age = None if snapshot is None else max(
            0.0,
            self._clock() - snapshot.completed_at,
        )
        ready = snapshot is not None and accessible
        body = {
            'ok': ready,
            'ready': ready,
            'library_access': accessible,
            'snapshot_ready': snapshot is not None,
            'snapshot_age_seconds': age,
            'count': 0 if snapshot is None else int(snapshot.body.get('count') or 0),
            'refreshing': refreshing,
            'last_refresh_error': last_error,
            'library_access_error': access_error,
        }
        return (200 if ready else 503), body


BACKLOG_SNAPSHOT_CACHE = BacklogSnapshotCache()


def _with_operation_ack(body: dict, operation_id: str | None) -> dict:
    result = dict(body)
    if operation_id:
        result['operation_id'] = operation_id
        result['operation_status'] = 'acknowledged'
    return result


def _cached_operation_response(operation_id: str | None) -> tuple[int, dict] | None:
    return _OPERATION_GATE.peek(operation_id)


def _remember_operation_response(
    operation_id: str | None,
    status: int,
    body: dict,
) -> None:
    _OPERATION_GATE.remember(operation_id, status, body)


def _worker_add_skipped(worker_output: str) -> bool:
    """True when ``worker.py --add`` skipped instead of writing a record.

    Exit 0 is not enough. A work-type skip is a clean outcome for automatic
    intake, and the report still says SKIPPED_WORK_TYPE. An explicit add
    that only skipped must not look like a committed library change.
    """
    return (
        'SKIPPED_WORK_TYPE' in worker_output
        or 'SKIPPED (work type)' in worker_output
    )


def _review_add_worker_timeout_body(
    doi: str,
    timeout_seconds: int = REVIEW_ADD_WORKER_TIMEOUT_S,
) -> dict:
    return {
        'ok': False,
        'error': 'worker_timeout',
        'detail': f'Adding {doi} timed out after {timeout_seconds} seconds',
        'timeout_seconds': timeout_seconds,
    }


def _reconcile_backlog_for_api() -> None:
    """Schedule expensive backlog reconciliation for request bursts.

    `/api/backlog` is hit by foreground and headless app instances, plus
    event-triggered refreshes. Reconcile scans the Glean index and checks
    attachment paths, so the HTTP handler returns the current JSON snapshot
    immediately and lets one background reconcile refresh the durable backlog
    for the next request.
    """
    global _BACKLOG_RECONCILE_RUNNING
    with _BACKLOG_RECONCILE_LOCK:
        now = time.monotonic()
        if now - _BACKLOG_RECONCILE_LAST_OK < _BACKLOG_RECONCILE_TTL_S:
            return
        if _BACKLOG_RECONCILE_RUNNING:
            return
        _BACKLOG_RECONCILE_RUNNING = True

    def run() -> None:
        global _BACKLOG_RECONCILE_LAST_OK, _BACKLOG_RECONCILE_RUNNING
        succeeded = False
        try:
            pdf_backlog.reconcile()
            succeeded = True
        except Exception as e:
            sys.stderr.write(f'WARN: backlog reconcile failed: {e}\n')
            sys.stderr.flush()
        finally:
            with _BACKLOG_RECONCILE_LOCK:
                if succeeded:
                    _BACKLOG_RECONCILE_LAST_OK = time.monotonic()
                _BACKLOG_RECONCILE_RUNNING = False

    threading.Thread(
        target=run,
        daemon=True,
        name='api-backlog-reconcile',
    ).start()


class Handler(http.server.BaseHTTPRequestHandler):

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError, OSError):
            # Normal for clients that timed out or closed an SSE/reused
            # connection before sending another request. BaseHTTPRequestHandler
            # otherwise lets socketserver print a full traceback to stderr.
            pass

    def _json(self, status: int, body: dict) -> None:
        operation_id = self.headers.get(OPERATION_ID_HEADER)
        body = _with_operation_ack(body, operation_id)
        _remember_operation_response(operation_id, status, body)
        payload = json.dumps(body).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _sse_stream(self) -> None:
        """Long-lived text/event-stream response. Sends one `state-changed`
        event whenever the watcher thread sees a state-file mtime tick;
        sends a `:keepalive` comment line every ~25s so the client (and
        any intermediaries) can detect dead connections promptly. Holds
        this handler's thread for the lifetime of the connection — fine
        because ThreadingMixIn handles one connection per thread."""
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'keep-alive')
        self.send_header('X-Accel-Buffering', 'no')
        self.end_headers()

        q = _sse_subscribe()
        try:
            # Initial hello so the client knows the connection is live
            # without waiting for the first state change.
            self.wfile.write(b'event: ready\ndata: \n\n')
            self.wfile.flush()
            while True:
                try:
                    event = q.get(timeout=SSE_KEEPALIVE_S)
                    self.wfile.write(
                        f'event: {event}\ndata: \n\n'.encode('utf-8')
                    )
                except _queue.Empty:
                    self.wfile.write(b': keepalive\n\n')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            # Client closed the connection; that's the normal exit path.
            pass
        finally:
            _sse_unsubscribe(q)

    def _backlog_snapshot(self) -> None:
        response = BACKLOG_SNAPSHOT_CACHE.response(
            accept_encoding=self.headers.get('Accept-Encoding', ''),
            if_none_match=self.headers.get('If-None-Match', ''),
        )
        if response is None:
            _, health = BACKLOG_SNAPSHOT_CACHE.health()
            return self._json(503, {
                'error': 'backlog snapshot unavailable',
                **health,
            })
        status, headers, payload = response
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if payload:
            self.wfile.write(payload)

    def do_GET(self):
        parsed = _urlparse(self.path)
        path = parsed.path
        if path in ('/', '/index.html', '/pdf-backlog', '/pdf-backlog/'):
            body = render_page().encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == '/health':
            status, body = BACKLOG_SNAPSHOT_CACHE.health()
            self._json(status, body)
        elif path == '/events':
            self._sse_stream()
        elif path == '/api/backlog':
            # Read-only JSON feed consumed by Glean Mac and the legacy UI.
            # Tailnet-only; no auth.
            qs = _parse_qs(parsed.query)
            tag = (qs.get('tag', ['']) or [''])[0].strip() or None
            scope = (qs.get('scope', ['global']) or ['global'])[0].strip().lower()
            if scope not in ('global', 'tracked'):
                return self._json(400, {
                    'error': "scope must be 'global' or 'tracked'",
                })
            if scope == 'global' and tag is None:
                return self._backlog_snapshot()
            # Tagged and tracked views are small and uncommon. Retain their
            # on-demand schema while keeping reconciliation off the request.
            try:
                _reconcile_backlog_for_api()
            except Exception as e:
                sys.stderr.write(f'WARN: backlog reconcile failed: {e}\n')
                sys.stderr.flush()
            include_index_missing = scope == 'global'
            entries = pdf_backlog.list_entries(
                tag=tag,
                include_index_missing=include_index_missing,
            )
            self._json(200, {
                'count': len(entries),
                'entries': entries,
                'scope': 'tag' if tag and include_index_missing else scope,
                'tag': tag or '',
            })
        elif path == '/api/archive-queue':
            # The colocated archive worker polls this endpoint. Entries
            # are age-eligible publisher misses routed to Sci-Hub / LibGen
            # / Anna's Archive (campus blacklists those sources).
            try:
                entries = pdf_backlog.list_archive_queue()
            except Exception as e:
                return self._json(500, {'error': f'archive queue failed: {e}'})
            slim = []
            for e in entries:
                slim.append({
                    'doi': e.get('doi') or '',
                    'citekey': e.get('citekey') or '',
                    'title': e.get('title') or '',
                    'year': e.get('year'),
                    'form': e.get('form') or '',
                    'archive_lane': e.get('archive_lane') or '',
                    'archive_state': e.get('archive_state') or '',
                    'archive_tried': e.get('archive_tried') or [],
                    'tried': e.get('tried') or [],
                })
            self._json(200, {'count': len(slim), 'entries': slim})
        elif path == '/api/author-proposals':
            try:
                items = author_proposals.pending()
            except Exception as e:
                return self._json(500, {'error': f'compute failed: {e}'})
            self._json(200, {'count': len(items), 'entries': items})
        elif path == '/api/review-queue':
            # The "maybes" the worker queued for manual decision. mb's
            # backlog page renders these above the PDF backlog with
            # Add / Skip buttons.
            try:
                review_queue.reconcile()
                entries = review_queue.parse()
            except Exception as e:
                return self._json(500, {'error': f'parse failed: {e}'})
            self._json(200, {'count': len(entries), 'entries': entries})
        elif path == '/api/intake-status':
            # Lightweight per-file status probe. mb's UI polls this every
            # few seconds after a drop so the user sees real phase
            # transitions ("syncing", "processing", "attached") instead
            # of the static "will attach in ~1 min" we used to ship.
            qs = _parse_qs(parsed.query)
            fn = (qs.get('filename', ['']) or [''])[0]
            if not fn:
                return self._json(400, {'error': 'missing filename'})
            from pathlib import Path as _Path
            intake = _Path.home() / 'Documents' / 'glean' / 'intake'
            in_intake = (intake / fn).exists()
            in_unmatched = (intake / 'unmatched' / fn).exists()
            self._json(200, {
                'filename': fn,
                'in_intake': in_intake,
                'in_unmatched': in_unmatched,
                'backlog_count': pdf_backlog.count(),
            })
        else:
            self.send_response(404)
            self.end_headers()

    def _log_event(self, msg: str) -> None:
        sys.stderr.write(
            f'[{datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}] '
            f'{self.client_address[0]} ATTACH {msg}\n'
        )
        sys.stderr.flush()

    def _read_body_form(self) -> dict:
        """Read application/x-www-form-urlencoded body into a dict.
        Used by the lightweight review-queue action endpoints."""
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        body = self.rfile.read(length).decode('utf-8') if length else ''
        from urllib.parse import parse_qs
        return {k: (v[0] if v else '')
                for k, v in parse_qs(body, keep_blank_values=True).items()}

    def _log_review_decision(self, doi: str, user_decision: str,
                             entry: dict, source: str) -> bool:
        """Append a structured decision record so the relevance filter's
        few-shot prompt picks it up on the next classification (see
        relevance_filter._recent_decisions_block).

        Skipped if `entry` is empty — that means the DOI wasn't in the
        review queue (stale POST, smoke test, race), and we don't want
        synthetic noise polluting the few-shot examples.

        We source filter context from the review-queue entry directly —
        (no prior filter verdict lookup is performed for modern RSS items;
        the review-queue entry itself contains the reasoning).
        """
        if not entry:
            return False
        try:
            decisions_log.log_decision(
                doi=doi,
                user_decision=user_decision,
                title=entry.get('title', ''),
                filter_decision='maybe',
                filter_reason=entry.get('reasoning', ''),
                source=source,
                authors=entry.get('authors', ''),
            )
            return True
        except Exception as e:
            self._log_event(f'decision log failed for {doi}: {e}')
            return False

    def _review_result_body(self,
                            doi: str,
                            removal: dict,
                            *,
                            decision_logged: bool,
                            worker_output: str = '') -> dict:
        status = removal.get('status', 'not_found')
        ok = status in {
            'removed',
            'already_decided',
            'already_removed',
            'not_queued_added',
        }
        body = {
            'ok': ok,
            'doi': doi,
            'review_status': status,
            'removed_from_queue': bool(removal.get('removed')),
            'decision_logged': decision_logged,
        }
        if removal.get('matched_doi'):
            body['matched_doi'] = removal['matched_doi']
        if worker_output:
            body['worker_output'] = worker_output[:600]
        if not ok:
            body['error'] = status
            body['detail'] = f'Review queue action did not retire {doi}: {status}'
        return body

    def _log_review_action_result(self, endpoint: str, body: dict) -> None:
        headers = getattr(self, 'headers', {})
        operation_id = headers.get(OPERATION_ID_HEADER, '')
        sys.stderr.write(
            f'[{datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}] '
            f'{self.client_address[0]} REVIEW endpoint={endpoint} '
            f'doi={body.get("doi", "")} '
            f'status={body.get("review_status", "")} '
            f'removed_from_queue={body.get("removed_from_queue", False)} '
            f'decision_logged={body.get("decision_logged", False)} '
            f'operation_id={operation_id}\n'
        )
        sys.stderr.flush()

    def _review_action_add(self,
                           doi: str,
                           *,
                           require_queue_entry: bool = True) -> dict:
        """Invoke worker.py --add for the chosen DOI, then strip the
        entry from review_queue.md and log the decision."""
        if not doi:
            return {'ok': False, 'error': 'missing doi'}
        # Thread lock only: the worker subprocess takes the DOI flock
        # around glean check-then-create. Holding that flock here would
        # deadlock the child.
        with _DOI_HTTP_LOCKS.locked(review_queue.canonicalize_doi(doi)):
            return self._review_action_add_unlocked(
                doi, require_queue_entry=require_queue_entry,
            )

    def _review_action_add_unlocked(self,
                                    doi: str,
                                    *,
                                    require_queue_entry: bool = True) -> dict:
        # Snapshot the queue entry before mutating anything — we need
        # title + reasoning for the decisions log even after the entry
        # is gone.
        entry = _entry_for_doi(doi)
        if require_queue_entry and not entry:
            removal = review_queue.remove_by_doi(doi)
            body = self._review_result_body(
                doi,
                removal,
                decision_logged=False,
            )
            self._log_review_action_result('/api/review/add', body)
            return body
        try:
            r = subprocess.run(
                [GLEAN_RUNNER, 'paper-add', doi],
                capture_output=True, text=True,
                env=_bounded_pdf_subprocess_env(),
                timeout=REVIEW_ADD_WORKER_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            return _review_add_worker_timeout_body(doi)
        except Exception as e:
            return {'ok': False, 'error': 'worker exec failed', 'detail': str(e)}
        if r.returncode != 0:
            return {
                'ok': False, 'error': 'worker_failed',
                'rc': r.returncode,
                'detail': (r.stderr or r.stdout).strip()[:600],
            }
        worker_output = f'{r.stdout or ""}\n{r.stderr or ""}'
        if _worker_add_skipped(worker_output):
            return {
                'ok': False,
                'error': 'worker_skipped',
                'detail': (r.stderr or r.stdout or 'worker skipped this work type').strip()[:600],
            }
        # The worker has committed the record. Tell clients now. The
        # index watcher also notices the WAL, but a checkpoint can lag
        # minutes behind the commit, and the Mac only reloads on this
        # event.
        _sse_broadcast('library-changed')
        if entry:
            try:
                removal = review_queue.remove_by_doi(doi)
            except Exception as e:
                removal = {
                    'status': 'remove_failed',
                    'removed': False,
                    'canonical_doi': review_queue.canonicalize_doi(doi),
                    'matched_doi': '',
                }
                self._log_event(f'review remove failed for {doi}: {e}')
        else:
            removal = {
                'status': 'not_queued_added',
                'removed': False,
                'canonical_doi': review_queue.canonicalize_doi(doi),
                'matched_doi': '',
            }
        logged = self._log_review_decision(doi, 'save', entry, 'webui-add')
        body = self._review_result_body(
            doi,
            removal,
            decision_logged=logged,
            worker_output=(r.stdout or '').strip(),
        )
        self._log_review_action_result('/api/review/add', body)
        return body

    def _review_action_skip(self, doi: str) -> dict:
        if not doi:
            return {'ok': False, 'error': 'missing doi'}
        with _DOI_LOCKS.locked(review_queue.canonicalize_doi(doi)):
            return self._review_action_skip_unlocked(doi)

    def _review_action_skip_unlocked(self, doi: str) -> dict:
        entry = _entry_for_doi(doi)
        try:
            removal = review_queue.remove_by_doi(doi)
        except Exception as e:
            return {'ok': False, 'error': 'remove failed', 'detail': str(e)}
        logged = self._log_review_decision(doi, 'skip', entry, 'webui-skip')
        body = self._review_result_body(
            doi,
            removal,
            decision_logged=logged,
        )
        self._log_review_action_result('/api/review/skip', body)
        return body

    def _library_action_delete(self, citekey: str, doi: str = '',
                               title: str = '') -> dict:
        citekey = (citekey or '').strip()
        doi = (doi or '').strip()
        title = (title or '').strip()
        if not citekey:
            return {'ok': False, 'error': 'missing citekey'}

        with _CITEKEY_LOCKS.locked(citekey.lower()):
            return self._library_action_delete_unlocked(citekey, doi, title)

    def _library_action_delete_unlocked(self, citekey: str, doi: str = '',
                                        title: str = '') -> dict:
        record_path = GLEAN_LIBRARY / 'records' / f'{citekey}.yaml'
        existed = record_path.is_file()
        deleted = False
        if existed:
            try:
                deleted = bool(glean_delete(citekey))
            except Exception as e:
                return {
                    'ok': False,
                    'error': 'delete failed',
                    'detail': str(e),
                    'citekey': citekey,
                }
            still_exists = record_path.is_file()
            if not deleted and still_exists:
                return {
                    'ok': False,
                    'error': 'delete failed',
                    'citekey': citekey,
                }

        removed_backlog = False
        if doi and pdf_backlog.remove(doi):
            removed_backlog = True
        if pdf_backlog.remove(citekey):
            removed_backlog = True

        decision_logged = False
        if doi:
            try:
                decisions_log.log_decision(
                    doi=doi,
                    user_decision='skip',
                    title=title,
                    filter_decision='',
                    filter_reason='',
                    source='webui-delete',
                )
                decision_logged = True
            except Exception as e:
                self._log_event(f'decision log failed for {doi}: {e}')

        return {
            'ok': True,
            'citekey': citekey,
            'doi': doi,
            'removed_from_library': deleted,
            'removed_from_backlog': removed_backlog,
            'decision_logged': decision_logged,
            'status': 'removed' if deleted else 'already_removed',
        }

    def do_POST(self):
        operation_id = self.headers.get(OPERATION_ID_HEADER)
        cached = _cached_operation_response(operation_id)
        if cached is not None:
            return self._json(cached[0], cached[1])
        owned = _OPERATION_GATE.begin(operation_id)
        if not owned:
            cached = _cached_operation_response(operation_id)
            if cached is not None:
                return self._json(cached[0], cached[1])
            return self._json(409, {
                'ok': False,
                'error': 'operation_in_progress',
            })
        try:
            return self._do_POST_unlocked()
        finally:
            _OPERATION_GATE.finish(operation_id)

    def _do_POST_unlocked(self):
        if self.path == '/api/review/add':
            form = self._read_body_form()
            body = self._review_action_add(
                form.get('doi', ''),
                require_queue_entry=form.get('source') != 'add-paper',
            )
            return self._json(200 if body.get('ok') else 409, body)
        if self.path == '/api/review/skip':
            form = self._read_body_form()
            body = self._review_action_skip(form.get('doi', ''))
            return self._json(200 if body.get('ok') else 409, body)
        if self.path == '/api/library/delete':
            form = self._read_body_form()
            body = self._library_action_delete(
                form.get('citekey', ''),
                doi=form.get('doi', ''),
                title=form.get('title', ''),
            )
            if not body.get('ok'):
                status = 400 if body.get('error') == 'missing citekey' else 500
                return self._json(status, body)
            return self._json(200, body)
        if self.path == '/api/author/follow':
            form = self._read_body_form()
            author = form.get('author', '').strip()
            if not author:
                return self._json(400, {'ok': False, 'error': 'missing author'})
            try:
                ok = author_proposals.follow(author)
            except Exception as e:
                return self._json(500, {'ok': False, 'error': str(e)})
            return self._json(200, {'ok': ok, 'author': author,
                                    'detail': 'appended to interests_context.md'
                                              if ok else 'follow section not found'})
        if self.path == '/api/author/dismiss':
            form = self._read_body_form()
            author = form.get('author', '').strip()
            if not author:
                return self._json(400, {'ok': False, 'error': 'missing author'})
            try:
                ok = author_proposals.dismiss(author)
            except Exception as e:
                return self._json(500, {'ok': False, 'error': str(e)})
            return self._json(200, {'ok': True, 'author': author,
                                    'newly_dismissed': ok})
        if self.path == '/api/archive-attempt':
            # Fractus archive worker reports a try. JSON body preferred;
            # form-encoded also accepted for simple curl debugging.
            ctype = (self.headers.get('Content-Type') or '').lower()
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length) if length else b''
            payload: dict = {}
            if 'application/json' in ctype:
                try:
                    payload = json.loads(raw.decode('utf-8') or '{}')
                except json.JSONDecodeError:
                    return self._json(400, {'ok': False, 'error': 'bad_json'})
            else:
                from urllib.parse import parse_qs as _qs
                form = {
                    k: (v[0] if v else '')
                    for k, v in _qs(raw.decode('utf-8', errors='replace')).items()
                }
                payload = form
                if isinstance(payload.get('tried_labels'), str):
                    try:
                        payload['tried_labels'] = json.loads(payload['tried_labels'])
                    except json.JSONDecodeError:
                        payload['tried_labels'] = [
                            x for x in payload['tried_labels'].split(',') if x
                        ]
                if 'ok' in payload:
                    payload['ok'] = str(payload['ok']).lower() in (
                        '1', 'true', 'yes', 'ok',
                    )
            doi = (payload.get('doi') or '').strip()
            citekey = (payload.get('citekey') or '').strip()
            if not doi and not citekey:
                return self._json(400, {'ok': False, 'error': 'missing doi/citekey'})
            tried_labels = payload.get('tried_labels') or []
            if not isinstance(tried_labels, list):
                tried_labels = [str(tried_labels)]
            ok = bool(payload.get('ok'))
            error = (payload.get('error') or '').strip()
            pdf_backlog.record_archive_attempt(
                doi,
                citekey=citekey,
                ok=ok,
                tried_labels=tried_labels,
                error=error,
            )
            self._log_event(
                f'archive-attempt doi={doi!r} citekey={citekey!r} '
                f'ok={ok} error={error!r} tried={tried_labels!r}'
            )
            return self._json(200, {
                'ok': True,
                'doi': doi,
                'citekey': citekey,
                'archive_ok': ok,
            })
        from urllib.parse import urlparse as _urlparse, parse_qs as _qs
        parsed = _urlparse(self.path)
        if parsed.path != '/attach':
            self.send_response(404)
            self.end_headers()
            return
        qs = _qs(parsed.query)
        allow_large = qs.get('large', ['0'])[0] in ('1', 'true', 'yes')
        ceiling = MAX_UPLOAD_BYTES_LARGE if allow_large else MAX_UPLOAD_BYTES

        ctype = self.headers.get('Content-Type', '')
        if not ctype.startswith('multipart/form-data'):
            return self._json(400, {'ok': False, 'error': 'expected multipart/form-data'})
        m = re.search(r'boundary=([^;]+)', ctype)
        if not m:
            return self._json(400, {'ok': False, 'error': 'missing multipart boundary'})
        boundary = m.group(1).strip().strip('"')

        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            length = 0
        if length <= 0 or length > ceiling:
            return self._json(413, {'ok': False, 'error': 'payload too large or missing'})

        body = self.rfile.read(length)
        if len(body) != length:
            # Client disconnected mid-upload (slow link, browser timeout,
            # curl --max-time hit). Without this guard we'd parse a
            # truncated multipart body and silently treat the partial PDF
            # as a malformed input — confusing to debug.
            self._log_event(
                f'reject truncated content_length={length} received={len(body)}'
            )
            return self._json(400, {
                'ok': False,
                'error': 'truncated_upload',
                'detail': f'expected {length} bytes, received {len(body)}',
            })
        # Multipart bodies end with a closing boundary (`--boundary--`).
        # If it's missing the client didn't finish sending — reject the
        # same way so we don't feed a half-PDF to pdftotext.
        closing = ('--' + boundary + '--').encode('utf-8')
        if closing not in body:
            self._log_event(
                f'reject missing_closing_boundary content_length={length}'
            )
            return self._json(400, {
                'ok': False,
                'error': 'incomplete_multipart',
                'detail': 'multipart body missing closing boundary',
            })
        try:
            file_bytes, filename, citekey = _parse_multipart_file(body, boundary)
        except ValueError as e:
            return self._json(400, {'ok': False, 'error': 'bad multipart', 'detail': str(e)})

        if not file_bytes.startswith(b'%PDF-'):
            self._log_event(f'reject filename={filename!r} bytes={len(file_bytes)} not_a_pdf')
            return self._json(400, {'ok': False, 'error': 'not_a_pdf',
                                    'detail': 'missing %PDF- magic bytes'})

        tmp_path = UPLOAD_DIR / f'{uuid.uuid4().hex}.pdf'
        with open(tmp_path, 'wb') as f:
            f.write(file_bytes)
        self._log_event(
            f'received filename={filename!r} bytes={len(file_bytes)} '
            f'citekey_override={citekey!r}'
        )

        # Resolve target citekey. Explicit form field wins; otherwise
        # derive from DOI extracted from the PDF.
        target_ck = citekey.strip()
        extracted_doi = ''
        target_doi = ''
        if not target_ck:
            extracted_doi = _extract_doi(tmp_path)
            self._log_event(f'extracted_doi={extracted_doi!r}')
            if not extracted_doi:
                self._log_event('result=no_doi')
                try: tmp_path.unlink()
                except Exception: pass
                return self._json(200, {'ok': False, 'error': 'no_doi',
                                        'filename': filename})
            data = pdf_backlog._load()
            key = extracted_doi.lower()
            if key not in data:
                self._log_event(
                    f'result=unmatched backlog_keys={sorted(data.keys())}'
                )
                try: tmp_path.unlink()
                except Exception: pass
                return self._json(200, {'ok': False, 'error': 'unmatched',
                                        'extracted_doi': extracted_doi,
                                        'filename': filename})
            entry = data[key]
            target_ck = entry.get('citekey') or ''
            target_doi = entry.get('doi') or ''
            if not target_ck:
                # Backlog entries can land in pdf_backlog.json with an
                # empty citekey when the intake worker added them before
                # glean's SQLite index had reflected the just-created
                # record. Heal on the fly: look the citekey up by DOI now.
                # If the index has it, attach succeeds (and the next
                # pdf_backlog.add for this DOI will store the real citekey).
                healed = pdf_backlog.citekey_for_doi(target_doi)
                if healed:
                    self._log_event(
                        f'healed empty citekey: doi={target_doi} -> {healed}'
                    )
                    target_ck = healed
                else:
                    self._log_event(f'result=no_citekey entry_key={key}')
                    try: tmp_path.unlink()
                    except Exception: pass
                    return self._json(200, {'ok': False, 'error': 'no_citekey',
                                            'extracted_doi': extracted_doi,
                                            'detail': 'backlog entry has no citekey'})
        else:
            # Citekey override — look up the DOI for the later remove() call.
            for k, entry in pdf_backlog._load().items():
                if (entry.get('citekey') or '').lower() == target_ck.lower():
                    target_doi = entry.get('doi') or ''
                    break

        attach_key = (
            f'{target_ck.lower()}:'
            f'{hashlib.sha256(file_bytes).hexdigest()}'
        )
        with _CITEKEY_LOCKS.locked(target_ck.lower()):
            if not _ATTACH_ONCE.claim(attach_key):
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
                return self._json(200, {
                    'ok': True,
                    'citekey': target_ck,
                    'doi': target_doi,
                    'extracted_doi': extracted_doi,
                    'detail': 'already_attached',
                })
            ok, detail = _glean_attach(target_ck, tmp_path)
            # On success the --move flag already deleted the temp file; on
            # failure we tidy up ourselves so /tmp doesn't accumulate.
            if not ok:
                _ATTACH_ONCE.release(attach_key)
                self._log_event(
                    f'result=attach_failed citekey={target_ck} detail={detail!r}'
                )
                try:
                    tmp_path.unlink()
                except Exception:
                    pass
                return self._json(200, {'ok': False, 'error': 'attach_failed',
                                        'detail': detail, 'citekey': target_ck})
            self._log_event(f'result=ok citekey={target_ck} doi={target_doi}')

            # Drop the entry from the backlog. Match by DOI if we have it,
            # else by citekey scan.
            if target_doi:
                pdf_backlog.remove(target_doi)
            else:
                data = pdf_backlog._load()
                for k, entry in list(data.items()):
                    if (entry.get('citekey') or '').lower() == target_ck.lower():
                        pdf_backlog.remove(entry.get('doi') or k)
                        break

            return self._json(200, {'ok': True,
                                    'citekey': target_ck,
                                    'doi': target_doi,
                                    'extracted_doi': extracted_doi,
                                    'detail': detail})

    def log_message(self, fmt, *args):
        # Log everything except HEALTH probes and 200 on "/" (renders),
        # which would otherwise dominate the log once the page polls.
        msg = fmt % args if args else fmt
        if '/health' in msg:
            return
        if self.command == 'GET' and (' 200 ' in msg):
            quiet_paths = (
                ' / ',
                'index.html',
                '/api/backlog',
                '/api/archive-queue',
                '/api/review-queue',
                '/api/author-proposals',
                '/events',
            )
            if any(path in msg for path in quiet_paths):
                return
        sys.stderr.write(
            f'[{datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}] '
            f'{self.client_address[0]} {msg}\n'
        )
        sys.stderr.flush()


class ThreadedServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main():
    BACKLOG_SNAPSHOT_CACHE.start()
    _start_state_watcher(on_state_change=BACKLOG_SNAPSHOT_CACHE.request_refresh)
    _start_backfill_worker()
    with ThreadedServer((BIND, PORT), Handler) as srv:
        print(f'pdf_backlog_server listening on {BIND}:{PORT}', flush=True)
        srv.serve_forever()


if __name__ == '__main__':
    main()
