#!/usr/bin/env python3
"""Watch ~/Documents/glean/intake/ and attach PDFs to glean records.

Triggered by the com.miyawaki.paper-intake-inbox-watch LaunchAgent:
  - WatchPaths fires when the directory changes (iCloud dropped a file)
  - StartInterval reruns every 60 s as a fallback poll

For each *.pdf in the inbox:
  1. Wait for iCloud sync to report Current + size to stop changing
  2. Extract DOI via pdftotext on the whole document
  3. If DOI matches a pdf_backlog entry → glean attach --move → remove
     the entry from pdf_backlog.json
  4. Else → move the file to intake/unmatched/ so it's visible but not
     retried on every tick

Idempotent: safe to rerun on partial failures. Uses --move so the
inbox file is deleted iff glean accepts it; iCloud propagates the
deletion back to mb.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from io_lock import KeyedLocks, exclusive_file_lock

sys.path.insert(0, str(Path(__file__).parent))
import pdf_backlog
from glean_backend import GLEAN_RUNNER, glean_subprocess_env

_DOI_LOCKS = KeyedLocks(prefix='doi')
_CITEKEY_LOCKS = KeyedLocks(prefix='citekey')

INTAKE_DIR = Path.home() / 'Documents' / 'glean' / 'intake'
UNMATCHED_DIR = INTAKE_DIR / 'unmatched'
LOG_PATH = Path.home() / 'Library' / 'Logs' / 'paper-intake-inbox-watch.log'

PDFTOTEXT = '/opt/homebrew/bin/pdftotext'
MDLS = '/usr/bin/mdls'

DOI_REGEX = re.compile(r'\b10\.\d{4,9}/[-._;()/:A-Z0-9]+', re.IGNORECASE)

SETTLE_MAX_S = 180
SETTLE_CHECK_INTERVAL_S = 2.0
SIZE_STABILITY_WINDOW_S = 1.5


def log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with open(LOG_PATH, 'a') as f:
        f.write(f'[{ts}] {msg}\n')


def icloud_current(path: Path) -> bool:
    """True if iCloud reports the file is fully downloaded + current.

    For files outside iCloud's ubiquity container, `mdls` returns
    `(null)` for this attribute — treat that as "ready" (it's just a
    regular local file)."""
    try:
        r = subprocess.run(
            [MDLS, '-name', 'kMDItemUbiquitousItemDownloadingStatus',
             '-raw', str(path)],
            capture_output=True, text=True, timeout=5,
        )
    except Exception:
        return False
    out = (r.stdout or '').strip()
    if out in ('(null)', ''):
        return True
    return 'Current' in out


def wait_settled(path: Path) -> bool:
    """Block until iCloud is Current AND size is stable across a short
    window, or SETTLE_MAX_S elapses. Returns False on timeout or if
    the file disappears mid-wait."""
    deadline = time.time() + SETTLE_MAX_S
    last_state = ''
    while time.time() < deadline:
        if not path.exists():
            log(f'SETTLE vanished: {path.name}')
            return False
        if not icloud_current(path):
            if last_state != 'downloading':
                log(f'SETTLE waiting iCloud: {path.name}')
                last_state = 'downloading'
            time.sleep(SETTLE_CHECK_INTERVAL_S)
            continue
        try:
            s1 = path.stat().st_size
        except FileNotFoundError:
            return False
        time.sleep(SIZE_STABILITY_WINDOW_S)
        try:
            s2 = path.stat().st_size
        except FileNotFoundError:
            return False
        if s1 == s2 and s1 > 0:
            log(f'SETTLE stable: {path.name} size={s1}')
            return True
        log(f'SETTLE size changed: {path.name} {s1}->{s2}')
        last_state = 'changing'
    log(f'SETTLE TIMEOUT: {path.name} gave up after {SETTLE_MAX_S}s')
    return False


def extract_doi(path: Path) -> str:
    try:
        r = subprocess.run(
            [PDFTOTEXT, str(path), '-'],
            capture_output=True, text=True, timeout=30,
        )
    except Exception as e:
        log(f'pdftotext error on {path.name}: {e}')
        return ''
    if r.returncode != 0:
        return ''
    m = DOI_REGEX.search(r.stdout)
    if not m:
        return ''
    return m.group(0).rstrip('.,;)')


def glean_attach(citekey: str, path: Path) -> tuple[bool, str]:
    """Attach a PDF to a glean record.

    Stages the PDF through /tmp before invoking `glean attach` because
    macOS's `fcopyfile()` (used by Python's shutil.copy2) deadlocks with
    EDEADLK when the source and destination are both on the same iCloud-
    managed APFS volume — a known clone-on-same-volume issue. /tmp is on
    the system volume, so the staged copy lives in a different APFS
    container and `fcopyfile()` falls back to a regular read+write.

    Glean's --move deletes the staging file on success; we then unlink
    the original in intake/ ourselves.
    """
    import uuid as _uuid
    staging = Path('/tmp') / f'paper_intake_attach_{_uuid.uuid4().hex}.pdf'
    # macOS's fcopyfile() syscall returns EDEADLK when the source is an
    # iCloud-managed file — and BOTH Python's shutil.copy*/copyfileobj
    # AND /bin/cp use fcopyfile under the hood. /bin/cat is the only
    # path I've found that reliably reads iCloud sources without
    # tripping the deadlock (it uses pure read() syscalls, no clone
    # path). Empirically tested 2026-04-24.
    try:
        with open(staging, 'wb') as dst:
            rc = subprocess.run(
                ['/bin/cat', str(path)],
                stdout=dst, stderr=subprocess.PIPE, timeout=120,
            )
    except Exception as e:
        if staging.exists():
            try: staging.unlink()
            except Exception: pass
        return False, f'cat staging failed: {e}'
    if rc.returncode != 0:
        err = rc.stderr.decode('utf-8', errors='replace').strip()
        if staging.exists():
            try: staging.unlink()
            except Exception: pass
        return False, f'cat staging rc={rc.returncode}: {err}'
    if staging.stat().st_size != path.stat().st_size:
        # Belt-and-suspenders: if cat got truncated for any reason,
        # don't hand glean a partial PDF.
        try: staging.unlink()
        except Exception: pass
        return False, 'cat staging produced wrong-sized file'

    try:
        r = subprocess.run(
            [GLEAN_RUNNER, 'glean-cli', 'attach', '--move', citekey,
             str(staging)],
            capture_output=True, text=True, timeout=120,
            env=glean_subprocess_env(),
        )
    except Exception as e:
        if staging.exists():
            try: staging.unlink()
            except Exception: pass
        return False, f'subprocess error: {e}'

    if r.returncode == 0:
        # --move deleted the staging file. Now remove the original from
        # intake/ — glean only saw the staged copy.
        try:
            path.unlink()
        except Exception as e:
            log(f'unlink intake source failed for {path.name}: {e}')
        return True, (r.stdout.strip() or 'ok')

    # glean failed; clean up if the staging file is still there.
    if staging.exists():
        try: staging.unlink()
        except Exception: pass
    return False, (r.stderr.strip() or f'glean rc={r.returncode}')


def move_to_unmatched(path: Path) -> None:
    UNMATCHED_DIR.mkdir(exist_ok=True)
    target = UNMATCHED_DIR / path.name
    # Avoid clobbering an earlier file of the same name.
    if target.exists():
        stem, suffix = target.stem, target.suffix
        i = 1
        while target.exists():
            target = UNMATCHED_DIR / f'{stem}.{i}{suffix}'
            i += 1
    try:
        path.rename(target)
    except Exception as e:
        log(f'MOVE_UNMATCHED failed for {path.name}: {e}')


def _read_citekey_sidecar(pdf_path: Path) -> str:
    """Look for `<pdf>.citekey` next to the PDF. The mb-side server writes
    this when the user drops onto a specific backlog entry — it lets us
    skip DOI extraction and force-attach to the chosen record."""
    sidecar = pdf_path.with_suffix(pdf_path.suffix + '.citekey')
    if not sidecar.exists():
        return ''
    try:
        return sidecar.read_text().strip()
    except Exception as e:
        log(f'sidecar read failed for {sidecar.name}: {e}')
        return ''


def _delete_sidecar(pdf_path: Path) -> None:
    sidecar = pdf_path.with_suffix(pdf_path.suffix + '.citekey')
    if sidecar.exists():
        try:
            sidecar.unlink()
        except Exception as e:
            log(f'sidecar unlink failed for {sidecar.name}: {e}')


def process_pdf(path: Path) -> None:
    log(f'PROCESS {path.name}')
    with exclusive_file_lock(path):
        _process_pdf_unlocked(path)


def _process_pdf_unlocked(path: Path) -> None:
    if not path.exists():
        return
    if not wait_settled(path):
        log(f'SKIP unsettled: {path.name}')
        return

    # Sidecar wins: explicit user choice via per-entry drop. We trust it
    # and don't run pdftotext at all (which is exactly what the user
    # asked for when they dropped on a specific entry — usually because
    # auto-extraction is unreliable for that PDF).
    forced_ck = _read_citekey_sidecar(path)
    if forced_ck:
        log(f'FORCED citekey={forced_ck} from sidecar for {path.name}')
        with _CITEKEY_LOCKS.locked(forced_ck.lower()):
            ok, detail = glean_attach(forced_ck, path)
        if not ok:
            log(f'ATTACH_FAILED (forced) citekey={forced_ck}: {detail}')
            return
        # Map citekey back to a DOI so we can prune the backlog entry.
        for k, e in pdf_backlog._load().items():
            if (e.get('citekey') or '').lower() == forced_ck.lower():
                pdf_backlog.remove(e.get('doi') or k)
                break
        _delete_sidecar(path)
        log(f'ATTACHED (forced) citekey={forced_ck}')
        return

    doi = extract_doi(path)
    if not doi:
        log(f'NO_DOI {path.name} -> unmatched/')
        move_to_unmatched(path)
        return
    log(f'EXTRACTED doi={doi} from {path.name}')
    entry = pdf_backlog._load().get(doi.lower())
    if not entry:
        log(f'NO_MATCH doi={doi} -> unmatched/')
        move_to_unmatched(path)
        return
    citekey = entry.get('citekey', '')
    if not citekey:
        log(f'NO_CITEKEY doi={doi}; leaving in place for manual review')
        return
    with _DOI_LOCKS.locked(doi.lower()):
        with _CITEKEY_LOCKS.locked(citekey.lower()):
            ok, detail = glean_attach(citekey, path)
    if not ok:
        log(f'ATTACH_FAILED citekey={citekey} doi={doi}: {detail}')
        return
    pdf_backlog.remove(entry.get('doi') or doi)
    log(f'ATTACHED citekey={citekey} doi={doi}')


def main() -> int:
    if not INTAKE_DIR.exists():
        INTAKE_DIR.mkdir(parents=True, exist_ok=True)
        return 0
    # Top-level *.pdf only. Subdirs (unmatched/, _paused/) are
    # explicitly off-limits — anything in them is either user-managed
    # or already triaged.
    try:
        # Path.glob() can turn a macOS TCC denial into an empty iterator.
        # os.listdir() preserves PermissionError so the launchd failure is
        # observable instead of masquerading as an empty inbox.
        pdfs = sorted(
            INTAKE_DIR / name
            for name in os.listdir(INTAKE_DIR)
            if name.lower().endswith('.pdf') and (INTAKE_DIR / name).is_file()
        )
    except PermissionError as e:
        # macOS TCC protects ~/Documents/. LaunchAgents use the signed
        # ToolsPythonRunner app as their stable privacy identity; without its
        # Full Disk Access grant, directory reads fail with "Operation not
        # permitted". Surface this loudly so the cause is obvious.
        log(f'TCC_BLOCKED reading {INTAKE_DIR}: {e}. '
            f'Grant Full Disk Access to ToolsPythonRunner.app in '
            f'System Settings > Privacy & Security.')
        return 1
    if not pdfs:
        return 0
    log(f'SCAN {len(pdfs)} pdf(s)')
    for p in pdfs:
        try:
            process_pdf(p)
        except Exception as e:
            log(f'UNCAUGHT for {p.name}: {e}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
