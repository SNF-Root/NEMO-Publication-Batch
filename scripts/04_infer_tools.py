import difflib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Dict, List, Optional, Tuple

import pandas as pd
from pydantic import BaseModel, Field
from lib.ai_api import AI_API_KEY, call_llm
from lib.nemo_api import NemoClient, load_env
from lib.sanitize import strip_markup

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("04_infer_tools")

EXTRACTED_CSV = Path("outputs") / "extracted_publications.csv"
MD_DIR = Path("outputs") / "publications" / "md"
TOOLS_CSV = Path("data") / "nemo_tools.csv"

SNF_GUIDE_CSV = Path("data") / "snf_guide_full_names.csv" # optional, create manually by scraping
PROMPT_PATH = Path("assets") / "prompt.md"
TOOL_RESOLVE_PROMPT_PATH = Path("assets") / "tool_resolve_prompt.md"
OUTPUT_CSV = Path("outputs") / "tool_inferences.csv"
OUTPUT_SUMMARY_CSV = Path("outputs") / "tool_inferences_by_publication.csv"
RESOLVED_TOOLS_CSV = Path("outputs") / "nemo_tools_resolved.csv"
# Keyed by api_root so a dev-token outage never falls back to a prod tool
# list (or vice versa) - tool ids aren't portable across NEMO instances.
LIVE_TOOLS_CACHE = Path("outputs") / "live_tools_cache.json"

# Column names in data/nemo_tools.csv - adjust here if your export differs.
# The CSV has no ID column, so it's cross-referenced against the live NEMO
# /tools/ API (see fetch_live_tools/build_tool_index) to resolve a tool_id
# for every name we can match. Names with no live match stay ID-less and
# get flagged for a human to reconcile - see RESOLVED_TOOLS_CSV.
TOOL_NAME_COLUMN = "Tool name"
TOOL_DESC_COLUMN = "Description"  # matched by prefix below, actual header has extra text

MIN_CONFIDENCE_TO_KEEP = 0.3
LLM_WORKERS = 4


class ToolPrediction(BaseModel):
    tool_name: str = Field(description="Exact tool name, copied character-for-character from the Tool Table.")
    confidence: float = Field(ge=0.0, le=1.0, description="Calibrated confidence (0-1) that this tool was used.")
    evidence: str = Field(description="A short quote or close paraphrase (<=25 words) supporting this match.")


class PublicationToolExtraction(BaseModel):
    paper_title: str = Field(description="Best-guess title of the paper. Empty string if unclear.")
    tools_used: List[ToolPrediction] = Field(description="Every matched tool. Empty list if none.")
    no_match_reason: str = Field(description="If tools_used is empty, a one-sentence reason why.")


class ToolNameResolution(BaseModel):
    matched_tool_name: str = Field(
        description="The exact tool_name from the Tool Table this refers to, copied "
                    "character-for-character. Empty string if you're not confident it's any of them."
    )
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str = Field(description="One sentence.")


AI_RESOLVE_MIN_CONFIDENCE = 0.6
TOOL_NAME_RESOLVE_SYSTEM_PROMPT = TOOL_RESOLVE_PROMPT_PATH.read_text(encoding="utf-8")


def ai_resolve_tool_name(raw_name: str, evidence: str, tool_table_markdown: str,
                          valid_tool_names: set[str]) -> Optional[str]:
    """Last-resort rescue for a tool name none of ToolNameMatcher's
    deterministic tiers could place. A second, narrowly-scoped LLM call
    (not the original per-paper extraction), so it only runs for names that
    already failed every deterministic tier."""
    user_prompt = f"""## Tool Table
{tool_table_markdown}

## Unmatched name
"{raw_name}"

## Paper's evidence sentence
"{evidence}"

## Task
Which Tool Table entry (if any) does the unmatched name refer to?"""
    try:
        result = call_llm(TOOL_NAME_RESOLVE_SYSTEM_PROMPT, user_prompt, ToolNameResolution)
    except Exception as exc:
        logger.debug("AI tool-name resolution failed for '%s': %s", raw_name, exc)
        return None
    if result.matched_tool_name in valid_tool_names and result.confidence >= AI_RESOLVE_MIN_CONFIDENCE:
        return result.matched_tool_name
    return None


FACILITY_SUFFIX_RE = re.compile(r"[\s_-]*(?:_\d+)?[\s_-]*(?:snl|snc|fcr|loaner)\d*$", re.I)
# A closed whitelist rather than an open-ended '<anything>[:-]' pattern: an
# unbounded prefix would mangle names like 'SPM Horiba Raman-AFM', where the
# dash is part of the name, not a category label.
_CATEGORY_LABELS = ["TEM", "SEM", "AFM", "SPM", "XRD", "XCT", "FIB", "SAXS", "XPS",
                     "Admin", "Wet Bench", "3D Printer"]
CATEGORY_PREFIX_RE = re.compile(
    r"^(?:" + "|".join(re.escape(c) for c in _CATEGORY_LABELS) + r")\s*[:\-]\s+", re.I
)
TOKEN_STOP = {"snl", "snc", "fcr"}

FUZZY_NAME_CUTOFF = 0.72
FUZZY_NAME_MARGIN = 0.05
FUZZY_NAME_MIN_LEN = 8  # below this, short strings hit high difflib ratios by pure chance
FUZZY_DESC_CUTOFF = 0.55
FUZZY_DESC_MARGIN = 0.05
FUZZY_DESC_MIN_LEN = 20


def _normalize_tool_name(name: str) -> str:
    """Loose key for matching names that differ only in punctuation/spacing
    (e.g. 'AFM - Asylum Cypher ES' vs 'AFM: Asylum Cypher ES')."""
    name = re.sub(r"[:\-_/]+", " ", str(name).strip().lower())
    return re.sub(r"\s+", " ", name).strip()


def _strip_decorations(name: str) -> str:
    """Strips facility-location suffixes (_snl, _snc, ...) and a leading
    category label ('SEM:', 'TEM -', ...)."""
    n = FACILITY_SUFFIX_RE.sub("", name.strip())
    n = CATEGORY_PREFIX_RE.sub("", n)
    return n.strip()


def _token_key(name: str) -> str:
    """Order-independent key so 'SPM Bruker Icon AFM' and 'AFM: Bruker
    Icon' are recognized as the same tool."""
    tokens = [t for t in re.findall(r"[a-z0-9]+", name.lower()) if t not in TOKEN_STOP]
    return " ".join(sorted(tokens))


def _best_fuzzy_match(query: str, candidates: Dict[str, dict], cutoff: float, margin: float,
                       min_len: int = 0) -> Optional[dict]:
    """Best difflib match of `query` against candidate keys, only returned
    if it clears `cutoff` AND beats the runner-up by `margin`. `min_len`
    refuses to fuzzy-match short strings at all (a 4-character key can hit
    a high ratio against something unrelated purely by chance)."""
    if not query or len(query) < min_len or not candidates:
        return None
    scored = sorted(
        ((difflib.SequenceMatcher(None, query, key).ratio(), key) for key in candidates),
        reverse=True,
    )
    if not scored:
        return None
    best_score, best_key = scored[0]
    if best_score < cutoff:
        return None
    if len(scored) > 1 and (best_score - scored[1][0]) < margin:
        return None
    return candidates[best_key]


def _token_subset_match(query_tokens: set, api_by_tokenset: List[Tuple[frozenset, dict]]) -> Optional[dict]:
    """Matches when the query's tokens are wholly contained in (or contain)
    exactly one candidate's tokens. Only fires when unique - e.g.
    'KJL-evaporator' is a subset of both 'KJL-evaporator 1' AND
    'KJL-evaporator 2', so that one is deliberately left unresolved."""
    if not query_tokens:
        return None
    hits = [
        tool for cand_tokens, tool in api_by_tokenset
        if cand_tokens and (query_tokens <= cand_tokens or cand_tokens <= query_tokens)
    ]
    if len(hits) == 1:
        return hits[0]
    return None


GENERIC_TECHNIQUE_TOKENS = {c.lower() for c in _CATEGORY_LABELS} | {
    "cvd", "pecvd", "hdpcvd", "etch", "etcher", "rie", "ale", "printer",
    "microscope", "microscopy", "system", "tool", "instrument", "analyzer",
    "evaporator", "evap", "deposition", "deposit", "chamber", "stage", "station",
    "furnace", "bath", "cleaner", "tester", "scope", "reactor", "spectrometer",
    "spectroscopy",
}


def _unique_shared_token_match(query_tokens: set, token_owners: Dict[str, set]) -> Optional[str]:
    """Matches when the query shares a distinctive token (len >= 4, not a
    generic technique/category word) with exactly one table name - e.g.
    'Seki PECVD' shares the brand token 'seki' with 'seki-diamond' and
    nothing else does, even though 'pecvd' vs 'diamond' don't overlap."""
    owners: set = set()
    for tok in query_tokens:
        if len(tok) < 4 or tok in GENERIC_TECHNIQUE_TOKENS:
            continue
        owners |= token_owners.get(tok, set())
        if len(owners) > 1:
            return None
    if len(owners) == 1:
        return next(iter(owners))
    return None


class ToolNameMatcher:
    """Rescues an AI-returned tool_name that's a near-miss of a closed-list
    CSV name instead of dropping it. The model is told to copy names
    character-for-character, but table entries are often internal short
    codes rather than natural instrument names, so it drifts toward the
    more natural name/brand it just read about. Tiered from safest to
    loosest, same strategy as build_tool_index's CSV<->live-API matching,
    run in reverse (free-text guess -> canonical CSV name):
      1. exact, case-insensitive
      2. punctuation-insensitive
      3. facility-suffix/category-prefix stripped
      4. order-independent token match
      5. unique token-subset match
      6. unique shared distinctive token
      7. fuzzy name match (difflib, gated by cutoff + margin over runner-up)
    Deliberately not a second AI call here - it's free, instant,
    deterministic, and every rescue is logged with which tier fired. A name
    genuinely nowhere in our data falls through to ai_resolve_tool_name()
    instead, which can weigh usage evidence, not just the name, against
    candidate descriptions."""

    def __init__(self, table_rows: list[dict]):
        self._by_exact: Dict[str, str] = {}
        self._by_norm: Dict[str, str] = {}
        self._by_stripped: Dict[str, str] = {}
        self._by_token: Dict[str, str] = {}
        self._by_tokenset: List[Tuple[frozenset, str]] = []
        self._token_owners: Dict[str, set] = {}
        for row in table_rows:
            name = str(row[TOOL_NAME_COLUMN]).strip()
            if not name:
                continue
            self._by_exact.setdefault(name.lower(), name)
            self._by_norm.setdefault(_normalize_tool_name(name), name)
            stripped = _normalize_tool_name(_strip_decorations(name))
            self._by_stripped.setdefault(stripped, name)
            self._by_token.setdefault(_token_key(name), name)
            stripped_tokens = stripped.split()
            self._by_tokenset.append((frozenset(stripped_tokens), name))
            for tok in stripped_tokens:
                self._token_owners.setdefault(tok, set()).add(name)

    def match(self, raw_name: str) -> Tuple[Optional[str], str]:
        raw_name = str(raw_name or "").strip()
        if not raw_name:
            return None, "none"
        norm_key = _normalize_tool_name(raw_name)
        stripped_key = _normalize_tool_name(_strip_decorations(raw_name))
        token_key = _token_key(raw_name)

        if raw_name.lower() in self._by_exact:
            return self._by_exact[raw_name.lower()], "exact_ci"
        if norm_key in self._by_norm:
            return self._by_norm[norm_key], "normalized"
        if stripped_key in self._by_stripped:
            return self._by_stripped[stripped_key], "stripped"
        if token_key in self._by_token:
            return self._by_token[token_key], "token"

        subset = _token_subset_match(frozenset(stripped_key.split()), self._by_tokenset)
        if subset:
            return subset, "token_subset"

        shared = _unique_shared_token_match(set(stripped_key.split()), self._token_owners)
        if shared:
            return shared, "shared_token"

        fuzzy = _best_fuzzy_match(stripped_key, self._by_stripped, FUZZY_NAME_CUTOFF, FUZZY_NAME_MARGIN,
                                   min_len=FUZZY_NAME_MIN_LEN)
        if fuzzy:
            return fuzzy, "fuzzy_name"

        return None, "none"


def _load_tools_cache() -> Dict[str, dict]:
    if not LIVE_TOOLS_CACHE.exists():
        return {}
    try:
        return json.loads(LIVE_TOOLS_CACHE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def _save_tools_cache(api_root: str, tools: list) -> None:
    cache = _load_tools_cache()
    cache[api_root] = {"fetched_at": datetime.now(timezone.utc).isoformat(), "tools": tools}
    LIVE_TOOLS_CACHE.write_text(json.dumps(cache, indent=2), encoding="utf-8")


def fetch_live_tools(client: Optional[NemoClient]) -> list:
    if client is None:
        return []
    try:
        tools = client.list_tools()
        logger.info("Fetched %d tools from NEMO /tools/ for ID resolution.", len(tools))
        _save_tools_cache(client.api_root, tools)
        return tools
    except Exception as exc:
        cached = _load_tools_cache().get(client.api_root)
        if cached and cached.get("tools"):
            logger.warning(
                "Could not fetch /tools/ from NEMO (%s) - falling back to a cached copy from %s "
                "(%d tools) for %s. May be stale - re-run once the live fetch works again.",
                exc, cached["fetched_at"], len(cached["tools"]), client.api_root,
            )
            return cached["tools"]
        logger.warning("Could not fetch /tools/ from NEMO (%s), and no cached copy exists yet for %s "
                        "- AI-inferred tool matches will have no tool_id this run.", exc, client.api_root)
        return []


def load_full_names(csv_path: Path) -> Dict[str, str]:
    if not csv_path.exists():
        return {}
    df = pd.read_csv(csv_path).fillna("")
    by_key: Dict[str, str] = {}
    for _, row in df.iterrows():
        code, full_name = str(row["code"]).strip(), str(row["full_name"]).strip()
        if not code or not full_name:
            continue
        by_key.setdefault(code, full_name)
        by_key.setdefault(code.lower(), full_name)
        by_key.setdefault(_normalize_tool_name(code), full_name)
    return by_key


def build_tool_index(csv_path: Path, api_tools: list) -> Tuple[str, set[str], Dict[str, str], Dict[str, str], "ToolNameMatcher"]:
    df = pd.read_csv(csv_path).dropna(subset=[TOOL_NAME_COLUMN])
    if TOOL_NAME_COLUMN not in df.columns:
        raise ValueError(f"{csv_path} needs a '{TOOL_NAME_COLUMN}' column. Found: {list(df.columns)}")
    desc_col = next((c for c in df.columns if c.startswith(TOOL_DESC_COLUMN)), None)
    full_names = load_full_names(SNF_GUIDE_CSV)

    api_by_exact: Dict[str, dict] = {}
    api_by_norm: Dict[str, dict] = {}
    api_by_stripped: Dict[str, dict] = {}
    api_by_token: Dict[str, dict] = {}
    api_by_tokenset: List[Tuple[frozenset, dict]] = []
    api_by_desc: Dict[str, dict] = {}
    for t in api_tools:
        name = str(t.get("name", "")).strip()
        if not name:
            continue
        api_by_exact.setdefault(name.lower(), t)
        api_by_norm.setdefault(_normalize_tool_name(name), t)
        stripped_norm = _normalize_tool_name(_strip_decorations(name))
        api_by_stripped.setdefault(stripped_norm, t)
        api_by_token.setdefault(_token_key(name), t)
        api_by_tokenset.append((frozenset(stripped_norm.split()), t))
        desc = strip_markup(t.get("_description", "")).strip().lower()
        if desc:
            api_by_desc.setdefault(desc, t)

    name_to_id: Dict[str, str] = {}
    id_to_name: Dict[str, str] = {str(t["id"]): t.get("name", "") for t in api_tools if t.get("id") is not None}
    table_rows = []
    match_info: Dict[str, str] = {}  # tool_name -> match tier, for the audit report
    unresolved = []

    for _, row in df.iterrows():
        tool_name = str(row[TOOL_NAME_COLUMN]).strip()
        csv_desc = str(row[desc_col]).strip() if desc_col and pd.notna(row.get(desc_col)) else ""

        api_match, tier = None, ""
        norm_key = _normalize_tool_name(tool_name)
        stripped_key = _normalize_tool_name(_strip_decorations(tool_name))
        token_key = _token_key(tool_name)

        if tool_name.lower() in api_by_exact:
            api_match, tier = api_by_exact[tool_name.lower()], "exact"
        elif norm_key in api_by_norm:
            api_match, tier = api_by_norm[norm_key], "normalized"
        elif stripped_key in api_by_stripped:
            api_match, tier = api_by_stripped[stripped_key], "stripped"
        elif token_key in api_by_token:
            api_match, tier = api_by_token[token_key], "token"
        else:
            subset = _token_subset_match(frozenset(stripped_key.split()), api_by_tokenset)
            if subset:
                api_match, tier = subset, "token_subset"
            else:
                fuzzy = _best_fuzzy_match(stripped_key, api_by_stripped, FUZZY_NAME_CUTOFF, FUZZY_NAME_MARGIN,
                                           min_len=FUZZY_NAME_MIN_LEN)
                if fuzzy:
                    api_match, tier = fuzzy, "fuzzy_name"
                elif csv_desc and csv_desc != "INFER_FROM_NAME":
                    fuzzy_desc = _best_fuzzy_match(csv_desc.lower(), api_by_desc, FUZZY_DESC_CUTOFF,
                                                    FUZZY_DESC_MARGIN, min_len=FUZZY_DESC_MIN_LEN)
                    if fuzzy_desc:
                        api_match, tier = fuzzy_desc, "fuzzy_description"

        if api_match:
            name_to_id[tool_name] = str(api_match["id"])
            match_info[tool_name] = tier
            api_desc = strip_markup(api_match.get("_description", ""))
            description = api_desc if (api_desc and (not csv_desc or csv_desc == "INFER_FROM_NAME")) else csv_desc
        else:
            unresolved.append(tool_name)
            match_info[tool_name] = "none"
            description = csv_desc

        full_name = (full_names.get(tool_name) or full_names.get(tool_name.lower())
                     or full_names.get(_normalize_tool_name(tool_name)) or "")
        table_rows.append({TOOL_NAME_COLUMN: tool_name, "Full Name": full_name, "Description": description})

    n_exact_ish = sum(1 for t in match_info.values() if t in ("exact", "normalized", "stripped", "token"))
    n_fuzzy = sum(1 for t in match_info.values() if t in ("token_subset", "fuzzy_name", "fuzzy_description"))
    n_full_names = sum(1 for r in table_rows if r["Full Name"])
    logger.info("Tool ID resolution: %d exact/structural matches, %d fuzzy/heuristic matches, %d unresolved (of %d).",
                n_exact_ish, n_fuzzy, len(unresolved), len(table_rows))
    logger.info("%d/%d tools have an official full name attached from %s.", n_full_names, len(table_rows), SNF_GUIDE_CSV)
    if unresolved:
        logger.warning(
            "%d/%d tools in %s have no matching live NEMO tool by name (renamed/retired/typo?) - "
            "AI matches on them will have no tool_id and won't be uploadable. See %s. Tools: %s",
            len(unresolved), len(table_rows), csv_path, RESOLVED_TOOLS_CSV, unresolved,
        )
    if n_fuzzy:
        logger.warning(
            "%d tool(s) resolved only via fuzzy/description matching (not an exact name match) - "
            "review these in %s before trusting them for an upload.",
            n_fuzzy, RESOLVED_TOOLS_CSV,
        )

    table_df = pd.DataFrame(table_rows)
    try:
        table_markdown = table_df.to_markdown(index=False)
    except ImportError:
        table_markdown = table_df.to_csv(index=False)

    resolved_df = pd.DataFrame([
        {
            "tool_name": r[TOOL_NAME_COLUMN],
            "tool_id": name_to_id.get(r[TOOL_NAME_COLUMN], ""),
            "match_method": match_info.get(r[TOOL_NAME_COLUMN], "none"),
            "full_name": r["Full Name"],
            "description": r["Description"],
            "resolved": r[TOOL_NAME_COLUMN] in name_to_id,
        }
        for r in table_rows
    ])
    resolved_df.to_csv(RESOLVED_TOOLS_CSV, index=False)

    valid_tool_names = set(table_df[TOOL_NAME_COLUMN].astype(str).str.strip())
    name_matcher = ToolNameMatcher(table_rows)
    return table_markdown, valid_tool_names, name_to_id, id_to_name, name_matcher


def build_user_prompt(tool_table_markdown: str, paper_markdown: str, doi: str) -> str:
    return f"""## Tool Table (the ONLY valid tools you may select from)

{tool_table_markdown}

## Research Paper
DOI: {doi}

{paper_markdown}

## Task
Identify every tool from the Tool Table that was used in this paper, following every rule in your \
instructions. Return a single JSON object matching the required schema — nothing else."""


def build_rows(doi: str, meta: dict, extraction: Optional[PublicationToolExtraction],
               valid_tool_names: set[str], name_to_id: Dict[str, str],
               name_matcher: Optional["ToolNameMatcher"] = None,
               tool_table_markdown: Optional[str] = None,
               error: Optional[str] = None) -> list[dict]:
    base = {"doi": doi}

    if error is not None:
        return [{**base, "paper_title": meta.get("title", ""), "tool_name": "", "tool_id": "", "match_tier": "",
                 "confidence": None, "evidence": "", "source": "inferred", "status": f"ERROR: {error}"}]

    title = meta.get("title") or extraction.paper_title
    rows = []
    for tool in extraction.tools_used:
        tool_name = tool.tool_name
        match_tier = "primary"
        if tool_name not in valid_tool_names:
            rescued, tier = (name_matcher.match(tool_name) if name_matcher else (None, "none"))
            if not rescued and tool_table_markdown:
                ai_rescue = ai_resolve_tool_name(tool_name, tool.evidence, tool_table_markdown, valid_tool_names)
                if ai_rescue:
                    rescued, tier = ai_rescue, "ai_resolved"
            if rescued:
                logger.info("%s: snapped AI tool '%s' -> '%s' (%s match) - spot-check before trusting for upload.",
                            doi, tool_name, rescued, tier)
                tool_name, match_tier = rescued, tier
            else:
                logger.warning("%s: model returned out-of-table tool '%s' with no close match, dropping it.",
                                doi, tool_name)
                continue
        if tool.confidence < MIN_CONFIDENCE_TO_KEEP:
            continue
        rows.append({**base, "paper_title": title, "tool_name": tool_name,
                     "tool_id": name_to_id.get(tool_name, ""), "match_tier": match_tier,
                     "confidence": tool.confidence, "evidence": tool.evidence, "source": "inferred", "status": "ok"})

    if not rows:
        reason = extraction.no_match_reason or "no candidate tools survived post-filters"
        rows.append({**base, "paper_title": title, "tool_name": "", "tool_id": "", "match_tier": "",
                     "confidence": None, "evidence": "", "source": "inferred", "status": f"no_match: {reason}"})
    return rows


def existing_tool_rows(doi: str, existing_tool_ids: str, title: str, id_to_name: Dict[str, str]) -> list[dict]:
    rows = []
    for tool_id in (t.strip() for t in existing_tool_ids.split(",") if t.strip()):
        rows.append({
            "doi": doi, "paper_title": title,
            "tool_name": id_to_name.get(tool_id, f"(unresolved name, id={tool_id})"), "tool_id": tool_id,
            "match_tier": "existing", "confidence": None, "evidence": "", "source": "existing", "status": "ok",
        })
    return rows


def load_resumable_state(output_csv: Path) -> Tuple[Dict[str, list], set]:
    if not output_csv.exists():
        return {}, set()
    try:
        existing_df = pd.read_csv(output_csv).fillna("")
    except pd.errors.EmptyDataError:
        return {}, set()
    if existing_df.empty or "doi" not in existing_df.columns:
        return {}, set()

    inferred = existing_df[existing_df.get("source", "") == "inferred"]
    done_dois = set(
        inferred.loc[inferred["status"].astype(str).str.startswith(("ok", "no_match")), "doi"].astype(str)
    )
    if not done_dois:
        return {}, set()

    # smaller one. Refuse outright rather than let that happen.
    existing_doi_count = existing_df["doi"].astype(str).nunique()
    if len(done_dois) < existing_doi_count * 0.5:
        raise RuntimeError(
            f"{output_csv} already has {existing_doi_count} DOIs on disk, but only {len(done_dois)} were "
            f"recognized as already-done and would be preserved. Continuing would overwrite the file with "
            f"a much smaller result on the first save. Refusing to proceed - if you intentionally cleared "
            f"most of the file, move it aside first and rerun; otherwise investigate why resume isn't "
            f"recognizing the existing rows before retrying."
        )

    rows_by_doi: Dict[str, list] = {
        str(doi): group.to_dict("records")
        for doi, group in existing_df[existing_df["doi"].astype(str).isin(done_dois)].groupby("doi")
    }
    return rows_by_doi, done_dois


def refresh_tool_ids(rows: list, name_to_id: Dict[str, str]) -> list:
    refreshed = []
    for r in rows:
        r = dict(r)
        if r.get("source") == "inferred" and r.get("tool_name"):
            r["tool_id"] = name_to_id.get(r["tool_name"], "")
        refreshed.append(r)
    return refreshed


def process_one(doi: str, meta: dict, tool_table_markdown: str, system_prompt: str,
                 valid_tool_names: set[str], name_to_id: Dict[str, str],
                 name_matcher: Optional["ToolNameMatcher"] = None) -> list[dict]:
    md_path = MD_DIR / f"{doi.replace('/', '_')}.md"
    if not md_path.exists():
        return build_rows(doi, meta, None, valid_tool_names, name_to_id, name_matcher, tool_table_markdown,
                           error="no converted markdown found")

    try:
        paper_markdown = md_path.read_text(encoding="utf-8")
        user_prompt = build_user_prompt(tool_table_markdown, paper_markdown, doi)
        extraction = call_llm(system_prompt, user_prompt, PublicationToolExtraction)
    except Exception as exc:
        logger.error("Skipping %s after failure: %s", doi, exc)
        return build_rows(doi, meta, None, valid_tool_names, name_to_id, name_matcher, tool_table_markdown,
                           error=str(exc))
    return build_rows(doi, meta, extraction, valid_tool_names, name_to_id, name_matcher, tool_table_markdown)


def main():
    if not AI_API_KEY:
        raise SystemExit("Set AI_API_KEY in your environment before running this.")

    system_prompt = PROMPT_PATH.read_text(encoding="utf-8")

    nemo_client = None
    try:
        env = load_env()
        nemo_client = NemoClient(env["api_root"], env["token"])
    except Exception as exc:
        logger.warning("NEMO API not configured/reachable (%s) - tool_id resolution will be skipped "
                        "and existing_tool_ids won't have names resolved this run.", exc)

    api_tools = fetch_live_tools(nemo_client)
    tool_table_markdown, valid_tool_names, name_to_id, id_to_name, name_matcher = build_tool_index(TOOLS_CSV, api_tools)

    df = pd.read_csv(EXTRACTED_CSV).fillna("")
    if "existing_tool_ids" not in df.columns:
        df["existing_tool_ids"] = ""

    cached_rows_by_doi, done_dois = load_resumable_state(OUTPUT_CSV)

    rows: list[dict] = []
    lock = Lock()
    for doi, cached in cached_rows_by_doi.items():
        rows.extend(refresh_tool_ids(cached, name_to_id))

    def save():
        with lock:
            pd.DataFrame(rows).to_csv(OUTPUT_CSV, index=False)

    pending = [r for _, r in df.iterrows() if str(r["doi"]).strip().upper() not in done_dois]
    if done_dois:
        md_ready = sum(
            1 for r in pending
            if (MD_DIR / f"{str(r['doi']).strip().upper().replace('/', '_')}.md").exists()
        )
        logger.info(
            "Resuming %s: %d/%d publications already inferred (kept, tool_ids refreshed against the "
            "current tool index). %d remaining need inference this run (%d have a converted .md ready, "
            "%d don't yet - those will record 'no converted markdown found' until 03_download_and_convert.py "
            "converts them).",
            OUTPUT_CSV, len(done_dois), len(df), len(pending), md_ready, len(pending) - md_ready,
        )
    save()

    with ThreadPoolExecutor(max_workers=LLM_WORKERS) as executor:
        futures = {}
        for r in pending:
            doi = str(r["doi"]).strip().upper()
            title = str(r.get("title_api") or r.get("title_docx") or "")
            meta = {"title": title}
            futures[executor.submit(process_one, doi, meta, tool_table_markdown, system_prompt,
                                     valid_tool_names, name_to_id, name_matcher)] = (doi, title, str(r.get("existing_tool_ids", "")))

        for i, future in enumerate(as_completed(futures), start=1):
            doi, title, existing_tool_ids = futures[future]
            try:
                new_rows = future.result()
            except Exception as exc:
                logger.error("Unexpected failure processing %s: %s", doi, exc)
                new_rows = build_rows(doi, {"title": title}, None, valid_tool_names, name_to_id, name_matcher,
                                       error=str(exc))

            new_rows.extend(existing_tool_rows(doi, existing_tool_ids, title, id_to_name))

            with lock:
                rows.extend(new_rows)
            save()
            logger.info("[%d/%d] Done: %s", i, len(futures), doi)

    logger.info("Results written to %s (%d rows)", OUTPUT_CSV, len(rows))
    write_summary(rows)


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
            if r["tool_id"] and r["tool_id"] not in seen_ids:
                seen_ids.add(r["tool_id"])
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

    dist = summary_df["tool_count"].value_counts().sort_index()
    multi = (summary_df["tool_count"] >= 2).sum()
    has_names_no_id = ((summary_df["tool_count"] > 0) & (summary_df["tool_ids"] == "")).sum()
    logger.info("Tools-per-publication distribution: %s", dict(dist))
    logger.info("%d/%d publications matched 2+ tools. Summary written to %s", multi, len(summary_df), OUTPUT_SUMMARY_CSV)
    if has_names_no_id:
        logger.warning(
            "%d publications have matched tool names but no resolvable NEMO tool ID "
            "(the matched tool's name in data/nemo_tools.csv has no live match in NEMO /tools/) "
            "- these won't be uploadable via 06_upload.py. See %s for which tool names are unresolved.",
            has_names_no_id, RESOLVED_TOOLS_CSV,
        )
    needs_review = (summary_df["needs_review"] != "").sum()
    if needs_review:
        logger.warning(
            "%d publications have a tool that only matched via a rescue tier (not an exact/primary "
            "match) - see the needs_review column in %s and spot-check before trusting for an upload.",
            needs_review, OUTPUT_SUMMARY_CSV,
        )


if __name__ == "__main__":
    main()
