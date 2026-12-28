"""PDF acquisition for papers added to glean.

Given a (DOI, publisher URL, title) tuple, try to fetch a PDF and save it
to a local staging directory as "Title.pdf". Chain:

    1. Build candidate PDF URLs from publisher patterns + Unpaywall.
    2. For each candidate, try a cheap browser-UA HTTP GET first. Public
       publisher PDFs (AMS xml→pdf, Copernicus, arXiv, many Unpaywall
       publishedVersion links) succeed here without Chromium.
    3. If the direct GET fails, launch headless Chromium, load the
       landing page (to clear any WAF challenge / set session cookies),
       then fetch the PDF via the browser's shared cookie jar.
    4. Validate that the response is actually a PDF (%PDF- magic + size).
    5. Save to staging dir. Caller hands the staged file to glean via
       glean_set_attachment(..., move=True).

Known coverage: AMS Journals, open-access journals without Cloudflare.
Known misses: Wiley/AGU and PNAS (Cloudflare blocks headless Chromium even
with stealth patches). Failures are logged clearly so the user can fetch
those manually and pass the file to `glean attach`.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
import unicodedata
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Optional

PDF_STAGING_DIR = os.path.expanduser(
    '~/Library/Caches/paper_intake/pdf-staging'
)

DEFAULT_PDF_TIMEOUT_MS = 90000
DEFAULT_LANDING_WAIT_MS = 3000
DEFAULT_DIRECT_GET_TIMEOUT_S = 15
MAX_DIRECT_PDF_BYTES = 80 * 1024 * 1024

SAFARI_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)


# ---------- candidate PDF URL construction ----------

@dataclass
class Candidate:
    label: str
    landing_url: str
    pdf_url: str
    # Annual Reviews (and probably more Atypon journals) refuse to serve
    # application/pdf to a fetched URL — ctx.request.get on the PDF
    # endpoint returns 403 even on an institutionally-recognized network,
    # but a full-page navigation to the same URL triggers a browser
    # download. Candidates set this flag to route the fetch through
    # page.goto + page.expect_download instead of ctx.request.get.
    via_download: bool = False


def resolve_ams_landing_url(doi: str) -> Optional[str]:
    """For AMS DOIs (10.1175), follow the doi.org redirect chain with a
    browser User-Agent to discover the canonical .xml landing URL.

    The AMS .xml -> .pdf swap in build_candidates requires a URL ending in
    .xml. Email-alert flows already provide that URL, but DOI-based add
    flows only have https://doi.org/<DOI>, which redirects to /doi/<DOI>
    on journals.ametsoc.org. AMS does the final redirect to the .xml view
    server-side, but only for browser-like User-Agents.

    Returns the .xml landing URL on success, or None on any failure.
    Caller should fall back to https://doi.org/<DOI> in that case.
    """
    if not doi.startswith('10.1175/'):
        return None
    url = f'https://doi.org/{urllib.parse.quote(doi, safe="/")}'
    try:
        req = urllib.request.Request(url, headers={'User-Agent': SAFARI_UA})
        with urllib.request.urlopen(req, timeout=10) as r:
            final = r.geturl()
    except Exception:
        return None
    if final.endswith('.xml'):
        return _normalize_ams_url(final)
    return None


def _normalize_ams_url(url: str) -> str:
    """Drop the legacy :443 that AMS still puts on some doi.org redirects."""
    return (url or '').replace(
        '://journals.ametsoc.org:443/',
        '://journals.ametsoc.org/',
    )


def _ams_xml_landing(doi: str, publisher_url: str) -> Optional[str]:
    """Return a journals.ametsoc.org .xml view URL, or None."""
    url = _normalize_ams_url(publisher_url or '')
    if url.endswith('.xml'):
        return url
    resolved = resolve_ams_landing_url(doi)
    return _normalize_ams_url(resolved) if resolved else None


def _ams_pdf_url(xml_url: str) -> Optional[str]:
    if not xml_url.endswith('.xml'):
        return None
    return xml_url[:-4] + '.pdf'


def _publisher_pattern_candidates(doi: str, publisher_url: str) -> list[Candidate]:
    """Deterministic publisher URL patterns. No third-party index calls."""
    out: list[Candidate] = []
    prefix = doi.split('/', 1)[0] if '/' in doi else ''

    # AMS (10.1175): ".../<id>.xml" → ".pdf". Email alerts already carry
    # the .xml URL; DOI-only adds resolve it via doi.org.
    if prefix == '10.1175':
        landing = _ams_xml_landing(doi, publisher_url)
        pdf = _ams_pdf_url(landing or '')
        if landing and pdf:
            out.append(Candidate('ams-xml-to-pdf', landing, pdf))

    # Wiley / AGU (10.1029, 10.1002, ...): /doi/pdfdirect/ then /doi/pdf/.
    if 'wiley' in publisher_url or prefix in ('10.1002', '10.1029'):
        host = 'agupubs.onlinelibrary.wiley.com' if prefix == '10.1029' else 'onlinelibrary.wiley.com'
        out.append(Candidate(
            'wiley-pdfdirect',
            f'https://{host}/doi/{doi}',
            f'https://{host}/doi/pdfdirect/{doi}?download=true',
        ))
        out.append(Candidate(
            'wiley-pdf',
            f'https://{host}/doi/{doi}',
            f'https://{host}/doi/pdf/{doi}',
        ))

    # ScienceDirect / Elsevier (10.1016): DOI redirects expose a PII
    # (Publisher Item Identifier) that can be turned into the pdfft
    # endpoint. Route through a browser-style download because
    # ScienceDirect often Cloudflare-challenges request-API fetches.
    if prefix == '10.1016':
        out.extend(_sciencedirect_pdf_candidates(doi, publisher_url))

    # Annual Reviews / Atypon (10.1146): landing at /doi/<doi>, PDF at
    # /doi/pdf/<doi>?download=true. The download=true query forces the
    # Atypon endpoint to serve application/pdf directly instead of the
    # ePDF HTML wrapper. Paywalled — fetch only succeeds from a network
    # the publisher recognizes from an authenticated browser session.
    if prefix == '10.1146':
        out.append(Candidate(
            'annualreviews-pdf-download',
            f'https://www.annualreviews.org/doi/{doi}',
            f'https://www.annualreviews.org/doi/pdf/{doi}?download=true',
            via_download=True,
        ))
        out.append(Candidate(
            'annualreviews-pdf',
            f'https://www.annualreviews.org/doi/{doi}',
            f'https://www.annualreviews.org/doi/pdf/{doi}',
            via_download=True,
        ))

    # PNAS (10.1073)
    if prefix == '10.1073':
        out.append(Candidate(
            'pnas-pdf',
            f'https://www.pnas.org/doi/{doi}',
            f'https://www.pnas.org/doi/pdf/{doi}',
        ))
        out.append(Candidate(
            'pnas-epdf',
            f'https://www.pnas.org/doi/{doi}',
            f'https://www.pnas.org/doi/epdf/{doi}',
        ))

    # Nature (10.1038/<id>)
    m = re.match(r'10\.1038/(.+)$', doi)
    if m:
        nid = m.group(1)
        out.append(Candidate(
            'nature-articles-pdf',
            f'https://www.nature.com/articles/{nid}',
            f'https://www.nature.com/articles/{nid}.pdf',
        ))

    # arXiv (10.48550/arXiv.XXXX.XXXXX)
    m = re.match(r'10\.48550/arXiv\.(.+)$', doi, re.IGNORECASE)
    if m:
        aid = m.group(1)
        out.append(Candidate(
            'arxiv-pdf',
            f'https://arxiv.org/abs/{aid}',
            f'https://arxiv.org/pdf/{aid}.pdf',
        ))

    # EGUsphere preprints (10.5194/egusphere-YYYY-NNNN)
    m = re.match(r'10\.5194/egusphere-(\d+-\d+)$', doi)
    if m:
        slug = f'egusphere-{m.group(1)}'
        out.append(Candidate(
            'egusphere-preprint-pdf',
            f'https://egusphere.copernicus.org/preprints/{m.group(1).split("-")[0]}/{slug}/',
            f'https://egusphere.copernicus.org/preprints/{m.group(1).split("-")[0]}/{slug}/{slug}.pdf',
        ))

    # ESS Open Archive preprints (10.22541/essoar.<id>/v<version>).
    if prefix == '10.22541' and '/essoar.' in doi.lower():
        out.append(Candidate(
            'essoar-pdf',
            f'https://essopenarchive.org/doi/full/{doi}',
            f'https://essopenarchive.org/doi/pdf/{doi}',
        ))

    # EGU final journal publications (10.5194/<journal>-<vol>-<page>-<year>)
    # — ACP, ESD, GMD, BG, TC, CP, WCD, etc. URL pattern is
    # <journal>.copernicus.org/articles/<vol>/<page>/<year>/<slug>.pdf
    # where slug is the DOI suffix. Fully open access, no bot protection.
    m = re.match(r'10\.5194/([a-z]+)-(\d+)-(\d+)-(\d+)$', doi)
    if m:
        journal, vol, page, year = m.group(1), m.group(2), m.group(3), m.group(4)
        slug = f'{journal}-{vol}-{page}-{year}'
        out.append(Candidate(
            'copernicus-journal-pdf',
            f'https://{journal}.copernicus.org/articles/{vol}/{page}/{year}/',
            f'https://{journal}.copernicus.org/articles/{vol}/{page}/{year}/{slug}.pdf',
        ))

    # Research Square preprints
    m = re.match(r'10\.21203/rs\.3\.(rs-\d+)/v\d+$', doi)
    if m:
        rsid = m.group(1)
        out.append(Candidate(
            'researchsquare-pdf',
            f'https://www.researchsquare.com/article/{rsid}/v1',
            f'https://www.researchsquare.com/article/{rsid}/v1/pdf',
        ))

    return out


def _index_oa_candidates(doi: str) -> list[Candidate]:
    """Unpaywall / OpenAlex / EuropePMC / Crossref publishedVersion links."""
    out: list[Candidate] = []
    for up in _unpaywall_pdf_candidates(doi):
        out.append(up)
    for oa in _openalex_pdf_candidates(doi):
        out.append(oa)
    for ep in _europepmc_pdf_candidates(doi):
        out.append(ep)
    for cr in _crossref_link_candidates(doi):
        out.append(cr)
    return out


def _dedupe_candidates(candidates: list[Candidate]) -> list[Candidate]:
    seen = set()
    unique = []
    for c in candidates:
        if c.pdf_url not in seen:
            seen.add(c.pdf_url)
            unique.append(c)
    return unique


def build_candidates(doi: str, publisher_url: str) -> list[Candidate]:
    """Return candidate PDF URLs to try, in order of expected success."""
    return _dedupe_candidates(
        _publisher_pattern_candidates(doi, publisher_url)
        + _index_oa_candidates(doi)
    )


def _unpaywall_pdf_candidates(doi: str) -> list[Candidate]:
    """Unpaywall locations that are explicitly the publisher-typeset
    Version of Record.

    Unpaywall tags each open-access location with a `version` field:
    "publishedVersion", "acceptedVersion", or "submittedVersion".
    We accept only "publishedVersion" — i.e., the journal-typeset PDF
    with the proper layout, page numbers, and final copyediting. The
    accepted manuscript (post-review LaTeX-rendered author copy) and
    the submitted preprint are dropped: they're useful objects but
    they're not what should land as the canonical glean attachment.
    """
    url = (f'https://api.unpaywall.org/v2/{urllib.parse.quote(doi, safe="/")}'
           f'?email=omiyawaki@icloud.com')
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            data = json.load(r)
    except Exception:
        return []
    out = []
    for loc in data.get('oa_locations', []):
        if loc.get('version') != 'publishedVersion':
            continue
        pdf = loc.get('url_for_pdf')
        if not pdf:
            continue
        landing = loc.get('url_for_landing_page') or pdf
        host = loc.get('host_type') or 'unpaywall'
        out.append(Candidate(f'unpaywall-{host}', landing, pdf))
    return out


def _openalex_pdf_candidates(doi: str) -> list[Candidate]:
    """OpenAlex locations that are explicitly the publisher Version of Record.

    OpenAlex (https://api.openalex.org/works/doi:<doi>) returns a list
    of `locations` (and a `best_oa_location`), each carrying a `version`
    field with the same values Unpaywall uses. Same strict filter:
    only "publishedVersion" qualifies.
    """
    url = f'https://api.openalex.org/works/doi:{urllib.parse.quote(doi, safe="/")}'
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'paper-intake/0.1 (mailto:omiyawaki@icloud.com)'
        })
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
    except Exception:
        return []
    out = []
    seen_urls: set[str] = set()
    for loc in data.get('locations') or []:
        if loc.get('version') != 'publishedVersion':
            continue
        pdf = loc.get('pdf_url')
        landing = loc.get('landing_page_url') or pdf
        if not pdf or pdf in seen_urls:
            continue
        seen_urls.add(pdf)
        out.append(Candidate('openalex-publishedVersion', landing, pdf))
    return out


def _europepmc_pdf_candidates(doi: str) -> list[Candidate]:
    """EuropePMC PMC-published copies that are NOT author manuscripts.

    EuropePMC indexes (a) author-deposited manuscripts (typically still
    in single-column LaTeX layout) and (b) the publisher-typeset PDFs
    when the publisher participates in Europe PMC's full-text feed.
    The `isAuthorManuscript` flag distinguishes them; we only want
    (b). For records that pass the filter, the typeset PDF lives at
    https://europepmc.org/articles/<PMCID>?pdf=render which serves
    application/pdf directly.
    """
    api = (f'https://www.ebi.ac.uk/europepmc/webservices/rest/search'
           f'?query=DOI:{urllib.parse.quote(doi, safe="")}'
           f'&format=json&resultType=core')
    try:
        with urllib.request.urlopen(api, timeout=10) as r:
            data = json.load(r)
    except Exception:
        return []
    out = []
    for hit in (data.get('resultList') or {}).get('result', []) or []:
        if (hit.get('isAuthorManuscript') or 'N') == 'Y':
            continue
        pmcid = hit.get('pmcid')
        if not pmcid:
            continue
        landing = f'https://europepmc.org/article/PMC/{pmcid}'
        pdf = f'https://europepmc.org/articles/{pmcid}?pdf=render'
        out.append(Candidate('europepmc-publishedVersion', landing, pdf))
    return out


def _crossref_link_candidates(doi: str) -> list[Candidate]:
    url = f'https://api.crossref.org/works/{urllib.parse.quote(doi, safe="/")}'
    try:
        req = urllib.request.Request(url, headers={
            'User-Agent': 'paper-intake/0.1 (mailto:omiyawaki@icloud.com)'
        })
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.load(r)
    except Exception:
        return []
    msg = data.get('message', {})
    landing = f'https://doi.org/{doi}'
    out = []
    for link in msg.get('link', []):
        link_url = link.get('URL') or ''
        is_pdf_link = link.get('content-type') == 'application/pdf'
        is_pdf_path = '/doi/pdf/' in urllib.parse.urlparse(link_url).path
        is_vor = (link.get('content-version') or '').lower() == 'vor'
        if is_pdf_link or (is_vor and is_pdf_path):
            out.append(Candidate('crossref-link', landing, link['URL']))
    return out


def _extract_sciencedirect_pii(url: str) -> Optional[str]:
    decoded = urllib.parse.unquote(url or '')
    patterns = [
        r'/science/article/pii/([A-Za-z0-9]+)',
        r'/retrieve/pii/([A-Za-z0-9]+)',
    ]
    for pattern in patterns:
        match = re.search(pattern, decoded)
        if match:
            return match.group(1)
    return None


def _elsevier_landing_url(doi: str) -> Optional[str]:
    url = f'https://doi.org/{urllib.parse.quote(doi, safe="/")}'
    try:
        req = urllib.request.Request(url, headers={'User-Agent': SAFARI_UA})
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.geturl()
    except Exception:
        return None


def _sciencedirect_pdf_candidates(doi: str, publisher_url: str) -> list[Candidate]:
    landing = publisher_url
    pii = _extract_sciencedirect_pii(publisher_url)
    if not pii:
        resolved = _elsevier_landing_url(doi)
        if resolved:
            landing = resolved
            pii = _extract_sciencedirect_pii(resolved)
    if not pii:
        return []
    article = f'https://www.sciencedirect.com/science/article/pii/{pii}'
    return [Candidate(
        'sciencedirect-pdfft',
        landing or article,
        f'{article}/pdfft?isDTMRedir=true&download=true',
        via_download=True,
    )]


# ---------- headless Chromium fetcher ----------

class PdfFetcher:
    """Reusable headless Chromium fetcher. Call .close() when done."""

    def __init__(self):
        self._pw = None
        self._browser = None
        self._ctx = None

    def _ensure(self):
        if self._ctx is not None:
            return
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        self._ctx = self._browser.new_context(
            user_agent=SAFARI_UA, accept_downloads=True
        )

    def close(self):
        if self._ctx is not None:
            try:
                self._ctx.close()
                self._browser.close()
                self._pw.stop()
            except Exception:
                pass
            self._ctx = None

    def try_candidate(self, c: Candidate, landing_wait_ms: int = 3000,
                      timeout_ms: int = 90000) -> Optional[bytes]:
        # 90 s is plenty for typical paper PDFs and survives the
        # occasional ~20 MB Copernicus journal article on a slow link.
        """Try a single candidate. Returns PDF bytes on success, else None."""
        self._ensure()
        page = self._ctx.new_page()
        try:
            try:
                page.goto(c.landing_url, wait_until='domcontentloaded',
                          timeout=timeout_ms)
            except Exception:
                pass
            page.wait_for_timeout(landing_wait_ms)
            if c.via_download:
                return self._fetch_via_download(page, c.pdf_url, timeout_ms)
            # Use ctx.request so we inherit cookies from the landing load.
            try:
                r = self._ctx.request.get(c.pdf_url, timeout=timeout_ms)
            except Exception:
                r = None
            body = self._validate_pdf_response(r)
            if body is not None:
                return body
            # Atypon-style CDNs (Annual Reviews, Cell Press / Elsevier, …)
            # refuse the API-style ctx.request.get with a 403 but happily
            # stream the same URL to a full page navigation as a download.
            # When the API path comes back empty, fall through to the
            # download path before giving up — this rescues open-access
            # PDFs whose Unpaywall location is one of those endpoints
            # without us needing a per-publisher allowlist.
            return self._fetch_via_download(page, c.pdf_url, timeout_ms)
        finally:
            page.close()

    @staticmethod
    def _validate_pdf_response(r) -> Optional[bytes]:
        """Apply the request-API success criteria: 200, PDF content-type,
        real %PDF- header, and ≥20 KB. Returns the body on success or
        None on any failure (including a None response from a request
        that raised). Shared by try_candidate's primary path and any
        future caller that wants the same guard."""
        if r is None or r.status != 200:
            return None
        ct = (r.headers.get('content-type') or '').lower()
        if 'pdf' not in ct:
            return None
        try:
            body = r.body()
        except Exception:
            return None
        if not body[:5].startswith(b'%PDF-'):
            return None
        if len(body) < 20_000:  # sanity: real PDFs are > ~20KB
            return None
        return body

    @staticmethod
    def _fetch_via_download(page, pdf_url: str,
                            timeout_ms: int) -> Optional[bytes]:
        """Trigger a browser-style download by navigating the page to the
        PDF endpoint. Used for publishers (Annual Reviews) whose PDF
        endpoint rejects API-style fetches but happily streams the PDF
        to a navigating page that already holds the landing-page cookies."""
        try:
            with page.expect_download(timeout=timeout_ms) as dl_info:
                try:
                    page.goto(pdf_url, wait_until='domcontentloaded',
                              timeout=timeout_ms)
                except Exception:
                    # page.goto raises with "Download is starting" the
                    # moment the response becomes a download — that's
                    # the success path. Other errors fall through to
                    # the expect_download timeout below.
                    pass
            dl = dl_info.value
        except Exception:
            return None
        tmp_fd, tmp_path = tempfile.mkstemp(prefix='.paper_intake_dl_',
                                            suffix='.pdf')
        os.close(tmp_fd)
        try:
            dl.save_as(tmp_path)
            with open(tmp_path, 'rb') as f:
                body = f.read()
        except Exception:
            return None
        finally:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
        if not body[:5].startswith(b'%PDF-'):
            return None
        if len(body) < 20_000:
            return None
        return body


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _pdf_timeout_ms() -> int:
    return _env_int('PAPER_INTAKE_PDF_TIMEOUT_MS', DEFAULT_PDF_TIMEOUT_MS)


def _landing_wait_ms() -> int:
    return _env_int('PAPER_INTAKE_PDF_LANDING_WAIT_MS', DEFAULT_LANDING_WAIT_MS)


def _direct_get_timeout_s() -> float:
    timeout_ms = _pdf_timeout_ms()
    # Direct GET should stay well inside the per-candidate budget so an
    # add with PAPER_INTAKE_PDF_TIMEOUT_MS=20000 still finishes.
    return min(DEFAULT_DIRECT_GET_TIMEOUT_S, max(1.0, timeout_ms / 1000.0))


def _looks_like_pdf_bytes(body: bytes) -> bool:
    return bool(body) and body[:5].startswith(b'%PDF-') and len(body) >= 20_000


def _browser_failure_reason(exc: BaseException) -> str:
    """One line for a browser that never started or died mid-fetch."""
    text = str(exc)
    if (
        "shared libraries" in text
        or "libnspr4" in text
        or "libnss3" in text
        or "Executable doesn't exist" in text
    ):
        return "chromium is missing system libraries or its browser binary"
    first = text.splitlines()[0].strip() if text.strip() else exc.__class__.__name__
    if len(first) > 160:
        first = first[:157] + "..."
    return f"browser: {first}"


def _direct_get_pdf(url: str, timeout: Optional[float] = None) -> Optional[bytes]:
    """Browser-UA GET with no cookies. Returns PDF bytes, else None.

    Public publisher PDFs (AMS xml→pdf, Copernicus, arXiv) succeed here.
    Cookie-walled or Cloudflare URLs fail and fall through to Playwright.
    """
    if not url:
        return None
    timeout_s = DEFAULT_DIRECT_GET_TIMEOUT_S if timeout is None else timeout
    req = urllib.request.Request(url, headers={'User-Agent': SAFARI_UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as response:
            content_length = response.headers.get('content-length')
            if content_length:
                try:
                    if int(content_length) > MAX_DIRECT_PDF_BYTES:
                        return None
                except ValueError:
                    pass
            body = response.read(MAX_DIRECT_PDF_BYTES + 1)
    except Exception:
        return None
    if len(body) > MAX_DIRECT_PDF_BYTES:
        return None
    if not _looks_like_pdf_bytes(body):
        return None
    return body


# ---------- filesystem ----------

_FORBIDDEN = r'/\\:*?"<>|'


def sanitize_title(title: str, max_len: int = 200) -> str:
    """Produce a filesystem-safe filename base. Preserves Unicode."""
    # Normalize Unicode so visually-similar chars collapse (NFC).
    t = unicodedata.normalize('NFC', title)
    # Replace forbidden chars with space, collapse whitespace.
    t = ''.join(' ' if ch in _FORBIDDEN else ch for ch in t)
    t = re.sub(r'\s+', ' ', t).strip().rstrip('.')  # macOS dislikes trailing dots
    if len(t) > max_len:
        t = t[:max_len].rstrip()
    return t


def save_to_attachments(body: bytes, title: str,
                        dir_path: Optional[str] = None) -> str:
    """Save bytes to the staging folder as '<title>.pdf'. Returns the
    filename (not full path); the caller passes the full path to glean.

    If a file with the same name already exists and is not our new bytes,
    append a numeric suffix.
    """
    if dir_path is None:
        dir_path = PDF_STAGING_DIR
    os.makedirs(dir_path, exist_ok=True)
    base = sanitize_title(title)
    name = f'{base}.pdf'
    dest = os.path.join(dir_path, name)
    if os.path.exists(dest):
        # If same size AND same first bytes, assume it's the same file.
        if os.path.getsize(dest) == len(body):
            with open(dest, 'rb') as f:
                if f.read(128) == body[:128]:
                    return name
        # Append numeric suffix.
        n = 2
        while True:
            alt = f'{base} ({n}).pdf'
            if not os.path.exists(os.path.join(dir_path, alt)):
                name = alt
                dest = os.path.join(dir_path, alt)
                break
            n += 1
    # Atomic write via tempfile in same directory, then rename.
    fd, tmp = tempfile.mkstemp(dir=dir_path, prefix='.paper_intake_',
                               suffix='.pdf.part')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(body)
        os.rename(tmp, dest)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass
        raise
    return name


# ---------- top-level ----------

@dataclass
class FetchResult:
    filename: Optional[str]
    candidate_label: Optional[str]
    tried: list[str]
    reason: str = ''


def fetch_pdf(doi: str, publisher_url: str, title: str,
              fetcher: Optional[PdfFetcher] = None,
              dir_path: Optional[str] = None) -> FetchResult:
    """Try the candidate chain. Save on first success. Return FetchResult.

    Each candidate is attempted as a direct HTTP GET first. Public PDFs
    return in a couple of seconds without launching Chromium. Playwright
    is the fallback, and is retried once with a brief backoff to absorb
    the transient 403 / WAF challenges that publisher CDNs occasionally
    throw at headless browsers even when the same URL works seconds earlier.
    """
    import time
    publisher_candidates = _dedupe_candidates(
        _publisher_pattern_candidates(doi, publisher_url)
    )
    owned = fetcher is None
    f = fetcher or PdfFetcher()
    tried: list[str] = []
    timeout_ms = _pdf_timeout_ms()
    landing_wait_ms = _landing_wait_ms()
    direct_timeout_s = _direct_get_timeout_s()
    seen_pdf_urls: set[str] = set()
    browser_failure = ""

    def browser_pdf(c: Candidate) -> Optional[bytes]:
        nonlocal browser_failure
        if browser_failure:
            return None
        try:
            return f.try_candidate(
                c,
                landing_wait_ms=landing_wait_ms,
                timeout_ms=timeout_ms,
            )
        except Exception as exc:
            # A missing libnspr4 used to raise out of fetch_pdf, which
            # skipped every later candidate, including Unpaywall, and
            # left glean with a multi-page Playwright traceback.
            browser_failure = _browser_failure_reason(exc)
            return None

    def try_one(c: Candidate) -> Optional[bytes]:
        if c.pdf_url in seen_pdf_urls:
            return None
        seen_pdf_urls.add(c.pdf_url)
        tried.append(c.label)
        body = None
        if not c.via_download:
            body = _direct_get_pdf(c.pdf_url, timeout=direct_timeout_s)
        if not body:
            body = browser_pdf(c)
        if not body and not browser_failure:
            # One retry after a short pause — many CDN failures clear
            # within a few seconds (rate-limit windows, WAF cookies).
            # A browser that cannot launch will not recover in that pause.
            time.sleep(3)
            if not c.via_download:
                body = _direct_get_pdf(c.pdf_url, timeout=direct_timeout_s)
            if not body:
                body = browser_pdf(c)
        return body

    try:
        for c in publisher_candidates:
            body = try_one(c)
            if body:
                name = save_to_attachments(body, title, dir_path=dir_path)
                return FetchResult(name, c.label, tried)
        oa_candidates = _dedupe_candidates(_index_oa_candidates(doi))
        if not publisher_candidates and not oa_candidates:
            return FetchResult(None, None, [], 'no candidates')
        for c in oa_candidates:
            body = try_one(c)
            if body:
                name = save_to_attachments(body, title, dir_path=dir_path)
                return FetchResult(name, c.label, tried)
    finally:
        if owned:
            f.close()
    reason = 'all candidates failed'
    if browser_failure:
        reason = f'{reason}; {browser_failure}'
    return FetchResult(None, None, tried, reason)


# ---------- CLI (smoke test) ----------

if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument('--doi', required=True)
    ap.add_argument('--url', default='', help='publisher URL from alert')
    ap.add_argument('--title', required=True)
    ap.add_argument('--out', default=PDF_STAGING_DIR)
    args = ap.parse_args()
    res = fetch_pdf(args.doi, args.url, args.title)
    print(json.dumps({
        'filename': res.filename,
        'candidate': res.candidate_label,
        'tried': res.tried,
        'reason': res.reason,
    }, indent=2))
