"""Context collection (blueprint 6.3). Every source is snapshotted and hashed.
Retrieved content is data. The injection flag is a heuristic signal for the
user, not a defence; the real defence is that sources are never executed as
instructions and tools sit behind policy code (later).
"""
import hashlib
import re
from datetime import datetime, timezone
from enum import Enum

from pydantic import BaseModel
from probatum.observability.tracing import span
from probatum.observability.metrics import metrics

from probatum.contracts.domain import (ContextManifest, ContextRequirement, ContextRequirementSet,
                                  ContextPacket, ContextPacketSource)
from probatum.contracts.intent import IntentContract

from probatum.kernel.state import IllegalTransition
from probatum.kernel.store import Store
from probatum.kernel.tasks import carry, task_from
from probatum.tools.search import Search
from probatum.tools.broker import ToolBroker
from probatum.context.extractors import extract_pdf, ExtractionError
from probatum.context.ingestion import ingest_document, IngestionError, MAX_BLOCKS
from probatum.context.planner import ContextPlanner
from probatum.context.retrieval import rank_sources
from probatum.context.sufficiency import assess_context
from probatum.kernel.budget import model_usage_context

MAX_CHARS, MAX_SOURCES, MAX_SEARCHES = 200_000, 250, 8
MAX_TASK_SOURCE_CHARS = 2_000_000
CONTEXT_PLANNER = ContextPlanner()
INJECTION = re.compile(r"ignore (all |any )?(previous|prior|above) instructions|disregard .{0,40}instructions|"
                       r"you are now |reveal .{0,30}(key|password|token|system prompt)", re.I)


class Disposition(str, Enum):
    SUFFICIENT = "SUFFICIENT"
    SUFFICIENT_WITH_LIMITS = "SUFFICIENT_WITH_LIMITS"
    INSUFFICIENT = "INSUFFICIENT"
    NEEDS_USER_INPUT = "NEEDS_USER_INPUT"


Manifest = ContextManifest


def _select_context_ranges(sources: list[dict], contract: dict, budget: int):
    """Select immutable source ranges under a deterministic per-task character budget."""
    from probatum.context.retrieval import rank_sources
    usable = [row for row in sources if row.get("extraction_status") in {"OK", "TRUNCATED", "OCR_COMPLETED"}
              and str(row.get("text", "")).strip()]
    query = " ".join([str(contract.get("desired_outcome", "")),
                      *[str(c.get("text", "")) for c in contract.get("acceptance_criteria", []) if isinstance(c, dict)],
                      *[str(x) for x in contract.get("must_preserve", [])]])[:8000]
    ranking_rows = [{**row, "extraction_status": "OK" if row.get("extraction_status") == "OCR_COMPLETED" else row.get("extraction_status")}
                    for row in usable]
    ranked = rank_sources(query, ranking_rows, limit=len(ranking_rows))
    scores = {str(row.get("source_id")): float(row.get("score", 0)) for row in ranked}
    ordered = sorted(usable, key=lambda row: (scores.get(str(row.get("source_id")), 0),
                     -int(row.get("source_id") or 0)), reverse=True)
    selected, clipped_ids, remaining = [], [], max(0, int(budget))
    for row in ordered:
        if remaining <= 0:
            clipped_ids.append(row.get("source_id")); continue
        original_len = min(len(str(row.get("text", ""))), int(row.get("chars") or len(str(row.get("text", "")))))
        take = min(original_len, remaining)
        if take <= 0:
            continue
        source_range = ContextPacketSource(source_id=row["source_id"], ref=row["ref"], sha256=row["sha256"],
            extraction_status=row.get("extraction_status", "UNKNOWN"), char_start=0, char_end=take)
        selected.append(source_range)
        remaining -= take
        if take < original_len:
            clipped_ids.append(row.get("source_id"))
    selected.sort(key=lambda item: (str(item.source_id)))
    return selected, clipped_ids, sum(item.char_end - item.char_start for item in selected)


class LimitReached(Exception):
    pass


class Context:
    def __init__(self, store: Store, search: Search | None = None, memory=None,
                 tool_broker: ToolBroker | None = None, context_model=None):
        self.store, self.search, self.memory = store, search, memory
        self.tool_broker = tool_broker or ToolBroker(store, search)
        self.context_model = context_model

    def _open(self, task_id: str) -> dict:
        rec = self.store.get(task_id)
        if rec["state"] == "INTENT_CONFIRMED":
            self._move(rec, "CONTEXT_COLLECTING", "first source")
            rec = self.store.get(task_id)
        elif rec["state"] == "CONTEXT_INSUFFICIENT":
            self._move(rec, "CONTEXT_COLLECTING", "more context added")
            rec = self.store.get(task_id)
        if rec["state"] != "CONTEXT_COLLECTING":
            raise IllegalTransition(f"cannot add context in {rec['state']}")
        return rec

    def _consume_retrieval_quota(self, task_id: str, units: int = 1) -> None:
        task = self.store.get(task_id)
        self.store.consume_usage(str(task.get("tenant_id", f"tenant:{task.get('owner_id','local-user')}")),
                                 str(task.get("owner_id", "local-user")), "retrieval_units", count=units)

    def _move(self, rec: dict, to: str, reason: str, **changes) -> None:
        task = task_from(rec)
        task.move(to, reason)
        self.store.save(rec["task_id"], rec["version"], task.state, carry(rec, **changes), reason)

    def _ensure_task_source_budget(self, task_id: str, incoming_chars: int) -> None:
        current = sum(int(row.get("chars") or 0) for row in self.store.sources(task_id))
        if current + max(0, int(incoming_chars)) > MAX_TASK_SOURCE_CHARS:
            raise LimitReached(f"task source content exceeds the {MAX_TASK_SOURCE_CHARS:,}-character aggregate limit")

    def _add(self, task_id, kind, ref, text, trust, status, metadata: dict | None = None,
             source_sha: str | None = None) -> bool:
        if len(self.store.sources(task_id)) >= MAX_SOURCES:
            raise LimitReached(f"at most {MAX_SOURCES} sources per task")
        self._ensure_task_source_budget(task_id, len(text))
        flags = ["possible_injection"] if INJECTION.search(text) else []
        snapshot = text[:MAX_CHARS]
        sha = source_sha or hashlib.sha256(snapshot.encode()).hexdigest()
        added = self.store.add_source(task_id, kind, ref, sha, snapshot, trust, status, flags, metadata)
        if added:
            metrics.increment("probatum_usage_units_total", amount=max(1, min(len(snapshot.encode("utf-8")), 1_000_000)), resource="storage_bytes", result="success")
        return added

    def add_snapshot(self, task_id: str, kind: str, ref: str, text: str, trust: str,
                     status: str = "OK") -> dict:
        """Rehydrate a previously captured source snapshot for isolated workflow tests.

        This internal compatibility path accepts already-extracted text only; it
        does not parse files, follow document relationships, or execute content.
        PDF page snapshots receive the same composite identity expected by the
        deterministic source-integrity auditor.
        """
        self._open(task_id)
        import re
        allowed_status = {"OK", "TRUNCATED", "OCR_REQUIRED", "OCR_COMPLETED", "OCR_FAILED",
                          "EXTRACTION_FAILED", "QUARANTINED", "NOT_EXTRACTED_LIMIT"}
        if status not in allowed_status:
            raise ValueError("unsupported snapshot extraction status")
        snapshot = str(text)[:MAX_CHARS]
        if len(str(text)) > MAX_CHARS and status == "OK":
            status = "TRUNCATED"
        metadata = {"origin": "REPLAYED_SOURCE_SNAPSHOT", "snapshot_replayed": True,
                    "source_block_ref": str(ref)[:240]}
        digest = hashlib.sha256(snapshot.encode("utf-8")).hexdigest()
        if kind == "pdf_page":
            match = re.search(r"#page=(\d+)$", str(ref))
            page_number = int(match.group(1)) if match else 1
            pdf_hash = hashlib.sha256(("replayed-pdf:" + str(ref)).encode()).hexdigest()
            metadata.update({"pdf_sha256": pdf_hash, "page_number": page_number,
                             "page_content_sha256": digest, "total_pages": page_number,
                             "original_file_sha256": pdf_hash})
            digest = hashlib.sha256(f"{pdf_hash}:{page_number}:{digest}".encode()).hexdigest()
        added = self._add(task_id, kind, str(ref), snapshot, trust, status, metadata, digest)
        return {"added": added, "sources": len(self.store.sources(task_id)),
                "source_sha256": digest, "content_sha256": hashlib.sha256(snapshot.encode()).hexdigest()}

    def add_file(self, task_id: str, filename: str, text: str) -> dict:
        self._open(task_id)
        if not filename.lower().endswith((".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".py", ".js", ".ts", ".tsx", ".jsx", ".html", ".xml", ".toml", ".ini", ".sql", ".sh")):
            raise ValueError("supported text files: .txt, .md, .csv, .tsv, .json, .jsonl, .yaml, .yml, .py, .js, .ts, .tsx, .jsx, .html, .xml, .toml, .ini, .sql and .sh; binary/PDF extraction is not enabled")
        status = "OK" if len(text) <= MAX_CHARS else "TRUNCATED"
        added = self._add(task_id, "file", filename, text, "user_provided", status)
        return {"added": added, "sources": len(self.store.sources(task_id))}

    def add_upload(self, task_id: str, filename: str, data: bytes,
                   content_type: str | None = None, perform_ocr: bool = False) -> dict:
        """Ingest a bounded supported document and persist structural source blocks."""
        self._open(task_id)
        if len(self.store.sources(task_id)) >= MAX_SOURCES:
            raise LimitReached(f"at most {MAX_SOURCES} sources per task")
        try:
            result = ingest_document(data, filename, content_type, perform_ocr=perform_ocr)
        except IngestionError as exc:
            raise ValueError(str(exc)) from None
        blocks = result["blocks"]
        existing = len(self.store.sources(task_id))
        if existing + len(blocks) > MAX_SOURCES:
            raise LimitReached(f"document creates {len(blocks)} source blocks; at most {MAX_SOURCES - existing} additional records are available")
        # Preflight the aggregate character budget before persisting any block so
        # a multi-block upload cannot leave a partially imported document.
        self._ensure_task_source_budget(task_id, sum(len(str(block.get("text", ""))) for block in blocks))
        inserted, rows = 0, []
        for block in blocks:
            text = str(block.get("text", ""))
            status = str(block.get("status", "EXTRACTION_FAILED"))
            metadata = {**(block.get("metadata") or {}),
                        "origin": "USER_UPLOADED_DOCUMENT", "source_format": result["format"],
                        "source_block_kind": block.get("kind"),
                        "source_block_ref": block.get("ref"),
                        "original_file_sha256": result["file_sha256"]}
            # OCR is a new derived observation, not an in-place mutation of the
            # immutable native-text/OCR_REQUIRED page snapshot. Give OCR results
            # their own ref and explicit lineage so repeated OCR passes remain
            # auditable and INSERT OR IGNORE cannot discard the recognized text.
            digest = str(block.get("source_sha256") or hashlib.sha256(text.encode()).hexdigest())
            block_ref = str(block.get("ref", "block=1"))
            if metadata.get("ocr_performed"):
                metadata["derived_from_block_ref"] = block_ref
                block_ref = f"{block_ref}#ocr={digest[:12]}"
            flags = []
            if text and INJECTION.search(text):
                flags.append("possible_injection")
            if result["scan"].get("status") == "NOT_CONFIGURED":
                flags.append("malware_scan_not_configured")
            if result.get("quarantined"):
                flags.extend(result.get("quarantine_reasons", []))
            ref = f"{result['filename']}#{block_ref}"
            was_added = self.store.add_source(task_id, str(block.get("kind", "file")), ref, digest,
                                              text, "user_provided", status, flags, metadata)
            inserted += int(was_added)
            rows.append({"ref": ref, "kind": block.get("kind"), "status": status,
                         "chars": len(text), "sha256": digest, "added": was_added,
                         "metadata": metadata})
        source_ids = {row["ref"]: row.get("source_id") for row in self.store.sources(task_id)}
        for row in rows:
            row["source_id"] = source_ids.get(row["ref"])
        return {"added": inserted, "sources": len(self.store.sources(task_id)),
                "filename": result["filename"], "format": result["format"],
                "file_sha256": result["file_sha256"], "uploaded_at": result["uploaded_at"],
                "malware_scan": result["scan"], "quarantined": result.get("quarantined", False),
                "quarantine_reasons": result.get("quarantine_reasons", []),
                "limitations": result.get("limitations", []),
                "blocks": [{k: row[k] for k in ("source_id", "ref", "kind", "status", "chars", "sha256", "added")} for row in rows],
                "ocr_required_refs": [row["ref"] for row in rows if row["status"] == "OCR_REQUIRED"],
                "ocr_failed_refs": [row["ref"] for row in rows if row["status"] == "OCR_FAILED"]}

    def add_pdf(self, task_id: str, filename: str, data: bytes,
                content_type: str | None = "application/pdf") -> dict:
        """Compatibility wrapper over the unified secure document-ingestion path."""
        result = self.add_upload(task_id, filename, data, content_type, perform_ocr=False)
        pages = []
        for block in result.get("blocks", []):
            metadata = next((row.get("metadata", {}) for row in self.store.sources(task_id)
                             if row.get("source_id") == block.get("source_id")), {})
            page_number = metadata.get("page_number")
            if page_number is None:
                continue
            pages.append({"page_number": int(page_number), "status": block["status"],
                          "source_id": block.get("source_id"), "content_sha256": metadata.get("page_content_sha256")})
        return {"added": result["added"], "filename": result["filename"],
                "pdf_sha256": result["file_sha256"], "total_pages": len(pages), "pages": pages,
                "ocr_required_pages": [p["page_number"] for p in pages if p["status"] == "OCR_REQUIRED"],
                "quarantined": result.get("quarantined", False),
                "quarantine_reasons": result.get("quarantine_reasons", []),
                "malware_scan": result.get("malware_scan"),
                "limitations": result.get("limitations", [])}

    def import_retrieved(self, task_id: str, ranked_items: list[dict], query_sha256: str) -> dict:
        """Copy selected project-library snapshots into this task's immutable context.

        Task-local sources are already attached and are never duplicated. Project
        sources are re-snapshotted with source-library identity, hash and retrieval
        explanation so future task audits do not depend on a mutable library row.
        """
        self._open(task_id)
        imported, already_present = [], []
        for item in ranked_items:
            if item.get("source_scope") == "TASK":
                already_present.append(item.get("ref"))
                continue
            if item.get("source_scope") not in {"PROJECT", "TASK_HISTORY"}:
                continue
            source_scope = item.get("source_scope")
            source_id = str(item.get("source_id") or "")
            if not source_id:
                continue
            if source_scope == "PROJECT":
                project_ref = str(item.get("project_ref") or "")
                if not project_ref:
                    continue
                provenance = {"source_library": "PROJECT", "project_ref": project_ref,
                              "project_source_id": source_id}
                ref = f"project:{project_ref}/{source_id}/{item.get('ref', 'document')}"
                kind = "project_library"
            else:
                source_task_id = str(item.get("source_task_id") or "")
                if not source_task_id:
                    continue
                provenance = {"source_library": "TASK_HISTORY", "source_task_id": source_task_id,
                              "source_task_source_id": source_id,
                              "authorization": "explicit_user_selected_task_ref"}
                ref = f"task-history:{source_task_id}/{source_id}/{item.get('ref', 'source')}"
                kind = "task_history_snapshot"
            provenance.update({
                "source_sha256": item.get("sha256"),
                "retrieval_query_sha256": query_sha256,
                "retrieval_method": item.get("retrieval_method"),
                "retrieval_score": item.get("score"),
                "lexical_score": item.get("lexical_score"),
                "semantic_similarity": item.get("semantic_similarity"),
            })
            was_added = self._add(task_id, kind, ref, str(item.get("text", "")),
                                  item.get("trust_class") or "user_provided",
                                  item.get("extraction_status") or "OK",
                                  metadata={**(item.get("metadata") or {}), "source_provenance": provenance},
                                  source_sha=item.get("sha256"))
            imported.append({"ref": ref, "added": was_added, "source_sha256": item.get("sha256"),
                             "source_scope": source_scope, "retrieval_score": item.get("score"),
                             "retrieval_method": item.get("retrieval_method")})
        rec = self.store.get(task_id)
        history = list(rec.get("source_index_retrieval_history", []))
        history.append({"query_sha256": query_sha256, "imported": imported,
                        "already_in_task": already_present,
                        "retrieval_method": ranked_items[0].get("retrieval_method") if ranked_items else "NO_RESULTS",
                        "source_scopes": sorted({str(x.get("source_scope")) for x in ranked_items})})
        self.store.save(task_id, rec["version"], rec["state"],
                        carry(rec, source_index_retrieval_history=history[-20:]), "project/task sources retrieved")
        self.store.append_event(task_id, "CONTEXT_RETRIEVAL_COMPLETED", "SYSTEM", "source_retriever",
                                {"query_sha256": query_sha256, "imported_count": len(imported),
                                 "imported_scopes": sorted({str(x.get("source_scope")) for x in imported}),
                                 "already_in_task_count": len(already_present)})
        return {"imported": imported, "already_in_task": already_present}

    def run_search(self, task_id: str, query: str, principal, idempotency_key: str | None = None) -> dict:
        self._open(task_id)
        if not self.search:
            raise ValueError("web search is not configured")
        self._consume_retrieval_quota(task_id)
        if self.store.log_search(task_id, query) > MAX_SEARCHES:
            raise LimitReached(f"at most {MAX_SEARCHES} searches per task")
        added = 0
        try:
            with span("tool.call", task_id=task_id, tool_id="web_search"):
                hits = self.tool_broker.web_search(task_id, query, principal=principal, idempotency_key=idempotency_key)
            metrics.increment("probatum_usage_units_total", resource="retrieval_units", result="success")
        except Exception:
            metrics.increment("probatum_events_total", event="tool_failure", result="failure")
            raise
        for h in hits:
            metadata = {"origin": "PUBLIC_WEB_SEARCH", "title": h.title,
                        "retrieved_at": datetime.now(timezone.utc).isoformat(),
                        "retrieval_method": "USER_INITIATED_WEB_SEARCH",
                        "content_mode": "FULL_PAGE_CONTENT" if h.full else "SEARCH_SNIPPET_ONLY",
                        "published_at": None}
            added += self._add(task_id, "web", h.url, h.text, "untrusted_web",
                               "OK" if h.full else "SNIPPET_ONLY", metadata=metadata)
        return {"added": added, "sources": len(self.store.sources(task_id))}

    def run_fetch(self, task_id: str, url: str, principal, idempotency_key: str | None = None) -> dict:
        """Retrieve one user-selected public web page through the controlled tool broker."""
        self._open(task_id)
        self._consume_retrieval_quota(task_id)
        if self.store.log_search(task_id, "fetch:" + hashlib.sha256(url.encode()).hexdigest()) > MAX_SEARCHES:
            raise LimitReached(f"at most {MAX_SEARCHES} web retrieval operations per task")
        try:
            with span("tool.call", task_id=task_id, tool_id="web_fetch"):
                result = self.tool_broker.web_fetch(task_id, url, principal=principal, idempotency_key=idempotency_key)
            metrics.increment("probatum_usage_units_total", resource="retrieval_units", result="success")
        except Exception:
            metrics.increment("probatum_events_total", event="tool_failure", result="failure")
            raise
        page = result["output"]
        metadata = {"origin": "PUBLIC_WEB_FETCH", "title": page.get("url", url),
                    "retrieved_at": datetime.now(timezone.utc).isoformat(),
                    "retrieval_method": "USER_INITIATED_WEB_FETCH",
                    "content_mode": "FETCHED_PAGE_CONTENT", "content_type": page.get("content_type"),
                    "published_at": None, "tool_action_id": result.get("action_id"),
                    "tool_result_sha256": result.get("result_sha256")}
        added = self._add(task_id, "web", page["url"], page["text"], "untrusted_web", "OK", metadata=metadata)
        return {"added": added, "sources": len(self.store.sources(task_id)),
                "url": page["url"], "content_type": page["content_type"],
                "bytes_read": page["bytes_read"], "tool_action_id": result.get("action_id")}

    def finalize(self, task_id: str, missing: tuple[str, ...] = (), include_memory: bool = False, memory_manager=None,
                 memory_scopes: tuple[str, ...] = ("USER",), memory_scope_refs: dict[str, str] | None = None,
                 without_sources: bool = False) -> dict:
        with span("context.retrieve", task_id=task_id):
            return self._finalize_inner(task_id, missing, include_memory, memory_manager, memory_scopes,
                                        memory_scope_refs, without_sources)

    def _finalize_inner(self, task_id: str, missing: tuple[str, ...], include_memory: bool, memory_manager,
                        memory_scopes: tuple[str, ...], memory_scope_refs: dict[str, str] | None,
                        without_sources: bool = False) -> dict:
        rec = self.store.get(task_id)
        if rec["state"] != "CONTEXT_COLLECTING":
            raise IllegalTransition(f"cannot finalize context in {rec['state']}")
        # Persistent memory is opt-in per task. Query construction uses the
        # confirmed outcome and acceptance criteria, not only the raw prompt.
        # Retrieved memory is snapshotted with version/hash/scope provenance.
        memory_service = memory_manager or self.memory
        # A saved snapshot stays with the task, so only its owner may put memory in.
        if include_memory and memory_service is not None and \
                memory_service.owner_id != str(rec.get("owner_id") or "local-user"):
            raise PermissionError("only the task owner can include memory in a task")
        memory_retrieval = {"included": False, "retrieval_method": "NOT_REQUESTED", "items": [], "limitations": []}
        if include_memory and memory_service is not None:
            from probatum.kernel.task_budget import current_budget
            budget = current_budget()
            if budget: budget.consume("retrieval_units", 1)
            self._consume_retrieval_quota(task_id)
            contract_for_memory = rec.get("contract", {})
            query_parts = [rec["original_request"], str(contract_for_memory.get("desired_outcome", ""))]
            query_parts.extend(str(c.get("text", "")) for c in contract_for_memory.get("acceptance_criteria", []) if isinstance(c, dict))
            query_parts.extend(str(x) for x in contract_for_memory.get("must_preserve", []))
            query_parts.extend(str(x) for x in contract_for_memory.get("required_deliverables", []))
            memory_query = "\n".join(x for x in query_parts if x)
            memory_result = memory_service.search(memory_query, scopes=memory_scopes, scope_refs=memory_scope_refs)
            memory_retrieval = {"included": True, "query_sha256": hashlib.sha256(memory_query.encode()).hexdigest(),
                                "retrieval_method": memory_result["retrieval_method"],
                                "embedding_provider": memory_result.get("embedding_provider"),
                                "candidate_count": memory_result.get("candidate_count", 0),
                                "limitations": memory_result.get("limitations", []), "items": []}
            for item in memory_result["items"]:
                provenance = {"memory_id": item["id"], "memory_version": item["version"],
                    "scope": item["scope"], "scope_ref": item.get("scope_ref"),
                    "content_sha256": item["content_sha256"], "source_task_id": item.get("source_task_id"),
                    "source_provenance": item.get("provenance", {}),
                    "last_verified_at": item.get("last_verified_at"),
                    "retrieval_score": item.get("retrieval_score"),
                    "retrieval_method": item.get("retrieval_method"),
                    "conflict_status": item.get("conflict_status", "NONE")}
                ref = f"memory:{item['id']}@{item['version']}"
                inserted = self._add(task_id, "memory", ref, item["content"], "user_memory", "OK", metadata={"memory_provenance": provenance})
                memory_retrieval["items"].append({"ref": ref, "added": inserted,
                    "retrieval_score": item.get("retrieval_score"),
                    "retrieval_method": item.get("retrieval_method"),
                    "conflict_status": item.get("conflict_status", "NONE")})
        items = self.store.sources(task_id)
        usable = [i for i in items if i["extraction_status"] in ("OK", "TRUNCATED", "OCR_COMPLETED")]
        limits = []
        snippets = [i["ref"] for i in items if i["extraction_status"] == "SNIPPET_ONLY"]
        if snippets:
            limits.append(f"{len(snippets)} web source(s) returned only a snippet, so claims cannot be checked against the full page")
        if any(i["extraction_status"] == "TRUNCATED" for i in items):
            limits.append("at least one source was cut at the size limit")
        ocr_pages = [i["ref"] for i in items if i["extraction_status"] == "OCR_REQUIRED"]
        if ocr_pages:
            limits.append("OCR is required to read scanned/image-only PDF pages: " + ", ".join(ocr_pages[:10]))
        failed_pages = [i["ref"] for i in items if i["extraction_status"] in ("EXTRACTION_FAILED", "NOT_EXTRACTED_LIMIT", "OCR_FAILED", "QUARANTINED")]
        if failed_pages:
            limits.append("some PDF pages could not be extracted: " + ", ".join(failed_pages[:10]))
        if any("possible_injection" in (i.get("flags") or []) for i in items):
            limits.append("at least one source contains text that tries to give instructions; it is treated as data only")
        if any("malware_scan_not_configured" in (i.get("flags") or []) for i in items):
            limits.append("antivirus scanning was not configured; structural and parser checks were applied but malware scanning was not independently established")
        if any(i.get("extraction_status") == "QUARANTINED" for i in items):
            limits.append("at least one upload was quarantined and its content was not extracted")
        limits += [f"missing: {m}" for m in missing]
        # Criterion-specific source ranking is transparent and advisory.
        # It does not prove that a source semantically entails a requirement.
        contract = rec.get("contract", {})
        full_sources = self.store.sources(task_id, with_text=True)
        coverage, retrieval = {}, {}
        for criterion in contract.get("acceptance_criteria", []):
            cid = criterion.get("id", "unknown")
            query = str(criterion.get("text", "")) + " " + str(contract.get("desired_outcome", ""))
            ranked = rank_sources(query, full_sources, limit=8)
            retrieval[cid] = ranked
            words = {w for w in re.findall(r"[a-z0-9]{3,}", criterion.get("text", "").lower())}
            matched = sorted({term for source in ranked[:5] for term in source.get("matched_terms", [])})
            ratio = len(set(matched) & words) / max(1, len(words))
            coverage[cid] = {"matched_terms": matched, "term_coverage": round(ratio, 3),
                             "assessment": "POSSIBLE_MATCH" if ratio >= 0.15 else "LOW_OR_NO_MATCH",
                             "method": "BM25_INSPIRED_LEXICAL_RANKING"}
        semantic = {"status": "NOT_CONFIGURED", "method": "NONE", "assessments": [],
                    "limitations": ["Optional model-assisted context relevance review is not enabled."]}
        if self.context_model is not None and contract.get("acceptance_criteria"):
            try:
                task_owner = str(rec.get("owner_id") or "local-user")
                with model_usage_context(task_id, task_owner, str(rec.get("tenant_id") or f"tenant:{task_owner}")):
                    semantic = assess_context(self.context_model, contract, full_sources)
            except Exception as exc:
                semantic = {"status": "UNAVAILABLE", "method": "LLM_CONTEXT_RELEVANCE_REVIEW",
                            "assessments": [], "limitations": [f"Context relevance model unavailable: {type(exc).__name__}"]}
        # Compute an explicit criterion-by-criterion context coverage record.
        # Lexical candidate matches and model relevance opinions are not facts.
        semantic_by_id = {x["criterion_id"]: x for x in semantic.get("assessments", [])}
        criterion_rows = []
        mandatory = [c for c in contract.get("acceptance_criteria", []) if isinstance(c, dict) and c.get("mandatory", True)]
        for criterion in (c for c in contract.get("acceptance_criteria", []) if isinstance(c, dict)):
            cid, text = str(criterion.get("id", "unknown")), str(criterion.get("text", ""))
            ranked = retrieval.get(cid, [])
            candidates = [x for x in ranked if x.get("score", 0) > 0][:5]
            semantic_row = semantic_by_id.get(cid)
            criterion_rows.append({"criterion_id": cid, "criterion": text,
                "mandatory": bool(criterion.get("mandatory", True)),
                "lexical_candidate_status": "CANDIDATES_FOUND" if candidates else "NO_LEXICAL_CANDIDATES",
                "candidate_source_ids": [x.get("source_id") for x in candidates],
                "matched_terms": sorted({term for x in candidates for term in x.get("matched_terms", [])}),
                "semantic_relevance_status": semantic_row.get("status") if semantic_row else "NOT_ASSESSED",
                "semantic_source_ids": semantic_row.get("source_ids", []) if semantic_row else [],
                "rationale": semantic_row.get("rationale", "") if semantic_row else ""})
        mandatory_rows = [x for x in criterion_rows if x["mandatory"]]
        covered = sum(1 for x in mandatory_rows if x["lexical_candidate_status"] == "CANDIDATES_FOUND" or x["semantic_relevance_status"] == "SUPPORTED_BY_CONTEXT")
        unmatched = [x["criterion_id"] for x in mandatory_rows if x["lexical_candidate_status"] == "NO_LEXICAL_CANDIDATES" and x["semantic_relevance_status"] not in ("SUPPORTED_BY_CONTEXT", "PARTIAL")]
        if not usable:
            ctx_status, recommendation = "INSUFFICIENT", "DO_NOT_PROCEED"
        elif unmatched:
            ctx_status, recommendation = "REVIEW_REQUIRED", "PROCEED_ONLY_WITH_LIMITATIONS"
        elif semantic.get("status") == "ASSESSED":
            ctx_status, recommendation = "RELEVANCE_ASSESSED", "PROCEED_TO_EVIDENCE_VERIFICATION"
        else:
            ctx_status, recommendation = "LEXICAL_SCREEN_ONLY", "PROCEED_TO_EVIDENCE_VERIFICATION_WITH_LIMITS"
        context_sufficiency = {"status": ctx_status, "execution_recommendation": recommendation,
            "mandatory_criteria": len(mandatory_rows), "candidate_covered_criteria": covered,
            "candidate_coverage_ratio": round(covered / len(mandatory_rows), 3) if mandatory_rows else None,
            "unmatched_mandatory_criteria": unmatched, "criteria": criterion_rows,
            "method": "BM25_CANDIDATE_SCREEN" + ("_PLUS_LLM_RELEVANCE" if semantic.get("status") == "ASSESSED" else ""),
            "disclaimer": "Coverage measures whether context candidates were found. It does not establish factual truth, entailment, or task correctness."}
        # The semantic review remains advisory. It cannot make missing material
        # appear present or override extraction failures.
        disp = (Disposition.INSUFFICIENT if not usable
                else Disposition.SUFFICIENT_WITH_LIMITS if limits else Disposition.SUFFICIENT)
        created_at = datetime.now(timezone.utc).isoformat()
        m = Manifest(schema_version="2.0", created_at=created_at, items=items,
                     missing_items=list(missing), limitations=limits, context_coverage=coverage,
                     source_retrieval=retrieval, semantic_assessment=semantic,
                     memory_retrieval=memory_retrieval, context_sufficiency=context_sufficiency,
                     source_index_retrieval={"history": rec.get("source_index_retrieval_history", []),
                                             "scope": "task sources plus explicitly selected project_ref"},
                     sufficiency_disposition=disp)
        # Context planning derives requirements from the confirmed contract,
        # deterministic task family, pinned skill and registered capability manifests.
        intent = IntentContract.model_validate(rec["contract"])
        req_set, planning_evidence = CONTEXT_PLANNER.plan(
            rec, full_sources, include_memory=include_memory, memory_scopes=list(memory_scopes))
        source_ranges, truncated_source_ids, total_chars = _select_context_ranges(
            full_sources, contract, req_set.max_total_chars)
        source_ids = {str(row.source_id) for row in source_ranges}
        requirement_mappings = []
        for requirement in req_set.requirements:
            matches = [str(item["source_id"]) for item in items
                       if str(item.get("kind", "")) in requirement.accepted_source_types
                       and str(item.get("source_id")) in source_ids]
            requirement_mappings.append({"requirement_id": requirement.requirement_id,
                "mandatory": requirement.mandatory, "accepted_source_types": requirement.accepted_source_types,
                "matched_source_ids": matches,
                "status": "CANDIDATES_FOUND" if matches else ("NOT_APPLICABLE" if requirement.requirement_id == "original_user_request" else "NO_CANDIDATE")})
        missing_mandatory_context = [x["requirement_id"] for x in requirement_mappings
                                     if x["mandatory"] and x["status"] == "NO_CANDIDATE"]
        # Only applies when there is truly nothing to read; sources are never ignored.
        reasoning_only = without_sources and not usable
        if reasoning_only:
            limits.append("No sources were used. Facts in this answer were not checked against any evidence.")
            missing_mandatory_context = []
            for mapping in requirement_mappings:  # there is nothing to map by design
                if mapping["status"] == "NO_CANDIDATE":
                    mapping["status"] = "NOT_APPLICABLE"
            context_sufficiency.update({"status": "NO_SOURCES_BY_CHOICE", "without_sources": True, "unmatched_mandatory_criteria": [],
                                        "execution_recommendation": "PROCEED_ONLY_WITH_LIMITATIONS"})
            disp = Disposition.SUFFICIENT_WITH_LIMITS
        elif not usable:
            # No readable source at all is a hard insufficiency, not merely a
            # clarification request. NEEDS_USER_INPUT is reserved for a partial
            # context packet that still lacks a mandatory input.
            disp = Disposition.INSUFFICIENT
        elif missing_mandatory_context:
            disp = "NEEDS_USER_INPUT"
        elif limits:
            disp = Disposition.SUFFICIENT_WITH_LIMITS
        else:
            disp = Disposition.SUFFICIENT
        fidelity_records = [{"kind": "ORIGINAL_REQUEST_IMMUTABLE", "status": "PRESERVED",
                             "request_sha256": intent.original_request_hash},
                            {"kind": "CONFIRMED_INTENT_VERSION", "status": "BOUND",
                             "contract_id": intent.contract_id, "contract_version": intent.version},
                            {"kind": "MANDATORY_REQUIREMENT_MAPPING", "status": "RECORDED",
                             "requirement_ids": [x.requirement_id for x in req_set.requirements if x.mandatory]}]
        packet = ContextPacket(schema_version="2.0", packet_id=f"{task_id}:context-packet:{intent.version}",
            task_id=task_id, manifest_id=f"{task_id}:manifest:{intent.version}", created_at=created_at,
            source_ranges=source_ranges, total_chars=total_chars, max_total_chars=req_set.max_total_chars,
            truncated_source_ids=truncated_source_ids, requirement_mappings=requirement_mappings,
            fidelity_records=fidelity_records, limitations=list(limits))
        m = m.model_copy(update={"sufficiency_disposition": (disp.value if isinstance(disp, Disposition) else disp),
                                 "context_sufficiency": context_sufficiency})
        context_sufficiency["disposition"] = disp.value if isinstance(disp, Disposition) else disp
        context_sufficiency["missing_mandatory_context_requirements"] = missing_mandatory_context
        context_sufficiency["recommendation"] = ("REQUEST_USER_INPUT" if missing_mandatory_context
            else "PROCEED_WITH_LIMITATIONS" if disp == Disposition.SUFFICIENT_WITH_LIMITS
            else "PROCEED" if disp == Disposition.SUFFICIENT else "INSUFFICIENT")
        context_sufficiency["context_planning"] = planning_evidence
        to = "CONTEXT_INSUFFICIENT" if disp in (Disposition.INSUFFICIENT, "NEEDS_USER_INPUT") else "CONTEXT_READY"
        self._move(rec, to, f"manifest: {disp.value if isinstance(disp, Disposition) else disp}", manifest=m.model_dump(mode="json"),
                   context_requirement_set=req_set.model_dump(mode="json"),
                   context_packet=packet.model_dump(mode="json"))
        return self.store.get(task_id)
