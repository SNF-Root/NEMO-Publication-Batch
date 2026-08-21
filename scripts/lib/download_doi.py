"""Resolves a DOI to a landing URL, then downloads the PDF:
  1. Unpaywall   - resolves the DOI to a legally hosted open-access copy
     (arXiv, OSTI, PMC, institutional repos, publisher OA copy).
  2. Direct      - hit the publisher URL with a curl_cffi session
     impersonating Chrome's TLS/HTTP2 fingerprint, warmed up on the
     abstract/landing page first.
  3. Direct-scan - if the publisher URL turns out to be an HTML landing/
     article page rather than the PDF itself, parse that page for the
     real PDF download link (see find_pdf_link) and fetch that instead,
     through the same warmed-up session.

Publishers behind a hard Cloudflare challenge won't be reachable by any of
these; those DOIs are reported as failed for manual download.

Paced per domain (min interval + jitter + backoff + circuit breaker).
DomainThrottle and SessionPool are safe to share across threads, so a
caller can run several DOIs concurrently while still serializing requests
to any single domain. See 03_download_and_convert.py's FAST/DOWNLOAD_WORKERS
for a higher-throughput mode for quick runs.
"""

import json
import logging
import random
import re
import threading
import time
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from curl_cffi import requests as cf_requests

logger = logging.getLogger("download_doi")

# Shared with 03.1_download_assist.py's CdpDriver so both scripts treat
# file types the same way.
PDF_EXT_RE = re.compile(r"\.pdf(?:[?#]|$)", re.IGNORECASE)
NON_PDF_EXT_RE = re.compile(
    r"\.(mp4|avi|mov|wmv|mkv|cif|zip|tar|gz|7z|xlsx?|docx?|pptx?|csv|txt|rtf|"
    r"png|jpe?g|gif|bmp|tiff?|svg|mp3|wav|flac|m4a)(?:[?#]|$)",
    re.IGNORECASE,
)
# Deliberately broad - matches plenty of non-PDF links too (e.g. a
# supplementary dataset zip). Every match not already excluded by
# NON_PDF_EXT_RE gets a real HEAD/ranged-GET confirmation before being
# trusted (see _confirm_pdf_via_request).
PDF_LINK_KEYWORD_RE = re.compile(r"sifile|/pdf/|\bpdf\b|fulltext|article-pdf|getpdf", re.IGNORECASE)

UNPAYWALL_EMAIL = "publications-batch@stanford.edu"
UNPAYWALL_API = "https://api.unpaywall.org/v2/{doi}"
DOI_RESOLVE_API = "https://doi.org/{doi}"

# 418/403 are Cloudflare/publisher bot-detection; 429/503 are explicit
# throttling; 5xx is transient.
RETRYABLE_STATUS_CODES = {403, 418, 429, 500, 502, 503, 504}

BROWSER_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

PDF_HEADERS = {
    "Accept": "application/pdf,text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
}


def domain_of(url: str) -> str:
    return urlparse(url).netloc.lower()


def looks_like_pdf(content: bytes) -> bool:
    return content[:5] == b"%PDF-"


class DomainThrottle:
    def __init__(
        self,
        min_interval=(3.0, 7.0),
        cooldown_after_failures: int = 4,
        base_cooldown_seconds: float = 120.0,
        max_cooldown_seconds: float = 1800.0,
    ):
        self.min_interval = min_interval
        self.cooldown_after_failures = cooldown_after_failures
        self.base_cooldown_seconds = base_cooldown_seconds
        self.max_cooldown_seconds = max_cooldown_seconds
        self._last_request: dict[str, float] = {}
        self._consecutive_failures: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}
        self._domain_locks: dict[str, threading.Lock] = {}
        self._locks_lock = threading.Lock()

    def _lock_for(self, domain: str) -> threading.Lock:
        with self._locks_lock:
            if domain not in self._domain_locks:
                self._domain_locks[domain] = threading.Lock()
            return self._domain_locks[domain]

    def wait_if_needed(self, domain: str):
        # Held for the whole check-and-sleep so concurrent requests to the
        # same domain still serialize; different domains don't block each other.
        with self._lock_for(domain):
            now = time.monotonic()
            cooldown = self._cooldown_until.get(domain, 0.0)
            if cooldown > now:
                sleep_for = cooldown - now
                logger.info("Domain %s is cooling down, sleeping %.0fs", domain, sleep_for)
                time.sleep(sleep_for)
                now = time.monotonic()

            last = self._last_request.get(domain)
            min_gap = random.uniform(*self.min_interval)
            if last is not None:
                elapsed = now - last
                if elapsed < min_gap:
                    time.sleep(min_gap - elapsed)
            self._last_request[domain] = time.monotonic()

    def record_success(self, domain: str):
        with self._lock_for(domain):
            self._consecutive_failures[domain] = 0

    def record_failure(self, domain: str):
        with self._lock_for(domain):
            n = self._consecutive_failures.get(domain, 0) + 1
            self._consecutive_failures[domain] = n
            if n >= self.cooldown_after_failures:
                extra = n - self.cooldown_after_failures
                cooldown = min(self.base_cooldown_seconds * (2 ** extra), self.max_cooldown_seconds)
                self._cooldown_until[domain] = time.monotonic() + cooldown
                logger.warning("Domain %s failed %d times in a row, cooling down for %.0fs", domain, n, cooldown)

    def is_circuit_open(self, domain: str) -> bool:
        return self._cooldown_until.get(domain, 0.0) > time.monotonic() + 60


class SessionPool:
    """One persistent curl_cffi session per domain, so cookies and the
    TLS/HTTP2 fingerprint stay consistent across requests. Thread-safe."""

    def __init__(self):
        self._sessions: dict[str, cf_requests.Session] = {}
        self._lock = threading.Lock()

    def get(self, domain: str) -> cf_requests.Session:
        with self._lock:
            if domain not in self._sessions:
                self._sessions[domain] = cf_requests.Session(impersonate="chrome")
            return self._sessions[domain]


class FetchResult:
    def __init__(self, ok: bool, content: bytes = b"", status_code: Optional[int] = None,
                 final_url: str = "", error: str = "", landing_html: str = ""):
        self.ok = ok
        self.content = content
        self.status_code = status_code
        self.final_url = final_url
        self.error = error
        # Set when a non-PDF response looked like HTML, so the caller can
        # try find_pdf_link() on it (see download_doi()'s direct-scan fallback).
        self.landing_html = landing_html


def fetch_pdf(
    session: cf_requests.Session,
    url: str,
    throttle: DomainThrottle,
    referer: Optional[str] = None,
    max_retries: int = 3,
) -> FetchResult:
    """GET a URL expecting a PDF, with per-domain pacing, retry/backoff on
    retryable status codes, and a magic-byte check on the payload."""
    domain = domain_of(url)
    headers = dict(PDF_HEADERS)
    if referer:
        headers["Referer"] = referer

    last_status = None
    last_error = ""
    last_html = ""
    last_final_url = ""
    for attempt in range(1, max_retries + 1):
        throttle.wait_if_needed(domain)
        try:
            r = session.get(url, headers=headers, timeout=30, allow_redirects=True)
        except Exception as exc:
            last_error = str(exc)
            throttle.record_failure(domain)
            time.sleep(random.uniform(2, 5) * attempt)
            continue

        if r.status_code in (200, 202) and looks_like_pdf(r.content):
            throttle.record_success(domain)
            return FetchResult(True, r.content, r.status_code, str(r.url))

        last_status = r.status_code
        last_final_url = str(r.url)
        ctype = (r.headers.get("content-type") or "").lower()
        if "html" in ctype or r.content[:200].lstrip().startswith(b"<"):
            last_html = r.content.decode("utf-8", errors="ignore")

        if r.status_code in RETRYABLE_STATUS_CODES and attempt < max_retries:
            throttle.record_failure(domain)
            time.sleep(random.uniform(4, 9) * (2 ** (attempt - 1)))
            continue

        throttle.record_failure(domain)
        last_error = f"status {r.status_code}, not a PDF (or non-retryable)"
        break

    return FetchResult(
        False, status_code=last_status, error=last_error or "exhausted retries",
        landing_html=last_html, final_url=last_final_url,
    )


def _confirm_pdf_via_request(session: cf_requests.Session, url: str, throttle: DomainThrottle) -> bool:
    """Confirms an ambiguous candidate link actually serves a PDF, via a
    real HEAD then a ranged GET through the same session."""
    domain = domain_of(url)
    throttle.wait_if_needed(domain)
    try:
        r = session.head(url, timeout=10, allow_redirects=True)
        ctype = (r.headers.get("content-type") or "").lower()
        cdisp = r.headers.get("content-disposition") or ""
        if "pdf" in ctype or PDF_EXT_RE.search(cdisp):
            return True
        # A generic/placeholder type (octet-stream, or none at all) tells
        # us nothing - only a specific, recognizable non-PDF type is worth
        # trusting without checking actual bytes.
        if ctype and "html" not in ctype and "octet-stream" not in ctype:
            return False
    except Exception as exc:
        logger.debug("HEAD confirmation failed for %s (%s)", url, exc)

    throttle.wait_if_needed(domain)
    try:
        r = session.get(url, timeout=10, headers={"Range": "bytes=0-15"}, allow_redirects=True)
        if looks_like_pdf(r.content):
            return True
        ctype = (r.headers.get("content-type") or "").lower()
        cdisp = r.headers.get("content-disposition") or ""
        return "pdf" in ctype or bool(PDF_EXT_RE.search(cdisp))
    except Exception as exc:
        logger.debug("Ranged-GET confirmation failed for %s (%s)", url, exc)
        return False


def find_pdf_link(html: str, base_url: str, session: cf_requests.Session, throttle: DomainThrottle) -> Optional[str]:
    """Scans a landing/article HTML page for the actual PDF download link,
    checked in order of trust:
      1. <meta name="citation_pdf_url"> - trusted outright.
      2. <a href> ending in .pdf - trusted outright.
      3. <a href> that merely looks PDF/supplementary-file-ish
         (PDF_LINK_KEYWORD_RE) and isn't confidently something else
         (NON_PDF_EXT_RE) - confirmed via _confirm_pdf_via_request first.
    Returns an absolute URL, or None if nothing could be confirmed."""
    try:
        soup = BeautifulSoup(html, "html.parser")
    except Exception:
        return None

    strong: list[str] = []
    meta = soup.find("meta", attrs={"name": "citation_pdf_url"})
    if meta and meta.get("content"):
        strong.append(urljoin(base_url, meta["content"].strip()))

    ambiguous: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith("#") or href.lower().startswith("javascript:"):
            continue
        resolved = urljoin(base_url, href)
        if PDF_EXT_RE.search(href):
            strong.append(resolved)
        elif NON_PDF_EXT_RE.search(href):
            continue
        elif PDF_LINK_KEYWORD_RE.search(href) or PDF_LINK_KEYWORD_RE.search(a.get_text(" ", strip=True) or ""):
            ambiguous.append(resolved)

    for candidate in strong:
        if candidate != base_url:
            return candidate
    for candidate in ambiguous:
        if candidate != base_url and _confirm_pdf_via_request(session, candidate, throttle):
            return candidate
    return None


def warm_up(session: cf_requests.Session, abstract_url: str, throttle: DomainThrottle):
    """Visit the abstract/landing page first so the session picks up
    cookies and a plausible referer chain before requesting the PDF."""
    domain = domain_of(abstract_url)
    throttle.wait_if_needed(domain)
    try:
        session.get(abstract_url, headers=BROWSER_HEADERS, timeout=20)
    except Exception as exc:
        logger.debug("Warm-up request failed for %s: %s", abstract_url, exc)


_unpaywall_cache: dict[str, list[str]] = {}
_doi_resolve_cache: dict[str, dict] = {}
_cache_lock = threading.Lock()


def _load_cache(path: Path, target: dict):
    if path.exists():
        try:
            target.update(json.loads(path.read_text()))
        except (json.JSONDecodeError, OSError):
            pass


def _save_cache(path: Path, data: dict):
    with _cache_lock:
        path.write_text(json.dumps(data, indent=2))


def _get_with_retries(get_fn, max_retries: int = 3):
    """Calls get_fn() (a zero-arg callable doing one GET) up to max_retries
    times with backoff. Returns (response_or_None, definitive) - definitive
    is True only for a 200 or a clean 404. A transient failure (network
    error, 429/5xx, or anything else surviving every retry) comes back as
    definitive=False - callers should not cache that, or a single bad
    network moment permanently poisons a DOI as unresolvable."""
    for attempt in range(1, max_retries + 1):
        try:
            r = get_fn()
        except Exception:
            if attempt < max_retries:
                time.sleep(random.uniform(1, 3) * attempt)
                continue
            return None, False
        if r.status_code in (200, 202) or r.status_code == 404:
            return r, True
        if r.status_code in RETRYABLE_STATUS_CODES and attempt < max_retries:
            time.sleep(random.uniform(1, 3) * attempt)
            continue
        return r, False
    return None, False


def unpaywall_candidate_urls(doi: str, cache_path: Path, session: Optional[cf_requests.Session] = None) -> list[str]:
    """Candidate OA PDF URLs for a DOI, best first. Cached to disk, but only
    once resolution is definitive (see _get_with_retries)."""
    with _cache_lock:
        if not _unpaywall_cache:
            _load_cache(cache_path, _unpaywall_cache)
        if doi in _unpaywall_cache:
            return _unpaywall_cache[doi]

    client = session or cf_requests
    urls: list[str] = []
    r, definitive = _get_with_retries(
        lambda: client.get(UNPAYWALL_API.format(doi=doi), params={"email": UNPAYWALL_EMAIL}, timeout=15)
    )
    if r is not None and r.status_code in (200, 202):
        try:
            data = r.json()
            locations = []
            if data.get("best_oa_location"):
                locations.append(data["best_oa_location"])
            locations.extend(data.get("oa_locations", []) or [])
            seen = set()
            for loc in locations:
                for key in ("url_for_pdf", "url"):
                    u = loc.get(key)
                    if u and u not in seen:
                        seen.add(u)
                        urls.append(u)
        except Exception as exc:
            logger.debug("Unpaywall response for %s wasn't parseable (%s)", doi, exc)
            definitive = False

    if not definitive:
        logger.debug("Unpaywall lookup for %s inconclusive after retries - not caching, will retry next run.", doi)
        return urls

    with _cache_lock:
        _unpaywall_cache[doi] = urls
    _save_cache(cache_path, _unpaywall_cache)
    return urls


def resolve_doi(doi: str, cache_path: Path) -> dict:
    """Resolve a DOI to {url, resource, abstract} via doi.org content
    negotiation. Cached to disk, but only once definitive.

    'url' is Crossref's declared direct-file link (when a publisher bothers
    to register one) and 'resource' is the plain landing page - either is
    enough for download_doi() to work with. Some DOIs have neither in their
    Crossref metadata (a metadata-light deposit, not an invalid DOI); for
    those, a second plain request (following doi.org's own redirect) fills
    'resource' from wherever it actually lands."""
    with _cache_lock:
        if not _doi_resolve_cache:
            _load_cache(cache_path, _doi_resolve_cache)
        if doi in _doi_resolve_cache:
            return _doi_resolve_cache[doi]

    resolved = {"url": "", "resource": "", "abstract": ""}
    r, definitive = _get_with_retries(
        lambda: cf_requests.get(DOI_RESOLVE_API.format(doi=doi), headers={"Accept": "application/json"}, timeout=15, impersonate="chrome")
    )
    if r is not None and r.status_code in (200, 202):
        try:
            data = r.json()
            resolved["url"] = ((data.get("link") or [{}])[0]).get("URL", "")
            resolved["resource"] = ((data.get("resource") or {}).get("primary") or {}).get("URL", "")
            resolved["abstract"] = data.get("abstract", "")
        except Exception as exc:
            # Not fatal - some registration agencies answer 202 with an
            # empty body. Fall through to the plain-redirect fallback below.
            logger.debug("DOI resolution response for %s wasn't parseable (%s)", doi, exc)

    if not resolved["url"] and not resolved["resource"]:
        r2, definitive2 = _get_with_retries(
            lambda: cf_requests.get(f"https://doi.org/{doi}", headers=BROWSER_HEADERS, timeout=15, allow_redirects=True, impersonate="chrome")
        )
        if r2 is not None and r2.status_code in (200, 202):
            resolved["resource"] = str(r2.url)
        definitive = definitive and definitive2

    if not definitive:
        logger.debug("DOI resolution for %s inconclusive after retries - not caching, will retry next run.", doi)
        return resolved

    with _cache_lock:
        _doi_resolve_cache[doi] = resolved
    _save_cache(cache_path, _doi_resolve_cache)
    return resolved


def download_doi(doi: str, dest: Path, pool: SessionPool, throttle: DomainThrottle,
                  unpaywall_cache_path: Path, doi_cache_path: Path,
                  max_retries_unpaywall: int = 2, max_retries_direct: int = 3) -> tuple[bool, str]:
    """Try Unpaywall then a direct fetch. Returns (ok, strategy). Lower the
    max_retries_* args for a faster/more aggressive run."""
    resolved = resolve_doi(doi, doi_cache_path)
    abstract_url = resolved.get("resource") or ""

    for url in unpaywall_candidate_urls(doi, unpaywall_cache_path, session=pool.get("api.unpaywall.org")):
        session = pool.get(domain_of(url))
        result = fetch_pdf(session, url, throttle, referer=abstract_url, max_retries=max_retries_unpaywall)
        if result.ok:
            dest.write_bytes(result.content)
            logger.info("Unpaywall OA hit for %s -> %s", doi, url)
            return True, "unpaywall"

    # Crossref's direct-file link ("url") is optional metadata many
    # publishers never declare; fall back to the landing page
    # (resolved["resource"]) instead of giving up - fetch_pdf() will just
    # find HTML, and download_doi()'s direct-scan step below can still dig
    # the real PDF link out of it.
    url = resolved.get("url") or resolved.get("resource") or ""
    if not url:
        return False, ""

    domain = domain_of(url)
    if throttle.is_circuit_open(domain):
        logger.info("Skipping %s for now, %s is circuit-broken", doi, domain)
        return False, ""

    session = pool.get(domain)
    if abstract_url:
        warm_up(session, abstract_url, throttle)

    result = fetch_pdf(session, url, throttle, referer=abstract_url, max_retries=max_retries_direct)
    if result.ok:
        dest.write_bytes(result.content)
        logger.info("Direct download succeeded for %s", doi)
        return True, "direct"

    if result.landing_html:
        # The resolved URL wasn't the PDF itself - look for the real
        # "download PDF" link on it instead of giving up (see find_pdf_link).
        pdf_url = find_pdf_link(result.landing_html, result.final_url or url, session, throttle)
        if pdf_url:
            logger.info("%s: landing page wasn't a PDF - found a likely PDF link on it, trying that.", doi)
            result2 = fetch_pdf(session, pdf_url, throttle, referer=url, max_retries=max_retries_direct)
            if result2.ok:
                dest.write_bytes(result2.content)
                logger.info("Direct (via page-scan) download succeeded for %s", doi)
                return True, "direct-scan"
            logger.debug("%s: page-scanned PDF link also failed: %s", doi, result2.error)

    logger.debug("Direct download failed for %s: %s", doi, result.error)
    return False, ""
