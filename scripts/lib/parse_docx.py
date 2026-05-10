import re
from typing import Dict, List, Optional
from docx import Document

DOI_RE = re.compile(r"(10\.\d{4,9}/[-._;()/:A-Z0-9]+)", re.I)
ENTRY_START_RE = re.compile(r"^\s*\d+\.\s+[A-Z—]")
DOI_ONLY_RE = re.compile(r"^\s*(https?://(dx\.)?doi\.org/)?10\.\d{4,9}/[-._;()/:A-Z0-9]+\.?\s*$", re.I)
EMBEDDED_ENTRY_RE = re.compile(r"\s+(?=\d+\.\s+[A-Z])")
AUTHOR_YEAR_TITLE_RE = re.compile(r"^\s*\d+\.\s*(.+?)\.\s*(?:19|20)\d{2}\.\s*“")


def split_embedded_entries(text: str) -> List[str]:
    parts = EMBEDDED_ENTRY_RE.split(text.strip())
    return [part.strip() for part in parts if part.strip()]

def extract_publication_lines(docx_path: str) -> List[str]:
    doc = Document(docx_path)
    paras = []
    current_parts: List[str] = []

    def flush_current():
        if not current_parts:
            return
        merged = " ".join(part.strip() for part in current_parts if part.strip()).strip()
        if merged and DOI_RE.search(merged):
            paras.append(merged)
        current_parts.clear()

    for p in doc.paragraphs:
        raw = (p.text or "").strip()
        if not raw:
            continue

        for t in split_embedded_entries(raw):
            has_doi = "doi.org" in t.lower() or DOI_RE.search(t)
            starts_entry = bool(ENTRY_START_RE.match(t))
            doi_only = bool(DOI_ONLY_RE.match(t))

            if starts_entry:
                flush_current()
                current_parts.append(t)
                if has_doi:
                    flush_current()
                continue

            if current_parts:
                current_parts.append(t)
                if has_doi:
                    flush_current()
                continue

            if doi_only:
                paras.append(t)
                continue

            if has_doi:
                paras.append(t)

    flush_current()
    return paras

def parse_publication_line(line: str) -> Optional[Dict[str, str]]:
    mdoi = DOI_RE.search(line)
    if not mdoi:
        return None
    doi = mdoi.group(1).rstrip(".")
    mtitle = re.search(r"“([^”]+)”", line)
    title = mtitle.group(1).strip() if mtitle else ""

    if "“" in line:
        m_auth = AUTHOR_YEAR_TITLE_RE.match(line)
        if m_auth:
            author_part = m_auth.group(1).strip()
        else:
            author_part = line.split("“", 1)[0]
            author_part = re.sub(r"\b(?:19|20)\d{2}\.\s*$", "", author_part).strip()
    else:
        author_part = line.split(".", 1)[0]
    author_part = re.sub(r"^\s*\d+\.\s*", "", author_part).strip(" ,.;")

    return {"doi": doi, "title_docx": title, "authors_raw": author_part, "line": line}
