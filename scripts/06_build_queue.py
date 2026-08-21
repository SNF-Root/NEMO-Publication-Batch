import os
import pandas as pd
from dotenv import load_dotenv
from lib.match_authors import load_members, parse_author_names, match_internal_authors


def dedupe_ints(values: list) -> list[int]:
    seen, out = set(), []
    for v in values:
        v = str(v).strip()
        if not v:
            continue
        try:
            # int("280.0") raises - numeric columns with blanks round-trip
            # through pandas as floats.
            v = int(float(v))
        except (TypeError, ValueError):
            continue
        if v not in seen:
            seen.add(v)
            out.append(v)
    return out


def parse_id_list(s: str, sep: str = ",") -> list[int]:
    return dedupe_ints((s or "").split(sep))


def main():
    load_dotenv()
    extracted_path = os.path.join("outputs", "extracted_publications.csv")
    tool_summary_path = os.path.join("outputs", "tool_inferences_by_publication.csv")
    members_path = os.path.join("data", "nemo_users.csv")
    out_queue = os.path.join("outputs", "batch_queue.csv")
    os.makedirs("outputs", exist_ok=True)

    pubs = pd.read_csv(extracted_path).fillna("")
    members = load_members(members_path)

    tools_by_doi: dict[str, dict] = {}
    if os.path.exists(tool_summary_path):
        tool_df = pd.read_csv(tool_summary_path).fillna("")
        for _, r in tool_df.iterrows():
            tools_by_doi[str(r["doi"]).strip().upper()] = r.to_dict()

    out_rows = []
    for _, r in pubs.iterrows():
        doi = str(r["doi"]).strip().upper()
        title = str(r.get("title_api") or r.get("title_docx") or "").strip()
        authors_raw = str(r.get("authors_raw", "") or "").strip()
        line = str(r.get("line", "") or "").strip()
        existing_author_ids = parse_id_list(str(r.get("existing_author_ids", "")))

        # Prefer resolved internal author IDs already on NEMO over
        # re-matching names, falling back to name matching for anything
        # only in the DOCX bibliography.
        name_matched_ids, unmatched = match_internal_authors(parse_author_names(authors_raw), members)
        matched_ids = dedupe_ints(existing_author_ids + name_matched_ids)

        tool_row = tools_by_doi.get(doi, {})
        # tool_inferences_by_publication.csv joins tool_ids with ";", not ","
        tool_ids = parse_id_list(str(tool_row.get("tool_ids", "")), sep=";")
        tools = str(tool_row.get("tools", ""))

        if not matched_ids:
            status = "NO_INTERNAL_AUTHORS"
        elif not tool_ids:
            status = "NO_TOOLS"
        else:
            status = "READY"

        out_rows.append({
            "doi": doi,
            "title_docx": title,
            "authors_raw": authors_raw,
            "line": line,
            "internal_author_ids": ",".join(map(str, matched_ids)),
            "unmatched_authors": "; ".join(unmatched),
            "tool_ids": ",".join(map(str, tool_ids)),
            "tools": tools,
            "status": status,
        })

    q = pd.DataFrame(out_rows)
    q.to_csv(out_queue, index=False)
    print(f"Wrote queue ({len(q)} rows) -> {out_queue}")
    print(q["status"].value_counts().to_string())
    print("Tip: review unmatched_authors / NO_INTERNAL_AUTHORS / NO_TOOLS before uploading.")


if __name__ == "__main__":
    main()
