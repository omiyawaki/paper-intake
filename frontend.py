#!/usr/bin/env python3
"""Human-facing frontend for paper_intake.

The peer to worker.py: worker.py runs the headless intake pipeline
(Scholar/RSS scan, glean writes, pdf_backlog management); frontend.py
is the HTTP UI for everything that needs human judgment — the backlog,
PDF uploads, "maybe" paper review, proposed author additions.

Currently installed on mb only (the laptop where the user downloads
PDFs). The mini backend runs pdf_backlog_server.py at the same port.

Why a separate UI on mb instead of just hitting the mini server:
  Uploading a 40 MB PDF over Tailscale from mb to mini can take minutes
  (the hosts are often on different networks; Tailscale's direct path
  still traverses the public internet with ~250 ms RTT). By routing
  the file through iCloud Drive (write locally → sync → mini's
  inbox_watcher attaches), both legs hit fast cloud endpoints —
  seconds instead of minutes.

Responsibilities:
  - GET  /             rendered backlog page; state fetched from mini
  - GET  /health       local liveness + upstream status
  - GET  /api/backlog  pass-through cache of mini's /api/backlog
  - POST /attach       multipart file → atomic write into intake/

No authentication; binds to 127.0.0.1 only.
"""
from __future__ import annotations

import html as _html
import http.server
import json
import os
import re
import socketserver
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

from io_lock import KeyedLocks, OperationGate

PORT = 8765
BIND = '127.0.0.1'
MAX_UPLOAD_BYTES = 200 * 1024 * 1024   # 200 MB — local-save headroom
                                       # since the write is local-only
INTAKE_DIR = Path.home() / 'Documents' / 'glean' / 'intake'
LOG_PATH = Path.home() / 'Library' / 'Logs' / 'paper-intake-frontend.log'

# Tailnet IP of mini/fractus: stable across the cloud-name rename.
BACKEND_BASE = os.environ.get('PAPER_INTAKE_BACKEND_BASE', 'http://100.87.52.13:8765').rstrip('/')
BACKEND_API_URL = f'{BACKEND_BASE}/api/backlog'
BACKEND_HEALTH_URL = f'{BACKEND_BASE}/health'
BACKEND_FETCH_TIMEOUT_S = 4
# worker.py --add can take a while (CrossRef + DOI resolution + PDF fetch).
# Allow the mini-side worker window plus a small proxy/client buffer.
BACKEND_REVIEW_ADD_TIMEOUT_S = 660

_last_upstream: dict = {'fetched_at': 0.0, 'data': None, 'error': None}


# ---------- logging ----------

def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(LOG_PATH, 'a') as f:
            f.write(f'[{ts}] {msg}\n')
    except Exception:
        pass


# ---------- upstream state ----------

def fetch_backlog() -> tuple[dict, str]:
    """Pull backlog JSON from mini. Returns (data, error_message).

    On network failure or non-2xx, returns ({}, "<why>") so the UI can
    degrade gracefully — empty list + a banner.
    """
    try:
        with urllib.request.urlopen(BACKEND_API_URL, timeout=BACKEND_FETCH_TIMEOUT_S) as r:
            if r.status != 200:
                return {}, f'upstream status {r.status}'
            return json.loads(r.read().decode('utf-8')), ''
    except urllib.error.URLError as e:
        return {}, f'upstream unreachable: {e.reason}'
    except Exception as e:
        return {}, f'upstream error: {e}'


def fetch_review_queue() -> tuple[dict, str]:
    """Pull the maybe-queue from mini. Same shape as fetch_backlog."""
    try:
        with urllib.request.urlopen(
            f'{BACKEND_BASE}/api/review-queue', timeout=BACKEND_FETCH_TIMEOUT_S,
        ) as r:
            if r.status != 200:
                return {}, f'upstream status {r.status}'
            return json.loads(r.read().decode('utf-8')), ''
    except urllib.error.URLError as e:
        return {}, f'upstream unreachable: {e.reason}'
    except Exception as e:
        return {}, f'upstream error: {e}'


def fetch_author_proposals() -> tuple[dict, str]:
    """Pull the author-proposal list from mini."""
    try:
        with urllib.request.urlopen(
            f'{BACKEND_BASE}/api/author-proposals', timeout=BACKEND_FETCH_TIMEOUT_S,
        ) as r:
            if r.status != 200:
                return {}, f'upstream status {r.status}'
            return json.loads(r.read().decode('utf-8')), ''
    except urllib.error.URLError as e:
        return {}, f'upstream unreachable: {e.reason}'
    except Exception as e:
        return {}, f'upstream error: {e}'


# ---------- HTML ----------

# Styling + JS duplicated from fractus's pdf_backlog_server.py so the two
# pages feel identical. If we ever factor them into a shared module,
# both servers should import from it.
THEME_CSS = """
  /* ---------- Tokyo Night palette + Apple-grade motion ---------- */
  /* Dark = Tokyo Night ; Light = Tokyo Night Day. CSS variables make
     the per-mode swap a single override block at the bottom.
     Animation curves are Apple's standard ease-out springs (the same
     ones used by iOS sheet opens / macOS NSAnimation defaults). */
  :root {
    --bg:           #e1e2e7;
    --bg-elev:      #ffffff;
    --bg-hover:     #d0d5e3;
    --bg-press:     #c5c9d6;
    --border:       #a8aecb;
    --border-soft:  #c4c8da;
    --text:         #3760bf;
    --text-strong:  #1f2335;
    --text-muted:   #848cb5;
    --comment:      #9699b3;
    --link:         #2e7de9;
    --link-hover:   #1a5fcf;
    --success:      #587539;
    --success-bg:   #587539;
    --success-fg:   #ffffff;
    --warning:      #8c6c3e;
    --warning-bg:   #8c6c3e;
    --warning-fg:   #ffffff;
    --error:        #f52a65;
    --error-bg:     #f52a65;
    --error-fg:     #ffffff;
    --info:         #007197;
    --info-bg:      #007197;
    --info-fg:      #ffffff;
    --accent-progress: #2e7de9;
    --shadow-soft:  0 1px 2px rgba(15, 23, 42, 0.04),
                    0 4px 12px rgba(15, 23, 42, 0.06);
    --shadow-lift:  0 2px 4px rgba(15, 23, 42, 0.06),
                    0 8px 24px rgba(15, 23, 42, 0.10);

    /* Apple's primary ease curves. ease-out for entries, gentle for
       continuous motion, snap for press-down on buttons. */
    --ease-out:     cubic-bezier(0.32, 0.72, 0, 1);
    --ease-gentle:  cubic-bezier(0.23, 1, 0.32, 1);
    --ease-snap:    cubic-bezier(0.4, 0, 0.2, 1);
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg:           #1a1b26;
      --bg-elev:      #24283b;
      --bg-hover:     #2f334d;
      --bg-press:     #3b4261;
      --border:       #414868;
      --border-soft:  #2f334d;
      --text:         #a9b1d6;
      --text-strong:  #c0caf5;
      --text-muted:   #787c99;
      --comment:      #565f89;
      --link:         #7aa2f7;
      --link-hover:   #9eb5fa;
      --success:      #9ece6a;
      --success-bg:   #9ece6a;
      --success-fg:   #1a1b26;
      --warning:      #e0af68;
      --warning-bg:   #e0af68;
      --warning-fg:   #1a1b26;
      --error:        #f7768e;
      --error-bg:     #f7768e;
      --error-fg:     #1a1b26;
      --info:         #7dcfff;
      --info-bg:      #7dcfff;
      --info-fg:      #1a1b26;
      --accent-progress: #7aa2f7;
      --shadow-soft:  0 1px 2px rgba(0, 0, 0, 0.4),
                      0 4px 12px rgba(0, 0, 0, 0.35);
      --shadow-lift:  0 2px 4px rgba(0, 0, 0, 0.45),
                      0 8px 24px rgba(0, 0, 0, 0.5);
    }
  }

  ::selection { background: var(--bg-press); color: var(--text-strong); }
  html { scroll-behavior: smooth; }

  body {
    margin: 0; padding: 28px 18px 64px;
    font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Text',
                 'Helvetica Neue', Arial, sans-serif;
    font-size: 14px; line-height: 1.5;
    color: var(--text);
    background: var(--bg);
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
    text-rendering: optimizeLegibility;
  }
  .wrap { max-width: 900px; margin: 0 auto; }

  h1 {
    font-size: 22px; font-weight: 700;
    margin: 0 0 4px 0;
    color: var(--text-strong);
    letter-spacing: -0.01em;
  }
  h2 {
    font-size: 15px; font-weight: 600;
    margin: 28px 0 10px 0;
    color: var(--text-strong);
    letter-spacing: -0.005em;
  }

  .t-default { color: var(--text-strong); }
  .t-muted   { color: var(--text-muted); }

  a, .link, a.link {
    color: var(--link);
    text-decoration: none;
    transition: color 0.18s var(--ease-out);
  }
  a:hover, .link:hover, a.link:hover {
    color: var(--link-hover);
    text-decoration: underline;
    text-underline-offset: 2px;
  }

  .chip {
    background: var(--bg-hover);
    border-radius: 5px;
    color: var(--text-strong);
  }

  /* ---------- pills (count badges in section intros) ---------- */
  .pill-warn, .pill-ok, .pill-err, .pill-info {
    display: inline-block;
    padding: 3px 10px;
    border-radius: 12px;
    font-size: 12px; font-weight: 600;
    letter-spacing: 0.01em;
  }
  .pill-warn { background: var(--warning-bg); color: var(--warning-fg); }
  .pill-ok   { background: var(--success-bg); color: var(--success-fg); }
  .pill-err  { background: var(--error-bg);   color: var(--error-fg); }
  .pill-info { background: var(--info-bg);    color: var(--info-fg);
               padding: 2px 8px; border-radius: 10px; font-size: 11px; }

  /* ---------- maybe / author / pdf-backlog cards ---------- */
  .maybe-entry, .entry {
    padding: 14px 14px;
    border: 1px solid var(--border-soft);
    background: var(--bg-elev);
    border-radius: 10px;
    margin: 10px 0;
    overflow: hidden;
    transform-origin: center top;
    will-change: transform, opacity;
    animation: card-in 360ms var(--ease-out) backwards;
    transition:
      opacity        320ms var(--ease-out),
      transform      320ms var(--ease-out),
      max-height     320ms var(--ease-out),
      margin         320ms var(--ease-out),
      padding        320ms var(--ease-out),
      border-color   320ms var(--ease-out),
      box-shadow     220ms var(--ease-out),
      background     220ms var(--ease-out);
  }
  @keyframes card-in {
    from { opacity: 0; transform: translateY(6px) scale(0.995); }
    to   { opacity: 1; transform: translateY(0) scale(1); }
  }
  .maybe-entry.removing, .entry.removing {
    opacity: 0;
    transform: translateY(-4px) scale(0.97);
    max-height: 0 !important;
    margin-top: 0 !important;
    margin-bottom: 0 !important;
    padding-top: 0 !important;
    padding-bottom: 0 !important;
    border-color: transparent !important;
    box-shadow: none !important;
  }
  .maybe-meta { margin-top: 6px; font-size: 12px; }
  .maybe-reasoning {
    margin-top: 10px; font-size: 13px; line-height: 1.5;
    padding: 9px 11px;
    background: var(--bg);
    border-left: 3px solid var(--comment);
    border-radius: 6px;
    color: var(--text);
  }
  .maybe-actions { margin-top: 12px; display: flex; gap: 8px; }

  /* ---------- buttons ---------- */
  .btn {
    border: 0;
    cursor: pointer;
    padding: 7px 14px;
    border-radius: 7px;
    font-size: 13px; font-weight: 600;
    font-family: inherit;
    letter-spacing: 0.005em;
    box-shadow: var(--shadow-soft);
    transition:
      background  180ms var(--ease-out),
      color       180ms var(--ease-out),
      transform   140ms var(--ease-snap),
      box-shadow  180ms var(--ease-out),
      filter      180ms var(--ease-out);
    will-change: transform;
  }
  .btn:focus-visible {
    outline: 2px solid var(--link);
    outline-offset: 2px;
  }
  .btn:hover:not(:disabled) {
    transform: translateY(-1px);
    box-shadow: var(--shadow-lift);
    filter: brightness(1.06);
  }
  .btn:active:not(:disabled) {
    transform: scale(0.97);
    box-shadow: var(--shadow-soft);
    filter: brightness(0.97);
    transition-duration: 60ms;
  }
  .btn:disabled {
    opacity: 0.55;
    cursor: progress;
    transform: none;
    box-shadow: none;
  }
  .btn-add  { background: var(--success-bg); color: var(--success-fg); }
  .btn-skip { background: var(--bg-press);   color: var(--text-strong); }

  /* ---------- dropzones ---------- */
  .dropzone {
    border: 2px dashed var(--border);
    border-radius: 12px;
    padding: 28px 16px;
    margin: 18px 0;
    text-align: center;
    color: var(--text-muted);
    font-size: 13px;
    background: transparent;
    transition:
      border-color 220ms var(--ease-out),
      background   220ms var(--ease-out),
      color        220ms var(--ease-out),
      transform    220ms var(--ease-out),
      box-shadow   220ms var(--ease-out);
  }
  .dropzone.drag-over {
    border-color: var(--success);
    background: color-mix(in srgb, var(--success) 12%, transparent);
    color: var(--success);
    transform: scale(1.015);
    box-shadow: var(--shadow-lift);
  }
  .entry.drag-over {
    border-color: var(--success);
    background: color-mix(in srgb, var(--success) 10%, var(--bg-elev));
    transform: translateY(-1px);
    box-shadow: var(--shadow-lift);
  }

  .title {
    font-weight: 600; font-size: 15px; line-height: 1.3;
    color: var(--text-strong);
  }
  .meta { margin-top: 6px; font-size: 12px; }
  .mono {
    font-family: 'SF Mono', 'JetBrains Mono', Menlo, Consolas, monospace;
    font-size: 12px;
  }
  .mono-small {
    font-family: 'SF Mono', 'JetBrains Mono', Menlo, Consolas, monospace;
    font-size: 11px; padding: 1px 6px;
  }

  /* ---------- banners + status ---------- */
  .banner {
    padding: 10px 14px; border-radius: 8px; margin: 12px 0;
    border: 1px solid color-mix(in srgb, var(--error) 35%, transparent);
    background: color-mix(in srgb, var(--error) 10%, transparent);
    color: var(--error);
    font-size: 12px;
  }
  .pending {
    padding: 10px 14px; border-radius: 8px; margin: 12px 0 6px 0;
    border: 1px solid color-mix(in srgb, var(--warning) 35%, transparent);
    background: color-mix(in srgb, var(--warning) 10%, transparent);
    color: var(--warning);
    font-size: 12px;
  }

  /* ---------- toast ---------- */
  #toast {
    position: fixed; top: 18px; right: 18px;
    min-width: 260px; max-width: 480px;
    padding: 11px 16px; border-radius: 10px;
    font-size: 13px; font-weight: 500;
    box-shadow: var(--shadow-lift);
    opacity: 0;
    transform: translateY(-12px) scale(0.96);
    transition:
      opacity   320ms var(--ease-out),
      transform 320ms var(--ease-out);
    pointer-events: none;
    z-index: 100;
  }
  #toast.show {
    opacity: 1;
    transform: translateY(0) scale(1);
  }
  #toast.ok   { background: var(--success-bg); color: var(--success-fg); }
  #toast.err  { background: var(--error-bg);   color: var(--error-fg); }
  #toast.info { background: var(--bg-hover);   color: var(--text-strong); }

  /* ---------- progress bar ---------- */
  .progress {
    margin-top: 10px; height: 22px;
    background: var(--bg);
    border-radius: 11px;
    overflow: hidden; position: relative;
    box-shadow: inset 0 1px 2px rgba(0, 0, 0, 0.12);
  }
  .progress-bar {
    height: 100%;
    background: var(--accent-progress);
    width: 0%;
    transition: width 240ms var(--ease-out);
    border-radius: 11px;
  }
  .progress-bar.indeterminate {
    width: 100% !important;
    background:
      linear-gradient(90deg,
        color-mix(in srgb, var(--accent-progress) 55%, transparent) 0%,
        var(--accent-progress) 50%,
        color-mix(in srgb, var(--accent-progress) 55%, transparent) 100%);
    background-size: 200% 100%;
    animation: indet-slide 1.2s linear infinite;
  }
  .progress-bar.ok  { background: var(--success); }
  .progress-bar.err { background: var(--error); }
  .progress-text {
    position: absolute; inset: 0;
    display: flex; align-items: center; justify-content: center;
    font-size: 11px; font-weight: 600; color: #fff;
    text-shadow: 0 1px 2px rgba(0, 0, 0, 0.45);
    white-space: nowrap; padding: 0 8px; pointer-events: none;
  }
  @keyframes indet-slide {
    0%   { background-position: 200% 0; }
    100% { background-position: -200% 0; }
  }

  /* ---------- section wrappers (animatable for empty-state collapse) ---------- */
  .section {
    overflow: hidden;
    transition:
      opacity      380ms var(--ease-out),
      transform    380ms var(--ease-out),
      max-height   380ms var(--ease-out),
      margin       380ms var(--ease-out);
  }
  .section.removing {
    opacity: 0;
    transform: translateY(-4px) scale(0.99);
    max-height: 0 !important;
    margin: 0 !important;
  }

  /* ---------- accessibility: honor reduced motion ---------- */
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      animation-duration: 0.001ms !important;
      animation-iteration-count: 1 !important;
      transition-duration: 0.001ms !important;
      scroll-behavior: auto !important;
    }
    .maybe-entry.removing, .entry.removing {
      transform: none !important;
    }
  }
"""

DROP_JS = """
(function() {
  const toast = document.getElementById('toast');
  function showToast(msg, kind) {
    toast.textContent = msg;
    toast.className = 'show ' + (kind || 'info');
    setTimeout(() => { toast.className = (kind || 'info'); }, 4500);
  }
  function prevent(e) { e.preventDefault(); e.stopPropagation(); }
  function humanBytes(n) {
    if (n < 1024) return n + ' B';
    if (n < 1048576) return (n / 1024).toFixed(0) + ' KB';
    return (n / 1048576).toFixed(1) + ' MB';
  }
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
  function clearProgress(p) { if (p && p.parentNode) p.parentNode.removeChild(p); }

  function upload(file, targetEl, citekey) {
    if (!file || !/\\.pdf$/i.test(file.name)) {
      showToast('Not a PDF: ' + (file ? file.name : '(no file)'), 'err');
      return;
    }
    const progressEl = ensureProgressEl(targetEl);
    setProgress(progressEl, 0, 'Copying ' + humanBytes(file.size) + '…');

    const fd = new FormData();
    fd.append('file', file);
    if (citekey) fd.append('citekey', citekey);

    const xhr = new XMLHttpRequest();
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      const pct = (e.loaded / e.total) * 100;
      setProgress(progressEl, pct,
        Math.round(pct) + '% · ' + humanBytes(e.loaded) + ' / ' + humanBytes(e.total));
    };
    xhr.upload.onload = () => {
      setProgress(progressEl, 100,
        'Saved locally — syncing to mini via iCloud…', 'indeterminate');
    };
    xhr.onload = () => {
      let j = {};
      try { j = JSON.parse(xhr.responseText); } catch (_) {}
      if (j.ok) {
        showToast('Dropped into iCloud inbox · ' + j.saved_as, 'ok');
        watchUpload(j.saved_as, progressEl);
      } else {
        const msg = 'Save failed: ' + (j.detail || j.error || 'unknown');
        setProgress(progressEl, 100, msg, 'err');
        showToast(msg, 'err');
        setTimeout(() => clearProgress(progressEl), 6000);
      }
    };
    xhr.onerror = () => {
      setProgress(progressEl, 100, 'Save failed (network)', 'err');
      showToast('Save failed: localhost unreachable', 'err');
    };
    xhr.open('POST', '/attach');
    xhr.send(fd);
  }

  // Per-upload state machine: poll /api/intake-status until we hit a
  // terminal state (attached or unmatched). Updates the same progress
  // bar in place so the user can read the file's actual phase rather
  // than a static guess.
  function watchUpload(filename, progressEl) {
    const baseline = parseInt(document.body.dataset.backlogCount || '0', 10);
    let lastPhase = 'syncing';
    setProgress(progressEl, 100,
      'Saved locally — syncing to mini via iCloud…', 'indeterminate');

    const tick = async () => {
      let st = null;
      try {
        const r = await fetch('/api/intake-status?filename=' +
                              encodeURIComponent(filename));
        st = await r.json();
      } catch (_) { /* keep current phase, retry */ }

      if (st) {
        // Terminal: fractus parked it in unmatched/. Stop polling, leave
        // the message visible so the user can drop on a specific entry.
        if (st.in_backend_unmatched) {
          setProgress(progressEl, 100,
            'No DOI match — parked in intake/unmatched/. Drop on a ' +
            'specific entry below to force-attach.', 'err');
          return;
        }
        // Backend processing: file is on fractus but not yet moved.
        if (st.in_backend_intake && lastPhase !== 'processing') {
          setProgress(progressEl, 100,
            'Synced to mini — extracting DOI + attaching…', 'indeterminate');
          lastPhase = 'processing';
        }
        // Terminal: file vanished from both mb and fractus intake. Use the
        // backlog count as the tiebreaker between "attached" and
        // "removed for some other reason."
        if (!st.in_mb_intake && !st.in_backend_intake && !st.in_backend_unmatched) {
          if (typeof st.backend_backlog_count === 'number' &&
              st.backend_backlog_count < baseline) {
            setProgress(progressEl, 100, 'Attached to glean ✓', 'ok');
            showToast('Attached ✓', 'ok');
            // Tick the backlog counter down immediately for visual
            // feedback. The reload that follows ~1.5 s later syncs
            // the actual entry list (we don't currently know which
            // specific .entry card matches the attached PDF, so we
            // can't selectively remove it without a reload).
            decrementCount('backlog');
            setTimeout(() => location.reload(), 1500);
            return;
          }
          // File is gone but backlog didn't shrink. Likely a race —
          // the watcher consumed the file but fractus has not yet propagated
          // the JSON write iCloud-wise. Wait one more tick.
        }
      }
      setTimeout(tick, 4000);
    };
    setTimeout(tick, 4000);
  }

  // Global dropzone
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
      upload(f, gz, null);
    });
  }

  // Per-entry dropzones force-attach to the chosen citekey via a
  // sidecar metadata file — bypasses DOI extraction so PDFs whose
  // text won't yield a clean DOI match still attach to the right
  // record.
  document.querySelectorAll('.entry').forEach(el => {
    const ck = el.dataset.citekey;
    ['dragenter','dragover'].forEach(evt => el.addEventListener(evt, e => {
      prevent(e); el.classList.add('drag-over');
    }));
    ['dragleave','dragend','drop'].forEach(evt => el.addEventListener(evt, e => {
      el.classList.remove('drag-over');
    }));
    el.addEventListener('drop', e => {
      prevent(e);
      const f = e.dataTransfer.files[0];
      upload(f, el, ck || null);
    });
  });

  window.addEventListener('dragover', e => e.preventDefault());
  window.addEventListener('drop', e => e.preventDefault());

  // Action handlers for the four kinds of buttons we now render:
  //   add / skip                (review queue maybes)
  //   author-follow / author-dismiss (author proposals)
  // All four route through the same flow: disable, fire, animate-out
  // on success, restore on failure. countKey indicates which section
  // counter pill to decrement.
  const ACTION_CONFIG = {
    'add':              { url: '/api/review/add',      label: 'Adding…',     ok: 'Added · ',     countKey: 'review' },
    'skip':             { url: '/api/review/skip',     label: 'Skipping…',   ok: 'Skipped · ',   countKey: 'review' },
    'author-follow':    { url: '/api/author/follow',   label: 'Following…',  ok: 'Following · ', countKey: 'author' },
    'author-dismiss':   { url: '/api/author/dismiss',  label: 'Dismissing…', ok: 'Dismissed · ', countKey: 'author' },
  };

  function actionSucceeded(action, payload) {
    if (!payload || !payload.ok) return false;
    if (action === 'add' || action === 'skip') {
      return ['removed', 'already_decided', 'already_removed'].includes(payload.review_status);
    }
    return true;
  }

  // Locate the count pill for a section, decrement its number in place,
  // and (if it hit zero) fade out the whole section so we don't leave
  // a "🤔 0" badge sitting above an empty area.
  function decrementCount(key) {
    const pill = document.querySelector('.count-pill[data-count-key="' + key + '"]');
    if (!pill) return;
    const cur = parseInt(pill.dataset.count || '0', 10);
    const next = Math.max(0, cur - 1);
    pill.dataset.count = String(next);
    const prefix = pill.dataset.countPrefix || '';
    pill.textContent = prefix + next;
    if (next === 0) {
      const section = document.getElementById('section-' + key);
      if (section) {
        const h = section.offsetHeight;
        section.style.maxHeight = h + 'px';
        void section.offsetHeight;
        section.classList.add('removing');
        setTimeout(() => section.remove(), 380);
      }
    }
  }

  document.querySelectorAll('.btn[data-action]').forEach(btn => {
    btn.addEventListener('click', async () => {
      const action = btn.dataset.action;
      const cfg = ACTION_CONFIG[action];
      if (!cfg) return;
      const doi = btn.dataset.doi || '';
      const author = btn.dataset.author || '';
      const card = btn.closest('.maybe-entry');
      const siblings = card ? card.querySelectorAll('.btn') : [];
      siblings.forEach(b => b.disabled = true);
      const orig = btn.textContent;
      btn.textContent = cfg.label;
      try {
        const fd = new URLSearchParams();
        if (doi)    fd.append('doi', doi);
        if (author) fd.append('author', author);
        const r = await fetch(cfg.url, {
          method: 'POST',
          headers: {'Content-Type': 'application/x-www-form-urlencoded'},
          body: fd.toString(),
        });
        const j = await r.json();
        if (actionSucceeded(action, j)) {
          showToast(cfg.ok + (doi || author), 'ok');
          if (card) {
            // CSS can't transition from height:auto to 0. Pin the
            // current pixel height first, force a reflow so the
            // browser commits the value, then add the .removing class
            // so max-height animates 0->0 from a known starting point.
            const h = card.offsetHeight;
            card.style.maxHeight = h + 'px';
            void card.offsetHeight;
            card.classList.add('removing');
            setTimeout(() => card.remove(), 360);
          }
          decrementCount(cfg.countKey);
        } else {
          showToast('Failed: ' + (j.detail || j.error || 'unknown'), 'err');
          siblings.forEach(b => b.disabled = false);
          btn.textContent = orig;
        }
      } catch (e) {
        showToast('Request failed: ' + e.message, 'err');
        siblings.forEach(b => b.disabled = false);
        btn.textContent = orig;
      }
    });
  });
})();
"""


def _esc(s: str) -> str:
    return _html.escape(s or '', quote=True)


def _doi_link(doi: str) -> str:
    return f'https://doi.org/{doi}' if doi.startswith('10.') else ''


def _fmt_age(iso_ts: str) -> str:
    if not iso_ts:
        return ''
    try:
        dt = datetime.strptime(iso_ts, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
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


def _author_proposal_html(e: dict) -> str:
    name = _esc(e.get('author') or '(unknown)')
    n = e.get('count', 0)
    samples = e.get('samples') or []
    samples_html = ''
    if samples:
        bits = []
        for s in samples:
            t = _esc((s.get('title') or '')[:90])
            doi = s.get('doi') or ''
            url = _doi_link(doi)
            if url:
                bits.append(f'<li><a href="{_esc(url)}" target="_blank" '
                            f'class="link">{t}</a></li>')
            else:
                bits.append(f'<li>{t}</li>')
        samples_html = (
            '<ul style="margin:6px 0 0 0;padding-left:20px;'
            'font-size:12px;line-height:1.5;">' + ''.join(bits) + '</ul>'
        )
    return (
        f'<div class="maybe-entry" data-author="{name}">'
        f'<div class="title">{name}</div>'
        f'<div class="maybe-meta">'
        f'<span class="t-muted">First author on </span>'
        f'<span class="pill-info" style="margin:0 4px;">{n} accepted paper{"s" if n != 1 else ""}</span>'
        f'<span class="t-muted">since the loop started.</span>'
        f'</div>'
        f'{samples_html}'
        f'<div class="maybe-actions">'
        f'<button class="btn btn-add"  data-action="author-follow"   data-author="{name}">+ Follow</button>'
        f'<button class="btn btn-skip" data-action="author-dismiss"  data-author="{name}">× Dismiss</button>'
        f'</div>'
        f'</div>'
    )


def _maybe_entry_html(e: dict) -> str:
    title = _esc(e.get('title') or '(no title)')
    doi = e.get('doi') or ''
    url = e.get('url') or _doi_link(doi)
    authors = _esc(e.get('authors') or '')
    journal = _esc(e.get('journal') or '')
    confidence = _esc(e.get('confidence') or '')
    reasoning = _esc(e.get('reasoning') or '')

    title_html = (
        f'<a href="{_esc(url)}" target="_blank" class="link t-default">{title}</a>'
        if url else title
    )

    meta_parts = []
    if authors:
        # Trim to keep card scannable; full list still in the queue file.
        short_authors = authors[:160] + ('…' if len(authors) > 160 else '')
        meta_parts.append(f'<span class="t-muted">{short_authors}</span>')
    if journal:
        meta_parts.append(f'<span class="t-muted">· {journal}</span>')
    if confidence:
        meta_parts.append(
            f'<span class="pill-info" style="margin-left:8px;">'
            f'maybe · {confidence}</span>'
        )
    meta_html = '<div class="maybe-meta">' + ' '.join(meta_parts) + '</div>' if meta_parts else ''

    reasoning_html = (
        f'<div class="maybe-reasoning t-default">{reasoning}</div>'
        if reasoning else ''
    )

    return (
        f'<div class="maybe-entry" data-doi="{_esc(doi)}">'
        f'<div class="title">{title_html}</div>'
        f'{meta_html}'
        f'{reasoning_html}'
        f'<div class="maybe-actions">'
        f'<button class="btn btn-add"  data-action="add"  data-doi="{_esc(doi)}">+ Add to glean</button>'
        f'<button class="btn btn-skip" data-action="skip" data-doi="{_esc(doi)}">× Skip</button>'
        f'</div>'
        f'</div>'
    )


def _entry_html(e: dict) -> str:
    title = _esc(e.get('title') or '(no title)')
    doi = e.get('doi') or ''
    citekey = e.get('citekey') or ''
    tried = e.get('tried') or []
    added_at = e.get('added_at') or ''
    doi_url = _doi_link(doi)

    title_html = (f'<a href="{_esc(doi_url)}" target="_blank" class="link t-default">{title}</a>'
                  if doi_url else title)

    chips = []
    if doi:
        chips.append(
            f'<span class="chip mono-small">'
            f'<a href="{_esc(doi_url)}" target="_blank" class="link">{_esc(doi)}</a>'
            f'</span>'
        )
    if citekey:
        chips.append(
            f'<span class="t-muted" style="margin-left:10px;">'
            f'citekey <span class="mono">{_esc(citekey)}</span></span>'
        )
    if added_at:
        chips.append(
            f'<span class="t-muted" style="margin-left:10px;">'
            f'queued {_esc(_fmt_age(added_at))}</span>'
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
        f'Drop the PDF here (or on the global zone) to queue for attach.</div>'
        f'</div>'
    )


def render_page() -> str:
    data, err = fetch_backlog()
    entries = data.get('entries', []) if data else []
    n = data.get('count', 0) if data else 0

    rdata, rerr = fetch_review_queue()
    rentries = rdata.get('entries', []) if rdata else []
    rn = rdata.get('count', 0) if rdata else 0

    adata, _ = fetch_author_proposals()
    aentries = adata.get('entries', []) if adata else []
    an = adata.get('count', 0) if adata else 0

    host = 'mb (local)'
    now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')

    banner = ''
    if err:
        banner = (
            f'<div class="banner">Mini backend unavailable — showing empty state. '
            f'<span class="mono">{_esc(err)}</span></div>'
        )
    if rerr and not err:
        banner = (
            f'<div class="banner">Review queue unavailable. '
            f'<span class="mono">{_esc(rerr)}</span></div>'
        )

    # --- Author proposals (top-most, above pending decisions) ---
    author_section = ''
    if an > 0:
        author_intro = (
            f'<div style="margin-top:6px;margin-bottom:8px;">'
            f'<span class="pill-warn count-pill" data-count-key="author" '
            f'data-count="{an}" data-count-prefix="👤 ">👤 {an}</span>'
            f'<span class="t-muted" style="margin-left:10px;">'
            f'author(s) keep showing up as first author on papers '
            f'you\'ve accepted from the maybe queue. Follow adds them '
            f'to <span class="mono">interests_context.md</span> so the '
            f'filter biases their future papers toward "save"; Dismiss '
            f'tells the loop to stop proposing them.'
            f'</span></div>'
        )
        author_cards = ''.join(_author_proposal_html(e) for e in aentries)
        author_section = (
            '<section id="section-author" class="section">'
            '<h2>Author proposals</h2>'
            + author_intro + author_cards
            + '<div style="height:24px;"></div>'
            '</section>'
        )

    # --- Pending decisions section (between author proposals and PDF backlog) ---
    review_section = ''
    if rn > 0:
        review_intro = (
            f'<div style="margin-top:6px;margin-bottom:8px;">'
            f'<span class="pill-warn count-pill" data-count-key="review" '
            f'data-count="{rn}" data-count-prefix="🤔 ">🤔 {rn}</span>'
            f'<span class="t-muted" style="margin-left:10px;">'
            f'paper(s) the worker classified as "maybe" — your call. '
            f'Add puts the record in glean (and queues a PDF if not '
            f'already attached); Skip drops it from the queue.'
            f'</span></div>'
        )
        cards = ''.join(_maybe_entry_html(e) for e in rentries)
        review_section = (
            '<section id="section-review" class="section">'
            '<h2>Pending decisions</h2>'
            + review_intro + cards
            + '<div style="height:24px;"></div>'
            '</section>'
        )

    # --- PDF backlog section ---
    if n == 0 and not err:
        backlog_section = (
            '<section id="section-backlog" class="section">'
            '<h2>PDF backlog</h2>'
            '<div style="margin-top:6px;">'
            '<span class="pill-ok">✓ 0</span>'
            '<span class="t-muted" style="margin-left:10px;">'
            'Backlog is empty. paper_intake has a PDF for everything it added.'
            '</span></div>'
            '</section>'
        )
    else:
        pill = (f'<span class="pill-warn count-pill" data-count-key="backlog" '
                f'data-count="{n}" data-count-prefix="⚠ ">⚠ {n}</span>') if n else ''
        intro = (
            f'<div style="margin-top:6px;margin-bottom:6px;">{pill}'
            f'<span class="t-muted" style="margin-left:10px;">'
            f'paper(s) in glean that still need a PDF. Drop below — the file '
            f'lands in iCloud and mini auto-attaches within ~1 min.'
            f'</span></div>'
        )
        global_zone = (
            '<div id="drop-global" class="dropzone">'
            'Drop a PDF here. Local save is instant; iCloud handles the hop to mini.'
            '</div>'
        )
        entries_html = ''.join(_entry_html(e) for e in entries)
        backlog_section = (
            '<section id="section-backlog" class="section">'
            '<h2>PDF backlog</h2>'
            + intro + global_zone + entries_html
            + '</section>'
        )

    body_inner = banner + author_section + review_section + backlog_section

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="color-scheme" content="light dark">
<meta name="supported-color-schemes" content="light dark">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>paper_intake — PDF backlog (mb)</title>
<style>{THEME_CSS}</style>
</head>
<body data-backlog-count="{n}">
<div id="toast"></div>
<div class="wrap">
  <h1 class="t-default">paper_intake — PDF backlog</h1>
  <div class="t-muted" style="font-size:12px;">
    Host {_esc(host)} · rendered {_esc(now)} · state mirrored from mini
  </div>
  {body_inner}
  <div class="t-muted" style="margin-top:40px;font-size:11px;">
    Uploads land in <span class="mono">~/Documents/glean/intake/</span> on mb;
    iCloud syncs to mini; inbox watcher attaches + removes. Non-matching PDFs
    get parked in <span class="mono">intake/unmatched/</span>.
  </div>
</div>
<script>{DROP_JS}</script>
</body>
</html>
"""


# ---------- upload handling ----------

def _parse_multipart(body: bytes, boundary: str) -> tuple[bytes, str, str]:
    """Pull the file and optional citekey form field out of a multipart
    body. Returns (file_bytes, filename, citekey). Raises ValueError if
    no file part is found."""
    boundary_bytes = ('--' + boundary).encode('utf-8')
    parts = body.split(boundary_bytes)
    file_bytes = b''
    filename = ''
    citekey = ''
    for p in parts:
        if not p or p in (b'--\r\n', b'--'):
            continue
        if p.startswith(b'\r\n'):
            p = p[2:]
        hdr_end = p.find(b'\r\n\r\n')
        if hdr_end < 0:
            continue
        headers_raw = p[:hdr_end].decode('utf-8', errors='replace')
        part_body = p[hdr_end + 4:]
        if part_body.endswith(b'\r\n'):
            part_body = part_body[:-2]
        cd = ''
        for line in headers_raw.splitlines():
            if line.lower().startswith('content-disposition:'):
                cd = line
                break
        if not cd:
            continue
        name_m = re.search(r'name="([^"]+)"', cd)
        if not name_m:
            continue
        name = name_m.group(1)
        if name == 'file' and 'filename=' in cd:
            fn_m = re.search(r'filename="([^"]*)"', cd)
            file_bytes = part_body
            filename = fn_m.group(1) if fn_m else 'uploaded.pdf'
        elif name == 'citekey':
            citekey = part_body.decode('utf-8', errors='replace').strip()
    if not file_bytes:
        raise ValueError('no file part in multipart body')
    return file_bytes, filename, citekey


_SAFE_FN = re.compile(r'[^A-Za-z0-9._-]+')


def _safe_filename(name: str) -> str:
    """Sanitize a user-supplied filename so it can't escape intake/ or
    clash with reserved names. Collapses unsafe chars to `_`."""
    if not name:
        return 'upload.pdf'
    name = os.path.basename(name).strip()
    if not name.lower().endswith('.pdf'):
        name += '.pdf'
    name = _SAFE_FN.sub('_', name)
    # Avoid purely hidden names or trivial ones that'd mask the file.
    if name in ('.pdf', '_.pdf') or name.startswith('.'):
        name = 'upload_' + name.lstrip('.')
    return name[:200]


def _choose_intake_dest(dest: Path, file_bytes: bytes) -> tuple[Path, bool]:
    """Return (path, reused). Same-bytes retry reuses the existing file."""
    if dest.exists():
        try:
            if dest.read_bytes() == file_bytes:
                return dest, True
        except OSError:
            pass
        dest = dest.with_name(f'{dest.stem}.{uuid.uuid4().hex[:8]}{dest.suffix}')
    return dest, False


def _atomic_write(dest: Path, data: bytes) -> None:
    """Write bytes to `dest` via a temp file in the same directory, then
    os.rename for atomicity. iCloud will only start syncing the final
    inode — never a half-written PDF."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f'.{uuid.uuid4().hex}.tmp'
    try:
        with open(tmp, 'wb') as f:
            f.write(data)
        os.rename(tmp, dest)
    except Exception:
        try: tmp.unlink()
        except Exception: pass
        raise


# ---------- HTTP ----------

OPERATION_ID_HEADER = 'X-Glean-Operation-ID'
_OPERATION_GATE = OperationGate()
_INTAKE_LOCKS = KeyedLocks(prefix='intake')
_OPERATION_RESPONSE_CACHE = _OPERATION_GATE


def _proxy_headers(source_headers) -> dict:
    headers = {
        'Content-Type': source_headers.get(
            'Content-Type',
            'application/x-www-form-urlencoded',
        ),
    }
    operation_id = source_headers.get(OPERATION_ID_HEADER)
    if operation_id:
        headers[OPERATION_ID_HEADER] = operation_id
    return headers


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


class Handler(http.server.BaseHTTPRequestHandler):

    def _json(self, status: int, body: dict) -> None:
        operation_id = self.headers.get(OPERATION_ID_HEADER)
        body = _with_operation_ack(body, operation_id)
        _remember_operation_response(operation_id, status, body)
        payload = json.dumps(body).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path in ('/', '/index.html'):
            body = render_page().encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == '/health':
            upstream, err = fetch_backlog()
            # Count top-level PDFs; surface TCC blocks instead of lying.
            # Using os.listdir because Path.glob() swallows PermissionError
            # silently and returns an empty iterator — indistinguishable
            # from "dir is empty" when TCC is actually blocking us.
            pending = None
            tcc_err = None
            if INTAKE_DIR.exists():
                try:
                    pending = sum(
                        1 for n in os.listdir(INTAKE_DIR)
                        if n.lower().endswith('.pdf')
                    )
                except PermissionError as e:
                    tcc_err = (
                        f'{e} — grant Full Disk Access to ToolsPythonRunner.app '
                        f'in System Settings > Privacy & Security'
                    )
            self._json(200, {
                'ok': tcc_err is None,
                'host': 'mb',
                'intake_dir': str(INTAKE_DIR),
                'pending_in_intake': pending,
                'tcc_error': tcc_err,
                'upstream': {
                    'count': (upstream or {}).get('count'),
                    'error': err or None,
                },
            })
        elif self.path == '/api/backlog':
            upstream, err = fetch_backlog()
            if err:
                return self._json(502, {'ok': False, 'error': err})
            self._json(200, upstream)
        elif self.path == '/api/review-queue':
            d, err = fetch_review_queue()
            if err:
                return self._json(502, {'ok': False, 'error': err})
            self._json(200, d)
        elif self.path == '/api/author-proposals':
            d, err = fetch_author_proposals()
            if err:
                return self._json(502, {'ok': False, 'error': err})
            self._json(200, d)
        elif self.path.startswith('/api/intake-status'):
            # Combine local intake state with fractus's intake, unmatched, and
            # backlog state.
            from urllib.parse import urlparse as _urlparse, parse_qs as _qs
            qs = _qs(_urlparse(self.path).query)
            fn = (qs.get('filename', ['']) or [''])[0]
            if not fn:
                return self._json(400, {'error': 'missing filename'})
            in_mb_intake = (INTAKE_DIR / fn).exists()
            try:
                with urllib.request.urlopen(
                    f'{BACKEND_BASE}/api/intake-status?filename='
                    f'{urllib.parse.quote(fn)}',
                    timeout=BACKEND_FETCH_TIMEOUT_S,
                ) as r:
                    backend = json.loads(r.read().decode('utf-8'))
            except Exception as e:
                backend = {'error': f'mini unreachable: {e}'}
            self._json(200, {
                'filename': fn,
                'in_mb_intake': in_mb_intake,
                'in_backend_intake': backend.get('in_intake'),
                'in_backend_unmatched': backend.get('in_unmatched'),
                'backend_backlog_count': backend.get('backlog_count'),
                'backend_error': backend.get('error'),
            })
        else:
            self.send_response(404)
            self.end_headers()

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
        # Proxy review-queue + author actions to fractus. The Add path may
        # take tens of seconds (CrossRef + PDF fetch); the others are
        # instant. One unified proxy block handles all four.
        if self.path in ('/api/review/add', '/api/review/skip',
                         '/api/author/follow', '/api/author/dismiss'):
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                length = 0
            body = self.rfile.read(length) if length else b''
            timeout = (BACKEND_REVIEW_ADD_TIMEOUT_S
                       if self.path == '/api/review/add'
                       else BACKEND_FETCH_TIMEOUT_S)
            try:
                req = urllib.request.Request(
                    f'{BACKEND_BASE}{self.path}',
                    data=body, method='POST',
                    headers=_proxy_headers(self.headers),
                )
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    payload = r.read()
                    status = r.status
                try:
                    parsed = json.loads(payload.decode('utf-8') or '{}')
                    if isinstance(parsed, dict):
                        parsed = _with_operation_ack(
                            parsed, self.headers.get(OPERATION_ID_HEADER),
                        )
                        _remember_operation_response(
                            self.headers.get(OPERATION_ID_HEADER),
                            status,
                            parsed,
                        )
                        payload = json.dumps(parsed).encode('utf-8')
                except json.JSONDecodeError:
                    pass
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except Exception as e:
                self._json(502, {'ok': False, 'error': 'upstream',
                                 'detail': str(e)})
            return

        if self.path != '/attach':
            self.send_response(404); self.end_headers(); return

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
        if length <= 0 or length > MAX_UPLOAD_BYTES:
            return self._json(413, {'ok': False, 'error': 'payload too large or missing'})

        body = self.rfile.read(length)
        if len(body) != length:
            return self._json(400, {'ok': False, 'error': 'truncated_upload',
                                    'detail': f'expected {length}, got {len(body)}'})
        closing = ('--' + boundary + '--').encode('utf-8')
        if closing not in body:
            return self._json(400, {'ok': False, 'error': 'incomplete_multipart'})

        try:
            file_bytes, filename, citekey = _parse_multipart(body, boundary)
        except ValueError as e:
            return self._json(400, {'ok': False, 'error': 'bad multipart', 'detail': str(e)})

        if not file_bytes.startswith(b'%PDF-'):
            return self._json(400, {'ok': False, 'error': 'not_a_pdf'})

        INTAKE_DIR.mkdir(parents=True, exist_ok=True)
        safe = _safe_filename(filename)
        dest = INTAKE_DIR / safe
        with _INTAKE_LOCKS.locked(safe):
            dest, reused = _choose_intake_dest(dest, file_bytes)
            if citekey:
                try:
                    _atomic_write(
                        dest.with_suffix(dest.suffix + '.citekey'),
                        citekey.encode('utf-8'),
                    )
                except Exception as e:
                    log(f'SIDECAR_WRITE failed: {e}')
            if not reused:
                try:
                    _atomic_write(dest, file_bytes)
                except Exception as e:
                    log(f'ATOMIC_WRITE failed: {e}')
                    return self._json(500, {'ok': False, 'error': 'write_failed',
                                            'detail': str(e)})
            log(f'SAVED {dest.name} bytes={len(file_bytes)} citekey={citekey or ""}')
            return self._json(200, {
                'ok': True, 'saved_as': dest.name,
                'bytes': len(file_bytes), 'citekey': citekey or None,
            })

    def log_message(self, fmt, *args):
        msg = fmt % args if args else fmt
        # Skip noisy GET-200 hits on the main page so launchd logs stay small.
        if self.command == 'GET' and (' 200 ' in msg) and (' / ' in msg or 'health' in msg):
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
    INTAKE_DIR.mkdir(parents=True, exist_ok=True)
    with ThreadedServer((BIND, PORT), Handler) as srv:
        print(f'paper_intake frontend listening on {BIND}:{PORT}', flush=True)
        srv.serve_forever()


if __name__ == '__main__':
    main()
