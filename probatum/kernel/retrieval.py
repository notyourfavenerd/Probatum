"""Deterministic, inspectable source ranking for context assembly.

This is a BM25-inspired lexical ranker, not embedding-based semantic search.
Its purpose is to select and order relevant saved source snapshots without
hiding mandatory evidence. Semantic assessment is a separate optional layer.
"""
from __future__ import annotations

import math
import re
from collections import Counter

STOP = {"the", "and", "for", "with", "that", "this", "from", "your", "you", "are", "was", "will", "would", "what", "when", "where", "how", "can", "could", "should", "into", "about", "have", "has", "had", "their", "them", "they", "our", "its", "than", "then", "also", "not", "but", "all", "any"}
TRUST_WEIGHT = {"user_provided": 1.15, "user_memory": 1.0, "verified_public": 1.10,
                "untrusted_web": 0.95, "unknown": 0.85}


def tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9][a-z0-9_-]{1,}", (text or "").lower()) if t not in STOP]


def rank_sources(query: str, sources: list[dict], limit: int = 10) -> list[dict]:
    query_terms = Counter(tokens(query))
    if not query_terms:
        return [{"source_id": s.get("source_id"), "ref": s.get("ref"), "score": 0.0,
                 "matched_terms": [], "trust_weight": TRUST_WEIGHT.get(s.get("trust_class", "unknown"), 0.85)}
                for s in sources[:limit]]
    docs = []
    for source in sources:
        doc_tokens = tokens(str(source.get("ref", "")) + " " + str(source.get("text", "")))
        docs.append((source, Counter(doc_tokens), len(doc_tokens)))
    n = max(1, len(docs))
    avg_len = sum(length for _, _, length in docs) / n or 1.0
    df = {term: sum(1 for _, tf, _ in docs if tf.get(term, 0)) for term in query_terms}
    ranked = []
    for source, tf, length in docs:
        score = 0.0
        matched = []
        for term, qf in query_terms.items():
            freq = tf.get(term, 0)
            if not freq:
                continue
            matched.append(term)
            idf = math.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5))
            denom = freq + 1.2 * (1 - 0.75 + 0.75 * length / avg_len)
            score += idf * (freq * 2.2 / denom) * min(2, qf)
        trust = TRUST_WEIGHT.get(source.get("trust_class", "unknown"), 0.85)
        status = source.get("extraction_status", "OK")
        status_weight = 0.85 if status == "TRUNCATED" else 0.95 if status == "OCR_COMPLETED" else 0.0 if status != "OK" else 1.0
        adjusted = score * trust * status_weight
        ranked.append({"source_id": source.get("source_id"), "ref": source.get("ref"),
                       "score": round(adjusted, 6), "raw_score": round(score, 6),
                       "matched_terms": sorted(matched), "trust_weight": trust,
                       "extraction_status": status, "rank_method": "BM25_INSPIRED_LEXICAL"})
    ranked.sort(key=lambda x: (x["score"], x["raw_score"], str(x["ref"])), reverse=True)
    return ranked[:max(0, limit)]


def select_prompt_sources(query: str, sources: list[dict], limit: int) -> tuple[list[dict], list[dict], list[dict]]:
    """Select bounded, query-relevant sources locally before building a model prompt.

    Returns (selected_sources_in_rank_order, selected_rank_rows, omitted_sources).
    If none of the sources match lexically, preserve the user's original source order.
    No source content is sent to a model by this helper.
    """
    rows = list(sources or [])
    cap = max(0, int(limit))
    if not rows or cap == 0:
        return [], [], rows
    ranked_all = rank_sources(query, rows, limit=len(rows))
    matched = [item for item in ranked_all if item.get("score", 0) > 0]
    if matched:
        selected_ranked = matched[:cap]
    else:
        rank_by_id = {item.get("source_id"): item for item in ranked_all}
        selected_ranked = [rank_by_id[row.get("source_id")] for row in rows[:cap]
                           if row.get("source_id") in rank_by_id]
    by_id = {row.get("source_id"): row for row in rows}
    selected_ids = {item.get("source_id") for item in selected_ranked}
    selected = [by_id[item.get("source_id")] for item in selected_ranked
                if item.get("source_id") in by_id]
    omitted = [row for row in rows if row.get("source_id") not in selected_ids]
    return selected, selected_ranked, omitted


# Prompt-side source excerpts are deliberately much smaller than ingestion limits.
# Keep exact substrings so downstream quote verification still checks against the
# complete stored source, not a rewritten summary.
DEFAULT_EXCERPT_CHARS = 1800
DEFAULT_EXCERPT_CHUNK_CHARS = 900
DEFAULT_EXCERPT_CHUNKS = 2

def select_relevant_excerpt(text: str, query: str, *, max_chars: int = DEFAULT_EXCERPT_CHARS,
                            chunk_chars: int = DEFAULT_EXCERPT_CHUNK_CHARS,
                            max_chunks: int = DEFAULT_EXCERPT_CHUNKS) -> str:
    """Return a small set of exact, query-relevant source passages.

    This is lexical passage selection, not semantic summarization. It preserves
    verbatim text for evidence extraction while avoiding large irrelevant prefixes.
    If no passage matches the query, the beginning is retained as a safe fallback.
    """
    value = str(text or "")
    budget = max(1, int(max_chars))
    if len(value) <= budget:
        return value
    size = max(200, min(int(chunk_chars), budget))
    count = max(1, int(max_chunks))
    overlap = min(120, max(0, size // 8))
    chunks: list[dict] = []
    spans: dict[int, tuple[int, int]] = {}
    start = 0
    while start < len(value):
        end = min(len(value), start + size)
        if end < len(value):
            boundary = value.rfind(" ", start + int(size * 0.72), end)
            if boundary > start:
                end = boundary
        if end <= start:
            end = min(len(value), start + size)
        chunk_id = len(chunks)
        piece = value[start:end].strip()
        if piece:
            # Keep offsets for reconstructing the exact slice from the original.
            left = start + len(value[start:end]) - len(value[start:end].lstrip())
            right = end - (len(value[start:end]) - len(value[start:end].rstrip()))
            spans[chunk_id] = (left, right)
            chunks.append({"source_id": chunk_id, "ref": str(chunk_id), "text": piece,
                           "trust_class": "unknown", "extraction_status": "OK"})
        if end >= len(value):
            break
        start = max(start + 1, end - overlap)

    ranked = rank_sources(query, chunks, limit=len(chunks))
    positive = [int(row["source_id"]) for row in ranked if row.get("score", 0) > 0]
    selected_ids = (positive or list(spans))[:count]
    selected_spans = sorted((spans[item] for item in selected_ids if item in spans))
    # Merge overlap to avoid repeating characters when neighbouring chunks rank highly.
    merged: list[list[int]] = []
    for left, right in selected_spans:
        if merged and left <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], right)
        else:
            merged.append([left, right])
    parts: list[str] = []
    used = 0
    separator = "\n[... intervening source text omitted ...]\n"
    for left, right in merged:
        remaining = budget - used - (len(separator) if parts else 0)
        if remaining <= 0:
            break
        part = value[left:min(right, left + remaining)].strip()
        if part:
            parts.append(part)
            used += len(part)
    if not parts:
        return value[:budget]
    # Explicit omission marker prevents the model treating separated excerpts as
    # adjacent source prose. The marker itself can never pass exact-quote checks.
    return separator.join(parts)
