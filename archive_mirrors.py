"""Live mirror discovery for Sci-Hub, LibGen, and Anna's Archive.

Campus networks blacklist these hosts; this module is intended for the
mini archive worker only. Resolvers consult meta trackers and fall back
to static seed lists when trackers are unreachable.

Sources:
  - Sci-Hub: https://www.sci-hub.pub/ (HTML list of official mirrors)
  - LibGen + Anna's Archive: open-slum Uptime Kuma status page
    (https://open-slum.org/ and https://open-slum.pages.dev/)
"""
from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlparse

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
)

SCI_HUB_META = "https://www.sci-hub.pub/"
OPEN_SLUM_BASES = (
    "https://open-slum.org",
    "https://open-slum.pages.dev",
)

# Static seeds — used when meta trackers fail. Order is preference only;
# live probe reorders by reachability.
SCI_HUB_SEEDS = [
    # Prefer currently less-captcha'd mirrors first (order still
    # re-sorted in archive_fetch, but seeds matter when meta is down).
    "https://sci-hub.al",
    "https://sci-hub.mk",
    "https://sci-hub.ee",
    "https://sci-hub.red",
    "https://sci-hub.su",
    "https://sci-hub.box",
    "https://sci-hub.st",
    "https://sci-hub.ru",
    "https://sci-hub.se",
    "https://www.sci-hub.st",
    "https://www.sci-hub.ru",
]

LIBGEN_SEEDS = [
    "https://libgen.la",
    "https://libgen.li",
    "https://libgen.bz",
    "https://libgen.gl",
    "https://libgen.vg",
    "https://libgen.is",
    "https://libgen.rs",
    "https://libgen.st",
]

ANNAS_SEEDS = [
    "https://annas-archive.gl",
    "https://annas-archive.gd",
    "https://annas-archive.pk",
    "https://annas-archive.se",
    "https://annas-archive.org",
]

DEFAULT_CACHE_TTL_S = 20 * 60
PROBE_TIMEOUT_S = 6


@dataclass
class MirrorList:
    scihub: list[str] = field(default_factory=list)
    libgen: list[str] = field(default_factory=list)
    annas: list[str] = field(default_factory=list)
    source: str = ""
    fetched_at: float = 0.0


_CACHE: Optional[MirrorList] = None
_CACHE_TTL_S = int(os.environ.get("PAPER_INTAKE_MIRROR_CACHE_TTL_S", DEFAULT_CACHE_TTL_S))


def _http_get(url: str, *, timeout: float = 15.0) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": BROWSER_UA,
            "Accept": "text/html,application/json,*/*",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _normalize_base(url: str) -> str:
    url = (url or "").strip()
    if not url:
        return ""
    if not url.startswith("http"):
        url = "https://" + url
    parsed = urlparse(url)
    if not parsed.netloc:
        return ""
    scheme = parsed.scheme or "https"
    # Drop trailing path/query for site roots.
    return f"{scheme}://{parsed.netloc}".rstrip("/")


def _dedupe_preserve(urls: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        base = _normalize_base(u)
        if not base:
            continue
        key = base.lower()
        # Collapse www. vs bare host to one entry (prefer non-www).
        host = urlparse(base).netloc.lower()
        bare = host[4:] if host.startswith("www.") else host
        if bare in seen or host in seen:
            continue
        seen.add(bare)
        seen.add(host)
        out.append(base)
    return out


def parse_scihub_pub_html(html: str) -> list[str]:
    """Extract sci-hub mirror roots from sci-hub.pub HTML."""
    # Matches https://sci-hub.st, https://www.sci-hub.ru, etc.
    found = re.findall(
        r'https?://(?:www\.)?sci-hub\.[a-z0-9.-]+',
        html,
        flags=re.IGNORECASE,
    )
    # Also bare domain mentions in markdown-ish lists.
    found += re.findall(
        r'(?:^|[\s>])((?:www\.)?sci-hub\.[a-z0-9.-]+)',
        html,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    urls = []
    for f in found:
        f = f.strip()
        if f.startswith("http"):
            urls.append(f)
        else:
            urls.append("https://" + f)
    # Drop the meta site itself.
    urls = [u for u in urls if "sci-hub.pub" not in u.lower()]
    return _dedupe_preserve(urls)


def parse_open_slum_status(
    page: dict,
    heartbeat: dict,
) -> tuple[list[str], list[str]]:
    """Return (libgen_urls, annas_urls) currently UP on open-slum."""
    latest: dict[int, dict] = {}
    for mid, beats in (heartbeat.get("heartbeatList") or {}).items():
        if beats:
            try:
                latest[int(mid)] = beats[0]
            except (TypeError, ValueError):
                continue

    libgen: list[str] = []
    annas: list[str] = []
    for group in page.get("publicGroupList") or []:
        gname = (group.get("name") or "").lower()
        for mon in group.get("monitorList") or []:
            if mon.get("type") == "group":
                continue
            url = mon.get("url") or ""
            if not url:
                continue
            mid = mon.get("id")
            try:
                mid_i = int(mid)
            except (TypeError, ValueError):
                mid_i = -1
            st = latest.get(mid_i) or {}
            # Uptime Kuma: 1 = UP
            if st.get("status") not in (1, "1", None):
                # If heartbeat missing, still include URL as a candidate
                # (pages.dev sometimes omits heartbeats).
                if st.get("status") is not None and st.get("status") != 1:
                    continue
            name = (mon.get("name") or "").lower()
            host = urlparse(url).netloc.lower()
            if "anna" in gname or "anna" in name or "annas-archive" in host:
                annas.append(url)
            elif "libgen" in gname or "libgen" in name or host.startswith("libgen."):
                libgen.append(url)
    return _dedupe_preserve(libgen), _dedupe_preserve(annas)


def fetch_scihub_mirrors() -> tuple[list[str], str]:
    try:
        html = _http_get(SCI_HUB_META, timeout=12)
        urls = parse_scihub_pub_html(html)
        if urls:
            return urls, "sci-hub.pub"
    except Exception:
        pass
    return list(SCI_HUB_SEEDS), "seed"


def fetch_open_slum_mirrors() -> tuple[list[str], list[str], str]:
    last_err = ""
    for base in OPEN_SLUM_BASES:
        try:
            page = json.loads(_http_get(f"{base}/api/status-page/slum", timeout=15))
            try:
                hb = json.loads(
                    _http_get(f"{base}/api/status-page/heartbeat/slum", timeout=15)
                )
            except Exception:
                hb = {"heartbeatList": {}}
            libgen, annas = parse_open_slum_status(page, hb)
            if libgen or annas:
                return libgen, annas, base
        except Exception as exc:
            last_err = str(exc)
            continue
    _ = last_err
    return list(LIBGEN_SEEDS), list(ANNAS_SEEDS), "seed"


def resolve_mirrors(*, force: bool = False, probe: bool = False) -> MirrorList:
    """Return cached (or freshly resolved) mirror lists."""
    global _CACHE
    now = time.time()
    if (
        not force
        and _CACHE is not None
        and (now - _CACHE.fetched_at) < _CACHE_TTL_S
    ):
        return _CACHE

    scihub, sci_src = fetch_scihub_mirrors()
    libgen, annas, slum_src = fetch_open_slum_mirrors()

    # Always append seeds so a partial meta response still has failover depth.
    scihub = _dedupe_preserve(scihub + SCI_HUB_SEEDS)
    libgen = _dedupe_preserve(libgen + LIBGEN_SEEDS)
    annas = _dedupe_preserve(annas + ANNAS_SEEDS)

    if probe:
        scihub = [u for u in scihub if probe_mirror(u)]
        libgen = [u for u in libgen if probe_mirror(u)]
        annas = [u for u in annas if probe_mirror(u)]
        # If probing wiped the list (all blocked briefly), fall back to seeds.
        if not scihub:
            scihub = list(SCI_HUB_SEEDS)
        if not libgen:
            libgen = list(LIBGEN_SEEDS)
        if not annas:
            annas = list(ANNAS_SEEDS)

    result = MirrorList(
        scihub=scihub,
        libgen=libgen,
        annas=annas,
        source=f"scihub={sci_src};slum={slum_src}",
        fetched_at=now,
    )
    _CACHE = result
    return result


def probe_mirror(url: str, *, timeout: float = PROBE_TIMEOUT_S) -> bool:
    """Cheap reachability check. GET with short timeout; any HTTP response counts."""
    base = _normalize_base(url)
    if not base:
        return False
    try:
        req = urllib.request.Request(
            base + "/",
            headers={"User-Agent": BROWSER_UA},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            # 2xx/3xx/403/503 all mean the host is reachable; captchas later.
            return resp.status < 500
    except urllib.error.HTTPError as e:
        return e.code < 500
    except Exception:
        return False


def clear_cache() -> None:
    global _CACHE
    _CACHE = None
