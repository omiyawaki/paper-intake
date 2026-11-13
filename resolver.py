"""DOI resolution for Google Scholar alert emails.

Pipeline:
    parse_alert(eml_path)          -> list[Paper]
    classify(paper)                -> 'published' | 'preprint' | 'abstract'
    resolve_doi(paper)             -> Resolution
    verify_doi(doi, title)         -> (ok: bool, crossref_title: str)

Resolution chain:
    1. publishers.json URL patterns (data-driven, no network)
    2. CrossRef title+author query (API)

Unknown publisher handling:
    When no pattern in publishers.json matches, we do NOT silently fall
    through. The paper is recorded in unknown_publishers.log with a
    ready-to-paste Claude prompt, and the email is left in the inbox.
"""
from __future__ import annotations

import email
import json
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timezone
from email import policy
from typing import Optional

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
PUBLISHERS_PATH = os.path.join(TOOL_DIR, 'publishers.json')
UNKNOWN_LOG = os.path.join(TOOL_DIR, 'unknown_publishers.log')


# ---------- parsing ----------

@dataclass
class Paper:
    title: str
    authors_line: str
    publisher_url: str
    source_eml: str = ""
    alert_author: str = ""  # the author whose alert this came from (from subject)


_ARTICLE_RE = re.compile(
    r'<a href="(https://scholar\.google\.com/scholar_url\?[^"]+)"[^>]*'
    r'class="gse_alrt_title"[^>]*>([^<]+)</a>'
    r'.*?<div style="color:#006621[^"]*">([^<]+)</div>',
    re.DOTALL,
)


def parse_alert(eml_path: str) -> list[Paper]:
    with open(eml_path) as f:
        msg = email.message_from_file(f, policy=policy.default)
    subject = msg.get('Subject', '')
    alert_author = re.sub(r'\s*-\s*new articles\s*$', '', subject).strip()
    body = msg.get_body(preferencelist=('html',))
    html = body.get_content() if body else msg.get_content()
    papers = []
    for m in _ARTICLE_RE.finditer(html):
        scholar_url, title, meta = m.group(1), m.group(2), m.group(3)
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(scholar_url).query)
        pub_url = qs.get('url', [''])[0]
        papers.append(Paper(
            title=_clean(title),
            authors_line=_clean(meta),
            publisher_url=pub_url,
            source_eml=eml_path,
            alert_author=alert_author,
        ))
    return papers


def _clean(s: str) -> str:
    """Normalize whitespace, NBSP, and HTML entities (e.g. &#39; → ')
    in extracted text. Without entity decoding, downstream title-based
    glean searches miss because glean stores the decoded form."""
    import html
    s = html.unescape(s)
    return re.sub(r'\s+', ' ', s.replace('\u00a0', ' ')).strip()


def strip_markup(text: str) -> str:
    """Remove HTML/XML markup (e.g. <scp>, <jats:p>, <i>, <sub>) from titles
    or abstracts coming from Crossref, publisher JATS deposits, etc.
    Also performs entity unescaping, NBSP normalization, and whitespace
    collapse. This is the single place that protects against <scp> and
    similar pollution leaking into Glean records.
    """
    if not text:
        return ""
    import html
    # Strip any XML/HTML tags (non-greedy, handles <scp>North Atlantic</scp> etc.)
    text = re.sub(r'<[^>]+>', ' ', text)
    # Unescape entities (&#39; → ', &amp; → &, etc.)
    text = html.unescape(text)
    # Normalize NBSP + collapse all whitespace runs
    text = re.sub(r'\s+', ' ', text.replace('\u00a0', ' ')).strip()
    return text


# ---------- classification ----------

# Hosts whose URLs always point to non-paper artifacts (conference abstracts,
# meeting programs, etc.). These are skipped entirely.
_ABSTRACT_HOSTS = ('meetingorganizer.copernicus.org',)

# Hosts known to serve non-publication content — personal websites, CVs,
# student project pages, teaching materials, talk slides, and news or
# explainer outlets (popular-science writeups). Scholar occasionally links
# here when authors host working papers, reports, or news pieces that are
# not formal research publications. Match on host suffix so any path under
# these hosts is skipped.
_NONPUB_HOSTS = (
    'yilinwangplanets.com',  # student summer reports (Wordsworth lab)
    'patents.google.com',    # patents — not academic publications
    'researchsquare.com',    # noisy preprint server; skip outright
    'theconversation.com',   # news/explainer outlet — not peer-reviewed research
    # Add more as encountered. Keep authoritative in this file — personal
    # hosts are not suitable for publishers.json because they do not have
    # a DOI pattern to extract.
)

# Heuristics for institutional repository / university hosting. When a URL
# doesn't match any publisher pattern AND the host looks like an IR, we
# fall back to fetching the page and extracting DOI from the Highwire-style
# `<meta name="citation_doi">` tag. Most IRs populate this.
import re as _re
_IR_HOST_RE = _re.compile(
    r'(?:\.(?:ac\.[a-z]{2,3}|edu\.[a-z]{2,3}|edu)$|'
    r'repository\.|pure\.|eprints\.|centaur\.|orcid\.|figshare\.|'
    r'openrepository\.|dspace\.|researchspace\.)',
    _re.IGNORECASE,
)


def is_ir_host(host: str) -> bool:
    return bool(_IR_HOST_RE.search(host))

# Hosts whose URLs point to preprints. We still ADD these to glean, but
# tag them as preprints so the supersession logic can later replace them when
# the journal version of the same paper appears.
_PREPRINT_HOSTS = (
    'egusphere.copernicus.org', 'arxiv.org',
    'biorxiv.org', 'medrxiv.org', 'ssrn.com', 'papers.ssrn.com',
    'chemrxiv.org', 'osf.io', 'preprints.org', 'essopenarchive.org',
)


def classify(paper: Paper) -> str:
    """Returns 'add_journal' | 'add_preprint' | 'abstract' | 'nonpub'.

    'add_*' variants are processed by the worker (the distinction matters
    only for downstream supersession logic). 'abstract' and 'nonpub' are
    skipped cleanly — email is deleted without any glean action.

    Institutional repositories are classified as 'nonpub' because they're
    not the canonical publication: the same paper will normally come
    through as a separate Scholar alert from the journal itself when it
    appears there. Filtering out IR alerts at the source avoids the
    review queue clutter and the dead-end retries on IR pages that
    don't have a DOI yet.
    """
    host = urllib.parse.urlparse(paper.publisher_url).netloc.lower()
    if any(h in host for h in _NONPUB_HOSTS):
        return 'nonpub'
    if is_ir_host(host):
        return 'nonpub'
    if any(h in host for h in _ABSTRACT_HOSTS):
        return 'abstract'
    if any(h in host for h in _PREPRINT_HOSTS):
        return 'add_preprint'
    return 'add_journal'


# DOI prefixes whose entries are preprints (independent of source URL host —
# useful when classifying an existing glean entry by DOI alone).
_PREPRINT_DOI_PREFIXES = {
    '10.48550',  # arxiv
    '10.5194',   # EGU (note: EGU has both preprint and journal DOIs under
                 # this prefix — egusphere-* are preprints, others journals.
                 # See is_preprint_doi for the refined check.)
    '10.1101',   # biorxiv / medrxiv
    '10.21203',  # research square
    '10.31219',  # OSF preprints
    '10.26434',  # chemrxiv
    '10.20944',  # preprints.org
    '10.22541',  # ESS Open Archive
}


_PROCEEDINGS_WORK_TYPES = {
    'proceedings-article',
    'proceedings-series',
    'proceedings',
}
_BOOK_REVIEW_TITLE_RE = re.compile(
    r'^\s*(?:\[?\s*)?book\s+reviews?\b',
    re.IGNORECASE,
)
# DOI prefixes whose proceedings article is the archival paper, not a
# meeting abstract. Weather and climate conferences are not in this set.
_ARCHIVAL_PROCEEDINGS_DOI_PREFIXES = (
    '10.1109/',   # IEEE, including CVPR and IGARSS
    '10.1145/',   # ACM
    '10.1609/',   # AAAI
    '10.18653/',  # ACL
    '10.24963/',  # IJCAI
    '10.48550/arxiv.',  # arXiv. In CS and ML this is often the cited version.
)
# Matched against the venue (container, journal, publisher), never the
# article title. A title that merely mentions IEEE must not rescue an
# AMS or EGU abstract.
_ARCHIVAL_PROCEEDINGS_VENUE_RE = re.compile(
    r'\b(?:ieee|acm|aaai|ijcai|neurips|nips|icml|iclr|cvpr|iccv|eccv|'
    r'emnlp|naacl|pmlr|kdd|arxiv)\b|'
    r'association for computing machinery|'
    r'association for computational linguistics|'
    r'association for the advancement of artificial intelligence|'
    r'neural information processing systems|'
    r'proceedings of machine learning research|'
    r'international conference on machine learning|'
    r'international conference on learning representations|'
    r'computer vision and pattern recognition',
    re.IGNORECASE,
)


def _metadata_text(metadata_or_type, *names: str) -> str:
    if isinstance(metadata_or_type, dict):
        for name in names:
            value = metadata_or_type.get(name)
            if value:
                return str(value)
        return ''
    for name in names:
        value = getattr(metadata_or_type, name, '')
        if value:
            return str(value)
    return ''


def archival_proceedings_venue(metadata_or_type) -> bool:
    """True when a proceedings article is the archival version in that field.

    Computer science, IEEE, and machine-learning venues publish the paper
    in the proceedings or on arXiv. Atmospheric and climate meetings
    usually publish the paper later in a journal, so those abstracts stay
    blocked. EGUsphere and ESS Open Archive are not this exception.
    """
    doi = _metadata_text(metadata_or_type, 'doi').strip().lower()
    for prefix in ('https://doi.org/', 'http://doi.org/', 'doi:'):
        if doi.startswith(prefix):
            doi = doi[len(prefix):]
            break
    if any(doi.startswith(prefix) for prefix in _ARCHIVAL_PROCEEDINGS_DOI_PREFIXES):
        return True
    venue = ' '.join(
        _metadata_text(metadata_or_type, name)
        for name in ('journal', 'container', 'container_title', 'publisher')
    )
    return _ARCHIVAL_PROCEEDINGS_VENUE_RE.search(venue) is not None


def blacklisted_work_type_reason(metadata_or_type) -> Optional[str]:
    """Return a skip reason for automatic intake, or None.

    Book chapters are allowed; edited-volume chapters can be useful primary
    scholarly material. Book reviews are skipped. Weather and climate
    conference proceedings are skipped because the meeting abstract is not
    the paper. A proceedings article from an archival CS, IEEE, or machine
    learning venue, including arXiv, is not skipped here; the relevance
    filter still decides whether it belongs in the library. An explicit
    ``worker.py --add`` does
    not use this filter, because the user asked for that record.
    """
    title = ''
    if isinstance(metadata_or_type, dict):
        work_type = (
            metadata_or_type.get('type')
            or metadata_or_type.get('work_type')
            or ''
        )
        title = metadata_or_type.get('title') or ''
    else:
        work_type = getattr(metadata_or_type, 'work_type', '')
        if not work_type:
            work_type = getattr(metadata_or_type, 'type', '')
        title = getattr(metadata_or_type, 'title', '') or ''
    work_type = str(work_type).strip().lower()

    if work_type == 'book-review' or _BOOK_REVIEW_TITLE_RE.match(title):
        return 'book review work type/title'
    if work_type in _PROCEEDINGS_WORK_TYPES:
        if (work_type == 'proceedings-article'
                and archival_proceedings_venue(metadata_or_type)):
            return None
        return f'conference/proceedings work type: {work_type}'
    return None


def is_preprint_doi(doi: str) -> bool:
    """Best-effort: does this DOI belong to a preprint server?"""
    if not doi:
        return False
    prefix = doi.split('/', 1)[0]
    if prefix not in _PREPRINT_DOI_PREFIXES:
        return False
    if prefix == '10.5194':
        # EGU prefix covers both preprints (egusphere-*) and final journal
        # publications (acp-, gmd-, esd-, ...). Only the egusphere ones are
        # preprints.
        return 'egusphere' in doi.lower()
    return True


# ---------- data-driven DOI extraction ----------

_PUBLISHERS_CACHE = None

# Some publisher landing-page URLs append a format selector to the DOI
# path itself (e.g. degruyterbrill ".../doi/10.1515/zna-2026-0041/html").
# The generic-doi-segment regex captures everything up to ?#/whitespace,
# so these tails bleed into the matched DOI and CrossRef 404s. Strip them
# defensively after extraction — these tokens are never part of a real DOI.
_DOI_FORMAT_SUFFIXES = ('/html', '/pdf', '/full', '/abstract', '/abs',
                        '/meta', '/epub', '/epdf', '/xml')


def _strip_doi_format_suffix(doi: str) -> str:
    if not doi:
        return doi
    lower = doi.lower()
    for suf in _DOI_FORMAT_SUFFIXES:
        if lower.endswith(suf):
            return doi[: -len(suf)]
    return doi


def load_publishers() -> list[dict]:
    global _PUBLISHERS_CACHE
    if _PUBLISHERS_CACHE is None:
        with open(PUBLISHERS_PATH) as f:
            _PUBLISHERS_CACHE = json.load(f)['entries']
    return _PUBLISHERS_CACHE


def doi_from_url(url: str) -> tuple[Optional[str], Optional[str], bool]:
    """Return (doi, entry_name, verify_skip) or (None, None, False)
    if no pattern matches. verify_skip is True for entries that explicitly
    opt out of CrossRef round-trip verification (e.g., arXiv, where the URL
    -> DOI mapping is bijective and brand-new papers may not yet be ingested
    by CrossRef).

    Methods (entry.method):
      - "url_pattern" (default): regex on URL, substitute into doi_template
      - "fetch_citation_doi": fetch the URL and read <meta name="citation_doi">
      - "crossref_pii": regex captures PII; look up via CrossRef alternative-id
    """
    host = urllib.parse.urlparse(url).netloc.lower()
    for entry in load_publishers():
        if entry.get('status') == 'broken':
            continue
        hc = entry.get('host_contains', '')
        if hc and hc not in host:
            continue
        method = entry.get('method', 'url_pattern')
        verify_skip = bool(entry.get('verify_skip', False))

        if method == 'url_pattern':
            m = re.search(entry['url_pattern'], url)
            if not m:
                continue
            groups = (m.group(0),) + m.groups()
            try:
                doi = entry['doi_template'].format(*groups)
            except (IndexError, KeyError):
                continue
            return _strip_doi_format_suffix(doi), entry['name'], verify_skip

        if method == 'fetch_citation_doi':
            # Optional landing URL rewrite:
            #   - landing_url_template: regex-based, substitutes url_pattern
            #     captures into a new URL (e.g. OSTI /servlets/purl/<id>
            #     → /pages/biblio/<id>, which is where the citation_doi
            #     meta tag actually lives).
            #   - url_strip_suffix: simpler, just trim from a substring
            #     onward (e.g. trim "/pdf" to reach the abstract page).
            fetch_url = url
            lut = entry.get('landing_url_template')
            if lut:
                m = re.search(entry['url_pattern'], url)
                if not m:
                    continue
                groups = (m.group(0),) + m.groups()
                try:
                    fetch_url = lut.format(*groups)
                except (IndexError, KeyError):
                    continue
            else:
                strip = entry.get('url_strip_suffix')
                if strip and strip in fetch_url:
                    fetch_url = fetch_url.split(strip, 1)[0]
            doi = doi_from_page(fetch_url)
            if doi:
                return doi, entry['name'], verify_skip
            continue

        if method == 'crossref_pii':
            m = re.search(entry['url_pattern'], url)
            if not m:
                continue
            pii = m.group(1)
            doi = doi_from_crossref_pii(pii)
            if doi:
                return doi, entry['name'], verify_skip
            continue

    return None, None, False


def doi_from_crossref_pii(pii: str, timeout: float = 10.0) -> Optional[str]:
    """Map an Elsevier PII (e.g. S2666675826001463) to a DOI via CrossRef.

    Elsevier's PDF URLs embed the PII but not the DOI; CrossRef indexes PII
    as an alternative-id, so a filtered query resolves it without scraping.
    """
    params = {'filter': f'alternative-id:{pii}', 'rows': '1', 'select': 'DOI'}
    api_url = 'https://api.crossref.org/works?' + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(api_url, headers={
            'User-Agent': 'paper-intake/0.1 (mailto:omiyawaki@icloud.com)'
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except Exception:
        return None
    items = data.get('message', {}).get('items', [])
    return items[0].get('DOI') if items else None


# ---------- CrossRef ----------

def first_author_surname(authors_line: str) -> str:
    first = authors_line.split(',')[0].strip()
    parts = first.split()
    return parts[-1] if parts else ''


def _title_similar(a: str, b: str) -> bool:
    norm = lambda s: re.sub(r'[^a-z0-9]+', ' ', s.lower()).strip()
    a_words = norm(a).split()
    b_words = norm(b).split()
    aw, bw = set(a_words), set(b_words)
    if not aw or not bw:
        return False
    shorter, longer = (
        (a_words, b_words) if len(a_words) <= len(b_words)
        else (b_words, a_words)
    )
    if len(shorter) >= 5 and longer[:len(shorter)] == shorter:
        return True
    return len(aw & bw) / max(len(aw), len(bw)) >= 0.7


def doi_from_crossref(title: str, surname: str = '',
                      timeout: float = 10.0) -> Optional[str]:
    params = {'query.title': title, 'rows': '5'}
    if surname:
        params['query.author'] = surname
    url = 'https://api.crossref.org/works?' + urllib.parse.urlencode(params)
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'paper-intake/0.1 (mailto:omiyawaki@icloud.com)'
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except Exception:
        return None
    for item in data.get('message', {}).get('items', []):
        cr_title = (item.get('title') or [''])[0]
        if _title_similar(title, cr_title):
            return item.get('DOI')
    return None


_CITATION_DOI_RE = re.compile(
    rb'<meta[^>]+name=["\']citation_doi["\'][^>]+content=["\']'
    rb'([^"\']+)["\']',
    re.IGNORECASE,
)


def doi_from_page(url: str, timeout: float = 10.0) -> Optional[str]:
    """Fetch a page and extract the DOI from <meta name="citation_doi">.

    Used as a fallback for institutional repositories and publisher pages
    where we don't have a URL-pattern entry but the page includes the
    Highwire-style citation_doi meta tag. Most IRs (CentAUR, dspace,
    eprints, pure, figshare, etc.) populate this reliably.

    Returns None on any network error or if the meta tag isn't present.
    """
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
                           'AppleWebKit/605.1.15 (KHTML, like Gecko) '
                           'Version/17.0 Safari/605.1.15'),
            'Accept': 'text/html,application/xhtml+xml,*/*',
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            # 256 KB is plenty for <head> tags — stop there, don't spill on
            # huge pages.
            data = r.read(256_000)
    except Exception:
        return None
    # Some publishers (e.g. techno-press.org) emit multiple citation_doi meta
    # tags on one page, with an empty/whitespace content attribute preceding
    # the real one. Skip blanks and return the first tag with a DOI-shaped
    # value.
    for m in _CITATION_DOI_RE.finditer(data):
        val = m.group(1).decode('utf-8', 'replace').strip()
        if val and re.match(r'10\.\d{4,9}/', val):
            return val
    return None


def _crossref_publication_date(message: dict) -> Optional[str]:
    """Return the best complete publication date in ISO form.

    Crossref deposits often include several date fields, and older deposits
    may contain only a year. Prefer the canonical published date, then online
    and print dates, but never invent January 1 for partial date parts.
    """
    for key in ('published', 'published-online', 'published-print', 'issued'):
        date_parts = (message.get(key) or {}).get('date-parts') or []
        if not date_parts or len(date_parts[0]) < 3:
            continue
        try:
            return date(*map(int, date_parts[0][:3])).isoformat()
        except (TypeError, ValueError):
            continue
    return None


def _arxiv_id_from_doi(doi: str) -> Optional[str]:
    """Return the arXiv id inside a 10.48550 DOI, without a version suffix."""
    match = re.search(r'10\.48550/arxiv\.([^\s?#]+)', (doi or '').strip(), re.I)
    if not match:
        return None
    ident = match.group(1).strip('/')
    ident = re.sub(r'v\d+$', '', ident, flags=re.I)
    return ident or None


def _arxiv_author_line(name: str) -> str:
    """Turn an arXiv display name into the 'Family, Given' line glean expects."""
    name = re.sub(r'\s+', ' ', (name or '').strip())
    if not name:
        return ''
    if ',' in name:
        return name
    bits = name.split(' ')
    if len(bits) == 1:
        return bits[0]
    return f'{bits[-1]}, {" ".join(bits[:-1])}'


def arxiv_metadata(arxiv_id: str, timeout: float = 10.0) -> Optional[dict]:
    """Fetch one arXiv record. Same dict shape as ``crossref_metadata``."""
    query = urllib.parse.urlencode({'id_list': arxiv_id})
    url = f'https://export.arxiv.org/api/query?{query}'
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'paper-intake/0.1 (mailto:omiyawaki@icloud.com)'
        })
        with urllib.request.urlopen(req, timeout=timeout) as response:
            payload = response.read()
    except Exception:
        return None
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return None
    atom = '{http://www.w3.org/2005/Atom}'
    arxiv_ns = '{http://arxiv.org/schemas/atom}'
    entry = root.find(f'{atom}entry')
    if entry is None:
        return None
    title = re.sub(r'\s+', ' ', (entry.findtext(f'{atom}title') or '')).strip()
    if not title:
        return None
    authors = []
    for author in entry.findall(f'{atom}author'):
        line = _arxiv_author_line(author.findtext(f'{atom}name') or '')
        if line:
            authors.append(line)
    if not authors:
        return None
    abstract = re.sub(r'\s+', ' ', (entry.findtext(f'{atom}summary') or '')).strip()
    published = (entry.findtext(f'{atom}published') or '').strip()
    year = published[:4] if len(published) >= 4 and published[:4].isdigit() else ''
    published_at = published[:10] if len(published) >= 10 and published[4] == '-' else ''
    category = ''
    primary = entry.find(f'{arxiv_ns}primary_category')
    if primary is not None:
        category = (primary.get('term') or '').strip()
    journal = f'arXiv ({category})' if category else 'arXiv'
    return {
        'title': title,
        'authors': '\n'.join(authors),
        'journal': journal,
        'abstract': abstract,
        'year': year,
        'published_at': published_at or None,
        'type': 'posted-content',
        'publisher': 'arXiv',
    }


def crossref_metadata(doi: str, timeout: float = 10.0) -> Optional[dict]:
    """Fetch title + authors + journal + abstract for a DOI.

    Crossref is the primary source. An arXiv DOI that Crossref has not
    ingested yet falls back to the arXiv API, which is where that record
    actually lives. Returns dict with keys: title, authors, journal,
    abstract, year, published_at, type, and publisher.
    None on failure. Abstract may be empty if the source has none.
    """
    meta = _crossref_work_metadata(doi, timeout=timeout)
    if meta:
        return meta
    arxiv_id = _arxiv_id_from_doi(doi)
    if not arxiv_id:
        return None
    return arxiv_metadata(arxiv_id, timeout=timeout)


def _crossref_work_metadata(doi: str, timeout: float = 10.0) -> Optional[dict]:
    url = f'https://api.crossref.org/works/{urllib.parse.quote(doi, safe="/")}'
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'paper-intake/0.1 (mailto:omiyawaki@icloud.com)'
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except Exception:
        return None
    msg = data.get('message') or {}
    title = (msg.get('title') or [''])[0]
    authors = []
    for a in msg.get('author') or []:
        family = a.get('family') or ''
        given = a.get('given') or ''
        if family:
            authors.append(f"{family}, {given}".rstrip(', '))
    if not title:
        return None

    # Both title and abstract can contain JATS/HTML inline markup
    # (e.g. <scp> for small-caps on acronyms from certain society journals).
    # We now sanitize titles the same way we always did for abstracts.
    title = strip_markup(title)
    abstract = strip_markup(msg.get('abstract') or '')
    journal = ''
    cont = msg.get('container-title') or []
    if cont:
        journal = cont[0]
    year = ''
    issued = (msg.get('issued') or {}).get('date-parts') or [[]]
    if issued and issued[0]:
        year = str(issued[0][0])
    return {
        'title': title,
        'authors': '\n'.join(authors),
        'journal': journal,
        'abstract': abstract,
        'year': year,
        'published_at': _crossref_publication_date(msg),
        'type': msg.get('type') or '',
        'publisher': msg.get('publisher') or '',
    }


def normalize_identifier(s: str) -> Optional[str]:
    """Normalize a user-supplied identifier (DOI, arxiv ID, URL) to a DOI.

    Accepts:
      - bare DOI: 10.1175/JCLI-D-25-0001.1
      - DOI URL: https://doi.org/10.1175/JCLI-D-25-0001.1
      - arxiv ID: 2401.12345 or arXiv:2401.12345
      - arxiv URL: https://arxiv.org/abs/2401.12345
      - publisher landing page: routed through doi_from_url() for DOI extraction
    """
    s = s.strip()
    # arXiv prefix
    m = re.match(r'(?:arxiv:)?(\d{4}\.\d{4,5})$', s, re.IGNORECASE)
    if m:
        return f'10.48550/arXiv.{m.group(1)}'
    # arXiv URL
    m = re.search(r'arxiv\.org/abs/(\d{4}\.\d{4,5})', s)
    if m:
        return f'10.48550/arXiv.{m.group(1)}'
    # bare DOI
    m = re.match(r'(10\.\d{4,9}/[^\s]+)$', s)
    if m:
        return m.group(1)
    # any URL / string with a doi.org/ component
    m = re.search(r'(?:dx\.)?doi\.org/(10\.\d{4,9}/[^\s?#]+)', s)
    if m:
        return m.group(1)
    # publisher landing page → try the publishers.json patterns
    if s.startswith('http'):
        doi, _, _ = doi_from_url(s)
        if doi:
            return doi
    return None


def verify_doi(doi: str, expected_title: str,
               timeout: float = 10.0) -> tuple[bool, str]:
    """Round-trip a DOI through CrossRef to catch wrong-but-plausible matches."""
    url = f'https://api.crossref.org/works/{urllib.parse.quote(doi, safe="/")}'
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'paper-intake/0.1 (mailto:omiyawaki@icloud.com)'
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except Exception as e:
        return False, f'crossref error: {e}'
    cr_title = (data.get('message', {}).get('title') or [''])[0]
    return _title_similar(expected_title, cr_title), cr_title


def _title_from_openalex(doi: str, timeout: float = 10.0) -> Optional[str]:
    """Return the title OpenAlex has on file for a DOI, or None on miss.

    OpenAlex sometimes carries papers that CrossRef hasn't ingested yet,
    especially Nature/Springer journals during their cataloguing lag.
    """
    api = f'https://api.openalex.org/works/doi:{urllib.parse.quote(doi, safe="/")}'
    try:
        req = urllib.request.Request(api, headers={
            'User-Agent': 'paper-intake/0.1 (mailto:omiyawaki@icloud.com)'
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except Exception:
        return None
    return data.get('title') or data.get('display_name') or None


def _title_from_europepmc(doi: str, timeout: float = 10.0) -> Optional[str]:
    """Return the title EuropePMC has for a DOI, or None on miss."""
    api = ('https://www.ebi.ac.uk/europepmc/webservices/rest/search'
           f'?query=DOI:{urllib.parse.quote(doi)}&format=json&pageSize=1')
    try:
        req = urllib.request.Request(api, headers={
            'User-Agent': 'paper-intake/0.1 (mailto:omiyawaki@icloud.com)'
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.load(r)
    except Exception:
        return None
    results = (data.get('resultList') or {}).get('result') or []
    if not results:
        return None
    return results[0].get('title')


@dataclass
class InvestigateResult:
    doi: Optional[str]      # resolved DOI (may differ from original if title-search caught a mismatch)
    source: str             # 'crossref' | 'crossref-title' | 'openalex' | 'europepmc' | 'unresolved'
    matched_title: str = '' # remote title used to confirm the match
    notes: str = ''


def investigate_doi(doi: str, expected_title: str,
                    authors_line: str = '') -> InvestigateResult:
    """Deeper resolution pass for an entry that's been failing CrossRef
    verification through the retry horizon. Tries:

      1. CrossRef DOI lookup (one more shot in case lag finally cleared).
      2. CrossRef title query (catches URL→DOI extraction errors that
         left a bogus DOI in the active queue).
      3. OpenAlex by DOI (Springer-Nature lag often clears here first).
      4. EuropePMC by DOI (PMC-deposited papers).

    Each path requires the remote title to match the queued title — we
    don't trust a name without that round-trip. The result's source
    distinguishes how the DOI was confirmed.
    """
    original_doi = doi
    doi = _strip_doi_format_suffix(doi)
    ok, cr_title = verify_doi(doi, expected_title)
    if ok:
        note = 'CrossRef now indexes this DOI'
        if doi.lower() != original_doi.lower():
            note = ('DOI normalized from a publisher format URL suffix; '
                    'CrossRef indexes the corrected DOI')
        return InvestigateResult(doi, 'crossref', cr_title, note)

    surname = first_author_surname(authors_line) if authors_line else ''
    alt_doi = doi_from_crossref(expected_title, surname)
    if alt_doi:
        ok2, cr_title2 = verify_doi(alt_doi, expected_title)
        if ok2:
            note = ('CrossRef title-search returned a different DOI; '
                    'the original was likely a URL-extraction artifact'
                    if alt_doi.lower() != doi.lower()
                    else 'CrossRef title-search confirmed the original DOI')
            return InvestigateResult(alt_doi, 'crossref-title', cr_title2, note)

    oa_title = _title_from_openalex(doi)
    if oa_title and _title_similar(expected_title, oa_title):
        return InvestigateResult(doi, 'openalex', oa_title,
                                 'OpenAlex has the paper but CrossRef does not')

    ep_title = _title_from_europepmc(doi)
    if ep_title and _title_similar(expected_title, ep_title):
        return InvestigateResult(doi, 'europepmc', ep_title,
                                 'EuropePMC has the paper but CrossRef does not')

    return InvestigateResult(
        None, 'unresolved',
        notes=('no source confirmed the DOI after 45 days; '
               'metadata likely needs human review'),
    )


# ---------- top-level resolver ----------

@dataclass
class Resolution:
    doi: Optional[str]
    method: str  # 'url:<entry>' | 'crossref' | 'unknown_publisher' | 'failed'
    reason: str = ''
    verified: bool = False
    crossref_title: str = ''


def resolve_doi(paper: Paper, verify: bool = True) -> Resolution:
    doi, entry, verify_skip = doi_from_url(paper.publisher_url)
    if doi:
        res = Resolution(doi, f'url:{entry}')
        if verify and not verify_skip:
            ok, cr_title = verify_doi(doi, paper.title)
            res.verified, res.crossref_title = ok, cr_title
            if not ok:
                res.reason = f'crossref title mismatch: "{cr_title[:80]}"'
        else:
            # Entry opted out of verification (e.g. arXiv where the
            # URL→DOI mapping is bijective and CrossRef may not yet have
            # ingested the paper).
            res.verified = True
            res.reason = 'verify_skip per publishers.json'
        return res

    # No URL pattern matched. (IR-meta-scrape fallback removed: IR-hosted
    # alerts are now classified as 'nonpub' upstream and never reach this
    # code path.) Breadcrumb and exit; do not fall through to a CrossRef
    # title-search since silent name-match can add the wrong paper.
    return Resolution(None, 'unknown_publisher',
                      reason=f'no publishers.json entry matches {paper.publisher_url}')


def resolve_doi_with_crossref_fallback(paper: Paper) -> Resolution:
    """Only use after supervised review has OK'd CrossRef as acceptable."""
    res = resolve_doi(paper)
    if res.doi:
        return res
    doi = doi_from_crossref(paper.title, first_author_surname(paper.authors_line))
    if doi:
        ok, cr_title = verify_doi(doi, paper.title)
        return Resolution(doi, 'crossref', verified=ok, crossref_title=cr_title)
    return Resolution(None, 'failed', 'unknown publisher and CrossRef missed')


# ---------- breadcrumb: unknown publisher log + copy-paste prompt ----------

def log_unknown_publisher(paper: Paper) -> str:
    """Append an entry to unknown_publishers.log. Returns the copy-paste prompt."""
    host = urllib.parse.urlparse(paper.publisher_url).netloc
    suggested_pattern, suggested_template = _suggest_pattern(paper.publisher_url)
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    prompt = _build_prompt(paper, host, suggested_pattern, suggested_template)
    entry = f"""
================================================================================
[{ts}] UNKNOWN PUBLISHER
Source email: {paper.source_eml}
Alert author: {paper.alert_author}
Title:        {paper.title}
Authors:      {paper.authors_line}
Host:         {host}
URL:          {paper.publisher_url}
Suggested pattern:  {suggested_pattern or '(none — could not infer)'}
Suggested template: {suggested_template or '(none)'}

--- COPY-PASTE PROMPT FOR NEW CLAUDE SESSION ---
{prompt}
--- END PROMPT ---
"""
    with open(UNKNOWN_LOG, 'a') as f:
        f.write(entry)
    return prompt


def _suggest_pattern(url: str) -> tuple[Optional[str], Optional[str]]:
    """Best-effort regex + template inference from a single URL."""
    m = re.search(r'(10\.\d{4,9}/[^\s?#]+)', url)
    if m:
        doi = m.group(1)
        escaped = re.escape(doi).replace('/', r'/')
        pattern = url.replace(doi, '(10\\.\\d{4,9}/[^\\s?#]+)')
        pattern = re.escape(pattern).replace(
            re.escape('(10\\.\\d{4,9}/[^\\s?#]+)'),
            '(10\\.\\d{4,9}/[^\\s?#]+)'
        )
        return '(10\\.\\d{4,9}/[^\\s?#]+)', '{1}'
    return None, None


def _build_prompt(paper: Paper, host: str, suggested_pattern: Optional[str],
                  suggested_template: Optional[str]) -> str:
    return f"""I'm extending the paper_intake tool at \
`~/tools/paper_intake/` to handle a new publisher it hasn't \
seen before.

Please:
1. Read `resolver.py` and `publishers.json` to understand how publisher \
entries work.
2. Investigate the URL below to determine the correct regex and DOI template \
for this publisher. Start by fetching the URL and looking for a \
`citation_doi` meta tag, or by inspecting the URL structure. You may also \
cross-check via CrossRef.
3. Add a new entry to `publishers.json` with a validated pattern, filling \
in `sample_url`, `sample_doi`, `last_verified` (today), and any quirks in \
`notes`.
4. Verify the pattern by running `paper-intake resolver.py fixtures/<the-eml>` \
and confirming the DOI round-trips through CrossRef.
5. Re-run the worker so the queued email is processed.

New publisher details:
  Title:    {paper.title}
  Authors:  {paper.authors_line}
  Host:     {host}
  URL:      {paper.publisher_url}
  Source:   {paper.source_eml}
  Alert:    {paper.alert_author}

My best guess at the pattern (verify before using):
  url_pattern:  {suggested_pattern or '(could not infer — investigate manually)'}
  doi_template: {suggested_template or '(could not infer)'}

See the full breadcrumb entry in `unknown_publishers.log`.
"""


# ---------- CLI ----------

if __name__ == '__main__':
    import sys
    import glob
    paths = sys.argv[1:] or sorted(glob.glob(os.path.join(TOOL_DIR, 'fixtures', '*.eml')))
    totals = {'published': 0, 'preprint': 0, 'abstract': 0,
              'resolved': 0, 'verified': 0, 'unknown': 0}
    for p in paths:
        for paper in parse_alert(p):
            cls = classify(paper)
            totals[cls] = totals.get(cls, 0) + 1
            print(f"\n[{os.path.basename(p)}] {paper.title[:70]}")
            print(f"  class: {cls}")
            if cls == 'abstract':
                continue
            res = resolve_doi(paper)
            if res.doi:
                totals['resolved'] += 1
                if res.verified:
                    totals['verified'] += 1
                v = 'verified' if res.verified else f'UNVERIFIED: {res.reason}'
                print(f"  doi:   {res.doi}  (via {res.method}, {v})")
            else:
                totals['unknown'] += 1
                print(f"  PAUSE: {res.reason}")
                log_unknown_publisher(paper)
                print(f"  -> appended to unknown_publishers.log with copy-paste prompt")
    print(f"\n=== totals: {totals} ===")
