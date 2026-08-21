import csv
import os
from dotenv import load_dotenv
from lib.parse_docx import extract_publication_lines, parse_publication_line

def main():
    load_dotenv()
    docx_path = os.path.join("data", "publications.docx")
    out_path = os.path.join("outputs", "extracted_publications.csv")
    os.makedirs("outputs", exist_ok=True)

    lines = extract_publication_lines(docx_path)
    rows = []
    for line in lines:
        parsed = parse_publication_line(line)
        if parsed:
            rows.append(parsed)

    with open(out_path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["doi", "title_docx", "authors_raw", "line"])
        w.writeheader()
        w.writerows(rows)

    print(f"Extracted {len(rows)} publication lines -> {out_path}")

if __name__ == "__main__":
    main()
