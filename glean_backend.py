"""Glean storage backend for paper_intake.

This module replaces the Bookends AppleScript layer that previously lived
in worker.py. It exposes the same callable shapes paper_intake already
depends on, rewritten to talk to glean via its CLI (for writes) and its
SQLite index (for fast reads).

Reads: open glean's SQLite index read-only.
Writes: shell out to `glean` CLI (stable interface contract).

Library and index locations are read from GLEAN_LIBRARY / GLEAN_INDEX if
set, matching glean CLI's convention — useful for tests.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Optional


# Pin to glean's Python so we don't depend on whatever version paper_intake runs under.
GLEAN_PYTHON = os.environ.get(
    "GLEAN_PYTHON",
    str(Path.home() / "tools" / "glean" / ".venv" / "bin" / "python"),
)
GLEAN_LIBRARY = Path(os.environ.get(
    "GLEAN_LIBRARY", str(Path.home() / "Documents" / "glean"),
)).expanduser()
GLEAN_INDEX = Path(os.environ.get(
    "GLEAN_INDEX",
    str(Path.home() / "Library" / "Caches" / "glean" / "index.sqlite"),
)).expanduser()

_CLI = [GLEAN_PYTHON, "-m", "glean.cli"]
_TIMEOUT = 60.0


def _run(*args: str, timeout: float = _TIMEOUT) -> tuple[int, str, str]:
    """Invoke the glean CLI. Returns (returncode, stdout_stripped, stderr_stripped)."""
    r = subprocess.run(
        _CLI + list(args),
        capture_output=True, text=True, timeout=timeout,
        env=os.environ.copy(),
    )
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def _ro_conn() -> sqlite3.Connection:
    """Open glean's index read-only. uri=True + mode=ro prevents accidental writes."""
    return sqlite3.connect(f"file:{GLEAN_INDEX}?mode=ro", uri=True)


# ---------- reads ----------


def glean_get_doi(citekey: str) -> str:
    with _ro_conn() as c:
        row = c.execute("SELECT doi FROM records WHERE citekey = ?", (citekey,)).fetchone()
    return (row[0] or "") if row else ""


def glean_get_title(citekey: str) -> str:
    with _ro_conn() as c:
        row = c.execute("SELECT title FROM records WHERE citekey = ?", (citekey,)).fetchone()
    return row[0] if row else ""


def glean_get_url(citekey: str) -> str:
    meta = glean_get_full_metadata(citekey)
    return meta.get("url") or ""


def glean_get_pages(citekey: str) -> str:
    meta = glean_get_full_metadata(citekey)
    return meta.get("pages") or ""


def glean_get_full_metadata(citekey: str) -> dict:
    """Return a dict of all fields for the record. Empty dict if not found."""
    rc, out, _ = _run("export", "--format", "json", citekey)
    if rc != 0 or not out:
        return {}
    try:
        arr = json.loads(out)
    except json.JSONDecodeError:
        return {}
    return arr[0] if arr else {}


def glean_get_minimal_bulk(citekeys: list[str]) -> list[dict]:
    """Fast batch read via SQLite. Returns one dict per found citekey with
    keys: id, title, doi, year, authors (authors_flat, '; '-separated)."""
    if not citekeys:
        return []
    with _ro_conn() as c:
        ph = ",".join("?" for _ in citekeys)
        rows = c.execute(
            f"SELECT r.citekey, r.title, r.doi, r.year, f.authors_flat "
            f"FROM records r LEFT JOIN fts f ON f.citekey = r.citekey "
            f"WHERE r.citekey IN ({ph})",
            citekeys,
        ).fetchall()
    return [
        {"id": ck, "title": title, "doi": doi or "", "year": year,
         "authors": authors_flat or ""}
        for (ck, title, doi, year, authors_flat) in rows
    ]


def glean_find_by_title_and_doi(title: str, doi: str) -> Optional[str]:
    """Find a record matching the given DOI. Returns citekey or None.

    DOIs are unique identifiers; a DOI hit is authoritative regardless of
    title. Title is accepted to match the old Bookends signature but not used.
    Comparison is case-insensitive (RFC 3986 DOI resolution rules).
    """
    if not doi:
        return None
    with _ro_conn() as c:
        row = c.execute(
            "SELECT citekey FROM records WHERE lower(doi) = lower(?)", (doi,)
        ).fetchone()
    return row[0] if row else None


def glean_find_by_title_only(title: str) -> list[str]:
    """FTS5 prefix-match on the title. Returns up to 20 citekeys, rank-ordered."""
    if not title.strip():
        return []
    terms = [f'"{w.replace(chr(34), chr(34)*2)}"' for w in title.split() if w]
    if not terms:
        return []
    query = " ".join(terms)
    with _ro_conn() as c:
        try:
            rows = c.execute(
                "SELECT citekey FROM fts WHERE fts MATCH ? ORDER BY rank LIMIT 20",
                (query,),
            ).fetchall()
        except sqlite3.OperationalError:
            return []
    return [r[0] for r in rows]


def glean_search_by_authors(surnames: set[str], exclude_id: str = "") -> list[str]:
    """Return citekeys of records with at least one author matching a surname.
    Case-insensitive exact family match.
    """
    if not surnames:
        return []
    lower = [s.lower() for s in surnames]
    ph = ",".join("?" for _ in lower)
    with _ro_conn() as c:
        rows = c.execute(
            f"SELECT DISTINCT citekey FROM authors WHERE lower(family) IN ({ph})",
            lower,
        ).fetchall()
    return [r[0] for r in rows if r[0] != exclude_id]


# ---------- writes ----------


def glean_quick_add(doi: str, title: str = "") -> tuple[Optional[str], bool]:
    """Add a record by DOI. Returns (citekey or None, was_added).

    was_added=True when glean created a new record (exit 0).
    was_added=False when a duplicate already existed (exit 4; citekey still returned).
    Returns (None, False) on resolve/network/validation failure.
    """
    rc, out, _ = _run("add", "--quiet", doi)
    if rc == 0:
        return (out or None), True
    if rc == 4:
        return (out or None), False
    return None, False


def glean_set_doi(citekey: str, doi: str) -> bool:
    rc, _, _ = _run("set", citekey, "--set", f"doi={doi}")
    return rc == 0


def glean_set_attachment(citekey: str, source_path: str, *, kind: str = "main",
                         move: bool = False) -> bool:
    """Attach a file to a record. Replaces any existing attachment of the same kind."""
    if not Path(source_path).is_file():
        return False
    args = ["attach", citekey, source_path, "--kind", kind]
    if move:
        args.append("--move")
    rc, _, _ = _run(*args)
    return rc == 0


def glean_clear_fields(citekey: str, *, clear_abstract: bool = False,
                       clear_pages: bool = False) -> bool:
    parts = ["set", citekey]
    did_anything = False
    if clear_abstract:
        parts.extend(["--clear", "abstract"])
        did_anything = True
    if clear_pages:
        parts.extend(["--clear", "pages"])
        did_anything = True
    if not did_anything:
        return True
    rc, _, _ = _run(*parts)
    return rc == 0


_OVERWRITE_KEYS = (
    "title", "doi", "journal", "volume", "issue", "pages",
    "publisher", "url", "abstract", "year", "pmid", "pmcid", "isbn",
)


def glean_overwrite_metadata(citekey: str, src: dict,
                             new_attachment: Optional[str] = None) -> bool:
    """Overwrite metadata fields on a record. Optionally replace the main attachment.

    src keys: title, doi, journal, volume, issue, pages, publisher, url,
              abstract, year, pmid, pmcid, isbn. Unknown keys ignored.
    """
    set_args: list[str] = []
    for k in _OVERWRITE_KEYS:
        v = src.get(k)
        if v is None or v == "":
            continue
        set_args.extend(["--set", f"{k}={v}"])
    if set_args:
        rc, _, _ = _run("set", citekey, *set_args)
        if rc != 0:
            return False
    if new_attachment:
        return glean_set_attachment(citekey, new_attachment, kind="main")
    return True


def glean_delete(citekey: str) -> bool:
    rc, _, _ = _run("rm", citekey)
    return rc == 0
