"""Downloads each publication's PDF, converts it to Markdown, and
(optionally) runs AI tool inference - each stage starts on a DOI as soon as
the previous stage finishes with it, not as separate batch passes. Three
worker pools chained by queues:

Each DOI is tried via Unpaywall, then a direct fetch of the publisher URL,
then a scan of that page for the real PDF link if it turned out to be an
HTML landing page. See lib/download_doi.py for the full strategy chain.
Only DOIs no automated strategy can reach (typically an interactive
Cloudflare/bot challenge) end up in failed_downloads.csv for
03.1_download_assist.py.

State (download_state.json) and the failure report (failed_downloads.csv)
are rewritten after every download.

Two speed modes:
  - Default: polite/sequential-ish downloading, generous per-domain pacing.
  - FAST=1: aggressive concurrent downloading, short per-domain pacing,
    fewer retries. Tune with DOWNLOAD_WORKERS (defaults to 10 under FAST).

Usage:
    python scripts/03_download_and_convert.py
    FAST=1 python scripts/03_download_and_convert.py
    FAST=1 INFER=1 DOWNLOAD_WORKERS=16 python scripts/03_download_and_convert.py
"""

import importlib.util
import json
import logging
import os
import queue
import random
import sys
from collections import defaultdict
from concurrent.futures import Future, ProcessPoolExecutor, wait as wait_futures
from pathlib import Path
from threading import Lock, Thread

import pandas as pd
from lib.download_doi import DomainThrottle, SessionPool, domain_of, download_doi, looks_like_pdf
from lib.pdf_to_md import convert_pdf, is_valid_pdf

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("03_download_and_convert")

EXTRACTED_CSV = Path("outputs") / "extracted_publications.csv"
PDF_DIR = Path("outputs") / "publications"
MD_DIR = Path("outputs") / "publications" / "md"
STATE_PATH = Path("outputs") / "download_state.json"
UNPAYWALL_CACHE = Path("outputs") / "unpaywall_cache.json"
DOI_CACHE = Path("outputs") / "doi_resolve_cache.json"
FAILED_REPORT = Path("outputs") / "failed_downloads.csv"

FAST = os.environ.get("FAST", "").strip().lower() not in ("", "0", "false", "no")
DOWNLOAD_WORKERS = int(os.environ.get("DOWNLOAD_WORKERS", "10" if FAST else "1"))

# Deliberately not os.cpu_count() by default due to RAM overhead
CONVERT_WORKERS = int(os.environ.get("CONVERT_WORKERS", str(min(4, os.cpu_count() or 4))))

CHAIN_INFER = os.environ.get("INFER", "").strip().lower() not in ("", "0", "false", "no")


def _load_infer_module():
    """04_infer_tools.py has a digit-leading filename, not importable with a
    plain `import` statement - load it by path instead."""
    path = Path(__file__).parent / "04_infer_tools.py"
    spec = importlib.util.spec_from_file_location("infer_tools", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def pdf_path_for(doi: str) -> Path:
    return PDF_DIR / f"{doi.replace('/', '_')}.pdf"


def md_path_for(doi: str) -> Path:
    return MD_DIR / f"{doi.replace('/', '_')}.md"


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except json.JSONDecodeError:
            logger.warning("%s is corrupt, starting fresh", STATE_PATH)
    return {}


def write_failure_report(state: dict):
    # permanent=True (set by 03.1_download_assist.py's 'x' command) is
    # excluded here - it stays "failed" for bookkeeping but is never retried.
    lines = ["doi,attempts"]
    for doi, entry in state.items():
        if entry.get("status") == "failed" and not entry.get("permanent"):
            lines.append(f'{doi},{entry.get("attempts", 0)}')
    FAILED_REPORT.write_text("\n".join(lines) + "\n")


def build_interleaved_queue(dois: list[str], resolve_cache: dict) -> list[str]:
    """Round-robin across domains so consecutive requests never land on the
    same host back-to-back. Domain is only known after DOI resolution, so
    unresolved DOIs (first run) go in one bucket."""
    by_domain: dict[str, list[str]] = defaultdict(list)
    for doi in dois:
        url = resolve_cache.get(doi, {}).get("url", "")
        by_domain[domain_of(url) if url else ""].append(doi)

    domains = list(by_domain.keys())
    random.shuffle(domains)
    queue_ = []
    while any(by_domain[d] for d in domains):
        for d in domains:
            if by_domain[d]:
                queue_.append(by_domain[d].pop(0))
    return queue_


def make_throttle() -> DomainThrottle:
    if FAST:
        return DomainThrottle(
            min_interval=(0.3, 0.8),
            cooldown_after_failures=6,
            base_cooldown_seconds=15.0,
            max_cooldown_seconds=120.0,
        )
    return DomainThrottle()


def download_one(doi: str, entry: dict, pool: SessionPool, throttle: DomainThrottle) -> dict:
    dest = pdf_path_for(doi)
    max_retries_unpaywall, max_retries_direct = (1, 2) if FAST else (2, 3)
    ok, strategy = download_doi(
        doi, dest, pool, throttle, UNPAYWALL_CACHE, DOI_CACHE,
        max_retries_unpaywall=max_retries_unpaywall, max_retries_direct=max_retries_direct,
    )
    if ok:
        return {"status": "ok", "strategy": strategy, "path": str(dest)}
    logger.warning("All strategies failed for %s", doi)
    return {"status": "failed", "attempts": entry.get("attempts", 0) + 1}


def main():
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    MD_DIR.mkdir(parents=True, exist_ok=True)

    df = pd.read_csv(EXTRACTED_CSV).fillna("")
    dois = [str(d).strip().upper() for d in df["doi"].dropna().unique()]

    state = load_state()
    resolve_cache = json.loads(DOI_CACHE.read_text()) if DOI_CACHE.exists() else {}
    ordered = build_interleaved_queue(dois, resolve_cache)
    already_ok = sum(1 for d in dois if state.get(d, {}).get("status") == "ok")
    logger.info(
        "Loaded %d publications, %d already downloaded. %d download worker(s), %d convert process(es)%s.",
        len(ordered), already_ok, DOWNLOAD_WORKERS, CONVERT_WORKERS, " [FAST mode]" if FAST else "",
    )

    infer_mod = None
    tool_table_markdown = valid_tool_names = system_prompt = name_matcher = None
    name_to_id: dict[str, str] = {}
    id_to_name: dict[str, str] = {}
    meta_by_doi: dict[str, dict] = {}
    infer_rows: list[dict] = []
    already_inferred: set[str] = set()
    infer_lock = Lock()

    if CHAIN_INFER:
        infer_mod = _load_infer_module()
        if not infer_mod.AI_API_KEY:
            raise SystemExit("INFER=1 but AI_API_KEY isn't set.")
        system_prompt = infer_mod.PROMPT_PATH.read_text(encoding="utf-8")

        nemo_client = None
        try:
            nemo_env = infer_mod.load_env()
            nemo_client = infer_mod.NemoClient(nemo_env["api_root"], nemo_env["token"])
        except Exception as exc:
            logger.warning("NEMO API not configured/reachable (%s) - tool_id resolution will be skipped.", exc)
        api_tools = infer_mod.fetch_live_tools(nemo_client)
        tool_table_markdown, valid_tool_names, name_to_id, id_to_name, name_matcher = infer_mod.build_tool_index(
            infer_mod.TOOLS_CSV, api_tools
        )
        for _, r in df.iterrows():
            d = str(r["doi"]).strip().upper()
            meta_by_doi[d] = {
                "title": str(r.get("title_api") or r.get("title_docx") or ""),
                "existing_tool_ids": str(r.get("existing_tool_ids", "")),
            }

        # Resume: skip DOIs already inferred in a previous run
        cached_rows_by_doi, already_inferred = infer_mod.load_resumable_state(infer_mod.OUTPUT_CSV)
        for cached in cached_rows_by_doi.values():
            infer_rows.extend(infer_mod.refresh_tool_ids(cached, name_to_id))
        if already_inferred:
            logger.info("Resuming inference: %d publications already inferred, skipping those.", len(already_inferred))

        def save_infer():
            with infer_lock:
                pd.DataFrame(infer_rows).to_csv(infer_mod.OUTPUT_CSV, index=False)

    state_lock = Lock()

    def record_result(doi: str, result: dict):
        with state_lock:
            state[doi] = result
            STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False))
            write_failure_report(state)

    work_q: "queue.Queue[str | None]" = queue.Queue()
    convert_q: "queue.Queue[str | None]" = queue.Queue()
    infer_q: "queue.Queue[str | None]" = queue.Queue() if CHAIN_INFER else None
    counters = {"converted": 0, "invalid": 0, "inferred": 0}
    counters_lock = Lock()
    pending_conversions: list[Future] = []
    convert_pool = ProcessPoolExecutor(max_workers=CONVERT_WORKERS)

    def download_worker():
        pool = SessionPool()
        throttle = make_throttle()
        while True:
            doi = work_q.get()
            if doi is None:
                work_q.task_done()
                return
            logger.info("Downloading %s", doi)
            result = download_one(doi, state.get(doi, {}), pool, throttle)
            record_result(doi, result)
            if result["status"] == "ok":
                convert_q.put(doi)
            work_q.task_done()

    def on_convert_done(doi: str, future: Future):
        try:
            future.result()
        except Exception as exc:
            logger.error("Conversion failed for %s: %s", doi, exc)
            return
        with counters_lock:
            counters["converted"] += 1
        logger.info("Converted %s", doi)
        if CHAIN_INFER and doi not in already_inferred:
            infer_q.put(doi)

    def convert_dispatcher():
        while True:
            doi = convert_q.get()
            if doi is None:
                convert_q.task_done()
                return
            dest, md_dest = pdf_path_for(doi), md_path_for(doi)
            if md_dest.exists():
                if CHAIN_INFER and doi not in already_inferred:
                    infer_q.put(doi)
                convert_q.task_done()
                continue
            if not is_valid_pdf(dest):
                logger.warning("%s: not a valid PDF (bad download), skipping conversion.", doi)
                with counters_lock:
                    counters["invalid"] += 1
                convert_q.task_done()
                continue
            logger.info("Submitting %s for conversion", doi)
            future = convert_pool.submit(convert_pdf, dest, md_dest)
            pending_conversions.append(future)  # single-writer (this thread), safe without a lock
            future.add_done_callback(lambda f, doi=doi: on_convert_done(doi, f))
            convert_q.task_done()

    def infer_worker():
        while True:
            doi = infer_q.get()
            if doi is None:
                infer_q.task_done()
                return
            meta = meta_by_doi.get(doi, {"title": "", "existing_tool_ids": ""})
            logger.info("Inferring tools for %s", doi)
            try:
                new_rows = infer_mod.process_one(doi, meta, tool_table_markdown, system_prompt,
                                                  valid_tool_names, name_to_id, name_matcher)
            except Exception as exc:
                logger.error("Inference failed for %s: %s", doi, exc)
                new_rows = infer_mod.build_rows(doi, meta, None, valid_tool_names, name_to_id, name_matcher,
                                                 error=str(exc))
            new_rows.extend(infer_mod.existing_tool_rows(
                doi, meta.get("existing_tool_ids", ""), meta.get("title", ""), id_to_name
            ))
            with infer_lock:
                infer_rows.extend(new_rows)
            save_infer()
            counters["inferred"] += 1
            infer_q.task_done()

    download_threads = [Thread(target=download_worker, daemon=True) for _ in range(DOWNLOAD_WORKERS)]
    convert_thread = Thread(target=convert_dispatcher, daemon=True)
    infer_threads = []
    if CHAIN_INFER:
        infer_workers = int(os.environ.get("INFER_WORKERS", str(infer_mod.LLM_WORKERS)))
        infer_threads = [Thread(target=infer_worker, daemon=True) for _ in range(infer_workers)]

    for t in download_threads + [convert_thread] + infer_threads:
        t.start()

    n_permanent_skipped = 0
    for doi in ordered:
        entry = state.get(doi, {})
        dest = pdf_path_for(doi)
        if entry.get("status") == "ok" and dest.exists() and looks_like_pdf(dest.read_bytes()[:5]):
            convert_q.put(doi)  # already downloaded - still feed the convert/infer pipeline if not done
        elif entry.get("status") == "failed" and entry.get("permanent"):
            n_permanent_skipped += 1
        else:
            work_q.put(doi)
    if n_permanent_skipped:
        logger.info("Skipping %d DOI(s) marked permanently failed (won't retry).", n_permanent_skipped)

    try:
        work_q.join()
        for _ in download_threads:
            work_q.put(None)
        for t in download_threads:
            t.join()

        convert_q.join()  # all conversions *submitted*; doesn't mean they've finished executing
        convert_q.put(None)
        convert_thread.join()
        wait_futures(pending_conversions)  # block until every submitted conversion actually completes
        convert_pool.shutdown(wait=True)

        if CHAIN_INFER:
            infer_q.join()
            for _ in infer_threads:
                infer_q.put(None)
            for t in infer_threads:
                t.join()
    except KeyboardInterrupt:
        logger.info(
            "Interrupted - download_state.json/failed_downloads.csv/tool_inferences.csv are all "
            "already up to date on disk, safe to rerun to resume."
        )
        convert_pool.shutdown(wait=False, cancel_futures=True)
        return

    n_ok = sum(1 for v in state.values() if v.get("status") == "ok")
    n_failed = sum(1 for v in state.values() if v.get("status") == "failed")
    logger.info(
        "Done. %d downloaded, %d failed, %d converted this run, %d invalid PDFs skipped. See %s for failures.",
        n_ok, n_failed, counters["converted"], counters["invalid"], FAILED_REPORT,
    )

    if CHAIN_INFER:
        logger.info("Inferred tools for %d papers this run -> %s", counters["inferred"], infer_mod.OUTPUT_CSV)
        infer_mod.write_summary(infer_rows)


if __name__ == "__main__":
    main()
