#!/usr/bin/env python3
"""Mini-side worker: drain the local archive PDF queue via Sci-Hub/LibGen/AA.

Campus blacklists shadow-library hosts; this process must run on mini
(personal network). It polls the mini backend, fetches one entry per tick,
POSTs the PDF to the local /attach endpoint, and reports attempts.

Usage:
  paper-intake archive_worker.py              # long-running loop
  paper-intake archive_worker.py --once       # process at most one entry
  paper-intake archive_worker.py --dry-run    # resolve mirrors + show queue
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional
sys.path.insert(0, str(Path(__file__).parent))

import archive_fetch
import archive_mirrors
from io_lock import OnceGuard

_ENTRY_ONCE = OnceGuard()

BACKEND_BASE = os.environ.get(
    "PAPER_INTAKE_BACKEND_BASE",
    "http://127.0.0.1:8765",
).rstrip("/")

TICK_S = int(os.environ.get("PAPER_INTAKE_ARCHIVE_TICK_S", "60"))
ALLOWED_HOSTS = {"mini", "fractus"}  # fractus = mini after the cloud-name rename


def _hostname() -> str:
    try:
        import subprocess
        r = subprocess.run(
            ["scutil", "--get", "LocalHostName"],
            capture_output=True, text=True, timeout=5,
        )
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip().lower()
    except Exception:
        pass
    return socket.gethostname().split(".")[0].lower()


def _assert_mini_host() -> None:
    if os.environ.get("PAPER_INTAKE_ARCHIVE_ALLOW_ANY_HOST"):
        return
    host = _hostname()
    if host not in ALLOWED_HOSTS:
        raise SystemExit(
            f"archive_worker refuses to run on host={host!r}; "
            f"expected one of {sorted(ALLOWED_HOSTS)}. "
            f"Set PAPER_INTAKE_ARCHIVE_ALLOW_ANY_HOST=1 to override."
        )


def _http_json(method: str, url: str, payload: Optional[dict] = None,
               timeout: float = 60.0) -> dict:
    data = None
    headers = {"User-Agent": "paper-intake-archive-worker/1.0", "Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        if not body:
            return {}
        return json.loads(body)


def fetch_queue() -> list[dict]:
    url = f"{BACKEND_BASE}/api/archive-queue"
    data = _http_json("GET", url, timeout=30)
    return list(data.get("entries") or [])


def report_attempt(
    *,
    doi: str,
    citekey: str,
    ok: bool,
    tried_labels: list[str],
    error: str = "",
) -> None:
    url = f"{BACKEND_BASE}/api/archive-attempt"
    try:
        _http_json(
            "POST",
            url,
            {
                "doi": doi,
                "citekey": citekey,
                "ok": ok,
                "tried_labels": tried_labels,
                "error": error,
            },
            timeout=30,
        )
    except Exception as exc:
        print(f"[archive] warn: report_attempt failed: {exc}", flush=True)


def attach_pdf(citekey: str, pdf_path: str) -> tuple[bool, str]:
    """POST multipart to the backend /attach with citekey override."""
    boundary = f"----paperintake{int(time.time())}{os.getpid()}"
    filename = Path(pdf_path).name
    with open(pdf_path, "rb") as f:
        pdf_bytes = f.read()

    parts = []
    # citekey field
    parts.append(
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="citekey"\r\n\r\n'
        f"{citekey}\r\n".encode("utf-8")
    )
    # file field
    parts.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; '
            f'filename="{filename}"\r\n'
            f"Content-Type: application/pdf\r\n\r\n"
        ).encode("utf-8")
        + pdf_bytes
        + b"\r\n"
    )
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(parts)

    url = f"{BACKEND_BASE}/attach"
    req = urllib.request.Request(
        url,
        data=body,
        headers={
            "User-Agent": "paper-intake-archive-worker/1.0",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Content-Length": str(len(body)),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                return False, f"non-json attach response: {raw[:200]}"
            if data.get("ok"):
                return True, data.get("detail") or "ok"
            return False, data.get("error") or data.get("detail") or raw[:200]
    except urllib.error.HTTPError as e:
        try:
            detail = e.read().decode("utf-8", errors="replace")[:300]
        except Exception:
            detail = str(e)
        return False, f"HTTP {e.code}: {detail}"
    except Exception as exc:
        return False, str(exc)


def process_entry(entry: dict, *, dry_run: bool = False) -> str:
    doi = entry.get("doi") or ""
    citekey = entry.get("citekey") or ""
    title = entry.get("title") or ""
    year = entry.get("year")
    form = entry.get("form") or "article"
    lane = entry.get("archive_lane") or ""
    tag = citekey or doi or "?"

    if dry_run:
        print(
            f"[archive] dry-run would fetch {tag} form={form} lane={lane} "
            f"year={year} doi={doi}",
            flush=True,
        )
        return "dry-run"

    claim_key = (doi or citekey or tag).lower()
    if not _ENTRY_ONCE.claim(claim_key):
        return "duplicate"

    keep = False
    try:
        print(
            f"[archive] fetching {tag} form={form} lane={lane} year={year}",
            flush=True,
        )
        try:
            mirrors = archive_mirrors.resolve_mirrors()
            result = archive_fetch.fetch_archive_pdf(
                doi=doi,
                title=title,
                year=year if year is None else int(year),
                form=form,
                archive_lane=lane,
                mirrors=mirrors,
            )
        except Exception as exc:
            report_attempt(
                doi=doi, citekey=citekey, ok=False,
                tried_labels=["archive-exception"], error=str(exc),
            )
            print(f"[archive] {tag}: exception {exc}", flush=True)
            return "exception"
        finally:
            # Drop Chromium between entries so launchd restarts stay light.
            try:
                archive_fetch.close_browser()
            except Exception:
                pass

        if not result.ok or not result.pdf_bytes:
            report_attempt(
                doi=doi,
                citekey=citekey,
                ok=False,
                tried_labels=result.tried,
                error=result.reason or "not found",
            )
            print(
                f"[archive] {tag}: failed ({result.reason}) tried={result.tried}",
                flush=True,
            )
            return "failed"

        path = archive_fetch.write_temp_pdf(
            result.pdf_bytes, prefix=f"archive_{citekey or 'doi'}_"
        )
        try:
            ok, detail = attach_pdf(citekey, path)
        finally:
            try:
                os.unlink(path)
            except Exception:
                pass

        if ok:
            report_attempt(
                doi=doi,
                citekey=citekey,
                ok=True,
                tried_labels=result.tried + [result.label],
                error="",
            )
            print(
                f"[archive] {tag}: attached via {result.label} ({detail})",
                flush=True,
            )
            keep = True
            return "attached"

        report_attempt(
            doi=doi,
            citekey=citekey,
            ok=False,
            tried_labels=result.tried + [result.label or "attach"],
            error=f"attach: {detail}",
        )
        print(f"[archive] {tag}: attach failed: {detail}", flush=True)
        return "attach_failed"
    finally:
        if not keep:
            _ENTRY_ONCE.release(claim_key)


def run_loop(*, once: bool = False, dry_run: bool = False) -> int:
    _assert_mini_host()
    print(
        f"[archive] worker start host={_hostname()} backend={BACKEND_BASE} "
        f"once={once} dry_run={dry_run}",
        flush=True,
    )
    if dry_run:
        try:
            mirrors = archive_mirrors.resolve_mirrors(probe=False)
            print(
                f"[archive] mirrors source={mirrors.source} "
                f"scihub={len(mirrors.scihub)} libgen={len(mirrors.libgen)} "
                f"annas={len(mirrors.annas)}",
                flush=True,
            )
            print(f"  scihub: {mirrors.scihub[:5]}", flush=True)
            print(f"  libgen: {mirrors.libgen[:5]}", flush=True)
            print(f"  annas:  {mirrors.annas[:5]}", flush=True)
        except Exception as exc:
            print(f"[archive] mirror resolve failed: {exc}", flush=True)

    while True:
        try:
            queue = fetch_queue()
        except Exception as exc:
            print(f"[archive] queue fetch failed: {exc}", flush=True)
            queue = []

        if not queue:
            print("[archive] queue empty", flush=True)
            if once or dry_run:
                return 0
            time.sleep(TICK_S)
            continue

        # One entry per tick — be polite to mirrors and attach endpoint.
        entry = queue[0]
        process_entry(entry, dry_run=dry_run)
        if once or dry_run:
            return 0
        time.sleep(TICK_S)


def main(argv: Optional[list[str]] = None) -> int:
    global BACKEND_BASE
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--once", action="store_true",
                   help="process at most one queue entry then exit")
    p.add_argument("--dry-run", action="store_true",
                   help="show mirrors + next queue entry without fetching")
    p.add_argument(
        "--backend-base",
        default=None,
        help="override backend URL (default from PAPER_INTAKE_BACKEND_BASE)",
    )
    args = p.parse_args(argv)
    if args.backend_base:
        BACKEND_BASE = args.backend_base.rstrip("/")
    return run_loop(once=args.once, dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
