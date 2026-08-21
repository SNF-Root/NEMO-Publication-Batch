"""PDF -> markdown conversion via Docling, cached to disk.

Docling's conversion is CPU-bound and largely single-process, so
convert_pdf is meant to be called through a ProcessPoolExecutor (see
03_download_and_convert.py's CONVERT_WORKERS) for parallelism.
"""

import logging
from pathlib import Path

from docling.document_converter import DocumentConverter

logger = logging.getLogger("pdf_to_md")

MAX_PAPER_CHARS = 60_000  # ~15k tokens; caps context on huge PDFs

_converter: DocumentConverter | None = None


def _get_converter() -> DocumentConverter:
    global _converter
    if _converter is None:
        _converter = DocumentConverter()
    return _converter


def is_valid_pdf(pdf_path: Path) -> bool:
    """The downloader occasionally saves an HTML error/paywall page, so this stops that here."""
    try:
        with open(pdf_path, "rb") as f:
            return f.read(5) == b"%PDF-"
    except OSError:
        return False


def convert_pdf(pdf_path: Path, md_path: Path) -> str:
    """Convert pdf_path to markdown, caching the result at md_path."""
    if md_path.exists():
        return md_path.read_text(encoding="utf-8")

    result = _get_converter().convert(str(pdf_path))
    markdown = result.document.export_to_markdown()
    if len(markdown) > MAX_PAPER_CHARS:
        logger.warning("%s: markdown is %d chars, truncating to %d.", pdf_path.name, len(markdown), MAX_PAPER_CHARS)
        markdown = markdown[:MAX_PAPER_CHARS]

    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(markdown, encoding="utf-8")
    return markdown
