"""Owner- and project-scoped semantic source retrieval.

This index covers source documents and evidence snapshots (task-local sources and
explicitly saved project-library documents). It is separate from persistent user
memory. Ranking is a retrieval heuristic only; it never verifies factual claims.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from probatum.context.embeddings import EmbeddingError, cosine_similarity
from probatum.context.retrieval import rank_sources
from probatum.kernel.store import Store

MAX_QUERY_CHARS = 8_000
MAX_DOCUMENT_EMBED_CHARS = 18_000
MAX_RETRIEVAL_LIMIT = 30
MAX_HISTORY_TASKS = 10
MAX_HISTORY_SOURCES = 50
TRUST_FACTOR = {
    "user_provided": 1.00,
    "verified_public": 1.00,
    "user_memory": 0.95,
    "untrusted_web": 0.82,
    "unknown": 0.75,
}


def _embedding_text(source: dict) -> str:
    return (str(source.get("ref", "")) + "\n" + str(source.get("text", "")))[:MAX_DOCUMENT_EMBED_CHARS]


def _source_key(source: dict) -> str:
    return str(source["source_key"])


class SourceRetriever:
    def __init__(self, store: Store, owner_id: str, embedder=None):
        self.store, self.owner_id, self.embedder = store, owner_id, embedder

    def _candidates(self, task_id: str, include_task_sources: bool, project_ref: str | None,
                    task_refs: list[str] | None = None) -> list[dict]:
        # Always establish task ownership, even when retrieval is project-only.
        self.store.get(task_id, self.owner_id)
        rows: list[dict] = []
        if include_task_sources:
            self.store.get(task_id, self.owner_id)
            for item in self.store.sources(task_id, with_text=True):
                if item.get("extraction_status") not in {"OK", "TRUNCATED", "OCR_COMPLETED"} or not item.get("text", "").strip():
                    continue
                rows.append({**item, "source_key": f"TASK:{task_id}:{item['source_id']}",
                             "source_scope": "TASK", "source_ref": item.get("ref"),
                             "text": item.get("text", "")})
        selected_history = list(task_refs or [])
        if len(selected_history) > MAX_HISTORY_TASKS:
            raise ValueError(f"at most {MAX_HISTORY_TASKS} prior task references may be selected")
        if len(selected_history) != len(set(selected_history)):
            raise ValueError("task_refs must not contain duplicates")
        history_rows = 0
        for source_task_id in selected_history:
            if not isinstance(source_task_id, str) or not source_task_id.strip() or len(source_task_id) > 80:
                raise ValueError("each task reference must be a non-empty task ID of at most 80 characters")
            if source_task_id == task_id:
                continue
            # Explicit reference is the user's authorization boundary. Validate ownership
            # before reading any text, and never search an owner's task corpus implicitly.
            # Being able to view a shared task does not allow copying its sources.
            if self.store.get(source_task_id, self.owner_id).get("owner_id") != self.owner_id:
                raise PermissionError("only your own prior tasks can be used as source history")
            # Your own memory must not travel into someone else's task this way.
            into_own_task = self.store.get(task_id, self.owner_id).get("owner_id") == self.owner_id
            for item in self.store.sources(source_task_id, with_text=True):
                if not into_own_task and "memory_provenance" in (item.get("metadata") or {}):
                    continue
                if history_rows >= MAX_HISTORY_SOURCES:
                    break
                if item.get("extraction_status") not in {"OK", "TRUNCATED", "OCR_COMPLETED"} or not item.get("text", "").strip():
                    continue
                rows.append({**item, "source_key": f"HISTORY:{source_task_id}:{item['source_id']}",
                             "source_scope": "TASK_HISTORY", "source_ref": item.get("ref"),
                             "source_task_id": source_task_id, "text": item.get("text", "")})
                history_rows += 1
            if history_rows >= MAX_HISTORY_SOURCES:
                break
        if project_ref:
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,159}", project_ref):
                raise ValueError("project_ref must contain only letters, numbers, dot, underscore, colon or hyphen")
            for item in self.store.project_sources(self.owner_id, project_ref, include_text=True):
                if item.get("extraction_status") not in {"OK", "TRUNCATED", "OCR_COMPLETED"} or not item.get("text", "").strip():
                    continue
                rows.append({**item, "source_key": f"PROJECT:{item['id']}",
                             "source_scope": "PROJECT", "source_ref": item.get("ref")})
        # Avoid duplicate content if a project source has already been copied into this task.
        dedup: dict[str, dict] = {}
        for row in rows:
            dedup.setdefault(row.get("sha256", "") or row.get("source_key", ""), row)
        return list(dedup.values())

    def _semantic_vectors(self, query: str, candidates: list[dict]) -> tuple[list[float] | None, dict[str, list[float]], str | None]:
        if self.embedder is None:
            return None, {}, "No embedding provider is configured; lexical source retrieval is used."
        try:
            query_vectors = self.embedder.embed([query])
            query_vector = query_vectors[0]
            vectors: dict[str, list[float]] = {}
            missing: list[dict] = []
            for source in candidates:
                key = _source_key(source)
                cached = self.store.get_source_embedding(key, source["sha256"], self.embedder.identity)
                if cached is None:
                    missing.append(source)
                else:
                    vectors[key] = cached
            # The embedding adapter limits each call to 128 inputs. Use smaller batches
            # to keep request sizes predictable for large project libraries.
            for start in range(0, len(missing), 64):
                batch = missing[start:start + 64]
                generated = self.embedder.embed([_embedding_text(x) for x in batch])
                if len(generated) != len(batch):
                    raise EmbeddingError("source embedding response count did not match the request")
                for source, vector in zip(batch, generated):
                    if len(vector) != len(query_vector):
                        raise EmbeddingError("source and query embedding dimensions differ")
                    self.store.put_source_embedding(_source_key(source), source["sha256"], self.embedder.identity, vector)
                    vectors[_source_key(source)] = vector
            return query_vector, vectors, None
        except Exception as exc:
            # Semantic outage is explicit and non-fatal. No row is represented as
            # semantically ranked when the provider could not complete the query.
            return None, {}, f"Semantic source retrieval unavailable ({type(exc).__name__}); lexical fallback used."

    def search(self, task_id: str, query: str, limit: int = 8, *,
               include_task_sources: bool = True, project_ref: str | None = None,
               task_refs: list[str] | None = None) -> dict:
        if not isinstance(query, str) or not query.strip() or len(query) > MAX_QUERY_CHARS:
            raise ValueError(f"query must contain 1-{MAX_QUERY_CHARS} characters")
        if not include_task_sources and not project_ref and not task_refs:
            raise ValueError("select task sources, explicit task_refs, a project_ref, or a combination")
        limit = max(1, min(int(limit), MAX_RETRIEVAL_LIMIT))
        candidates = self._candidates(task_id, include_task_sources, project_ref, task_refs)
        if not candidates:
            return {"items": [], "retrieval_method": "NO_SOURCE_CANDIDATES", "candidate_count": 0,
                    "embedding_provider": None, "limitations": ["No readable sources matched the requested task/project scope."]}
        lexical_inputs = [{"source_id": i, "ref": row.get("source_ref"), "text": row.get("text", ""),
                           "trust_class": row.get("trust_class"),
                           "extraction_status": row.get("extraction_status", "OK")}
                          for i, row in enumerate(candidates)]
        lexical = rank_sources(query, lexical_inputs, limit=len(lexical_inputs))
        lexical_by_idx = {int(row["source_id"]): row for row in lexical}
        lexical_max = max((float(row.get("score", 0)) for row in lexical), default=0.0) or 1.0
        query_vector, vectors, semantic_limit = self._semantic_vectors(query, candidates)
        semantic_on = query_vector is not None
        ranked = []
        for index, source in enumerate(candidates):
            lex = lexical_by_idx.get(index, {})
            lexical_score = min(1.0, float(lex.get("score", 0.0)) / lexical_max)
            vector = vectors.get(_source_key(source))
            similarity = cosine_similarity(query_vector, vector) if semantic_on and vector is not None else None
            semantic_score = max(0.0, float(similarity or 0.0)) if semantic_on else None
            trust_factor = TRUST_FACTOR.get(str(source.get("trust_class", "unknown")), TRUST_FACTOR["unknown"])
            if semantic_on:
                raw_score = (0.70 * (semantic_score or 0.0) + 0.30 * lexical_score) * trust_factor
                method = "HYBRID_SOURCE_EMBEDDING_BM25"
            else:
                raw_score = lexical_score
                method = "BM25_LEXICAL_FALLBACK"
            text = str(source.get("text", ""))
            ranked.append({
                "source_key": _source_key(source), "source_scope": source.get("source_scope"),
                "source_id": source.get("source_id") if source.get("source_scope") in {"TASK", "TASK_HISTORY"} else source.get("id"),
                "source_task_id": source.get("source_task_id"),
                "project_ref": source.get("project_ref"), "kind": source.get("kind"),
                "ref": source.get("source_ref"), "sha256": source.get("sha256"),
                "trust_class": source.get("trust_class"), "extraction_status": source.get("extraction_status"),
                "flags": source.get("flags", []), "metadata": source.get("metadata", {}),
                "published_at": source.get("published_at") or (source.get("metadata") or {}).get("published_at"),
                "retrieved_at": source.get("retrieved_at") or (source.get("metadata") or {}).get("retrieved_at"),
                "source_version": source.get("source_version") or (source.get("metadata") or {}).get("source_version"),
                "score": round(raw_score, 6), "lexical_score": round(lexical_score, 6),
                "semantic_similarity": round(float(similarity), 6) if similarity is not None else None,
                "matched_terms": lex.get("matched_terms", []), "retrieval_method": method,
                "snippet": text[:900], "text": text,
            })
        # Zero-score records have no retrieval signal. Excluding them prevents
        # arbitrary project-library files from entering task context just because
        # the result limit is larger than the number of relevant matches.
        ranked = [row for row in ranked if row["score"] > 0]
        ranked.sort(key=lambda x: (x["score"], x["lexical_score"], x["ref"] or ""), reverse=True)
        limitations = [semantic_limit] if semantic_limit else []
        if not ranked:
            limitations.append("No candidate source achieved a non-zero relevance score for this query.")
        limitations.append("Retrieval ranking estimates relevance only; it does not establish source truth, entailment or completeness.")
        if task_refs:
            limitations.append("Prior-task sources were searched only from the exact task IDs explicitly selected by the user; no other task history was searched.")
        return {"items": ranked[:limit], "retrieval_method": "HYBRID_SOURCE_EMBEDDING_BM25" if semantic_on else "BM25_LEXICAL_FALLBACK",
                "embedding_provider": self.embedder.identity if semantic_on else None,
                "candidate_count": len(candidates), "returned_count": min(limit, len(ranked)),
                "selected_task_refs": list(task_refs or []),
                "query_sha256": hashlib.sha256(query.encode()).hexdigest(), "limitations": limitations}
