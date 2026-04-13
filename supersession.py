"""Detect when a newly-added Bookends entry supersedes an existing one.

Typical case: a paper exists as an arxiv preprint; later the journal version
arrives via another Scholar alert. We want to merge the journal metadata into
the existing entry (preserving any user-attached PDF, notes, citekey) and
drop the duplicate, instead of letting two records accumulate.

Decision tree (per candidate match):

    1. Companion-paper guard (Part I vs Part II) — distinct
    2. Comment / erratum guard — distinct
    3. Asymmetric author rule (preprint authors must be a subset of the
       newer entry's authors) — if violated, distinct
    4. Title fuzzy similarity
       - >= 0.50            -> same paper
       - <  0.50            -> PDF content check
    5. PDF content check (when both PDFs available)
       - Jaccard >= 0.55    -> same paper
       - else               -> flag for review

When two entries are deemed the same paper, the *newer-published* one (lower
preprint-ness) wins. We rewrite the older entry's fields in place rather than
deleting it, so anything the user attached to the preprint (PDF, citekey,
notes, group memberships) is preserved.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Optional

from resolver import is_preprint_doi


# ---------- guards: distinct-paper detectors ----------

_PART_RE = re.compile(
    r'\bPart\s+(I{1,3}V?|VI{0,3}|IX|XI{0,3}|[1-9])\b|\(\s*(I{1,3}V?|VI{0,3}|[1-9])\s*\)\s*$',
    re.IGNORECASE,
)
_ROMAN = {'I': 1, 'II': 2, 'III': 3, 'IV': 4, 'V': 5, 'VI': 6, 'VII': 7,
          'VIII': 8, 'IX': 9, 'X': 10, 'XI': 11, 'XII': 12, 'XIII': 13}


def part_marker(title: str) -> Optional[int]:
    """Return part number if the title is part of a multi-part series."""
    m = _PART_RE.search(title)
    if not m:
        return None
    raw = (m.group(1) or m.group(2) or '').upper().strip()
    if raw.isdigit():
        return int(raw)
    return _ROMAN.get(raw)


def companion_paper_guard(title_a: str, title_b: str) -> bool:
    """True if a/b are different parts of a multi-part series → DISTINCT."""
    pa, pb = part_marker(title_a), part_marker(title_b)
    if pa is not None and pb is not None and pa != pb:
        return True
    return False


_REPLY_RE = re.compile(
    r'^\s*(?:erratum|corrigendum|reply\s+to|comment\s+on|response\s+to|'
    r'author\s+correction|publisher\s+correction|retraction(?:\s+(?:notice|of))?)\b',
    re.IGNORECASE,
)


def is_reply_or_erratum(title: str) -> bool:
    return bool(_REPLY_RE.match(title))


# ---------- author handling ----------

def last_names(authors: str) -> set[str]:
    """Extract normalized surnames from a Bookends `authors` field.

    Bookends stores authors newline-separated, each as 'Last, First' or
    'Last, F'. Some sources (e.g. CrossRef-imported) may store as 'First Last'.
    We try to be lenient.
    """
    out: set[str] = set()
    for raw in re.split(r'[\n\r]+', authors):
        raw = raw.strip()
        if not raw:
            continue
        if ',' in raw:
            surname = raw.split(',', 1)[0].strip()
        else:
            # 'First M Last' — last token is surname
            parts = raw.split()
            surname = parts[-1] if parts else ''
        s = _normalize_name(surname)
        if s:
            out.add(s)
    return out


def _normalize_name(name: str) -> str:
    # Strip diacritics, lowercase, alphanum only
    import unicodedata
    n = unicodedata.normalize('NFKD', name)
    n = ''.join(c for c in n if not unicodedata.combining(c))
    return re.sub(r'[^a-z]', '', n.lower())


def authors_subset(older_authors: str, newer_authors: str,
                   tolerance: int = 0) -> bool:
    """Asymmetric check: every author in `older` should appear in `newer`.

    `tolerance` lets a small number of older-only names slip through (handles
    name spelling differences, transliteration variants).
    """
    older = last_names(older_authors)
    newer = last_names(newer_authors)
    if not older or not newer:
        return False
    missing = older - newer
    return len(missing) <= tolerance


# ---------- title similarity ----------

def normalize_title(title: str) -> str:
    t = title.lower()
    t = re.sub(r'[^a-z0-9 ]+', ' ', t)
    return re.sub(r'\s+', ' ', t).strip()


def title_similarity(a: str, b: str) -> float:
    """SequenceMatcher ratio on normalized titles, [0, 1]."""
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


# ---------- PDF content comparison ----------

_PDFTOTEXT = shutil.which('pdftotext')


def pdf_text(path: str, max_chars: int = 4000) -> str:
    """Extract first chunk of body text from a PDF. Returns '' on any error."""
    if not _PDFTOTEXT or not os.path.exists(path):
        return ''
    try:
        out = subprocess.run(
            [_PDFTOTEXT, '-q', '-layout', '-l', '3', path, '-'],
            capture_output=True, text=True, timeout=15,
        )
    except Exception:
        return ''
    if out.returncode != 0:
        return ''
    text = out.stdout
    # Drop typical front matter — first ~500 chars are usually title+authors+
    # journal masthead. The abstract / intro starts shortly after.
    if len(text) > 500:
        text = text[500:]
    return text[:max_chars]


def _tokenize(text: str) -> set[str]:
    return set(re.findall(r'[a-z]{3,}', text.lower()))


def pdf_content_similarity(path_a: str, path_b: str) -> float:
    a = _tokenize(pdf_text(path_a))
    b = _tokenize(pdf_text(path_b))
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


# ---------- the verdict ----------

@dataclass
class SupersessionVerdict:
    same_paper: bool
    confidence: str  # 'high' | 'medium' | 'pdf_confirmed' | 'review' | 'distinct'
    reason: str
    title_sim: float = 0.0
    pdf_sim: float = 0.0


def evaluate_pair(
    new_title: str, new_authors: str, new_doi: str, new_pdf_path: Optional[str],
    old_title: str, old_authors: str, old_doi: str, old_pdf_path: Optional[str],
) -> SupersessionVerdict:
    """Decide whether two entries refer to the same paper."""
    if companion_paper_guard(new_title, old_title):
        return SupersessionVerdict(
            False, 'distinct', 'companion paper (different Part)',
        )
    if is_reply_or_erratum(new_title) or is_reply_or_erratum(old_title):
        if not (is_reply_or_erratum(new_title) and is_reply_or_erratum(old_title)):
            return SupersessionVerdict(
                False, 'distinct', 'one is reply/erratum/comment',
            )

    # Identify which is older (preprint). If both are preprints or both
    # journals, asymmetric author rule still applies: the existing entry is
    # treated as "older".
    new_is_pp = is_preprint_doi(new_doi)
    old_is_pp = is_preprint_doi(old_doi)
    if new_is_pp and not old_is_pp:
        older_a, newer_a = new_authors, old_authors
    else:  # default: existing is older
        older_a, newer_a = old_authors, new_authors

    if not authors_subset(older_a, newer_a, tolerance=0):
        return SupersessionVerdict(
            False, 'distinct',
            'asymmetric author rule violated (older has authors not in newer)',
        )

    ts = title_similarity(new_title, old_title)
    if ts >= 0.85:
        return SupersessionVerdict(True, 'high',
                                   f'title sim {ts:.2f}', title_sim=ts)
    if ts >= 0.50:
        return SupersessionVerdict(True, 'medium',
                                   f'title sim {ts:.2f}', title_sim=ts)

    # Title diverged → fall back to PDF content check.
    if new_pdf_path and old_pdf_path:
        ps = pdf_content_similarity(new_pdf_path, old_pdf_path)
        if ps >= 0.55:
            return SupersessionVerdict(
                True, 'pdf_confirmed',
                f'title sim {ts:.2f}, PDF token Jaccard {ps:.2f}',
                title_sim=ts, pdf_sim=ps,
            )
        return SupersessionVerdict(
            False, 'review',
            f'title sim {ts:.2f}, PDF token Jaccard {ps:.2f} below threshold',
            title_sim=ts, pdf_sim=ps,
        )

    return SupersessionVerdict(
        False, 'review',
        f'title sim {ts:.2f}, no PDF available for content check',
        title_sim=ts,
    )
