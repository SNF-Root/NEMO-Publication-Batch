import re
from collections import defaultdict
from typing import Dict, List, Optional, Tuple
import pandas as pd

def _norm(s: str) -> str:
    s = (s or "").strip().lower()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"\s+", " ", s)
    return s

def load_members(csv_path: str) -> Dict[str, Dict]:
    df = pd.read_csv(csv_path, sep=None, engine="python")
    members = df.copy()
    members["first_norm"] = members["first_name"].astype(str).map(_norm)
    members["last_norm"] = members["last_name"].astype(str).map(_norm)

    exact_index = defaultdict(list)
    last_index = defaultdict(list)

    for row in members.itertuples(index=False):
        first = str(getattr(row, "first_norm", "")).strip()
        last = str(getattr(row, "last_norm", "")).strip()
        try:
            member_id = int(getattr(row, "id"))
        except Exception:
            continue

        if not first or not last:
            continue

        exact_index[(last, first)].append(member_id)
        last_index[last].append((first, member_id))

    return {"exact": dict(exact_index), "last": dict(last_index)}

def load_active_members(csv_path: str) -> Dict[str, Dict]:
    # Backward-compatible alias: this project now matches against all members.
    return load_members(csv_path)

def parse_author_names(authors_raw: str) -> List[str]:
    a = authors_raw.strip()
    a = re.sub(r"\s+and\s+", ", ", a, flags=re.I)
    a = a.replace(", et al.", "").replace(", et al", "")
    tokens = [t.strip() for t in a.split(",") if t.strip()]

    names: List[str] = []
    if len(tokens) >= 2:
        last0 = tokens[0]
        first0 = tokens[1]
        names.append(f"{first0} {last0}".strip())
        for t in tokens[2:]:
            if t:
                names.append(t)
    else:
        names = tokens

    cleaned = []
    for n in names:
        n = re.sub(r"\s+", " ", n).strip().strip(".")
        if n:
            cleaned.append(n)
    return cleaned

def strong_match_member_id(name: str, members: Dict[str, Dict]) -> Optional[int]:
    name = re.sub(r"[^\w\s-]", "", name).strip()
    parts = name.split()
    if len(parts) < 2:
        return None

    first = _norm(parts[0])
    last = _norm(parts[-1])

    exact_ids = members["exact"].get((last, first), [])
    if len(exact_ids) == 1:
        return int(exact_ids[0])
    if len(exact_ids) > 1:
        return None

    last_bucket = members["last"].get(last, [])
    if not last_bucket:
        return None

    if len(first) >= 3:
        pref = sorted({member_id for fn, member_id in last_bucket if fn.startswith(first)})
        if len(pref) == 1:
            return int(pref[0])

    return None

def match_internal_authors(author_names: List[str], members: Dict[str, Dict]) -> Tuple[List[int], List[str]]:
    matched: List[int] = []
    unmatched: List[str] = []
    for n in author_names:
        mid = strong_match_member_id(n, members)
        if mid is None:
            unmatched.append(n)
        else:
            matched.append(mid)

    seen = set()
    matched_unique = []
    for m in matched:
        if m not in seen:
            seen.add(m)
            matched_unique.append(m)
    return matched_unique, unmatched
