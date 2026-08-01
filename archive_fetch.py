"""Archive PDF acquisition: Sci-Hub, LibGen, Anna's Archive.

Runs on home only (campus blacklists these hosts). Callers pass a backlog
entry (doi/title/year/form) and receive PDF bytes + a label describing
which mirror succeeded.
"""
from __future__ import annotations

import html as _html
import os
import re
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Optional

import archive_mirrors

BROWSER_UA = archive_mirrors.BROWSER_UA

# Archive PDFs (old Nature letters) can be small; still require magic.
MIN_PDF_BYTES = int(os.environ.get("PAPER_INTAKE_ARCHIVE_MIN_PDF_BYTES", "5000"))
REQUEST_TIMEOUT_S = float(os.environ.get("PAPER_INTAKE_ARCHIVE_TIMEOUT_S", "12"))
# Hard caps so a flaky mirror set can't burn minutes per entry.
MAX_MIRRORS_PER_LANE = int(os.environ.get("PAPER_INTAKE_ARCHIVE_MAX_MIRRORS", "8"))
MAX_SEARCH_URLS = 2
MAX_RESULT_LINKS = 4
MAX_DOWNLOAD_HOPS = 3
# Sci-Hub mirrors rotate captchas; try deeper before giving up.
MAX_SCIHUB_MIRRORS = int(os.environ.get("PAPER_INTAKE_ARCHIVE_MAX_SCIHUB", "10"))


@dataclass
class ArchiveResult:
    ok: bool
    pdf_bytes: Optional[bytes] = None
    label: str = ""
    tried: list[str] = field(default_factory=list)
    reason: str = ""


def _request(
    url: str,
    *,
    timeout: float = REQUEST_TIMEOUT_S,
    method: str = "GET",
    data: Optional[bytes] = None,
    headers: Optional[dict] = None,
) -> tuple[int, bytes, str, dict]:
    hdrs = {"User-Agent": BROWSER_UA, "Accept": "*/*"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            final = resp.geturl()
            status = resp.status
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return status, body, final, resp_headers
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, body, url, {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}


def is_pdf_bytes(body: bytes) -> bool:
    if not body or not body[:5].startswith(b"%PDF-"):
        return False
    return len(body) >= MIN_PDF_BYTES


def _looks_like_ddos_guard(body: bytes, headers: dict) -> bool:
    ct = (headers.get("content-type") or "").lower()
    if "text/html" not in ct and not body[:200].lstrip().lower().startswith(b"<!doctype"):
        return False
    text = body[:4000].decode("utf-8", errors="replace").lower()
    return "ddos-guard" in text or "__ddg" in text or "checking your browser" in text


def extract_scihub_pdf_url(page_html: str, page_url: str) -> Optional[str]:
    """Parse a Sci-Hub article page for the embedded PDF URL."""
    # iframe id=pdf src=...
    patterns = [
        r'id=["\']pdf["\'][^>]*src=["\']([^"\']+)["\']',
        r'src=["\']([^"\']+)["\'][^>]*id=["\']pdf["\']',
        r'<embed[^>]+src=["\']([^"\']+\.pdf[^"\']*)["\']',
        r'location\.href\s*=\s*["\']([^"\']+\.pdf[^"\']*)["\']',
        r'content=["\']0;\s*url=([^"\']+)["\']',
        r'https?://[^"\'\s]+/downloads/[^"\'\s]+',
        r'//[^"\'\s]+/downloads/[^"\'\s]+',
        r'/(downloads/[^"\'\s]+)',
    ]
    for pat in patterns:
        m = re.search(pat, page_html, flags=re.IGNORECASE)
        if not m:
            continue
        raw = m.group(1) if m.lastindex else m.group(0)
        raw = _html.unescape(raw.strip())
        if raw.startswith("//"):
            raw = "https:" + raw
        elif raw.startswith("/"):
            raw = urllib.parse.urljoin(page_url, raw)
        elif not raw.startswith("http"):
            raw = urllib.parse.urljoin(page_url, raw)
        return raw
    return None


class _Browser:
    """Lazy Playwright Chromium — needed for DDoS-Guard / altcha mirrors."""

    def __init__(self) -> None:
        self._pw = None
        self._browser = None
        self._ctx = None

    def available(self) -> bool:
        try:
            import playwright  # noqa: F401
            return True
        except ImportError:
            return False

    def _ensure(self) -> None:
        if self._ctx is not None:
            return
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.launch(headless=True)
        self._ctx = self._browser.new_context(
            user_agent=BROWSER_UA,
            accept_downloads=True,
            ignore_https_errors=True,
        )

    def close(self) -> None:
        if self._ctx is None:
            return
        try:
            self._ctx.close()
            self._browser.close()
            self._pw.stop()
        except Exception:
            pass
        self._ctx = None

    def get_pdf_via_page(
        self,
        url: str,
        *,
        timeout_ms: int = 25000,
        wait_ms: int = 2500,
    ) -> Optional[bytes]:
        """Navigate to url; return PDF bytes from response, iframe, or download."""
        self._ensure()
        page = self._ctx.new_page()
        try:
            # Capture application/pdf responses while navigating.
            pdf_holder: list[bytes] = []

            def on_response(resp) -> None:
                try:
                    ct = (resp.headers.get("content-type") or "").lower()
                    if "pdf" in ct or (resp.url or "").lower().endswith(".pdf"):
                        body = resp.body()
                        if is_pdf_bytes(body):
                            pdf_holder.append(body)
                except Exception:
                    pass

            page.on("response", on_response)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            except Exception:
                pass
            page.wait_for_timeout(wait_ms)
            if pdf_holder:
                return pdf_holder[0]

            # Bail early on unsolved captcha pages so we can rotate mirrors.
            title = (page.title() or "").lower()
            html = page.content()
            low = html.lower()
            captcha = (
                "робот" in title
                or "are you are robot" in title
                or "are you a robot" in title
                or "ddos-guard" in title
                or ("altcha-widget" in low and 'id="pdf"' not in low and "id='pdf'" not in low)
            )
            if captcha and 'id="pdf"' not in low and "id='pdf'" not in low:
                return None

            # Sci-Hub iframe#pdf
            iframe = page.query_selector("iframe#pdf, embed#pdf, #pdf")
            pdf_url = None
            if iframe:
                pdf_url = iframe.get_attribute("src")
            if not pdf_url:
                pdf_url = extract_scihub_pdf_url(html, page.url or url)
            if pdf_url:
                if pdf_url.startswith("//"):
                    pdf_url = "https:" + pdf_url
                elif pdf_url.startswith("/"):
                    pdf_url = urllib.parse.urljoin(page.url or url, pdf_url)
                # Prefer request API (inherits cookies, no download dance).
                try:
                    r = self._ctx.request.get(pdf_url, timeout=timeout_ms)
                    body = r.body()
                    if is_pdf_bytes(body):
                        return body
                except Exception:
                    pass
                try:
                    with page.expect_download(timeout=timeout_ms) as dl_info:
                        try:
                            page.goto(
                                pdf_url,
                                wait_until="domcontentloaded",
                                timeout=timeout_ms,
                            )
                        except Exception:
                            pass
                    dl = dl_info.value
                    path = dl.path()
                    if path:
                        data = open(path, "rb").read()
                        if is_pdf_bytes(data):
                            return data
                except Exception:
                    pass

            # Anna's Archive: click a slow_download link if present.
            try:
                link = page.query_selector('a[href*="slow_download"]')
                if link:
                    with page.expect_download(timeout=timeout_ms) as dl_info:
                        link.click()
                        page.wait_for_timeout(wait_ms)
                    dl = dl_info.value
                    path = dl.path()
                    if path:
                        data = open(path, "rb").read()
                        if is_pdf_bytes(data):
                            return data
            except Exception:
                pass
            return None
        finally:
            page.close()


_BROWSER: Optional[_Browser] = None


def _browser() -> _Browser:
    global _BROWSER
    if _BROWSER is None:
        _BROWSER = _Browser()
    return _BROWSER


def close_browser() -> None:
    global _BROWSER
    if _BROWSER is not None:
        _BROWSER.close()
        _BROWSER = None


def fetch_via_scihub(doi: str, mirrors: list[str]) -> ArchiveResult:
    tried: list[str] = []
    if not doi:
        return ArchiveResult(ok=False, tried=tried, reason="no doi")
    doi = doi.strip()
    browser = _browser()
    use_pw = browser.available()

    # Prefer less-captcha'd mirrors first when we have known-good TLDs.
    preferred_suffixes = (".al", ".mk", ".ee", ".red", ".su", ".box", ".st", ".ru", ".se")
    ordered = sorted(
        mirrors,
        key=lambda u: next(
            (i for i, s in enumerate(preferred_suffixes) if u.rstrip("/").endswith(s)),
            99,
        ),
    )

    for base in ordered[:MAX_SCIHUB_MIRRORS]:
        label = f"scihub:{urllib.parse.urlparse(base).netloc}"
        tried.append(label)
        url = base.rstrip("/") + "/" + doi

        # Fast path: plain HTTP (works when mirror has no challenge).
        try:
            status, body, final, headers = _request(url)
        except Exception:
            status, body, final, headers = 0, b"", url, {}

        if is_pdf_bytes(body):
            return ArchiveResult(ok=True, pdf_bytes=body, label=label, tried=tried)

        if body and not _looks_like_ddos_guard(body, headers) and status and status < 400:
            text = body.decode("utf-8", errors="replace")
            low = text.lower()
            if not any(
                m in low
                for m in ("не найдено", "article not found", "нет в базе", "проверка на робота")
            ):
                pdf_url = extract_scihub_pdf_url(text, final or url)
                if pdf_url:
                    try:
                        _, body2, _, _ = _request(
                            pdf_url, headers={"Referer": final or url}
                        )
                        if is_pdf_bytes(body2):
                            return ArchiveResult(
                                ok=True,
                                pdf_bytes=body2,
                                label=f"{label}:pdf",
                                tried=tried,
                            )
                    except Exception:
                        pass

        # Challenge / empty: Playwright with shared cookie jar.
        if use_pw:
            pw_label = f"{label}:pw"
            tried.append(pw_label)
            try:
                pdf = browser.get_pdf_via_page(url, wait_ms=3000)
            except Exception:
                pdf = None
            if pdf:
                return ArchiveResult(
                    ok=True, pdf_bytes=pdf, label=pw_label, tried=tried
                )

    return ArchiveResult(
        ok=False, tried=tried, reason="scihub: no mirror returned a PDF"
    )


def _libgen_search_urls(base: str, query: str) -> list[str]:
    q = urllib.parse.quote_plus(query)
    # Format-2 style search paths used across libgen.* mirrors.
    return [
        f"{base}/index.php?req={q}&columns%5B%5D=t&columns%5B%5D=a&columns%5B%5D=s&columns%5B%5D=y&columns%5B%5D=p&columns%5B%5D=i&objects%5B%5D=f&objects%5B%5D=e&objects%5B%5D=s&objects%5B%5D=a&objects%5B%5D=p&objects%5B%5D=w&topics%5B%5D=l&res=25&filesuns=all",
        f"{base}/search.php?req={q}&res=25",
        f"{base}/?q={q}",
        f"{base}/scimag/?q={q}",
    ]


def _extract_hrefs(html: str, base: str) -> list[str]:
    hrefs = re.findall(r'href=["\']([^"\']+)["\']', html, flags=re.IGNORECASE)
    out = []
    for h in hrefs:
        h = _html.unescape(h)
        if h.startswith("//"):
            h = "https:" + h
        elif h.startswith("/"):
            h = urllib.parse.urljoin(base + "/", h)
        elif not h.startswith("http"):
            continue
        out.append(h)
    return out


def _pick_libgen_ads_links(html: str, base: str) -> list[str]:
    """Find get.php / ads.php / book/index.php download entry points."""
    links = _extract_hrefs(html, base)
    scored: list[tuple[int, str]] = []
    for link in links:
        low = link.lower()
        score = 0
        if "ads.php" in low or "get.php" in low:
            score += 5
        if "/book/index.php" in low or "md5=" in low:
            score += 3
        if "libgen" in low or "library.lol" in low or "booksdl" in low:
            score += 1
        if score:
            scored.append((score, link))
    scored.sort(key=lambda x: -x[0])
    # Dedupe preserving order
    seen = set()
    out = []
    for _, link in scored:
        if link in seen:
            continue
        seen.add(link)
        out.append(link)
    return out[:12]


def _download_pdf_from_page(url: str, tried_label: str) -> Optional[bytes]:
    try:
        status, body, final, headers = _request(url)
    except Exception:
        return None
    if is_pdf_bytes(body):
        return body
    ct = (headers.get("content-type") or "").lower()
    if "pdf" in ct and is_pdf_bytes(body):
        return body
    text = body.decode("utf-8", errors="replace")
    # get.php direct links and library.lol "GET" anchors.
    for href in _extract_hrefs(text, final or url):
        low = href.lower()
        if not any(
            tok in low
            for tok in ("get.php", "download", ".pdf", "booksdl", "cloudflare-ipfs", "ipfs")
        ):
            continue
        try:
            st, b2, _, h2 = _request(href, headers={"Referer": final or url})
        except Exception:
            continue
        if is_pdf_bytes(b2):
            return b2
        _ = st, h2
    # <a> text GET
    m = re.search(
        r'href=["\']([^"\']+)["\'][^>]*>\s*GET\s*<',
        text,
        flags=re.IGNORECASE,
    )
    if m:
        href = urllib.parse.urljoin(final or url, _html.unescape(m.group(1)))
        try:
            _, b2, _, _ = _request(href, headers={"Referer": final or url})
            if is_pdf_bytes(b2):
                return b2
        except Exception:
            pass
    _ = tried_label
    return None


def fetch_via_libgen(
    *,
    doi: str = "",
    title: str = "",
    year: Optional[int] = None,
    mirrors: list[str],
) -> ArchiveResult:
    tried: list[str] = []
    queries: list[str] = []
    if doi:
        queries.append(doi.strip())
    if title:
        q = title.strip()
        if year:
            q = f"{q} {year}"
        queries.append(q)
    if not queries:
        return ArchiveResult(ok=False, tried=tried, reason="no query for libgen")

    for base in mirrors[:MAX_MIRRORS_PER_LANE]:
        host = urllib.parse.urlparse(base).netloc
        for query in queries[:2]:
            for search_url in _libgen_search_urls(base, query)[:MAX_SEARCH_URLS]:
                label = f"libgen:{host}"
                if label not in tried:
                    tried.append(label)
                try:
                    status, body, final, headers = _request(search_url)
                except Exception:
                    continue
                if status >= 400:
                    continue
                text = body.decode("utf-8", errors="replace")
                ads = _pick_libgen_ads_links(text, final or base)[:MAX_RESULT_LINKS]
                for ads_url in ads:
                    pdf = _download_pdf_from_page(ads_url, label)
                    if pdf:
                        return ArchiveResult(
                            ok=True,
                            pdf_bytes=pdf,
                            label=f"{label}:get",
                            tried=tried,
                        )
    return ArchiveResult(
        ok=False, tried=tried, reason="libgen: no PDF found"
    )


def _annas_search_urls(base: str, query: str) -> list[str]:
    q = urllib.parse.quote_plus(query)
    return [
        f"{base}/search?q={q}",
        f"{base}/search?index=&q={q}&page=1",
    ]


def _annas_md5_candidates(html: str, base: str, *, doi: str = "") -> list[str]:
    """Prefer MD5 item URLs near an exact DOI mention; else first few results."""
    preferred: list[str] = []
    if doi:
        for m in re.finditer(re.escape(doi), html, flags=re.IGNORECASE):
            window = html[max(0, m.start() - 800): m.end() + 800]
            for md5 in re.findall(r'/md5/([a-f0-9]{32})', window, flags=re.I):
                preferred.append(urllib.parse.urljoin(base + "/", f"md5/{md5}"))
    all_md5 = re.findall(r'/md5/([a-f0-9]{32})', html, flags=re.I)
    rest = [urllib.parse.urljoin(base + "/", f"md5/{m}") for m in all_md5]
    seen: set[str] = set()
    out: list[str] = []
    for u in preferred + rest:
        if u in seen:
            continue
        seen.add(u)
        out.append(u)
        if len(out) >= MAX_RESULT_LINKS:
            break
    return out


def fetch_via_annas(
    *,
    doi: str = "",
    title: str = "",
    year: Optional[int] = None,
    mirrors: list[str],
) -> ArchiveResult:
    tried: list[str] = []
    queries: list[str] = []
    if doi:
        queries.append(doi.strip())
    if title:
        q = title.strip()
        if year:
            q = f'"{q}" {year}'
        queries.append(q)
    if not queries:
        return ArchiveResult(ok=False, tried=tried, reason="no query for annas")

    browser = _browser()
    use_pw = browser.available()

    for base in mirrors[:MAX_MIRRORS_PER_LANE]:
        host = urllib.parse.urlparse(base).netloc
        label = f"annas:{host}"
        for query in queries[:2]:
            for search_url in _annas_search_urls(base, query)[:MAX_SEARCH_URLS]:
                if label not in tried:
                    tried.append(label)
                try:
                    status, body, final, headers = _request(search_url)
                except Exception:
                    continue
                if status >= 400 or not body:
                    continue
                text = body.decode("utf-8", errors="replace")
                candidates = _annas_md5_candidates(
                    text, final or base, doi=doi
                )
                for item_url in candidates:
                    # Item page → slow_download paths.
                    try:
                        st, b2, fin2, _ = _request(item_url)
                    except Exception:
                        continue
                    if is_pdf_bytes(b2):
                        return ArchiveResult(
                            ok=True, pdf_bytes=b2, label=f"{label}:direct",
                            tried=tried,
                        )
                    sub = b2.decode("utf-8", errors="replace") if b2 else ""
                    slow = re.findall(
                        r'(/slow_download/[a-f0-9]{32}/\d+/\d+)',
                        sub,
                        flags=re.I,
                    )
                    # Also try libgen.li/file.php mirrors linked from the page.
                    external = [
                        u for u in _extract_hrefs(sub, fin2 or item_url)
                        if re.search(r'libgen\.[a-z]+/file\.php', u, re.I)
                        or re.search(r'library\.lol/', u, re.I)
                    ][:MAX_RESULT_LINKS]

                    for path in slow[:MAX_DOWNLOAD_HOPS]:
                        dl_url = urllib.parse.urljoin(fin2 or base, path)
                        try:
                            _, b3, _, _ = _request(
                                dl_url, headers={"Referer": fin2 or item_url}
                            )
                        except Exception:
                            b3 = b""
                        if is_pdf_bytes(b3):
                            return ArchiveResult(
                                ok=True,
                                pdf_bytes=b3,
                                label=f"{label}:slow",
                                tried=tried,
                            )
                        if use_pw:
                            pw_label = f"{label}:pw"
                            if pw_label not in tried:
                                tried.append(pw_label)
                            try:
                                pdf = browser.get_pdf_via_page(dl_url)
                            except Exception:
                                pdf = None
                            if pdf:
                                return ArchiveResult(
                                    ok=True,
                                    pdf_bytes=pdf,
                                    label=pw_label,
                                    tried=tried,
                                )

                    for ext in external:
                        try:
                            _, b3, _, _ = _request(
                                ext, headers={"Referer": fin2 or item_url}
                            )
                        except Exception:
                            continue
                        if is_pdf_bytes(b3):
                            return ArchiveResult(
                                ok=True,
                                pdf_bytes=b3,
                                label=f"{label}:ext",
                                tried=tried,
                            )
                        if use_pw:
                            try:
                                pdf = browser.get_pdf_via_page(ext)
                            except Exception:
                                pdf = None
                            if pdf:
                                return ArchiveResult(
                                    ok=True,
                                    pdf_bytes=pdf,
                                    label=f"{label}:ext-pw",
                                    tried=tried,
                                )
                    _ = st
    return ArchiveResult(
        ok=False, tried=tried, reason="annas: no PDF found"
    )


def fetch_archive_pdf(
    *,
    doi: str = "",
    title: str = "",
    year: Optional[int] = None,
    form: str = "article",
    archive_lane: str = "",
    mirrors: Optional[archive_mirrors.MirrorList] = None,
) -> ArchiveResult:
    """Primary lane by form, then Anna's Archive tertiary."""
    mirrors = mirrors or archive_mirrors.resolve_mirrors()
    lane = archive_lane or (
        "libgen" if form == "book" else "scihub"
    )
    all_tried: list[str] = []

    if lane == "libgen":
        primary = fetch_via_libgen(
            doi=doi, title=title, year=year, mirrors=mirrors.libgen
        )
    else:
        primary = fetch_via_scihub(doi, mirrors.scihub)
    all_tried.extend(primary.tried)
    if primary.ok:
        primary.tried = all_tried
        return primary

    tertiary = fetch_via_annas(
        doi=doi, title=title, year=year, mirrors=mirrors.annas
    )
    all_tried.extend(tertiary.tried)
    if tertiary.ok:
        tertiary.tried = all_tried
        return tertiary

    # Cross-try the other primary lane once if DOI exists — books sometimes
    # live on Sci-Hub scimag and articles on LibGen scimag.
    if lane == "libgen" and doi:
        alt = fetch_via_scihub(doi, mirrors.scihub)
        all_tried.extend(alt.tried)
        if alt.ok:
            alt.tried = all_tried
            return alt
    elif lane == "scihub" and (doi or title):
        alt = fetch_via_libgen(
            doi=doi, title=title, year=year, mirrors=mirrors.libgen
        )
        all_tried.extend(alt.tried)
        if alt.ok:
            alt.tried = all_tried
            return alt

    reason = primary.reason or tertiary.reason or "all archive lanes failed"
    return ArchiveResult(ok=False, tried=all_tried, reason=reason)


def write_temp_pdf(pdf_bytes: bytes, *, prefix: str = "archive_") -> str:
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".pdf")
    os.close(fd)
    with open(path, "wb") as f:
        f.write(pdf_bytes)
    return path
