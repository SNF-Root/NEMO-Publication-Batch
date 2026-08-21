"""Cleans up outputs/tool_inferences.csv before it feeds 06_build_queue.py,
dropping AI tool matches that are too unreliable to upload:

  1. Low confidence: any inferred match below MIN_CONFIDENCE is dropped
     outright (existing/NEMO-confirmed tools are never touched here).
  2. Synonymous-duplicate matches: when 3+ of a publication's matched tools
     fall in the same instrument family (e.g. multiple AFMs, multiple wet
     bench stations) - a real paper essentially never uses that many
     interchangeable instruments for the same step - only the single
     highest-confidence tool in that family is kept.
  3. Still-inordinate tool counts: if, after (1) and (2), a publication
     still has more than MAX_TOOLS_PER_PUB distinct tools, every AI-inferred
     tool for it is dropped (existing NEMO associations are kept) rather
     than guessing which ones to trust.

Publications touched by (2) or (3) are written to
outputs/tool_inferences_excluded.csv for manual review. Rewrites
outputs/tool_inferences_by_publication.csv in place; re-run
06_build_queue.py afterward to rebuild the upload queue from it.

Usage:
    python scripts/05_filter_inferences.py
"""

import logging
import re
from pathlib import Path

import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("05_filter_inferences")

INPUT_CSV = Path("outputs") / "tool_inferences.csv"
OUTPUT_SUMMARY_CSV = Path("outputs") / "tool_inferences_by_publication.csv"
EXCLUDED_CSV = Path("outputs") / "tool_inferences_excluded.csv"

MIN_CONFIDENCE = 0.6
MAX_TOOLS_PER_PUB = 5
MIN_FAMILY_SIZE_FOR_DUPLICATE = 3  # 3+ tools in the same instrument family = treat as duplicates

FAMILY_PATTERNS = {
    "afm_spm": re.compile(r"\bafm\b|\bspm\b", re.I),
    "sem": re.compile(r"\bsem\b", re.I),
    "tem": re.compile(r"\btem\b", re.I),
    "xrd": re.compile(r"\bxrd\b", re.I),
    "xps": re.compile(r"\bxps\b", re.I),
    "saxs": re.compile(r"\bsaxs\b", re.I),
    "fib": re.compile(r"\bfib\b", re.I),
    "evaporator": re.compile(r"evap", re.I),
    "wet_bench": re.compile(r"\bwb[a-z]*[-_]|wet bench", re.I),
    "pecvd_cvd": re.compile(r"pecvd|hdpcvd|\bcvd\b", re.I),
    "rie_etch": re.compile(r"\brie\b|etch", re.I),
    "ald": re.compile(r"\bald\b", re.I),
    "sputter": re.compile(r"sputter", re.I),
    "furnace_anneal": re.compile(r"furnace|anneal", re.I),
    "lithography": re.compile(r"lithograph|\bmla\b|heidelberg|stepper", re.I),
}


def families_for(tool_name: str) -> set[str]:
    return {fam for fam, pat in FAMILY_PATTERNS.items() if pat.search(tool_name)}


def dedupe_synonymous_families(rows: list[dict]) -> tuple[list[dict], list[dict]]:
    by_family: dict[str, list[dict]] = {}
    for r in rows:
        for fam in families_for(r["tool_name"]):
            by_family.setdefault(fam, []).append(r)

    to_drop_ids = set()
    for fam, members in by_family.items():
        unique_by_tool = {m["tool_name"]: m for m in members}
        if len(unique_by_tool) < MIN_FAMILY_SIZE_FOR_DUPLICATE:
            continue
        best = max(unique_by_tool.values(), key=lambda m: (m["confidence"], m["tool_name"]))
        for m in unique_by_tool.values():
            if m["tool_name"] != best["tool_name"]:
                to_drop_ids.add(id(m))

    kept = [r for r in rows if id(r) not in to_drop_ids]
    dropped = [r for r in rows if id(r) in to_drop_ids]
    return kept, dropped


def main():
    df = pd.read_csv(INPUT_CSV).fillna("")
    df["confidence"] = pd.to_numeric(df["confidence"], errors="coerce")

    inferred_ok = df[(df["source"] == "inferred") & (df["status"] == "ok")]
    other_rows = df[~((df["source"] == "inferred") & (df["status"] == "ok"))]

    low_conf_mask = inferred_ok["confidence"] < MIN_CONFIDENCE
    n_low_conf = int(low_conf_mask.sum())
    survivors = inferred_ok[~low_conf_mask]

    existing_rows = df[df["source"] == "existing"]

    final_inferred: list[dict] = []
    excluded_report: list[dict] = []
    n_family_dupe = 0
    n_too_many_dropped_pubs = 0

    for doi, group in survivors.groupby("doi"):
        rows = group.to_dict("records")
        kept, family_dropped = dedupe_synonymous_families(rows)
        for r in family_dropped:
            excluded_report.append({
                "doi": doi, "tool_name": r["tool_name"], "tool_id": r["tool_id"],
                "confidence": r["confidence"], "reason": "synonymous_duplicate_family",
            })
        n_family_dupe += len(family_dropped)

        # One key per tool
        existing_ids_for_doi = set(existing_rows[existing_rows["doi"] == doi]["tool_id"].astype(str)) - {""}
        kept_keys = {str(r["tool_id"]) if r["tool_id"] else f"name:{r['tool_name']}" for r in kept}
        total_distinct = len(kept_keys | existing_ids_for_doi)

        if total_distinct > MAX_TOOLS_PER_PUB:
            n_too_many_dropped_pubs += 1
            for r in kept:
                excluded_report.append({
                    "doi": doi, "tool_name": r["tool_name"], "tool_id": r["tool_id"],
                    "confidence": r["confidence"], "reason": f"too_many_tools ({total_distinct} > {MAX_TOOLS_PER_PUB})",
                })
            continue

        final_inferred.extend(kept)

    n_low_conf_rows = [
        {"doi": r["doi"], "tool_name": r["tool_name"], "tool_id": r["tool_id"],
         "confidence": r["confidence"], "reason": "low_confidence"}
        for r in inferred_ok[low_conf_mask].to_dict("records")
    ]
    excluded_report = n_low_conf_rows + excluded_report

    cleaned_df = pd.concat([pd.DataFrame(final_inferred), other_rows], ignore_index=True) if final_inferred \
        else other_rows.copy()

    if excluded_report:
        pd.DataFrame(excluded_report).to_csv(EXCLUDED_CSV, index=False)

    logger.info(
        "Dropped %d low-confidence rows (<%.1f), %d synonymous-duplicate rows, "
        "and all AI tools for %d publication(s) with >%d distinct tools remaining.",
        n_low_conf, MIN_CONFIDENCE, n_family_dupe, n_too_many_dropped_pubs, MAX_TOOLS_PER_PUB,
    )
    if excluded_report:
        logger.info("Details -> %s", EXCLUDED_CSV)

    write_summary(cleaned_df.to_dict("records"))


def write_summary(rows: list[dict]):
    df = pd.DataFrame(rows)
    if df.empty:
        return
    if "match_tier" not in df.columns:
        df["match_tier"] = ""
    df["match_tier"] = df["match_tier"].fillna("")

    matched = df[df["status"] == "ok"]
    summary_rows = []
    for doi, group in df.groupby("doi"):
        matched_group = matched[matched["doi"] == doi]
        seen_names, tool_names = set(), []
        seen_ids, tool_ids = set(), []
        review_flags = []
        for _, r in matched_group.iterrows():
            if r["tool_name"] and r["tool_name"] not in seen_names:
                seen_names.add(r["tool_name"])
                tool_names.append(r["tool_name"])
                if r["match_tier"] not in ("primary", "existing", ""):
                    review_flags.append(f"{r['tool_name']} ({r['match_tier']})")
            if r["tool_id"] and str(r["tool_id"]) not in seen_ids:
                seen_ids.add(str(r["tool_id"]))
                tool_ids.append(str(r["tool_id"]))

        summary_rows.append({
            "doi": doi,
            "paper_title": group.iloc[0].get("paper_title", ""),
            "tool_count": len(tool_names),
            "tools": "; ".join(tool_names),
            "tool_ids": ";".join(tool_ids),
            "needs_review": "; ".join(review_flags),
            "status": "ok" if tool_names else group.iloc[0]["status"],
        })

    summary_df = pd.DataFrame(summary_rows).sort_values("tool_count", ascending=False)
    summary_df.to_csv(OUTPUT_SUMMARY_CSV, index=False)
    logger.info("Wrote %d publications -> %s", len(summary_df), OUTPUT_SUMMARY_CSV)


if __name__ == "__main__":
    main()
