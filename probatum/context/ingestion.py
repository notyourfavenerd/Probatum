"""Bounded, provenance-preserving ingestion for supported document formats.

Uploaded bytes are untrusted data. This module never executes document content,
never follows external relationships, and never evaluates spreadsheet formulas.
Archives are inspected before office parsers receive them.
"""
from __future__ import annotations

import csv
from datetime import date, datetime, time
from decimal import Decimal
import hashlib
import io
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from probatum.context.extractors import ExtractionError, extract_pdf, MAX_PDF_BYTES, MAX_TOTAL_CHARS

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
MAX_EXTRACTED_CHARS = 200_000
MAX_BLOCKS = 250
MAX_ARCHIVE_FILES = 1_000
MAX_ARCHIVE_EXPANDED_BYTES = 50 * 1024 * 1024
MAX_ARCHIVE_MEMBER_BYTES = 20 * 1024 * 1024
MAX_COMPRESSION_RATIO = 100
MAX_TABLE_ROWS = 50_000
MAX_TABLE_COLUMNS = 500
MAX_JSON_DEPTH = 80
MAX_JSON_NODES = 200_000
SUPPORTED_EXTENSIONS = {
    ".pdf", ".docx", ".pptx", ".xlsx", ".csv", ".tsv", ".json", ".jsonl",
    ".md", ".markdown", ".txt", ".text", ".yaml", ".yml", ".xml",
    ".html", ".htm", ".toml", ".ini", ".py", ".js", ".jsx", ".ts",
    ".tsx", ".sql", ".sh", ".css", ".java", ".go", ".rs", ".rb",
}
OFFICE_MIME = {
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


class IngestionError(ValueError):
    """An unsafe or unsupported upload that must not be passed to a parser."""


def _safe_filename(filename: str) -> str:
    base = Path(filename or "upload.bin").name
    base = re.sub(r"[^A-Za-z0-9._ -]", "_", base).strip(" .")
    if not base or base in {".", ".."}:
        raise IngestionError("invalid upload filename")
    if len(base) > 180:
        base = base[:180]
    return base


def _duplicate_rejecting_object(pairs: list[tuple[str, Any]]) -> dict:
    out = {}
    for key, value in pairs:
        if key in out:
            raise IngestionError(f"JSON contains duplicate object key: {key[:80]!r}")
        out[key] = value
    return out


def _json_limits(value: Any, depth: int = 0, counter: list[int] | None = None) -> None:
    counter = counter if counter is not None else [0]
    counter[0] += 1
    if counter[0] > MAX_JSON_NODES:
        raise IngestionError("JSON contains too many values")
    if depth > MAX_JSON_DEPTH:
        raise IngestionError("JSON nesting depth exceeds the supported limit")
    if isinstance(value, dict):
        for item in value.values():
            _json_limits(item, depth + 1, counter)
    elif isinstance(value, list):
        for item in value:
            _json_limits(item, depth + 1, counter)


def _scan_with_clamav(data: bytes, filename: str) -> dict:
    """Run ClamAV without shell interpolation; scanner unavailability is explicit."""
    configured = os.environ.get("PROBATUM_CLAMSCAN_PATH")
    binary = configured or shutil.which("clamscan")
    required = os.environ.get("PROBATUM_REQUIRE_MALWARE_SCAN", "0") == "1"
    if not binary:
        return {"status": "UNAVAILABLE" if required else "NOT_CONFIGURED",
                "scanner": None, "required": required,
                "reason": "ClamAV is not configured in this deployment."}
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(prefix="probatum-upload-", suffix=Path(filename).suffix[:12], delete=False) as tmp:
            tmp.write(data)
            tmp.flush()
            temp_path = tmp.name
        result = subprocess.run([binary, "--no-summary", temp_path], capture_output=True,
                                text=True, timeout=20, check=False,
                                env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")})
        output = (result.stdout + "\n" + result.stderr).strip()[:1000]
        if result.returncode == 0:
            return {"status": "CLEAN", "scanner": "ClamAV", "version": _clam_version(binary),
                    "required": required, "details": output}
        if result.returncode == 1:
            return {"status": "INFECTED", "scanner": "ClamAV", "version": _clam_version(binary),
                    "required": required, "details": output}
        return {"status": "ERROR", "scanner": "ClamAV", "required": required,
                "details": output or f"scanner exit code {result.returncode}"}
    except subprocess.TimeoutExpired:
        return {"status": "ERROR", "scanner": "ClamAV", "required": required, "reason": "malware scan timed out"}
    except OSError as exc:
        return {"status": "ERROR", "scanner": "ClamAV", "required": required,
                "reason": f"scanner execution failed: {type(exc).__name__}"}
    finally:
        if temp_path:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass


def _clam_version(binary: str) -> str | None:
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True,
                             timeout=3, check=False).stdout.strip()
        return out[:120] if out else None
    except Exception:
        return None


def _inspect_office_archive(data: bytes, ext: str) -> dict:
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        raise IngestionError("office document is not a valid ZIP container") from None
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ARCHIVE_FILES:
            raise IngestionError("office archive contains too many members")
        total = 0
        members = set()
        embedded, macros, external_rels, suspicious = [], [], [], []
        for info in infos:
            name = info.filename.replace("\\", "/")
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or re.match(r"^[A-Za-z]:", name):
                raise IngestionError("office archive contains an unsafe member path")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise IngestionError("office archive contains a symbolic link")
            if info.flag_bits & 0x1:
                raise IngestionError("encrypted office archive members are not supported")
            if info.file_size > MAX_ARCHIVE_MEMBER_BYTES:
                raise IngestionError("office archive member exceeds the expanded-size limit")
            total += info.file_size
            if total > MAX_ARCHIVE_EXPANDED_BYTES:
                raise IngestionError("office archive exceeds the total expanded-size limit")
            if info.file_size and info.compress_size == 0:
                raise IngestionError("office archive has an invalid compression ratio")
            if info.compress_size and info.file_size / info.compress_size > MAX_COMPRESSION_RATIO:
                raise IngestionError("office archive exceeds the permitted compression ratio")
            members.add(name)
            lower = name.lower()
            if "/embeddings/" in lower or "/activex/" in lower or lower.endswith(".bin") and "embedding" in lower:
                embedded.append(name[:240])
                if Path(lower).suffix in {".exe", ".dll", ".js", ".vbs", ".bat", ".cmd", ".ps1"}:
                    suspicious.append(name[:240])
            if "vbaproject.bin" in lower or lower.endswith((".docm", ".pptm")):
                macros.append(name[:240])
            if lower.endswith(".rels") and info.file_size <= 1_000_000:
                try:
                    raw = archive.read(info)
                except Exception:
                    raise IngestionError("office relationship metadata could not be inspected") from None
                if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                    raise IngestionError("office relationship XML contains a DTD/entity declaration")
                if b'TargetMode="External"' in raw or b"TargetMode='External'" in raw:
                    external_rels.append(name[:240])
            if lower.endswith(".xml") and info.file_size <= 1_000_000:
                raw = archive.read(info)
                if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
                    raise IngestionError("office document XML contains a DTD/entity declaration")
        required = ({"[Content_Types].xml", "word/document.xml"} if ext == ".docx"
                    else {"[Content_Types].xml", "ppt/presentation.xml"} if ext == ".pptx"
                    else {"[Content_Types].xml", "xl/workbook.xml"})
        if not required.issubset(members):
            raise IngestionError("ZIP container does not have the required office document structure")
        return {"archive_member_count": len(infos), "expanded_bytes": total,
                "embedded_objects": embedded[:50], "macro_objects": macros[:50],
                "external_relationships": external_rels[:50], "suspicious_members": suspicious[:50]}


def _block(text: str, ref: str, kind: str, metadata: dict, source_sha: str) -> dict:
    text = text.replace("\x00", "").strip()
    return {"text": text, "ref": ref, "kind": kind, "status": "OK" if text else "EXTRACTION_FAILED",
            "metadata": metadata, "source_sha256": source_sha,
            "content_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}


def _limit_blocks(blocks: list[dict], filename: str, file_hash: str, fmt: str, base_meta: dict) -> list[dict]:
    out, total = [], 0
    for item in blocks[:MAX_BLOCKS]:
        remaining = MAX_EXTRACTED_CHARS - total
        text = item["text"]
        status = item["status"]
        if len(text) > remaining:
            text = text[:max(0, remaining)]
            status = "TRUNCATED"
        total += len(text)
        metadata = {**base_meta, **item["metadata"], "document_type": fmt.upper(),
                    "filename": filename, "original_file_sha256": file_hash,
                    "content_sha256": hashlib.sha256(text.encode()).hexdigest()}
        identity = (item.get("source_sha256") if fmt == "pdf" and item.get("source_sha256")
                    else hashlib.sha256(f"{file_hash}:{item['ref']}:{metadata['content_sha256']}".encode()).hexdigest())
        out.append({**item, "text": text, "status": status, "metadata": metadata,
                    "source_sha256": identity})
        if total >= MAX_EXTRACTED_CHARS:
            break
    if not out:
        raise IngestionError("document produced no readable content blocks")
    if len(blocks) > MAX_BLOCKS or total >= MAX_EXTRACTED_CHARS:
        out[-1]["status"] = "TRUNCATED"
        out[-1]["metadata"]["truncation_reason"] = "block_count_or_total_character_limit"
    return out


def _text_blocks(text: str, fmt: str) -> list[dict]:
    if not text.strip():
        raise IngestionError("text document is empty")
    blocks = []
    if fmt in {"md", "markdown"}:
        current, current_kind, heading = [], "paragraph", None
        index = 0
        for line in text.splitlines():
            m = re.match(r"^(#{1,6})\s+(.+)$", line.strip())
            if m:
                if current:
                    index += 1; body = "\n".join(current).strip()
                    blocks.append(_block(body, f"block={index}", current_kind, {"heading": heading}, "0" * 64))
                    current = []
                index += 1; heading = m.group(2).strip()
                blocks.append(_block(heading, f"heading={index}", "heading", {"level": len(m.group(1)), "heading": heading}, "0" * 64))
                current_kind = "paragraph"
            elif line.strip():
                current.append(line)
            elif current:
                index += 1; body = "\n".join(current).strip()
                blocks.append(_block(body, f"block={index}", current_kind, {"heading": heading}, "0" * 64))
                current = []
        if current:
            index += 1; body = "\n".join(current).strip()
            blocks.append(_block(body, f"block={index}", current_kind, {"heading": heading}, "0" * 64))
    else:
        paragraphs = [item.strip() for item in re.split(r"\n\s*\n", text) if item.strip()]
        if not paragraphs:
            paragraphs = [text.strip()]
        blocks = [_block(item, f"paragraph={index}", "paragraph", {"paragraph_index": index}, "0" * 64)
                  for index, item in enumerate(paragraphs[:MAX_BLOCKS], start=1)]
        if len(paragraphs) > MAX_BLOCKS or sum(len(item) for item in paragraphs) > MAX_EXTRACTED_CHARS:
            blocks[-1]["status"] = "TRUNCATED"
    return blocks


def _extract_docx(data: bytes) -> list[dict]:
    try:
        from docx import Document
        from docx.table import Table
        from docx.text.paragraph import Paragraph
        doc = Document(io.BytesIO(data))
    except Exception as exc:
        raise IngestionError(f"DOCX parser failed: {type(exc).__name__}") from None
    blocks, paragraph_index, table_index = [], 0, 0
    # iter_inner_content preserves paragraph/table order from the source document.
    for item in doc.iter_inner_content():
        if isinstance(item, Paragraph):
            text = item.text.strip()
            if not text:
                continue
            paragraph_index += 1
            style = getattr(item.style, "name", "") or "Normal"
            kind = "heading" if style.lower().startswith("heading") or style.lower() == "title" else "paragraph"
            level_match = re.search(r"(\d+)$", style)
            level = int(level_match.group(1)) if level_match else None
            blocks.append(_block(text, f"paragraph={paragraph_index}", kind,
                                 {"paragraph_index": paragraph_index, "style": style, "heading_level": level}, "0" * 64))
        elif isinstance(item, Table):
            table_index += 1
            rows = []
            source_rows = item.rows
            row_truncated = len(source_rows) > MAX_TABLE_ROWS
            column_truncated = False
            cell_truncated = False
            for row_index, row in enumerate(source_rows, start=1):
                source_cells = row.cells
                column_truncated = column_truncated or len(source_cells) > MAX_TABLE_COLUMNS
                cells = []
                for cell in source_cells[:MAX_TABLE_COLUMNS]:
                    value = cell.text.replace("\n", " / ").strip()
                    if len(value) > 4000:
                        cell_truncated = True
                        value = value[:4000]
                    cells.append(value)
                rows.append("\t".join(cells))
                if row_index >= MAX_TABLE_ROWS:
                    break
            if rows:
                block = _block("\n".join(rows), f"table={table_index}#rows=1-{len(rows)}", "table",
                    {"table_index": table_index, "row_start": 1, "row_end": len(rows),
                     "column_count": max((len(r.split("\t")) for r in rows), default=0),
                     "table_rows_truncated": row_truncated, "table_columns_truncated": column_truncated,
                     "cell_text_truncated": cell_truncated}, "0" * 64)
                if row_truncated or column_truncated or cell_truncated:
                    block["status"] = "TRUNCATED"
                    block["metadata"]["truncation_reason"] = "docx_table_limits"
                blocks.append(block)
        if len(blocks) >= MAX_BLOCKS:
            break
    if not blocks:
        raise IngestionError("DOCX contains no readable paragraphs or tables")
    if len(blocks) >= MAX_BLOCKS:
        blocks[-1]["status"] = "TRUNCATED"
        blocks[-1]["metadata"]["truncation_reason"] = "maximum_docx_blocks_reached_or_possible"
    return blocks


def _cell_text(value: Any) -> str:
    """Render workbook values without evaluating formulas or coercing dates ambiguously."""
    if value is None:
        return ""
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def _extract_xlsx(data: bytes) -> list[dict]:
    """Read bounded XLSX cell values in read-only mode; formulas remain inert text."""
    try:
        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    except Exception as exc:
        raise IngestionError(f"XLSX parser failed: {type(exc).__name__}") from None
    blocks: list[dict] = []
    cells_seen = 0
    formula_cells = 0
    try:
        if len(workbook.worksheets) > 100:
            raise IngestionError("XLSX contains too many worksheets; limit is 100")
        cut: list[str] = []  # workbook-level limits that dropped content

        def emit(sheet: str, rows: list[list[str]], numbers: list[int]) -> None:
            width = max(len(row) for row in rows)
            buffer = io.StringIO()
            csv.writer(buffer, delimiter="\t", lineterminator="\n").writerows(
                row + [""] * (width - len(row)) for row in rows)
            start_row, end_row = numbers[0], numbers[-1]
            blocks.append(_block(buffer.getvalue(), f"sheet={sheet}#rows={start_row}-{end_row}", "spreadsheet_rows",
                {"sheet_name": sheet, "row_start": start_row, "row_end": end_row, "column_count": width,
                 "range": f"A{start_row}:{_excel_column(width)}{end_row}",
                 "formulas_preserved_as_text": True}, "0" * 64))

        for worksheet in workbook.worksheets:
            if len(blocks) >= MAX_BLOCKS or cells_seen >= 1_000_000:
                cut.append("worksheets_not_read")
                break
            # The file's declared sheet size may be wrong or missing: read what is there.
            worksheet.reset_dimensions()
            first_block, reasons = len(blocks), []
            row_batch: list[list[str]] = []
            row_numbers: list[int] = []
            for row_number, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
                if row_number > MAX_TABLE_ROWS:
                    reasons.append("xlsx_row_limit")
                    break
                if cells_seen >= 1_000_000 or len(blocks) >= MAX_BLOCKS:
                    reasons.append("xlsx_cell_or_block_limit")
                    break
                rendered = [_cell_text(value) for value in row]
                if any(rendered[MAX_TABLE_COLUMNS:]) and "xlsx_column_limit" not in reasons:
                    reasons.append("xlsx_column_limit")
                rendered = rendered[:MAX_TABLE_COLUMNS]
                formula_cells += sum(1 for value in rendered if value.lstrip().startswith("="))
                cells_seen += max(1, len(rendered))
                if any(rendered):
                    row_batch.append(rendered)
                    row_numbers.append(row_number)
                if len(row_batch) >= 100:
                    emit(worksheet.title, row_batch, row_numbers)
                    row_batch, row_numbers = [], []
            if row_batch and len(blocks) < MAX_BLOCKS:
                emit(worksheet.title, row_batch, row_numbers)
            elif row_batch:
                reasons.append("xlsx_cell_or_block_limit")
            if reasons:
                if len(blocks) == first_block:
                    cut.extend(reasons)  # nothing from this sheet to carry the warning
                for item in blocks[first_block:]:
                    item["status"] = "TRUNCATED"
                    item["metadata"]["truncation_reason"] = ",".join(reasons)
        if not blocks:
            raise IngestionError("XLSX contains no readable worksheet values")
        if cut:
            blocks[-1]["status"] = "TRUNCATED"
            blocks[-1]["metadata"]["truncation_reason"] = ",".join(dict.fromkeys(cut))
        for item in blocks:
            item["metadata"]["formula_like_cells_preserved_as_text"] = formula_cells
            item["metadata"]["cell_limit"] = 1_000_000
            item["metadata"]["sheet_limit"] = 100
        return blocks
    finally:
        workbook.close()


def _excel_column(index: int) -> str:
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result or "A"


def _extract_pptx(data: bytes) -> list[dict]:
    try:
        from pptx import Presentation
        prs = Presentation(io.BytesIO(data))
    except Exception as exc:
        raise IngestionError(f"PPTX parser failed: {type(exc).__name__}") from None
    if len(prs.slides) > 500:
        raise IngestionError("PPTX has too many slides; limit is 500")
    blocks = []
    def walk(shapes, prefix: str = ""):
        for index, shape in enumerate(shapes, start=1):
            label = f"{prefix}{index}"
            # Only group shapes expose a child collection.
            if hasattr(shape, "shapes"):
                if label.count(".") >= 20:
                    raise IngestionError("PPTX shape groups are nested too deeply")
                yield from walk(shape.shapes, label + ".")
            else:
                yield label, shape

    for slide_no, slide in enumerate(prs.slides, start=1):
        parts, regions = [], []
        for label, shape in walk(slide.shapes):
            content = ""
            if getattr(shape, "has_text_frame", False):
                content = "\n".join(p.text for p in shape.text_frame.paragraphs).strip()
            elif getattr(shape, "has_table", False):
                content = "\n".join("\t".join(cell.text.replace("\n", " / ").strip() for cell in row.cells)
                                    for row in shape.table.rows)
            if content:
                parts.append(f"[Shape {label}]\n{content}")
                # Grouped shapes report positions in their group's coordinates.
                regions.append({"shape_index": int(label) if "." not in label else label,
                                "left": int(shape.left or 0), "top": int(shape.top or 0),
                                "width": int(shape.width or 0), "height": int(shape.height or 0),
                                "shape_type": str(shape.shape_type)})
        if parts:
            blocks.append(_block("\n\n".join(parts), f"slide={slide_no}", "slide",
                                 {"slide_number": slide_no, "content_regions": regions}, "0" * 64))
        if len(blocks) >= MAX_BLOCKS:
            break
    if not blocks:
        raise IngestionError("PPTX contains no readable slide text")
    if len(blocks) >= MAX_BLOCKS and len(prs.slides) > MAX_BLOCKS:
        blocks[-1]["status"] = "TRUNCATED"
        blocks[-1]["metadata"]["truncation_reason"] = "maximum_pptx_slides_reached"
    return blocks


def _extract_delimited(text: str, filename: str, fmt: str) -> list[dict]:
    delimiter = "\t" if fmt == "tsv" else ","
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        rows = []
        for row_number, row in enumerate(reader, start=1):
            if len(row) > MAX_TABLE_COLUMNS:
                raise IngestionError("delimited document exceeds the column limit")
            rows.append(row)
            if len(rows) > MAX_TABLE_ROWS:
                raise IngestionError("delimited document exceeds the row limit")
    except csv.Error as exc:
        raise IngestionError(f"malformed delimited text: {str(exc)[:180]}") from None
    if not rows:
        raise IngestionError("delimited document is empty")
    width = max(map(len, rows))
    if width == 0:
        raise IngestionError("delimited document contains no columns")
    # Formula-like fields remain inert strings. No spreadsheet engine is invoked.
    formula_cells = sum(1 for row in rows for cell in row if cell.lstrip().startswith(("=", "+", "-", "@")))
    blocks = []
    batch = 250
    for offset in range(0, len(rows), batch):
        subset = rows[offset:offset + batch]
        buf = io.StringIO()
        writer = csv.writer(buf, delimiter=delimiter, lineterminator="\n")
        writer.writerows(subset)
        start, end = offset + 1, offset + len(subset)
        blocks.append(_block(buf.getvalue(), f"rows={start}-{end}", "table_rows",
                             {"row_start": start, "row_end": end, "column_count": width,
                              "delimiter": "TAB" if delimiter == "\t" else "COMMA",
                              "formula_like_cells_preserved_as_text": formula_cells}, "0" * 64))
        if len(blocks) >= MAX_BLOCKS:
            break
    return blocks


def _extract_json(text: str) -> list[dict]:
    try:
        value = json.loads(text, object_pairs_hook=_duplicate_rejecting_object,
                           parse_constant=lambda x: (_ for _ in ()).throw(IngestionError(f"invalid JSON constant {x}")))
    except IngestionError:
        raise
    except Exception as exc:
        raise IngestionError(f"malformed JSON: {type(exc).__name__}") from None
    _json_limits(value)
    if isinstance(value, dict):
        pieces = list(value.items()) or [("root", value)]
        blocks = []
        for index, (key, item) in enumerate(pieces[:MAX_BLOCKS], start=1):
            rendered = json.dumps({key: item}, ensure_ascii=False, indent=2)
            blocks.append(_block(rendered, f"json_path=$.{key}", "json_member",
                                 {"json_path": f"$.{key}", "root_type": "object"}, "0" * 64))
        if len(pieces) > MAX_BLOCKS:
            blocks[-1]["status"] = "TRUNCATED"
            blocks[-1]["metadata"]["truncation_reason"] = "maximum_json_blocks_reached"
        return blocks
    if isinstance(value, list):
        blocks = []
        for offset in range(0, len(value), 100):
            rendered = json.dumps(value[offset:offset + 100], ensure_ascii=False, indent=2)
            blocks.append(_block(rendered, f"json_array_items={offset}-{min(offset+99,len(value)-1)}",
                                 "json_array", {"item_start": offset, "item_end": min(offset+99, len(value)-1),
                                                 "root_type": "array"}, "0" * 64))
            if len(blocks) >= MAX_BLOCKS:
                break
        if len(value) > MAX_BLOCKS * 100 and blocks:
            blocks[-1]["status"] = "TRUNCATED"
            blocks[-1]["metadata"]["truncation_reason"] = "maximum_json_blocks_reached"
        return blocks or [_block("[]", "json_array_items=empty", "json_array", {"root_type": "array"}, "0" * 64)]
    return [_block(json.dumps(value, ensure_ascii=False), "json_path=$", "json_scalar", {"root_type": "scalar"}, "0" * 64)]


def _extract_jsonl(text: str) -> list[dict]:
    lines = text.splitlines()
    if not lines:
        raise IngestionError("JSONL document is empty")
    blocks, batch = [], []
    start = 1
    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line, object_pairs_hook=_duplicate_rejecting_object,
                               parse_constant=lambda x: (_ for _ in ()).throw(IngestionError(f"invalid JSON constant {x}")))
            _json_limits(value)
        except IngestionError:
            raise
        except Exception:
            raise IngestionError(f"malformed JSONL at line {line_no}") from None
        batch.append(line)
        if len(batch) >= 100:
            blocks.append(_block("\n".join(batch), f"lines={start}-{line_no}", "jsonl_records",
                                 {"line_start": start, "line_end": line_no}, "0" * 64))
            batch, start = [], line_no + 1
            if len(blocks) >= MAX_BLOCKS:
                blocks[-1]["status"] = "TRUNCATED"
                blocks[-1]["metadata"]["truncation_reason"] = "maximum_jsonl_blocks_reached"
                break
    if batch and len(blocks) < MAX_BLOCKS:
        end = start + len(batch) - 1
        blocks.append(_block("\n".join(batch), f"lines={start}-{end}", "jsonl_records",
                             {"line_start": start, "line_end": end}, "0" * 64))
    if not blocks:
        raise IngestionError("JSONL document contains no records")
    return blocks


def _inspect_pdf(data: bytes) -> dict:
    """Inspect PDF object references for embedded attachments and active actions.

    The walk is bounded and follows PDF object references only; it never runs
    JavaScript, launches attachments, follows URLs, or opens embedded files.
    """
    try:
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise IngestionError("encrypted PDFs are not supported; upload an unlocked copy")
        root = reader.trailer.get("/Root")
        if hasattr(root, "get_object"):
            root = root.get_object()
        names = root.get("/Names") if root else None
        if hasattr(names, "get_object"):
            names = names.get_object()
        embedded_tree = names.get("/EmbeddedFiles") if names else None
        embedded_names = []
        if embedded_tree:
            if hasattr(embedded_tree, "get_object"):
                embedded_tree = embedded_tree.get_object()
            pending = [embedded_tree]
            visited = set()
            while pending and len(embedded_names) < 100:
                node = pending.pop()
                if hasattr(node, "get_object"):
                    node = node.get_object()
                marker = id(node)
                if marker in visited:
                    continue
                visited.add(marker)
                kids = node.get("/Kids", []) if hasattr(node, "get") else []
                pending.extend(list(kids or []))
                pairs = node.get("/Names", []) if hasattr(node, "get") else []
                for idx in range(0, len(pairs), 2):
                    embedded_names.append(str(pairs[idx])[:240])

        risky_actions = {"/JavaScript", "/Launch", "/GoToE", "/SubmitForm", "/ImportData", "/Rendition"}
        active_actions: list[str] = []
        visited_objects: set[int] = set()
        node_count = [0]

        def walk(obj, path: str, depth: int = 0):
            if obj is None or depth > 32 or node_count[0] >= 20_000:
                return
            if hasattr(obj, "get_object"):
                try:
                    obj = obj.get_object()
                except Exception:
                    return
            marker = id(obj)
            if marker in visited_objects:
                return
            if isinstance(obj, (dict, list, tuple)) or hasattr(obj, "items"):
                visited_objects.add(marker)
            node_count[0] += 1
            if hasattr(obj, "get"):
                action_type = str(obj.get("/S", ""))
                if action_type in risky_actions:
                    active_actions.append(f"{path}:{action_type}")
                if "/JavaScript" in obj and path.find("/Names") >= 0:
                    active_actions.append(f"{path}:/JavaScript-name-tree")
                if str(obj.get("/Subtype", "")) == "/RichMedia":
                    active_actions.append(f"{path}:/RichMedia")
                for key, value in list(obj.items()):
                    # Focus descent on executable/action-bearing catalog objects,
                    # annotations and embedded-file references; other dictionaries
                    # are still boundedly traversed to find indirect action refs.
                    walk(value, f"{path}/{key}", depth + 1)
            elif isinstance(obj, (list, tuple)):
                for index, value in enumerate(obj[:2000]):
                    walk(value, f"{path}[{index}]", depth + 1)

        # The catalog walk catches /OpenAction, /AA, JavaScript name trees,
        # document-level actions and embedded object dictionaries.
        walk(root, "catalog")
        for page_no, page in enumerate(reader.pages, start=1):
            walk(page.get("/AA"), f"page:{page_no}:/AA")
            annots = page.get("/Annots", []) or []
            for annot_no, annot in enumerate(annots, start=1):
                walk(annot, f"page:{page_no}:annotation:{annot_no}")
        suspicious = [name for name in embedded_names
                      if Path(name.strip("()\\")).suffix.lower() in {".exe", ".dll", ".js", ".vbs", ".bat", ".cmd", ".ps1", ".scr"}]
        return {"embedded_files": embedded_names, "active_actions": sorted(set(active_actions))[:100],
                "suspicious_embedded_files": suspicious,
                "pdf_objects_inspected": node_count[0], "pdf_object_scan_truncated": node_count[0] >= 20_000}
    except IngestionError:
        raise
    except Exception as exc:
        raise IngestionError(f"PDF security inspection failed: {type(exc).__name__}") from None


def _detect_format(data: bytes, filename: str, content_type: str | None) -> str:
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise IngestionError(f"unsupported file extension: {ext or '(none)'}")
    if ext == ".pdf":
        if not data.startswith(b"%PDF-"):
            raise IngestionError("file signature does not match the PDF extension")
        if content_type and content_type not in {"application/pdf", "application/octet-stream", "binary/octet-stream"}:
            raise IngestionError("declared MIME type does not match the PDF extension")
        return "pdf"
    if ext in {".docx", ".pptx", ".xlsx"}:
        if not data.startswith(b"PK\x03\x04"):
            raise IngestionError("office file signature does not match its extension")
        if content_type and content_type not in {OFFICE_MIME[ext], "application/octet-stream", "binary/octet-stream"}:
            raise IngestionError("declared MIME type does not match the office document extension")
        return ext[1:]
    if b"\x00" in data[:8192]:
        raise IngestionError("binary content is not accepted for this text format")
    try:
        data.decode("utf-8-sig", errors="strict")
    except UnicodeDecodeError:
        raise IngestionError("text document must use UTF-8 encoding") from None
    allowed_mime = {
        ".csv": {"text/csv", "application/csv", "application/vnd.ms-excel", "text/plain"},
        ".tsv": {"text/tab-separated-values", "text/plain"},
        ".json": {"application/json", "text/json", "text/plain"},
        ".jsonl": {"application/json", "application/x-ndjson", "application/jsonl", "text/plain"},
        ".md": {"text/markdown", "text/plain"}, ".markdown": {"text/markdown", "text/plain"},
        ".txt": {"text/plain"}, ".text": {"text/plain"},
        ".xml": {"application/xml", "text/xml", "text/plain"},
        ".html": {"text/html", "text/plain"}, ".htm": {"text/html", "text/plain"},
        ".py": {"text/x-python", "text/python", "text/plain"},
        ".js": {"text/javascript", "application/javascript", "text/plain"},
        ".jsx": {"text/jsx", "text/javascript", "application/javascript", "text/plain"},
        ".ts": {"text/typescript", "application/typescript", "text/plain"},
        ".tsx": {"text/tsx", "text/typescript", "application/typescript", "text/plain"},
        ".sh": {"application/x-sh", "text/x-shellscript", "text/plain"},
        ".sql": {"application/sql", "text/sql", "text/plain"},
    }
    expected = mimetypes.guess_type(filename)[0]
    if ext not in allowed_mime and expected:
        allowed_mime[ext] = {expected, "text/plain"}
    if content_type and content_type not in {"application/octet-stream", "binary/octet-stream"}:
        choices = allowed_mime.get(ext, {expected, "text/plain"})
        if content_type not in choices:
            raise IngestionError("declared MIME type does not match the filename extension")
    return ext.lstrip(".")


def ingest_document(data: bytes, filename: str, content_type: str | None = None,
                    perform_ocr: bool = False) -> dict:
    if not isinstance(data, bytes) or not data:
        raise IngestionError("uploaded file is empty")
    ext = Path(filename or "").suffix.lower()
    byte_limit = MAX_PDF_BYTES if ext == ".pdf" else MAX_UPLOAD_BYTES
    if len(data) > byte_limit:
        raise IngestionError(f"upload exceeds the {byte_limit // (1024 * 1024)} MB size limit")
    clean_name = _safe_filename(filename)
    fmt = _detect_format(data, clean_name, content_type)
    file_hash = hashlib.sha256(data).hexdigest()
    scanner = _scan_with_clamav(data, clean_name)
    quarantine_reasons = []
    if scanner["status"] == "INFECTED":
        quarantine_reasons.append("MALWARE_DETECTED")
    if scanner["status"] == "ERROR" or (scanner["status"] == "UNAVAILABLE" and scanner.get("required")):
        quarantine_reasons.append("MALWARE_SCAN_UNAVAILABLE")
    archive_meta = {}
    if fmt == "pdf":
        archive_meta = _inspect_pdf(data)
        if archive_meta.get("active_actions") or archive_meta.get("suspicious_embedded_files"):
            quarantine_reasons.append("ACTIVE_OR_SUSPICIOUS_PDF_CONTENT")
    if fmt in {"docx", "pptx", "xlsx"}:
        archive_meta = _inspect_office_archive(data, "." + fmt)
        if archive_meta.get("macro_objects") or archive_meta.get("suspicious_members"):
            quarantine_reasons.append("ACTIVE_OR_SUSPICIOUS_EMBEDDED_CONTENT")
    if quarantine_reasons:
        now = datetime.now(timezone.utc).isoformat()
        empty = ""
        return {"filename": clean_name, "format": fmt, "file_sha256": file_hash,
                "uploaded_at": now, "scan": scanner, "quarantined": True,
                "quarantine_reasons": quarantine_reasons,
                "blocks": [{"text": empty, "ref": "quarantine", "kind": "quarantined_upload",
                    "status": "QUARANTINED", "source_sha256": file_hash,
                    "content_sha256": hashlib.sha256(b"").hexdigest(),
                    "metadata": {"filename": clean_name, "document_type": fmt.upper(),
                        "original_file_sha256": file_hash, "uploaded_at": now,
                        "malware_scan": scanner, "quarantine_reasons": quarantine_reasons,
                        **archive_meta}}]}
    try:
        if fmt == "pdf":
            extracted = extract_pdf(data, clean_name)
            blocks = []
            for page in extracted["pages"]:
                blocks.append({"text": page["text"], "ref": f"page={page['page_number']}",
                    "kind": "pdf_page", "status": page["status"],
                    "source_sha256": page["source_sha256"], "content_sha256": page["content_sha256"],
                    "metadata": page["metadata"]})
            if perform_ocr:
                from probatum.context.ocr import ocr_pdf_pages
                blocks = ocr_pdf_pages(data, blocks)
        elif fmt == "docx":
            blocks = _extract_docx(data)
        elif fmt == "pptx":
            blocks = _extract_pptx(data)
        elif fmt == "xlsx":
            blocks = _extract_xlsx(data)
        else:
            text = data.decode("utf-8-sig", errors="strict")
            if fmt in {"csv", "tsv"}:
                blocks = _extract_delimited(text, clean_name, fmt)
            elif fmt == "json":
                blocks = _extract_json(text)
            elif fmt == "jsonl":
                blocks = _extract_jsonl(text)
            elif fmt in {"md", "markdown"}:
                blocks = _text_blocks(text, "markdown")
            else:
                blocks = _text_blocks(text, fmt)
    except IngestionError:
        raise
    except ExtractionError as exc:
        raise IngestionError(str(exc)) from None
    except Exception as exc:
        # Parser exceptions are isolated and never leak raw document contents.
        raise IngestionError(f"document parser failed: {type(exc).__name__}") from None
    now = datetime.now(timezone.utc).isoformat()
    base = {"uploaded_at": now, "original_file_sha256": file_hash,
            "declared_content_type": content_type, "malware_scan": scanner,
            "embedded_objects_inspected": archive_meta.get("embedded_objects", archive_meta.get("embedded_files", [])),
            "macro_objects": archive_meta.get("macro_objects", []),
            "external_relationships": archive_meta.get("external_relationships", []),
            "pdf_active_actions": archive_meta.get("active_actions", []),
            "suspicious_embedded_files": archive_meta.get("suspicious_embedded_files", [])}
    final_blocks = _limit_blocks(blocks, clean_name, file_hash, fmt, base)
    for block in final_blocks:
        block["metadata"].setdefault("extractor", f"probatum-{fmt}-extractor")
        block["metadata"].setdefault("extractor_version", "0.18.0-alpha.1")
        block["metadata"].setdefault("malware_scan_status", scanner["status"])
        embedded = archive_meta.get("embedded_objects") or archive_meta.get("embedded_files")
        if embedded:
            block["metadata"]["embedded_object_inspection"] = "DETECTED_NOT_EXECUTED"
        if archive_meta.get("external_relationships"):
            block["metadata"]["external_relationships_not_followed"] = archive_meta["external_relationships"]
        if fmt == "pdf" and archive_meta.get("active_actions"):
            block["metadata"]["active_pdf_actions_not_executed"] = archive_meta["active_actions"]
    return {"filename": clean_name, "format": fmt, "file_sha256": file_hash,
            "uploaded_at": now, "scan": scanner, "quarantined": False,
            "limitations": (["Malware scanner was not configured; upload was structurally checked but not antivirus-scanned."]
                            if scanner["status"] == "NOT_CONFIGURED" else []),
            "blocks": final_blocks}
