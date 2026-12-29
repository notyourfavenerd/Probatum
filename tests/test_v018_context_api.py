"""API-to-context lifecycle tests for v0.18 ingestion and packet contracts."""
from __future__ import annotations

import hashlib
import io
import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from probatum.api import create_app
from probatum.compiler.spec import compile_spec
from probatum.context.manager import Context
from probatum.context.planner import ContextPlanner
from probatum.context.ingestion import ingest_document
from probatum.capabilities.base import TaskStoreView
from probatum.kernel.store import Store
from tests.test_context import Fake, TOKEN
from tests.test_v018_context_intelligence import make_docx, make_pptx, make_pdf


class ContextApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.mkdtemp()
        self.app = create_app(Fake(), self.temp + "/probatum.db", TOKEN)
        self.client = TestClient(self.app, headers={"Authorization": f"Bearer {TOKEN}"})

    def create_task(self, prompt: str):
        task = self.client.post("/tasks", json={"text": prompt}).json()
        self.assertIn("task_id", task)
        url = f"/tasks/{task['task_id']}"
        confirmed = self.client.post(url + "/confirm", json={"version": task["version"]})
        self.assertEqual(confirmed.status_code, 200, confirmed.text)
        return task, url

    def test_docx_upload_finalize_compiler_fidelity_and_packet_provenance(self):
        task, url = self.create_task("Analyze the uploaded project document and extract its milestones.")
        result = self.client.post(url + "/context/upload", files={
            "upload": ("brief.docx", make_docx(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        })
        self.assertEqual(result.status_code, 200, result.text)
        body = result.json()
        self.assertEqual(body["format"], "docx")
        self.assertEqual([x["kind"] for x in body["blocks"]], ["heading", "paragraph", "table"])
        final = self.client.post(url + "/context/finalize")
        self.assertEqual(final.status_code, 200, final.text)
        rec = final.json()
        self.assertIn(rec["state"], {"CONTEXT_READY", "CONTEXT_INSUFFICIENT"})
        self.assertEqual(rec["context_requirement_set"]["task_family"], "structured_document_analysis")
        packet = rec["context_packet"]
        self.assertLessEqual(packet["total_chars"], packet["max_total_chars"])
        self.assertTrue(packet["fidelity_records"])
        source_hashes = {str(x["source_id"]): x["sha256"] for x in rec["manifest"]["items"]}
        for selected in packet["source_ranges"]:
            self.assertEqual(selected["sha256"], source_hashes[str(selected["source_id"])])
        compiled = compile_spec(rec)
        self.assertEqual(compiled["context_packet_ref"], packet["packet_id"])
        self.assertEqual(compiled["context_fidelity"]["task_family"], "structured_document_analysis")

    def test_structured_data_upload_is_typed_and_range_bound(self):
        task, url = self.create_task("Analyze this JSON dataset and summarize the descriptive statistics.")
        payload = b'{"sales":[{"month":"Jan","amount":12},{"month":"Feb","amount":17}]}'
        result = self.client.post(url + "/context/upload", files={"upload": ("sales.json", payload, "application/json")})
        self.assertEqual(result.status_code, 200, result.text)
        final = self.client.post(url + "/context/finalize")
        self.assertEqual(final.status_code, 200, final.text)
        rec = final.json()
        self.assertEqual(rec["context_requirement_set"]["task_family"], "structured_data_analysis")
        source = rec["manifest"]["items"][0]
        self.assertEqual(source["extraction_status"], "OK")
        self.assertEqual(source["metadata"]["document_type"], "JSON")
        packet = rec["context_packet"]
        self.assertLessEqual(packet["total_chars"], packet["max_total_chars"])
        self.assertTrue(any(x["matched_source_ids"] for x in packet["requirement_mappings"] if x["requirement_id"] == "explicit_task_sources"))

    def test_scanned_pdf_upload_records_ocr_required_then_ocr_endpoint_reports_disabled(self):
        task, url = self.create_task("Analyze the uploaded PDF document and extract the project requirements.")
        pdf = make_pdf(image_only=True)
        result = self.client.post(url + "/context/upload", files={"upload": ("scan.pdf", pdf, "application/pdf")})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["ocr_required_refs"], ["scan.pdf#page=1"])
        old = os.environ.get("PROBATUM_ENABLE_OCR")
        os.environ["PROBATUM_ENABLE_OCR"] = "0"
        try:
            response = self.client.post(url + "/context/pdf/ocr", files={"upload": ("scan-copy.pdf", pdf, "application/pdf")})
        finally:
            if old is None: os.environ.pop("PROBATUM_ENABLE_OCR", None)
            else: os.environ["PROBATUM_ENABLE_OCR"] = old
        self.assertEqual(response.status_code, 422)
        self.assertIn("OCR is disabled", response.text)

    def test_ocr_output_is_saved_as_immutable_derived_source_not_ignored_as_duplicate(self):
        from unittest.mock import patch
        from probatum.context.ocr import ocr_pdf_pages
        task, url = self.create_task("Read this scanned PDF and extract its text.")
        pdf = make_pdf(image_only=True)
        uploaded = self.client.post(url + "/context/upload", files={"upload": ("scan.pdf", pdf, "application/pdf")})
        self.assertEqual(uploaded.status_code, 200, uploaded.text)
        original_ref = uploaded.json()["ocr_required_refs"][0]
        old = os.environ.get("PROBATUM_ENABLE_OCR")
        os.environ["PROBATUM_ENABLE_OCR"] = "1"
        def fake_ocr(data, blocks):
            output = []
            for block in blocks:
                if block["status"] == "OCR_REQUIRED":
                    text = "Recognized scanned page content."
                    import hashlib
                    digest = hashlib.sha256(text.encode()).hexdigest()
                    output.append({**block, "text": text, "status": "OCR_COMPLETED",
                        "source_sha256": hashlib.sha256((block["source_sha256"] + ":OCR:" + digest).encode()).hexdigest(),
                        "content_sha256": digest,
                        "metadata": {**block["metadata"], "ocr_performed": True,
                            "ocr_engine": "tesseract", "ocr_engine_version": "test-engine", "ocr_confidence": 92.0}})
                else:
                    output.append(block)
            return output
        try:
            with patch("probatum.context.ocr.ocr_pdf_pages", side_effect=fake_ocr):
                response = self.client.post(url + "/context/pdf/ocr", files={"upload": ("scan.pdf", pdf, "application/pdf")})
        finally:
            if old is None: os.environ.pop("PROBATUM_ENABLE_OCR", None)
            else: os.environ["PROBATUM_ENABLE_OCR"] = old
        self.assertEqual(response.status_code, 200, response.text)
        rows = self.client.get(url).json()["sources"]
        self.assertTrue(any(x["ref"] == original_ref and x["extraction_status"] == "OCR_REQUIRED" for x in rows))
        derived = [x for x in rows if "#ocr=" in x["ref"]]
        self.assertEqual(len(derived), 1)
        self.assertEqual(derived[0]["extraction_status"], "OCR_COMPLETED")
        self.assertEqual(derived[0]["metadata"]["derived_from_block_ref"], "page=1")

    def test_quarantined_document_never_enters_packet_and_requests_input(self):
        from pypdf import PdfWriter
        task, url = self.create_task("Analyze the PDF document and extract its requirements.")
        writer = PdfWriter(); writer.add_blank_page(width=612, height=792); writer.add_js("app.alert('x')")
        b = io.BytesIO(); writer.write(b)
        result = self.client.post(url + "/context/upload", files={"upload": ("active.pdf", b.getvalue(), "application/pdf")})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["quarantined"])
        final = self.client.post(url + "/context/finalize")
        self.assertEqual(final.status_code, 200, final.text)
        rec = final.json()
        self.assertEqual(rec["context_packet"]["source_ranges"], [])
        self.assertEqual(rec["context_packet"]["total_chars"], 0)
        self.assertEqual(rec["context_packet"]["requirement_mappings"][-1]["status"], "NO_CANDIDATE")
        self.assertEqual(rec["manifest"]["sufficiency_disposition"], "INSUFFICIENT")

    def test_empty_context_packet_does_not_fall_back_to_unselected_sources(self):
        task, url = self.create_task("Analyze the supplied PDF document and extract its requirements.")
        from pypdf import PdfWriter
        writer = PdfWriter(); writer.add_blank_page(width=612, height=792); writer.add_js("app.alert('x')")
        buffer = io.BytesIO(); writer.write(buffer)
        response = self.client.post(url + "/context/upload", files={"upload": ("active.pdf", buffer.getvalue(), "application/pdf")})
        self.assertEqual(response.status_code, 200)
        final = self.client.post(url + "/context/finalize")
        self.assertEqual(final.status_code, 200)
        view = TaskStoreView(Store(self.temp + "/probatum.db"), task["task_id"])
        self.assertEqual(view.sources(task["task_id"], with_text=True), [])

    def test_legacy_pdf_route_enforces_declared_mime_and_quarantines_active_content(self):
        task, url = self.create_task("Analyze the attached PDF and identify requirements.")
        mismatch = self.client.post(url + "/context/pdf", files={"upload": ("brief.pdf", make_pdf(), "text/plain")})
        self.assertEqual(mismatch.status_code, 422, mismatch.text)
        from pypdf import PdfWriter
        writer = PdfWriter(); writer.add_blank_page(width=612, height=792); writer.add_js("app.alert('x')")
        data = io.BytesIO(); writer.write(data)
        response = self.client.post(url + "/context/pdf", files={"upload": ("active.pdf", data.getvalue(), "application/pdf")})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["quarantined"])
        self.assertEqual(response.json()["total_pages"], 0)
        stored = self.client.get(url).json()["sources"]
        self.assertEqual(stored[-1]["extraction_status"], "QUARANTINED")
        self.assertEqual(stored[-1].get("text", ""), "")

    def test_legacy_project_pdf_route_uses_secure_ingestion_and_preserves_kind(self):
        good = self.client.post("/projects/legacy-project/sources/pdf",
            files={"upload": ("brief.pdf", make_pdf(), "application/pdf")})
        self.assertEqual(good.status_code, 200, good.text)
        self.assertEqual(good.json()["total_pages"], 1)
        listed = self.client.get("/projects/legacy-project/sources").json()["items"]
        self.assertEqual(listed[0]["kind"], "project_pdf_page")
        from pypdf import PdfWriter
        writer = PdfWriter(); writer.add_blank_page(width=612, height=792); writer.add_js("app.alert('x')")
        data = io.BytesIO(); writer.write(data)
        bad = self.client.post("/projects/legacy-project/sources/pdf",
            files={"upload": ("active.pdf", data.getvalue(), "application/pdf")})
        self.assertEqual(bad.status_code, 200, bad.text)
        self.assertTrue(bad.json()["quarantined"])
        self.assertEqual(bad.json()["total_pages"], 0)

    def test_upload_aggregate_source_budget_is_preflighted_without_partial_insert(self):
        from probatum.context import manager as context_module
        task, url = self.create_task("Summarize the uploaded file and identify key facts.")
        old = context_module.MAX_TASK_SOURCE_CHARS
        context_module.MAX_TASK_SOURCE_CHARS = 20
        try:
            response = self.client.post(url + "/context/upload",
                files={"upload": ("oversized.txt", b"This is more than twenty characters.", "text/plain")})
        finally:
            context_module.MAX_TASK_SOURCE_CHARS = old
        self.assertEqual(response.status_code, 429, response.text)
        self.assertEqual(self.client.get(url).json()["sources"], [])

    def test_project_upload_preserves_hash_and_source_metadata(self):
        payload = make_pptx()
        response = self.client.post("/projects/demo-project/sources/upload", files={
            "upload": ("roadmap.pptx", payload, "application/vnd.openxmlformats-officedocument.presentationml.presentation")
        })
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["format"], "pptx")
        self.assertEqual(body["blocks"][0]["status"], "OK")
        self.assertEqual(len(body["file_sha256"]), 64)
        listed = self.client.get("/projects/demo-project/sources")
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual(listed.json()["items"][0]["metadata"]["original_file_sha256"], body["file_sha256"])

    def test_explicit_context_budget_is_honoured_by_context_packet_and_capability_view(self):
        task, url = self.create_task("Summarize the uploaded source file for my team.")
        payload = ("A detailed requirement. " * 30).encode()
        added = self.client.post(url + "/context/upload", files={"upload": ("notes.txt", payload, "text/plain")})
        self.assertEqual(added.status_code, 200, added.text)
        # Recompute under a deliberately tiny task budget to prove enforcement.
        task_id = task["task_id"]
        from probatum.context import manager as context_module
        old_planner = context_module.CONTEXT_PLANNER
        context_module.CONTEXT_PLANNER = ContextPlanner(max_total_chars=32)
        try:
            final = self.client.post(url + "/context/finalize")
        finally:
            context_module.CONTEXT_PLANNER = old_planner
        self.assertEqual(final.status_code, 200, final.text)
        rec = final.json()
        packet = rec["context_packet"]
        self.assertEqual(packet["max_total_chars"], 32)
        self.assertLessEqual(packet["total_chars"], 32)
        store = Store(self.temp + "/probatum.db")
        view = TaskStoreView(store, task_id)
        rows = view.sources(task_id, with_text=True)
        self.assertLessEqual(sum(len(x.get("text", "")) for x in rows), 32)


if __name__ == "__main__":
    unittest.main()
