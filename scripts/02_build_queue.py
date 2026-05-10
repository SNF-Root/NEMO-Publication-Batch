import os
import pandas as pd
from dotenv import load_dotenv
from lib.match_authors import load_members, parse_author_names, match_internal_authors

def main():
    load_dotenv()
    extracted_path = os.path.join("outputs", "extracted_publications.csv")
    members_path = os.path.join("data", "nemo_users.csv")
    out_queue = os.path.join("outputs", "batch_queue.csv")
    os.makedirs("outputs", exist_ok=True)

    pubs = pd.read_csv(extracted_path)
    members = load_members(members_path)

    out_rows = []
    for _, r in pubs.iterrows():
        doi = str(r["doi"]).strip()
        title = str(r.get("title_docx", "")).strip()
        authors_raw = str(r.get("authors_raw", "")).strip()
        line = str(r.get("line", "")).strip()

        author_names = parse_author_names(authors_raw)
        matched_ids, unmatched = match_internal_authors(author_names, members)

        out_rows.append({
            "doi": doi.upper(),
            "title_docx": title,
            "authors_raw": authors_raw,
            "line": line,
            "internal_author_ids": ",".join(map(str, matched_ids)),
            "unmatched_authors": "; ".join(unmatched),
            "status": "READY" if len(matched_ids) > 0 else "NO_INTERNAL_AUTHORS",
        })

    q = pd.DataFrame(out_rows)
    q.to_csv(out_queue, index=False)
    print(f"Wrote queue ({len(q)} rows) → {out_queue}")
    print("Tip: review unmatched_authors / NO_INTERNAL_AUTHORS before uploading.")

if __name__ == "__main__":
    main()
