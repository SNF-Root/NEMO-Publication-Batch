"""Last-resort fallback for DOIs 03_download_and_convert.py couldn't fetch
automatically (outputs/failed_downloads.csv), typically publishers behind
an interactive Cloudflare/bot challenge that no scripted client can solve.

Institutional login through Stanford University is preferred here.

By default each DOI's page is driven over the Chrome DevTools Protocol, 
the tab is focused, the script searches the page for links matching
DOWNLOAD_ASSIST_AUTOCLICK_MATCH (default "sifile" for ACS, matching these
publisher pages' numbered supplementary-file links) and clicks whichever
one actually looks like a PDF. Any download that happens in that tab
afterward (autoclicked or manual) is captured directly to
outputs/publications/<doi>.pdf and recorded immediately - this matters
because once Playwright is attached to a tab it intercepts every download
on it, so an unclaimed one doesn't land in a normal Downloads folder at
all. Set DOWNLOAD_ASSIST_AUTOCLICK=0 to disable this and fall back to
plain OS-level browser opens + watching a downloads folder instead (also
the automatic fallback if playwright isn't installed).

Controls (type + Enter):
  <enter> or s  - skip the current DOI (stays in failed_downloads.csv)
  x             - permanently skip (e.g. auth-walled) - never retried again
  q             - stop after the current DOI
  o             - re-open the current DOI's tab (if you closed it or lost it)

Usage:
    python scripts/03.1_download_assist.py
    DOWNLOAD_MAX_WAIT=180 python scripts/03.1_download_assist.py
    DOWNLOAD_ASSIST_BROWSER=helium python scripts/03.1_download_assist.py
    DOWNLOAD_ASSIST_AUTOCLICK_MATCH=sifile python scripts/03.1_download_assist.py
    DOWNLOAD_ASSIST_AUTOCLICK=0 DOWNLOAD_WATCH_DIR=~/Downloads python scripts/03.1_download_assist.py

TODO:
- Probably add more dynamic support for other journals that have defualt hrefs?
"""

import importlib.util
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path
from urllib.parse import urljoin

import pandas as pd
from dotenv import load_dotenv

from lib.download_doi import NON_PDF_EXT_RE, PDF_EXT_RE, domain_of, looks_like_pdf

try:
    from playwright.sync_api import sync_playwright
    _PLAYWRIGHT_IMPORT_ERROR = None
except ImportError as _exc: 
    sync_playwright = None
    _PLAYWRIGHT_IMPORT_ERROR = _exc

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("03.1_download_assist")

WATCH_DIR = Path(os.environ.get("DOWNLOAD_WATCH_DIR", str(Path.home() / "Downloads"))).expanduser()
DOWNLOAD_MAX_WAIT = float(os.environ.get("DOWNLOAD_MAX_WAIT", "150"))
POLL_INTERVAL = 0.25
STABLE_CHECKS = 2  # consecutive unchanged-size polls before a file counts as "done downloading"

DOI_CACHE = Path("outputs") / "doi_resolve_cache.json"
FAILED_REPORT = Path("outputs") / "failed_downloads.csv"

BROWSER_CMD = (os.environ.get("DOWNLOAD_ASSIST_BROWSER") or os.environ.get("BROWSER") or "").strip()

AUTOCLICK_ENABLED = os.environ.get("DOWNLOAD_ASSIST_AUTOCLICK", "true").strip().lower() not in ("0", "false", "no")
AUTOCLICK_MATCH = os.environ.get("DOWNLOAD_ASSIST_AUTOCLICK_MATCH", "sifile").strip()
AUTOCLICK_TIMEOUT_MS = float(os.environ.get("DOWNLOAD_ASSIST_AUTOCLICK_TIMEOUT", "3")) * 1000
CDP_PORT = int(os.environ.get("DOWNLOAD_ASSIST_CDP_PORT", "9333"))
CDP_PROFILE_DIR = Path(os.environ.get(
    "DOWNLOAD_ASSIST_PROFILE_DIR", str(Path.home() / ".cache" / "nemo-download-assist" / "browser-profile")
)).expanduser()


def get_browser():
    """Returns a webbrowser controller: the configured BROWSER_CMD if set,
    otherwise the OS default. Fallback path when CDP automation isn't
    available or fails to start."""
    if not BROWSER_CMD:
        return webbrowser
    cmd = BROWSER_CMD if "%s" in BROWSER_CMD else BROWSER_CMD + " %s"
    try:
        return webbrowser.get(cmd)
    except webbrowser.Error as exc:
        raise SystemExit(f"Couldn't launch browser from DOWNLOAD_ASSIST_BROWSER={BROWSER_CMD!r}: {exc}")


class CdpDriver:
    def __init__(self, browser_cmd: str, port: int, profile_dir: Path):
        self.browser_cmd = browser_cmd
        self.port = port
        self.profile_dir = profile_dir
        self.on_captured = None  # set by caller: Callable[[str, Path, bool], None] (doi, dest, saved_ok)
        self._proc = None
        self._pw = None
        self._browser = None
        self._page = None

    def _debug_port_ready(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"http://localhost:{self.port}/json/version", timeout=1)
                return True
            except Exception:
                time.sleep(0.3)
        return False

    def start(self):
        if self._debug_port_ready(timeout=0.5):
            logger.info("Reusing already-running browser on CDP port %d.", self.port)
        else:
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            exe = self.browser_cmd.split()[0] if self.browser_cmd else "helium"
            logger.info("Launching %s with a dedicated debug profile at %s ...", exe, self.profile_dir)
            self._proc = subprocess.Popen(
                [exe, f"--remote-debugging-port={self.port}", f"--user-data-dir={self.profile_dir}",
                 "--no-first-run", "--no-default-browser-check"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            if not self._debug_port_ready(timeout=20):
                raise RuntimeError(f"{exe} didn't open its CDP debug port ({self.port}) within 20s")

        self._pw = sync_playwright().start()
        self._browser = self._pw.chromium.connect_over_cdp(f"http://localhost:{self.port}")
        context = self._browser.contexts[0] if self._browser.contexts else self._browser.new_context()
        # A fresh page, not context.pages[0], no leftover pages
        stale_pages = list(context.pages)
        self._page = context.new_page()
        for p in stale_pages:
            try:
                p.close()
            except Exception:
                pass

    def navigate_and_find(self, url: str, match: str, timeout_ms: float):
        try:
            self._page.bring_to_front()
            self._page.goto(url, wait_until="commit", timeout=10000)
        except Exception as exc:
            logger.warning("Navigation to %s didn't fully settle (%s) - continuing, page may still be usable.", url, exc)

        if not match:
            return None
        safe_match = match.replace("'", "\\'")
        group = self._page.locator(f"a[href*='{safe_match}' i]")
        try:
            group.first.wait_for(state="attached", timeout=timeout_ms)
            candidates = group.all()
        except Exception:
            candidates = []

        picked = self._pick_pdf_candidate(candidates)
        if picked is not None:
            return picked

        try:
            candidate = self._page.get_by_text(match, exact=False).first
            candidate.wait_for(state="visible", timeout=min(timeout_ms, 1500))
            return candidate
        except Exception:
            return None

    def _pick_pdf_candidate(self, candidates: list):
        if not candidates:
            return None
        strong_pdf, ambiguous = [], []
        for loc in candidates:
            try:
                href = loc.get_attribute("href") or ""
            except Exception:
                href = ""
            if PDF_EXT_RE.search(href):
                strong_pdf.append(loc)
            elif NON_PDF_EXT_RE.search(href):
                continue
            else:
                ambiguous.append((loc, href))

        if strong_pdf:
            return strong_pdf[0]

        for loc, href in ambiguous:
            if self._looks_like_pdf_via_request(href):
                return loc
        return None

    def _looks_like_pdf_via_request(self, href: str) -> bool:
        if not href:
            return False
        try:
            resolved = urljoin(self._page.url, href)
        except Exception:
            return False
        for attempt in (
            lambda: self._page.request.head(resolved, timeout=5000),
            lambda: self._page.request.get(resolved, timeout=5000, headers={"Range": "bytes=0-0"}),
        ):
            try:
                resp = attempt()
            except Exception as exc:
                logger.debug("PDF-type check request failed for %s (%s)", resolved, exc)
                continue
            ctype = (resp.headers.get("content-type") or "").lower()
            cdisp = resp.headers.get("content-disposition") or ""
            if "pdf" in ctype or PDF_EXT_RE.search(cdisp):
                return True
            if ctype:
                return False
        return False

    def _adopt_newest_page(self):
        try:
            pages = self._page.context.pages
        except Exception:
            return
        if pages and pages[-1] != self._page:
            newest = pages[-1]
            try:
                newest.bring_to_front()
            except Exception:
                pass
            logger.info("A new tab opened - now watching it instead of the original one.")
            self._page = newest

    def wait_chunk(self, doi: str, dest: Path, chunk_s: float, locator=None) -> bool:
        self._adopt_newest_page()
        try:
            with self._page.expect_download(timeout=chunk_s * 1000) as dl_info:
                if locator is not None:
                    try:
                        locator.click()
                    except Exception as exc:
                        logger.warning("%s: click() failed inside the armed window (%s)", doi, exc)
        except Exception:
            return False

        download = dl_info.value
        try:
            download.save_as(dest)
            saved_ok = True
        except Exception as exc:
            logger.warning("%s: failed to save captured download (%s)", doi, exc)
            saved_ok = False
        if self.on_captured:
            try:
                self.on_captured(doi, dest, saved_ok)
            except Exception:
                logger.exception("%s: on_captured callback failed", doi)
        return True

    def stop(self):
        # Deliberately doesn't kill self._proc, as the dedicated profile is
        # meant to keep running between invocations, so just detach playwright.
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:
                pass


def get_driver() -> "CdpDriver | None":
    if not AUTOCLICK_ENABLED:
        return None
    if sync_playwright is None:
        logger.warning(
            "playwright isn't installed (%s) - falling back to plain browser opens, no autoclick. Please install the requirements with `pip install -r requirements.txt` to enable automatic link clicking.",
            _PLAYWRIGHT_IMPORT_ERROR,
        )
        return None
    driver = CdpDriver(BROWSER_CMD or "helium", CDP_PORT, CDP_PROFILE_DIR)
    try:
        driver.start()
        return driver
    except Exception as exc:
        logger.warning("Couldn't start CDP-driven browser (%s) - falling back to plain browser opens, no autoclick.", exc)
        return None


def _load_module(name: str, filename: str):
    path = Path(__file__).parent / filename
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_doi_cache() -> dict:
    if DOI_CACHE.exists():
        try:
            return json.loads(DOI_CACHE.read_text())
        except json.JSONDecodeError:
            return {}
    return {}


def group_by_domain(dois: list[str], resolve_cache: dict) -> list[str]:
    by_domain: dict[str, list[str]] = {}
    for doi in dois:
        resolved = resolve_cache.get(doi, {})
        url = resolved.get("url") or resolved.get("resource") or ""
        d = domain_of(url) if url else "(unresolved)"
        by_domain.setdefault(d, []).append(doi)
    ordered = []
    for d in sorted(by_domain, key=lambda d: -len(by_domain[d])):
        ordered.extend(by_domain[d])
    return ordered


def open_browser(browser, url: str) -> None:
    threading.Thread(target=browser.open, args=(url,), daemon=True).start()


def landing_url_for(doi: str) -> str:
    return f"https://doi.org/{doi}"


class InputListener:
    def __init__(self):
        self._q: "queue.Queue[str]" = queue.Queue()
        t = threading.Thread(target=self._run, daemon=True)
        t.start()

    def _run(self):
        for line in sys.stdin:
            self._q.put(line.strip().lower())

    def get_nowait(self):
        try:
            return self._q.get_nowait()
        except queue.Empty:
            return None


def snapshot(watch_dir: Path) -> set:
    if not watch_dir.exists():
        return set()
    return {p.name for p in watch_dir.glob("*.pdf") if p.is_file()}


def wait_for_pdf(watch_dir: Path, before: set, deadline: float, listener: InputListener) -> tuple:
    seen_sizes: dict = {}
    stable_count: dict = {}
    while time.monotonic() < deadline:
        cmd = listener.get_nowait()
        if cmd == "":  # bare Enter - treat like 's' (skip)
            cmd = "s"
        if cmd in ("s", "q", "o", "x"):
            return None, cmd

        if watch_dir.exists():
            for p in watch_dir.glob("*.pdf"):
                if not p.is_file() or p.name in before:
                    continue
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                if size == seen_sizes.get(p.name) and size > 0:
                    stable_count[p.name] = stable_count.get(p.name, 0) + 1
                    if stable_count[p.name] >= STABLE_CHECKS:
                        return p, None
                else:
                    stable_count[p.name] = 0
                seen_sizes[p.name] = size

        time.sleep(POLL_INTERVAL)
    return None, None


CDP_CHUNK_SECONDS = 1.0  # how long each driver.wait_chunk() arms for - short enough to stay responsive to s/q/o/x


def wait_for_capture(driver: "CdpDriver", doi: str, dest: Path, locator, deadline: float, listener: InputListener) -> tuple[bool, "str | None"]:
    first = True
    while time.monotonic() < deadline:
        cmd = listener.get_nowait()
        if cmd == "":  # bare Enter - treat like 's' (skip)
            cmd = "s"
        if cmd in ("s", "q", "o", "x"):
            return False, cmd
        chunk = min(CDP_CHUNK_SECONDS, max(0.05, deadline - time.monotonic()))
        if driver.wait_chunk(doi, dest, chunk, locator if first else None):
            return True, None
        first = False
    return False, None


def main():
    if not WATCH_DIR.exists():
        raise SystemExit(f"Watch directory {WATCH_DIR} doesn't exist. Set DOWNLOAD_WATCH_DIR to your browser's download folder.")

    dl = _load_module("download_and_convert", "03_download_and_convert.py")

    if not FAILED_REPORT.exists():
        logger.info("No %s - nothing to do.", FAILED_REPORT)
        return

    failed_df = pd.read_csv(FAILED_REPORT).fillna("")
    dois = [str(d).strip().upper() for d in failed_df["doi"] if str(d).strip()]
    if not dois:
        logger.info("failed_downloads.csv is empty - nothing to do.")
        return

    resolve_cache = load_doi_cache()
    ordered = group_by_domain(dois, resolve_cache)

    state = dl.load_state()
    listener = InputListener()
    driver = get_driver()
    browser = None if driver else get_browser()

    state_lock = threading.Lock()
    counts = {"rescued": 0}

    def record_capture(doi: str, dest: Path, saved_ok: bool) -> None:
        with state_lock:
            if not saved_ok or not dest.exists():
                logger.warning("%s: download couldn't be saved, leaving as failed.", doi)
                return
            content = dest.read_bytes()
            if not looks_like_pdf(content):
                logger.warning("%s doesn't look like a real PDF (bad magic bytes), leaving as failed.", doi)
                dest.unlink(missing_ok=True)
                return
            state[doi] = {"status": "ok", "strategy": "manual", "path": str(dest)}
            dl.STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False))
            dl.write_failure_report(state)
            counts["rescued"] += 1
            logger.info("Captured %s -> %s", doi, dest)

    def permaskip(doi: str, reason: str = "auth-walled / permanently skipped by user") -> None:
        with state_lock:
            prev = state.get(doi, {})
            state[doi] = {"status": "failed", "attempts": prev.get("attempts", 0), "permanent": True, "note": reason}
            dl.STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False))
            dl.write_failure_report(state)
        logger.info("%s: permanently skipped (%s) - won't be retried again.", doi, reason)

    if driver:
        driver.on_captured = record_capture

    def prepare(url: str) -> "object | None":
        if driver:
            locator = driver.navigate_and_find(url, AUTOCLICK_MATCH, AUTOCLICK_TIMEOUT_MS)
            if locator is not None:
                logger.info("Found the '%s' link - clicking it and watching for its download.", AUTOCLICK_MATCH)
            else:
                logger.info(
                    "No '%s' link found automatically - go ahead and click it yourself; any download in "
                    "this window is still captured automatically, wherever it actually comes from.",
                    AUTOCLICK_MATCH,
                )
            return locator
        else:
            open_browser(browser, url)
            return None

    logger.info(
        "%d DOIs to attempt manually. Up to %.0fs each. Browser: %s%s. "
        "Hit enter (or type 's') to skip, 'x' to permanently skip (e.g. auth-walled), "
        "'q' to quit, 'o' to reopen the current tab, or just wait.",
        len(ordered), DOWNLOAD_MAX_WAIT, BROWSER_CMD or "(OS default)",
        f", autoclicking '{AUTOCLICK_MATCH}' links via CDP" if driver else f" (watching {WATCH_DIR} for new PDFs)",
    )

    quit_requested = False
    try:
        for i, doi in enumerate(ordered, 1):
            url = landing_url_for(doi)
            dest = dl.pdf_path_for(doi)
            logger.info("[%d/%d] Opening %s -> %s", i, len(ordered), doi, url)
            locator = prepare(url)

            deadline = time.monotonic() + DOWNLOAD_MAX_WAIT
            captured = False
            found = None
            if driver:
                captured, cmd = wait_for_capture(driver, doi, dest, locator, deadline, listener)
                while cmd == "o":
                    locator = prepare(url)
                    captured, cmd = wait_for_capture(driver, doi, dest, locator, time.monotonic() + DOWNLOAD_MAX_WAIT, listener)
            else:
                before = snapshot(WATCH_DIR)
                found, cmd = wait_for_pdf(WATCH_DIR, before, deadline, listener)
                while cmd == "o":
                    prepare(url)
                    found, cmd = wait_for_pdf(WATCH_DIR, before, time.monotonic() + DOWNLOAD_MAX_WAIT, listener)

            if captured:
                pass  # record_capture already ran, via the on_captured callback
            elif cmd == "x":
                permaskip(doi)
            elif cmd == "q":
                logger.info("Quitting after this DOI.")
                quit_requested = True
            elif cmd == "s":
                logger.info("Skipped %s.", doi)
            elif found is not None:
                dest.write_bytes(found.read_bytes())
                found.unlink()
                record_capture(doi, dest, True)
            else:
                logger.info("Timed out waiting for %s, left as failed.", doi)

            if quit_requested:
                break
    finally:
        if driver:
            driver.stop()

    logger.info(
        "Done. %d rescued this session, %d still failed. Rerun 03_download_and_convert.py "
        "(add INFER=1 if you want inference chained on) to convert/infer the rescued PDFs.",
        counts["rescued"], sum(1 for v in state.values() if v.get("status") == "failed" and not v.get("permanent")),
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        logger.info("Interrupted - state/failed_downloads.csv are already up to date as of the last capture.")
