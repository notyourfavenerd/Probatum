"""v0.18 document-ingestion, OCR, context-planning and compiler regressions."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch
import zipfile
from pathlib import Path

from probatum.context.ingestion import IngestionError, ingest_document
from probatum.context.ocr import OcrUnavailable, ocr_pdf_pages

needs_ocr_packages = unittest.skipUnless(
    importlib.util.find_spec("fitz") and importlib.util.find_spec("pytesseract"),
    "optional OCR packages are not installed (requirements-ocr.txt)")


def make_docx() -> bytes:
    from docx import Document
    d = Document()
    d.add_heading("Project Brief", level=1)
    d.add_paragraph("The objective is to launch the service safely.")
    table = d.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Milestone"
    table.cell(0, 1).text = "Date"
    table.cell(1, 0).text = "Pilot"
    table.cell(1, 1).text = "2027-02-01"
    b = io.BytesIO(); d.save(b); return b.getvalue()


def make_pptx() -> bytes:
    from pptx import Presentation
    from pptx.util import Inches
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    shape = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1))
    shape.text = "Launch roadmap"
    b = io.BytesIO(); prs.save(b); return b.getvalue()



def make_xlsx() -> bytes:
    from openpyxl import Workbook
    workbook = Workbook()
    first = workbook.active; first.title = "Sales"
    first.append(["Month", "Revenue", "Formula"])
    first.append(["Jan", 120, "=B2*0.1"])
    first.append(["", "", ""])
    first.append(["Feb", 150, "=B4*0.1"])
    second = workbook.create_sheet("Risks")
    second.append(["Risk", "Owner"])
    second.append(["Delay", "Operations"])
    buffer = io.BytesIO(); workbook.save(buffer); return buffer.getvalue()


def make_pdf(text: str | None = "Selectable PDF text", image_only: bool = False) -> bytes:
    from reportlab.pdfgen import canvas
    b = io.BytesIO(); c = canvas.Canvas(b, pagesize=(612, 792))
    if image_only:
        from PIL import Image, ImageDraw, ImageFont
        image = Image.new("RGB", (1600, 500), "white")
        draw = ImageDraw.Draw(image)
        try:
            font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 100)
        except Exception:
            font = ImageFont.load_default()
        draw.text((50, 150), "SCANNED PROJECT REPORT", fill="black", font=font)
        img = io.BytesIO(); image.save(img, format="PNG"); img.seek(0)
        from reportlab.lib.utils import ImageReader
        c.drawImage(ImageReader(img), 30, 500, width=550, height=170)
    elif text:
        c.drawString(60, 700, text)
    c.showPage(); c.save(); return b.getvalue()


def make_scanned_pdf_pages(count: int = 6) -> bytes:
    from reportlab.pdfgen import canvas
    from reportlab.lib.utils import ImageReader
    from PIL import Image, ImageDraw, ImageFont
    image = Image.new("RGB", (900, 300), "white")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 56)
    except Exception:
        font = ImageFont.load_default()
    draw.text((30, 100), "SCANNED PROJECT REPORT", fill="black", font=font)
    image_buffer = io.BytesIO(); image.save(image_buffer, format="PNG"); image_buffer.seek(0)
    b = io.BytesIO(); c = canvas.Canvas(b, pagesize=(612, 792))
    reader = ImageReader(image_buffer)
    for _ in range(count):
        c.drawImage(reader, 30, 500, width=550, height=180)
        c.showPage()
    c.save(); return b.getvalue()


class IngestionTests(unittest.TestCase):
    def test_csv_tsv_preserve_row_ranges_and_inert_formula_cells(self):
        csv_result = ingest_document(b"name,value\nAlpha,10\nBeta,=SUM(A1:A2)\n", "sample.csv", "text/csv")
        self.assertEqual(csv_result["format"], "csv")
        self.assertEqual(csv_result["blocks"][0]["metadata"]["row_start"], 1)
        self.assertEqual(csv_result["blocks"][0]["metadata"]["row_end"], 3)
        self.assertIn("=SUM", csv_result["blocks"][0]["text"])
        self.assertEqual(csv_result["blocks"][0]["metadata"]["formula_like_cells_preserved_as_text"], 1)
        tsv = ingest_document(b"a\tb\n1\t2\n", "sample.tsv", "text/tab-separated-values")
        self.assertEqual(tsv["blocks"][0]["metadata"]["delimiter"], "TAB")

    def test_json_duplicate_keys_and_nonstandard_constants_rejected(self):
        for raw in (b'{"x":1,"x":2}', b'{"x":NaN}', b'{"x":Infinity}'):
            with self.subTest(raw=raw), self.assertRaises(IngestionError):
                ingest_document(raw, "sample.json", "application/json")

    def test_jsonl_rejects_duplicate_keys_and_nonstandard_constants(self):
        for raw in (b'{"a":1,"a":2}\n', b'{"a":NaN}\n', b'{bad}\n'):
            with self.subTest(raw=raw), self.assertRaises(IngestionError):
                ingest_document(raw, "sample.jsonl", "application/x-ndjson")

    def test_json_depth_and_nodes_are_bounded(self):
        deep = ("[" * 82) + "0" + ("]" * 82)
        with self.assertRaises(IngestionError):
            ingest_document(deep.encode(), "deep.json", "application/json")

    def test_markdown_heading_and_paragraph_structure(self):
        result = ingest_document(b"# Heading\n\nFirst paragraph.\n\n## Second\n\nMore.", "x.md", "text/markdown")
        self.assertEqual([x["kind"] for x in result["blocks"]], ["heading", "paragraph", "heading", "paragraph"])
        self.assertEqual(result["blocks"][0]["metadata"]["level"], 1)

    def test_plain_text_paragraphs_and_provenance(self):
        result = ingest_document(b"First paragraph.\n\nSecond paragraph.", "x.txt", "text/plain")
        self.assertEqual(len(result["blocks"]), 2)
        self.assertEqual(len(result["file_sha256"]), 64)
        self.assertTrue(all(len(x["source_sha256"]) == 64 for x in result["blocks"]))
        self.assertTrue(all(x["metadata"]["original_file_sha256"] == result["file_sha256"] for x in result["blocks"]))

    def test_docx_preserves_order_heading_paragraph_and_table(self):
        result = ingest_document(make_docx(), "brief.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        kinds = [x["kind"] for x in result["blocks"]]
        self.assertEqual(kinds, ["heading", "paragraph", "table"])
        self.assertEqual(result["blocks"][2]["metadata"]["row_end"], 2)
        self.assertIn("2027-02-01", result["blocks"][2]["text"])

    def test_pptx_preserves_slide_number_and_shape_regions(self):
        result = ingest_document(make_pptx(), "deck.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation")
        self.assertEqual(result["blocks"][0]["metadata"]["slide_number"], 1)
        self.assertIn("Launch roadmap", result["blocks"][0]["text"])
        self.assertTrue(any(region["shape_index"] >= 1 for region in result["blocks"][0]["metadata"]["content_regions"]))

    def test_xlsx_preserves_sheet_names_ranges_and_formula_text(self):
        from openpyxl import Workbook
        result = ingest_document(make_xlsx(), "workbook.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.assertEqual(result["format"], "xlsx")
        sheets = {x["metadata"]["sheet_name"] for x in result["blocks"]}
        self.assertEqual(sheets, {"Sales", "Risks"})
        sales = next(x for x in result["blocks"] if x["metadata"]["sheet_name"] == "Sales")
        self.assertIn("=B2*0.1", sales["text"])
        self.assertTrue(sales["metadata"]["formulas_preserved_as_text"])
        self.assertEqual(sales["metadata"]["range"], "A1:C4")
        risks = next(x for x in result["blocks"] if x["metadata"]["sheet_name"] == "Risks")
        self.assertEqual(risks["metadata"]["range"], "A1:B2")

    def test_xlsx_embedded_macro_is_quarantined_before_parser(self):
        original = make_xlsx()
        buffer = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(original), "r") as src, zipfile.ZipFile(buffer, "w") as dst:
            for item in src.infolist():
                dst.writestr(item, src.read(item.filename))
            dst.writestr("xl/vbaProject.bin", b"MZ\x00\x00fake-macro-payload")
        result = ingest_document(buffer.getvalue(), "workbook.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.assertTrue(result["quarantined"])
        self.assertIn("ACTIVE_OR_SUSPICIOUS_EMBEDDED_CONTENT", result["quarantine_reasons"])
        self.assertEqual(result["blocks"][0]["status"], "QUARANTINED")
        self.assertEqual(result["blocks"][0]["text"], "")

    def test_pdf_preserves_page_provenance(self):
        result = ingest_document(make_pdf(), "brief.pdf", "application/pdf")
        self.assertEqual(result["blocks"][0]["ref"], "page=1")
        self.assertEqual(result["blocks"][0]["status"], "OK")
        self.assertEqual(result["blocks"][0]["metadata"]["page_number"], 1)

    def test_image_only_pdf_is_not_misrepresented_as_native_text(self):
        result = ingest_document(make_pdf(image_only=True), "scan.pdf", "application/pdf")
        self.assertEqual(result["blocks"][0]["status"], "OCR_REQUIRED")
        self.assertFalse(result["blocks"][0]["metadata"].get("ocr_performed"))

    def test_ocr_disabled_is_explicit_and_does_not_claim_success(self):
        pdf = make_pdf(image_only=True)
        native = ingest_document(pdf, "scan.pdf", "application/pdf")
        old = os.environ.get("PROBATUM_ENABLE_OCR")
        os.environ["PROBATUM_ENABLE_OCR"] = "0"
        try:
            with self.assertRaises(OcrUnavailable):
                ocr_pdf_pages(pdf, native["blocks"])
        finally:
            if old is None: os.environ.pop("PROBATUM_ENABLE_OCR", None)
            else: os.environ["PROBATUM_ENABLE_OCR"] = old

    @needs_ocr_packages
    def test_ocr_page_budget_leaves_excess_pages_explicitly_unprocessed(self):
        import pytesseract
        pdf = make_scanned_pdf_pages(6)
        native = ingest_document(pdf, "large-scan.pdf", "application/pdf")
        self.assertEqual(len(native["blocks"]), 6)
        old = os.environ.get("PROBATUM_ENABLE_OCR")
        os.environ["PROBATUM_ENABLE_OCR"] = "1"
        try:
            with patch.object(pytesseract, "get_tesseract_version", return_value="5.0-test"), \
                 patch.object(pytesseract, "image_to_data", return_value={"text": ["PAGE"], "conf": ["90"]}):
                result = ocr_pdf_pages(pdf, native["blocks"])
        finally:
            if old is None: os.environ.pop("PROBATUM_ENABLE_OCR", None)
            else: os.environ["PROBATUM_ENABLE_OCR"] = old
        self.assertEqual([x["status"] for x in result[:5]], ["OCR_COMPLETED"] * 5)
        self.assertEqual(result[5]["status"], "OCR_REQUIRED")
        self.assertFalse(result[5]["metadata"]["ocr_performed"])
        self.assertIn("page limit", result[5]["metadata"]["ocr_limitation"])

    @needs_ocr_packages
    def test_ocr_enabled_recognizes_scanned_page_when_engine_available(self):
        import shutil
        if not shutil.which("tesseract"):
            self.skipTest("Tesseract is not installed")
        pdf = make_pdf(image_only=True)
        native = ingest_document(pdf, "scan.pdf", "application/pdf")
        old = os.environ.get("PROBATUM_ENABLE_OCR")
        os.environ["PROBATUM_ENABLE_OCR"] = "1"
        try:
            result = ocr_pdf_pages(pdf, native["blocks"])
        finally:
            if old is None: os.environ.pop("PROBATUM_ENABLE_OCR", None)
            else: os.environ["PROBATUM_ENABLE_OCR"] = old
        self.assertIn(result[0]["status"], {"OCR_COMPLETED", "OCR_FAILED"})
        self.assertEqual(result[0]["metadata"]["ocr_engine"], "tesseract")
        if result[0]["status"] == "OCR_COMPLETED":
            self.assertIn("SCANNED", result[0]["text"].upper())
            self.assertIn("ocr_confidence", result[0]["metadata"])
        else:
            self.assertIn("ocr_error", result[0]["metadata"])


    def test_semantic_assessment_is_bounded_and_unreviewed_criteria_stay_uncertain(self):
        from probatum.context.sufficiency import assess_context
        class FakeResult:
            overall_limitations = []
            assessments = []
        class RecordingModel:
            identity = "test-model"
            def ask(self, system, user, schema):
                self.prompt = user
                payload = json.loads(user)
                FakeResult.assessments = [schema.model_fields["assessments"].annotation.__args__[0](
                    criterion_id=row["criterion_id"], status="NOT_FOUND", source_ids=[], rationale="not found")
                    for row in payload["criteria_and_context"]]
                return schema(assessments=FakeResult.assessments, overall_limitations=[])
        model = RecordingModel()
        criteria = [{"id": f"c{i}", "text": "project timeline requirements"} for i in range(55)]
        sources = [{"source_id": i, "ref": f"s{i}", "text": ("project timeline requirements " * 120),
                    "trust_class": "user_provided", "extraction_status": "OK"} for i in range(1, 130)]
        result = assess_context(model, {"desired_outcome": "review project context", "acceptance_criteria": criteria}, sources)
        self.assertLessEqual(len(model.prompt), 80_000)
        self.assertEqual(result["budget"]["assessed_criteria"], 40)
        self.assertEqual(len(result["assessments"]), 55)
        self.assertTrue(all(x["status"] == "UNCERTAIN" for x in result["assessments"] if x["criterion_id"] in {f"c{i}" for i in range(40,55)}))
        self.assertEqual(result["budget"]["max_sources"], 80)

    def test_signature_mime_and_malformed_data_rejected(self):
        cases = [
            (b"not a pdf", "x.pdf", "application/pdf"),
            (b"PK\x03\x04junk", "x.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
            (b"{}", "x.csv", "application/json"),
            (b"\xff\xfe\x00", "x.txt", "text/plain"),
            (b"{", "x.json", "application/json"),
            (b"a,b\n1,\"unterminated", "x.csv", "text/csv"),
        ]
        for args in cases:
            with self.subTest(filename=args[1]), self.assertRaises(IngestionError):
                ingest_document(*args)

    def test_oversize_upload_rejected_before_parser(self):
        from probatum.context.ingestion import MAX_UPLOAD_BYTES
        with self.assertRaises(IngestionError):
            ingest_document(b"a" * (MAX_UPLOAD_BYTES + 1), "large.txt", "text/plain")

    def test_office_archive_traversal_rejected(self):
        original = make_docx(); out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(original)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
            for item in src.infolist(): dst.writestr(item, src.read(item.filename))
            dst.writestr("../escape.txt", "bad")
        with self.assertRaises(IngestionError):
            ingest_document(out.getvalue(), "evil.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")

    def test_office_embedded_macro_is_quarantined(self):
        original = make_docx(); out = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(original)) as src, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as dst:
            for item in src.infolist(): dst.writestr(item, src.read(item.filename))
            dst.writestr("word/vbaProject.bin", b"not executed")
        result = ingest_document(out.getvalue(), "macro.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        self.assertTrue(result["quarantined"])
        self.assertEqual(result["blocks"][0]["status"], "QUARANTINED")
        self.assertEqual(result["blocks"][0]["text"], "")

    def test_pdf_suspicious_action_quarantined(self):
        from pypdf import PdfReader, PdfWriter
        writer = PdfWriter(); writer.add_blank_page(width=612, height=792)
        writer.add_js("app.alert('not executed')")
        b = io.BytesIO(); writer.write(b)
        result = ingest_document(b.getvalue(), "active.pdf", "application/pdf")
        self.assertTrue(result["quarantined"])
        self.assertEqual(result["blocks"][0]["status"], "QUARANTINED")

    def test_clamav_required_unavailable_fails_closed(self):
        from unittest.mock import patch
        old_req = os.environ.get("PROBATUM_REQUIRE_MALWARE_SCAN")
        old_path = os.environ.get("PROBATUM_CLAMSCAN_PATH")
        os.environ["PROBATUM_REQUIRE_MALWARE_SCAN"] = "1"
        os.environ.pop("PROBATUM_CLAMSCAN_PATH", None)
        try:
            with patch("probatum.context.ingestion.shutil.which", return_value=None):
                result = ingest_document(b"hello", "clean.txt", "text/plain")
        finally:
            if old_req is None: os.environ.pop("PROBATUM_REQUIRE_MALWARE_SCAN", None)
            else: os.environ["PROBATUM_REQUIRE_MALWARE_SCAN"] = old_req
            if old_path is not None: os.environ["PROBATUM_CLAMSCAN_PATH"] = old_path
        self.assertTrue(result["quarantined"])
        self.assertIn("MALWARE_SCAN_UNAVAILABLE", result["quarantine_reasons"])

    def test_clamav_optional_unavailable_is_disclosed_not_hidden(self):
        from unittest.mock import patch
        with patch("probatum.context.ingestion.shutil.which", return_value=None):
            result = ingest_document(b"hello", "clean.txt", "text/plain")
        self.assertEqual(result["scan"]["status"], "NOT_CONFIGURED")
        self.assertTrue(result["limitations"])


if __name__ == "__main__":
    unittest.main()
