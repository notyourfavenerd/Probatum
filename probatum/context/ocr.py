"""Separate, opt-in OCR capability for scanned PDF pages.

OCR is intentionally bounded per request. Pages beyond the configured cap stay
OCR_REQUIRED; failures are recorded and are never represented as successful text.
"""
from __future__ import annotations

import hashlib
import io
import os

from probatum.context.extractors import ExtractionError

MAX_OCR_PAGES_PER_REQUEST = 5
MAX_OCR_PIXELS_PER_PAGE = 12_000_000
MAX_OCR_TOTAL_PIXELS = 40_000_000
OCR_TIMEOUT_SECONDS = 15


class OcrUnavailable(ExtractionError):
    pass


def ocr_pdf_pages(data: bytes, existing_blocks: list[dict]) -> list[dict]:
    if os.environ.get("PROBATUM_ENABLE_OCR", "0") != "1":
        raise OcrUnavailable("OCR is disabled; set PROBATUM_ENABLE_OCR=1 and install the OCR dependencies")
    try:
        import fitz
        from PIL import Image
        import pytesseract
        from pytesseract import Output
    except ImportError as exc:
        raise OcrUnavailable(f"OCR dependencies unavailable: {type(exc).__name__}") from None
    try:
        pdf = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise OcrUnavailable(f"PDF could not be opened for OCR: {type(exc).__name__}") from None
    out = []
    attempted_pages = 0
    total_pixels = 0
    try:
        engine_version = str(pytesseract.get_tesseract_version())[:80]
        for block in existing_blocks:
            if block["status"] != "OCR_REQUIRED":
                out.append(block)
                continue
            page_no = int(block["metadata"].get("page_number", 0))
            if attempted_pages >= MAX_OCR_PAGES_PER_REQUEST:
                out.append({**block, "metadata": {**block["metadata"],
                    "ocr_performed": False, "ocr_engine": "tesseract", "ocr_engine_version": engine_version,
                    "ocr_limitation": f"Per-request OCR page limit ({MAX_OCR_PAGES_PER_REQUEST}) reached; page remains OCR_REQUIRED."}})
                continue
            if page_no < 1 or page_no > len(pdf):
                out.append({**block, "status": "OCR_FAILED", "metadata": {**block["metadata"],
                    "ocr_performed": False, "ocr_engine": "tesseract", "ocr_engine_version": engine_version,
                    "ocr_error": "page index unavailable"}})
                continue
            try:
                page = pdf[page_no - 1]
                matrix = fitz.Matrix(1.5, 1.5)
                width = max(1, int(page.rect.width * matrix.a))
                height = max(1, int(page.rect.height * matrix.d))
                pixels = width * height
                if pixels > MAX_OCR_PIXELS_PER_PAGE or total_pixels + pixels > MAX_OCR_TOTAL_PIXELS:
                    out.append({**block, "status": "OCR_FAILED", "metadata": {**block["metadata"],
                        "ocr_performed": False, "ocr_engine": "tesseract", "ocr_engine_version": engine_version,
                        "ocr_image_pixels": pixels,
                        "ocr_limitation": "OCR rasterization pixel budget exceeded; page was not rendered."}})
                    continue
                pix = page.get_pixmap(matrix=matrix, alpha=False)
                total_pixels += pixels
                attempted_pages += 1
                with Image.open(io.BytesIO(pix.tobytes("png"))) as image:
                    data_rows = pytesseract.image_to_data(image, output_type=Output.DICT,
                                                          timeout=OCR_TIMEOUT_SECONDS)
                words, confidences = [], []
                for word, conf in zip(data_rows.get("text", []), data_rows.get("conf", [])):
                    word = str(word).strip()
                    try:
                        confidence = float(conf)
                    except (TypeError, ValueError):
                        confidence = -1
                    if word:
                        words.append(word)
                    if confidence >= 0:
                        confidences.append(confidence)
                text = " ".join(words).strip()
                confidence = round(sum(confidences) / len(confidences), 2) if confidences else None
                if not text:
                    out.append({**block, "status": "OCR_FAILED", "metadata": {**block["metadata"],
                        "ocr_performed": True, "ocr_engine": "tesseract", "ocr_engine_version": engine_version,
                        "ocr_image_pixels": pixels, "ocr_confidence": confidence,
                        "ocr_limitation": "No text was recognized."}})
                    continue
                content_hash = hashlib.sha256(text.encode()).hexdigest()
                source_hash = hashlib.sha256(f"{block['source_sha256']}:OCR:{content_hash}".encode()).hexdigest()
                out.append({**block, "text": text[:40_000], "status": "OCR_COMPLETED",
                    "source_sha256": source_hash, "content_sha256": content_hash,
                    "metadata": {**block["metadata"], "ocr_performed": True,
                        "ocr_engine": "tesseract", "ocr_engine_version": engine_version,
                        "ocr_image_pixels": pixels, "ocr_confidence": confidence,
                        "ocr_confidence_method": "mean_tesseract_word_confidence",
                        "ocr_limitation": "OCR text may contain recognition errors; page layout fidelity is not guaranteed."}})
            except Exception as exc:
                out.append({**block, "status": "OCR_FAILED", "metadata": {**block["metadata"],
                    "ocr_performed": True, "ocr_engine": "tesseract", "ocr_engine_version": engine_version,
                    "ocr_error": type(exc).__name__}})
    finally:
        pdf.close()
    return out
