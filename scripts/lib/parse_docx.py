import re
from typing import Dict, List, Optional
from docx import Document

DOI_RE = re.compile(r"(10\.\d{4,9}/[-._;()/:A-Z0-9]+)", re.I)

def extract_publication_lines(docx_path: str) -> List[str]:
    doc = Document(docx_path)
    paras = []
    for p in doc.paragraphs:
        t = (p.text or "").strip()
        if not t:
            continue
        if "doi.org" in t.lower() or DOI_RE.search(t):
            paras.append(t)
    return paras

def parse_publication_line(line: str) -> Optional[Dict[str, str]]:
    mdoi = DOI_RE.search(line)
    if not mdoi:
        return None
    doi = mdoi.group(1).rstrip(".")
    mtitle = re.search(r"“([^”]+)”", line)
    title = mtitle.group(1).strip() if mtitle else ""

    if "“" in line:
        author_part = line.split("“", 1)[0]
    else:
        author_part = line.split(".", 1)[0]
    author_part = re.sub(r"^\s*\d+\.\s*", "", author_part).strip()

    return {"doi": doi, "title_docx": title, "authors_raw": author_part, "line": line}
