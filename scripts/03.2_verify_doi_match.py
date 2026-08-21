"""Sanity-checks that every publication marked "ok" in download_state.json
actually IS the DOI it's filed under - either by finding the DOI in the extracted text, or by fuzzy-matching.
If neither the DOI nor the title match, the publication is likely misfiled and will be reset for redownload if RESET_MISMATCHES=1.
"""

import difflib
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("03.2_verify_doi_match")

EXTRACTED_CSV = Path("outputs") / "extracted_publications.csv"
PDF_DIR = Path("outputs") / "publications"
MD_DIR = Path("outputs") / "publications" / "md"
STATE_PATH = Path("outputs") / "download_state.json"
MISMATCH_REPORT = Path("outputs") / "doi_mismatch_report.csv"

RESET_MISMATCHES = os.environ.get("RESET_MISMATCHES", "").strip().lower() not in ("", "0", "false", "no")
TITLE_MATCH_RATIO = 0.6  # below this, and no DOI match either, counts as a mismatch
MD_HEAD_CHARS = 20_000  # title/DOI stamps are always near the front

_PDFTOTEXT = shutil.which("pdftotext")


def pdf_path_for(doi: str) -> Path:
    return PDF_DIR / f"{doi.replace('/', '_')}.pdf"


def md_path_for(doi: str) -> Path:
    return MD_DIR / f"{doi.replace('/', '_')}.md"


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except json.JSONDecodeError:
            return {}
    return {}


def extract_text(doi: str) -> str:
    md = md_path_for(doi)
    if md.exists():
        return md.read_text(encoding="utf-8", errors="ignore")[:MD_HEAD_CHARS]

    pdf = pdf_path_for(doi)
    if not pdf.exists() or not _PDFTOTEXT:
        return ""
    try:
        result = subprocess.run(
            [_PDFTOTEXT, "-l", "3", str(pdf), "-"],
            capture_output=True, timeout=30,
        )
        return result.stdout.decode("utf-8", errors="ignore")
    except Exception as exc:
        logger.debug("%s: pdftotext failed (%s)", doi, exc)
        return ""


_WS_RE = re.compile(r"\s+")


def normalize(s: str) -> str:
    return _WS_RE.sub(" ", s).strip().lower()


def doi_found_in_text(doi: str, text: str) -> bool:
    # Compare with all whitespace collapsed out entirely, since PDF text
    # extraction scatters incidental whitespace around DOI slashes/punctuation.
    flat_text = re.sub(r"\s+", "", text.lower())
    flat_doi = re.sub(r"\s+", "", doi.lower())
    return bool(flat_doi) and flat_doi in flat_text


def title_match(title: str, text: str) -> tuple[bool, float]:
    norm_title = normalize(title)
    norm_text = normalize(text)
    if not norm_title:
        return False, 0.0
    if norm_title in norm_text:
        return True, 1.0

    window = len(norm_title) + 20
    step = max(1, window // 2)
    best = 0.0
    for i in range(0, max(1, len(norm_text) - window), step):
        chunk = norm_text[i:i + window]
        ratio = difflib.SequenceMatcher(None, norm_title, chunk).ratio()
        best = max(best, ratio)
        if best >= 0.95:
            break
    return best >= TITLE_MATCH_RATIO, best


def reset_for_redownload(doi: str, state: dict, reason: str):
    pdf_path_for(doi).unlink(missing_ok=True)
    md_path_for(doi).unlink(missing_ok=True)
    prev = state.get(doi, {})
    state[doi] = {
        "status": "failed", "attempts": prev.get("attempts", 0),
        "note": f"reset by 03.2_verify_doi_match.py: {reason}",
    }
    logger.info("%s: deleted and reset for redownload (%s).", doi, reason)


def _load_write_failure_report():
    path = Path(__file__).parent / "03_download_and_convert.py"
    spec = importlib.util.spec_from_file_location("download_and_convert", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.write_failure_report


def main():
    if not EXTRACTED_CSV.exists():
        raise SystemExit(f"{EXTRACTED_CSV} not found - run 02_extract_nemo.py first.")
    if not _PDFTOTEXT:
        logger.warning(
            "pdftotext not found on PATH (poppler-utils) - DOIs without an already-converted .md will be "
            "skipped rather than checked. Install poppler-utils to cover those too."
        )

    df = pd.read_csv(EXTRACTED_CSV).fillna("")
    title_by_doi = {}
    for _, r in df.iterrows():
        doi = str(r["doi"]).strip().upper()
        title_by_doi[doi] = str(r.get("title_api") or r.get("title_docx") or "").strip()

    state = load_state()
    ok_dois = [doi for doi, entry in state.items() if entry.get("status") == "ok"]
    logger.info("Checking %d downloaded publication(s) against their expected DOI/title.", len(ok_dois))

    rows = []
    n_checked = n_skipped = n_mismatch = 0
    for doi in ok_dois:
        text = extract_text(doi)
        if not text.strip():
            n_skipped += 1
            continue
        n_checked += 1

        has_doi = doi_found_in_text(doi, text)
        title = title_by_doi.get(doi, "")
        has_title, ratio = title_match(title, text) if title else (False, 0.0)

        if has_doi or has_title:
            continue

        n_mismatch += 1
        rows.append({
            "doi": doi, "expected_title": title, "title_match_ratio": round(ratio, 3),
            "doi_found_in_text": has_doi, "pdf_path": str(pdf_path_for(doi)),
        })
        logger.warning(
            "%s: doesn't look like the right paper (DOI not found in text, title match ratio %.2f < %.2f).",
            doi, ratio, TITLE_MATCH_RATIO,
        )
        if RESET_MISMATCHES:
            reset_for_redownload(doi, state, reason=f"title ratio {ratio:.2f}, DOI not found in text")

    if rows:
        pd.DataFrame(rows).to_csv(MISMATCH_REPORT, index=False)
    elif MISMATCH_REPORT.exists():
        MISMATCH_REPORT.unlink()

    if RESET_MISMATCHES and n_mismatch:
        STATE_PATH.write_text(json.dumps(state, indent=2, ensure_ascii=False))
        _load_write_failure_report()(state)

    logger.info(
        "Done. %d checked, %d skipped (no text available), %d likely mismatch(es)%s.",
        n_checked, n_skipped, n_mismatch,
        f" -> {MISMATCH_REPORT}" if rows else "",
    )
    if n_mismatch and not RESET_MISMATCHES:
        logger.info("Re-run with RESET_MISMATCHES=1 to delete these and queue them for redownload.")


if __name__ == "__main__":
    main()
