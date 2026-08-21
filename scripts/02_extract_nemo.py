import os
import re
import pandas as pd
from dotenv import load_dotenv
from lib.nemo_api import NemoClient, load_env
from lib.sanitize import strip_markup

PLACEHOLDER_RE = re.compile(r"^[-—\s,.;]*$")


def _row_quality(row: dict) -> tuple:
    authors = str(row.get("authors_raw", "") or "").strip()
    has_real_authors = bool(authors) and not PLACEHOLDER_RE.match(authors)
    has_title = bool(str(row.get("title_docx", "") or "").strip())
    return (has_real_authors, has_title, len(str(row.get("line", "") or "")))


def dedupe_docx_rows(docx_rows: pd.DataFrame) -> dict:
    by_doi: dict[str, dict] = {}
    dup_groups = 0
    for _, r in docx_rows.iterrows():
        doi = str(r["doi"]).strip().upper()
        row = r.to_dict()
        if doi in by_doi:
            dup_groups += 1
            if _row_quality(row) <= _row_quality(by_doi[doi]):
                continue
        by_doi[doi] = row
    if dup_groups:
        print(f"Collapsed {dup_groups} duplicate-DOI row(s) in the docx bibliography "
              f"down to {len(by_doi)} unique DOIs, keeping the most complete row per DOI.")
    return by_doi


def main():
    load_dotenv()
    env = load_env()
    client = NemoClient(env["api_root"], env["token"])

    extracted_path = os.path.join("outputs", "extracted_publications.csv")
    os.makedirs("outputs", exist_ok=True)

    docx_rows = pd.read_csv(extracted_path) if os.path.exists(extracted_path) else pd.DataFrame(
        columns=["doi", "title_docx", "authors_raw", "line"]
    )
    docx_by_doi = dedupe_docx_rows(docx_rows)

    api_publications = client.list_publications()
    print(f"Fetched {len(api_publications)} existing publications from NEMO.")

    merged = dict(docx_by_doi)
    for pub in api_publications:
        doi = str(pub.get("doi", "")).strip().upper()
        if not doi:
            continue
        title_api = strip_markup(pub.get("title", ""))
        existing_author_ids = ",".join(str(a) for a in pub.get("authors", []) or [])
        existing_tool_ids = ",".join(str(t) for t in pub.get("tools", []) or [])

        row = merged.get(doi, {"doi": doi, "title_docx": "", "authors_raw": "", "line": ""})
        row["title_api"] = title_api
        row["existing_author_ids"] = existing_author_ids
        row["existing_tool_ids"] = existing_tool_ids
        row["source"] = "both" if doi in docx_by_doi else "api"
        merged[doi] = row

    for doi, row in merged.items():
        row.setdefault("title_api", "")
        row.setdefault("existing_author_ids", "")
        row.setdefault("existing_tool_ids", "")
        row.setdefault("source", "docx")

    out = pd.DataFrame(merged.values())
    out.to_csv(extracted_path, index=False)
    print(f"Merged {len(out)} publications (docx + NEMO API) -> {extracted_path}")
    print(f"  {sum(1 for r in merged.values() if r['source'] == 'both')} matched in both")
    print(f"  {sum(1 for r in merged.values() if r['source'] == 'api')} API-only (not in bibliography)")
    print(f"  {sum(1 for r in merged.values() if r['existing_tool_ids'])} already have tools associated in NEMO")


if __name__ == "__main__":
    main()
