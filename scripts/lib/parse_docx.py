import re
from typing import Dict, List, Optional
from docx import Document

from lib.sanitize import strip_markup

# \s? between prefix digits and slash: Word's justified-text line-wrapping
# occasionally drops a literal space in right there (e.g.
# "https://doi.org/10.1038 /s41560-021-00962-y."). The embedded space this
# lets through is stripped in parse_publication_line.
DOI_RE = re.compile(r"(10\.\d{4,9}\s?/[-._;()/:A-Z0-9]+)", re.I)
DOI_CONTINUATION_RE = re.compile(r"[-._;()/:A-Z0-9]+", re.I)
ENTRY_START_RE = re.compile(r"^\s*\d+\.\s+[A-Z—]")
DOI_ONLY_RE = re.compile(r"^\s*(https?://(dx\.)?doi\.org/)?10\.\d{4,9}/[-._;()/:A-Z0-9]+\.?\s*$", re.I)
EMBEDDED_ENTRY_RE = re.compile(r"\s+(?=\d+\.\s+[A-Z])")
AUTHOR_YEAR_TITLE_RE = re.compile(r"^\s*\d+\.\s*(.+?)\.\s*(?:19|20)\d{2}\.\s*“")


def split_embedded_entries(text: str) -> List[str]:
    parts = EMBEDDED_ENTRY_RE.split(text.strip())
    return [part.strip() for part in parts if part.strip()]


def _doi_match_incomplete(t: str) -> bool:
    """True when the first DOI-looking match in t ends in a bare hyphen at
    (or effectively at) the end of the text, as the signature of a DOI whose
    tail got pushed into a separate Word paragraph rather than just
    wrapping mid-paragraph."""
    m = DOI_RE.search(t)
    if not m:
        return False
    return m.group(1).endswith("-") and not t[m.end(1):].strip(" .")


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
            has_doi = bool("doi.org" in t.lower() or DOI_RE.search(t))
            # Withhold the flush on an incomplete DOI match so accumulation
            # continues into whatever paragraph has the rest of it.
            doi_complete = has_doi and not _doi_match_incomplete(t)
            starts_entry = bool(ENTRY_START_RE.match(t))
            doi_only = bool(DOI_ONLY_RE.match(t))

            if starts_entry:
                flush_current()
                current_parts.append(t)
                if doi_complete:
                    flush_current()
                continue

            if current_parts:
                current_parts.append(t)
                if doi_complete:
                    flush_current()
                continue

            if doi_only:
                paras.append(t)
                continue

            if has_doi:
                paras.append(t)

    flush_current()
    return paras

MAX_WRAP_SPLICES = 5  # generous safety cap - every real case seen needed exactly one


def _mend_wrapped_doi(line: str, doi: str, end_pos: int) -> str:
    """Word's automatic hyphenation on justified paragraphs sometimes
    inserts a stray space into a DOI right where the line wrapped - seen at
    several positions within a DOI, not just one, so this can't key off any
    single character like a trailing hyphen.

    DOI_RE's char class includes '.', so a complete match (in
    this bibliography's style, the DOI is always the entry's last piece of
    information) has already swallowed its own trailing '.' by the time
    this runs. That's the signal used to keep splicing across a bare space
    + more DOI-safe characters, capped at MAX_WRAP_SPLICES so a
    period-less edge case can't run away across unrelated prose."""
    splices = 0
    while (
        not doi.endswith(".") and splices < MAX_WRAP_SPLICES
        and end_pos < len(line) and line[end_pos] == " "
    ):
        m = DOI_CONTINUATION_RE.match(line, end_pos + 1)
        if not m or not m.group(0):
            break
        doi += m.group(0)
        end_pos = m.end()
        splices += 1
    return doi.rstrip(".")


_TRAILING_GLUED_NAME_RE = re.compile(r"\.[A-Za-z]+$")


def _strip_glued_next_entry(doi: str, line: str, end_pos: int) -> tuple[str, int]:
    """Very rarely two bibliography entries run together with no separator
    between one entry's DOI and the next entry's author list (e.g.
    '...smll.202301383.Wei, Lingze, ...'). DOI_RE's char class includes
    letters, so it greedily swallows the glued-on surname. Signal: the
    match ends in '.<Word>' immediately followed by ', ' in the source
    text, which no real DOI suffix looks like."""
    m = _TRAILING_GLUED_NAME_RE.search(doi)
    if m and line[end_pos:end_pos + 2] == ", ":
        trimmed = len(doi) - m.start()
        return doi[:m.start()], end_pos - trimmed
    return doi, end_pos


def parse_publication_line(line: str) -> Optional[Dict[str, str]]:
    mdoi = DOI_RE.search(line)
    if not mdoi:
        return None
    doi, end_pos = _strip_glued_next_entry(mdoi.group(1), line, mdoi.end(1))
    doi = _mend_wrapped_doi(line, doi, end_pos)
    doi = re.sub(r"\s+", "", doi)  # DOIs never legitimately contain whitespace
    # bioRxiv/medRxiv site URLs append a version tag ('v1', 'v2', ...) right
    # after the DOI with no separator when a citation links straight to the
    # preprint page instead of doi.org - not part of the registered DOI.
    doi = re.sub(r"^(10\.1101/\d{4}\.\d{2}\.\d{2}\.\d+)v\d+$", r"\1", doi, flags=re.I)
    mtitle = re.search(r"“([^”]+)”", line)
    title = strip_markup(mtitle.group(1).strip()) if mtitle else ""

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
