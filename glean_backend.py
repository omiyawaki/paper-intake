"""Glean storage backend for paper_intake.

This module replaces the Bookends AppleScript layer that previously lived
in worker.py. It exposes the same callable shapes paper_intake already
depends on, rewritten to talk to glean via its CLI (for writes) and its
SQLite index (for fast reads).

Reads: open glean's SQLite index read-only.
Writes: invoke `glean` through the signed Tools Python Runner (stable CLI
contract and a direct, privacy-authorized Python child).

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
from datetime import date
from pathlib import Path
from typing import Optional


def _default_glean_python() -> str:
    candidate = (
        Path.home() / "tools" / "bringup" / "python-env" / ".pixi" /
        "envs" / "tools" / "bin" / "python"
    )
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    raise RuntimeError(
        "the shared Pixi tools interpreter is unavailable at "
        f"{candidate}; run ~/tools/bringup/bin/setup-python-env.sh"
    )


def _default_glean_runner() -> str:
    candidate = (
        Path.home() / "Applications" / "ToolsPythonRunner.app" /
        "Contents" / "MacOS" / "ToolsPythonRunner"
    )
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    raise RuntimeError(
        "the signed Tools Python Runner is unavailable at "
        f"{candidate}; run ~/tools/bringup/bin/install-tools-python-runner"
    )


GLEAN_PYTHON = os.environ.get("GLEAN_PYTHON") or _default_glean_python()
GLEAN_RUNNER = os.environ.get("GLEAN_RUNNER") or _default_glean_runner()
GLEAN_LIBRARY = Path(os.environ.get(
    "GLEAN_LIBRARY", str(Path.home() / "Documents" / "glean"),
)).expanduser()
GLEAN_INDEX = Path(os.environ.get(
    "GLEAN_INDEX",
    str(Path.home() / "Library" / "Caches" / "glean" / "index.sqlite"),
)).expanduser()

_CLI = [GLEAN_RUNNER, "glean-cli"]
_TIMEOUT = 60.0
_ADD_TIMEOUT = 180.0

# `glean add` saves the record and then does a best-effort PDF fetch. That
# fetch tries each candidate twice (~2*timeout + 3s backoff), so the glean
# default of 90s/candidate lets a single slow candidate run ~183s — past
# _ADD_TIMEOUT. The subprocess then gets killed *after* the record is already
# on disk: the add looks like a failure even though it succeeded, and the PDF
# is never queued to the backlog. Bound the fetch so it always finishes inside
# the add budget; PDFs that can't be grabbed in time fall through to the
# pdf_backlog (auto + manual backfill). Mirrors the limits pdf_backlog_server
# applies to its own backfill subprocess.
_ADD_PDF_TIMEOUT_MS = 20000
_ADD_PDF_LANDING_WAIT_MS = 1000


def glean_subprocess_env(
    env: Optional[dict[str, str]] = None,
) -> dict[str, str]:
    """Return an isolated environment copy for a signed Glean subprocess.

    The signed runner starts Glean's Pixi interpreter as its direct child so
    launchd privacy attribution survives nested Paper Intake work. No
    cross-version ``PYTHONPATH`` graft is added here.
    """
    return os.environ.copy() if env is None else dict(env)


def _run(*args: str, timeout: float = _TIMEOUT,
         env: Optional[dict[str, str]] = None) -> tuple[int, str, str]:
    """Invoke the glean CLI. Returns (returncode, stdout_stripped, stderr_stripped)."""
    r = subprocess.run(
        _CLI + list(args),
        capture_output=True, text=True, timeout=timeout,
        env=glean_subprocess_env(env),
    )
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def _add_env() -> dict[str, str]:
    """Env for the `glean add` subprocess with a bounded best-effort PDF fetch.

    setdefault so an operator-provided override still wins.
    """
    env = os.environ.copy()
    env.setdefault("PAPER_INTAKE_PDF_TIMEOUT_MS", str(_ADD_PDF_TIMEOUT_MS))
    env.setdefault("PAPER_INTAKE_PDF_LANDING_WAIT_MS",
                   str(_ADD_PDF_LANDING_WAIT_MS))
    return env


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


def glean_all_dois() -> list[str]:
    """Return every non-empty DOI in the glean index."""
    with _ro_conn() as c:
        rows = c.execute(
            "SELECT doi FROM records WHERE doi IS NOT NULL AND doi != ''"
        ).fetchall()
    return [row[0] for row in rows if row[0]]


def glean_find_by_title_and_doi(title: str, doi: str) -> Optional[str]:
    """Find a record matching the given DOI. Returns citekey or None.

    DOIs are unique identifiers; a DOI hit is authoritative regardless of
    title. Title is accepted to match the old Bookends signature but not used.
    Comparison is case-insensitive (RFC 3986 DOI resolution rules).

    If the SQLite index points at a citekey whose YAML file is missing on
    disk, treat the index as stale and return None so the caller can
    re-create the record. This guards against the failure mode where the
    YAML is deleted (manual rm, partial migration, etc.) but the index
    isn't refreshed: workers would otherwise loop forever reporting
    "duplicate" and PDF attach would fail with "not found: <citekey>".
    """
    if not doi:
        return None
    with _ro_conn() as c:
        row = c.execute(
            "SELECT citekey FROM records WHERE lower(doi) = lower(?)", (doi,)
        ).fetchone()
    if not row:
        return None
    citekey = row[0]
    yaml_path = GLEAN_LIBRARY / "records" / f"{citekey}.yaml"
    if not yaml_path.is_file():
        return None
    return citekey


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
    Raises RuntimeError with the CLI diagnostic on resolve, network, runtime,
    or validation failure.
    """
    rc, out, err = _run(
        "add", "--quiet", doi, timeout=_ADD_TIMEOUT, env=_add_env())
    if rc in {0, 4}:
        if not out:
            raise RuntimeError(
                f"glean add exited {rc} without returning a citekey")
        return out, rc == 0
    detail = err or out or "no diagnostic output"
    raise RuntimeError(f"glean add exited {rc}: {detail}")


def _split_review_authors(authors_line: str) -> list[dict[str, Optional[str]]]:
    """Best-effort parser for review-queue author strings.

    CrossRef metadata arrives as one "Family, Given" author per line, while
    RSS/review-queue metadata is usually "Given Family, Given Family". Keep
    this deliberately conservative; the fallback only runs when CrossRef has
    no metadata at all.
    """
    raw = (authors_line or "").strip()
    if not raw:
        return []

    def from_full_name(name: str) -> Optional[dict[str, Optional[str]]]:
        bits = [b for b in re.split(r"\s+", name.strip()) if b]
        if not bits:
            return None
        if len(bits) == 1:
            return {"family": bits[0], "given": None}
        return {"family": bits[-1], "given": " ".join(bits[:-1])}

    lines = [ln.strip().strip(",") for ln in raw.splitlines()
             if ln.strip().strip(",")]
    if len(lines) > 1:
        authors: list[dict[str, Optional[str]]] = []
        for line in lines:
            if "," in line:
                fam, giv = line.split(",", 1)
                authors.append({
                    "family": fam.strip(),
                    "given": giv.strip() or None,
                })
            else:
                parsed = from_full_name(line)
                if parsed:
                    authors.append(parsed)
        return [a for a in authors if a["family"]]

    parts = [p.strip() for p in re.split(r"\s*,\s*", raw) if p.strip()]
    if not parts:
        return []

    first_looks_full = bool(re.search(r"\s", parts[0]))
    if first_looks_full:
        return [a for a in (from_full_name(p) for p in parts)
                if a and a["family"]]

    if len(parts) % 2 == 0:
        paired = []
        for i in range(0, len(parts), 2):
            paired.append({"family": parts[i], "given": parts[i + 1] or None})
        return [a for a in paired if a["family"]]

    return [a for a in (from_full_name(p) for p in parts)
            if a and a["family"]]


def glean_manual_add(
    doi: str,
    *,
    title: str,
    authors_line: str,
    year: int,
    journal: str = "",
    url: str = "",
) -> tuple[Optional[str], bool]:
    """Create a glean record from supervised review metadata.

    Used only when a human accepts a review-queue paper whose DOI resolves at
    the publisher but is not in CrossRef yet. Returns (citekey, was_added),
    matching glean_quick_add.
    """
    existing = glean_find_by_title_and_doi(title, doi)
    if existing:
        return existing, False

    authors = _split_review_authors(authors_line)
    try:
        from glean.citekey import disambiguate, generate, is_valid
        from glean.index import Index
        from glean.schema import Author, Record, validate
        from glean.store import Library

        parsed_authors = [
            Author(family=author["family"], given=author.get("given"))
            for author in authors
            if author.get("family")
        ]
        if not title or not parsed_authors or not year:
            return None, False
        library = Library(GLEAN_LIBRARY)
        index = Index(library, GLEAN_INDEX)
        connection = index.connect()
        existing = connection.execute(
            "SELECT citekey FROM records WHERE lower(doi) = lower(?)",
            (doi,),
        ).fetchone()
        if existing:
            return existing[0], False
        existing_citekeys = {
            row[0] for row in connection.execute("SELECT citekey FROM records")
        }
        base = generate(parsed_authors[0].family, int(year), title)
        if not is_valid(base):
            base = f"Record{abs(hash(doi)) % 1_000_000}"
        citekey = disambiguate(base, existing_citekeys)
        record = Record(
            citekey=citekey,
            type="preprint" if doi.startswith("10.48550/arXiv.") else "journal-article",
            title=title,
            authors=parsed_authors,
            year=int(year),
            doi=doi,
            journal=journal or None,
            url=url or None,
            source="review_queue",
            source_fetched_at=date.today(),
        )
        validate(record)
        library.save(record)
        index._upsert(record)
    except Exception:
        return None, False
    return citekey, True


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
