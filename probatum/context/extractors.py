"""Safe, provenance-preserving document text extraction.

PDF text extraction is deliberately not OCR. Empty/scanned pages are preserved
as OCR_REQUIRED evidence records instead of being represented as readable text.
"""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
import re

MAX_PDF_BYTES = 15 * 1024 * 1024
MAX_PDF_PAGES = 200
MAX_PAGE_CHARS = 40_000
MAX_TOTAL_CHARS = 200_000


class ExtractionError(ValueError):
    pass


def safe_filename(name: str) -> str:
    base = Path(name or "document.pdf").name
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip(" .")
    if not base:
        base = "document.pdf"
    if not base.lower().endswith(".pdf"):
        raise ExtractionError("only PDF uploads are accepted by this endpoint")
    return base[:180]


def extract_pdf(data: bytes, filename: str) -> dict:
    if not data:
        raise ExtractionError("the uploaded PDF is empty")
    if len(data) > MAX_PDF_BYTES:
        raise ExtractionError(f"PDF exceeds the {MAX_PDF_BYTES // (1024 * 1024)} MB upload limit")
    if not data.startswith(b"%PDF-"):
        raise ExtractionError("file does not have a valid PDF signature")
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ExtractionError("PDF extraction dependency is not installed; install pypdf") from exc
    try:
        reader = PdfReader(io.BytesIO(data), strict=False)
    except Exception as exc:
        raise ExtractionError(f"PDF could not be opened: {type(exc).__name__}") from None
    if reader.is_encrypted:
        raise ExtractionError("encrypted PDFs are not supported; upload an unlocked copy")
    total_pages = len(reader.pages)
    if total_pages < 1:
        raise ExtractionError("PDF contains no pages")
    if total_pages > MAX_PDF_PAGES:
        raise ExtractionError(f"PDF has {total_pages} pages; limit is {MAX_PDF_PAGES}")
    pdf_hash = hashlib.sha256(data).hexdigest()
    pages = []
    total_chars = 0
    for index, page in enumerate(reader.pages, start=1):
        try:
            text = (page.extract_text(extraction_mode="layout") or "").replace("\x00", "").strip()
            status = "OK"
        except Exception as exc:
            text = ""
            status = "EXTRACTION_FAILED"
        if not text:
            status = "OCR_REQUIRED" if status == "OK" else status
        elif len(text) > MAX_PAGE_CHARS:
            text = text[:MAX_PAGE_CHARS]
            status = "TRUNCATED"
        remaining = MAX_TOTAL_CHARS - total_chars
        if len(text) > max(0, remaining):
            text = text[:max(0, remaining)]
            status = "TRUNCATED"
        total_chars += len(text)
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        identity_hash = hashlib.sha256(f"{pdf_hash}:{index}:{content_hash}".encode()).hexdigest()
        pages.append({
            "page_number": index,
            "text": text,
            "status": status,
            "source_sha256": identity_hash,
            "content_sha256": content_hash,
            "metadata": {
                "document_type": "PDF", "filename": safe_filename(filename),
                "pdf_sha256": pdf_hash, "page_number": index, "total_pages": total_pages,
                "page_content_sha256": content_hash, "extractor": "pypdf",
                "extraction_mode": "layout", "ocr_performed": False,
            },
        })
        if total_chars >= MAX_TOTAL_CHARS:
            for rest_index in range(index + 1, total_pages + 1):
                empty_hash = hashlib.sha256(b"").hexdigest()
                pages.append({
                    "page_number": rest_index, "text": "", "status": "NOT_EXTRACTED_LIMIT",
                    "source_sha256": hashlib.sha256(f"{pdf_hash}:{rest_index}:{empty_hash}".encode()).hexdigest(),
                    "content_sha256": empty_hash,
                    "metadata": {"document_type": "PDF", "filename": safe_filename(filename),
                                 "pdf_sha256": pdf_hash, "page_number": rest_index, "total_pages": total_pages,
                                 "extractor": "pypdf", "extraction_mode": "layout", "ocr_performed": False},
                })
            break
    return {"filename": safe_filename(filename), "pdf_sha256": pdf_hash, "total_pages": total_pages,
            "extracted_chars": total_chars, "pages": pages}
