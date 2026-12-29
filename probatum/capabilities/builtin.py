"""Deterministic, reusable capabilities used by the composition engine."""
from collections import Counter
from typing import Any

from probatum.capabilities.base import NodeHalt, Run


def requirements_mapper(run: Run) -> tuple[str, dict]:
    """Normalize the user's explicit requirements without inventing new ones."""
    spec = run.rec.get("spec") or {}
    raw = spec.get("criteria", spec.get("requirements", [])) or []
    if isinstance(raw, dict):
        raw = [{"text": f"{key}: {value}"} for key, value in raw.items()]
    rows = []
    for index, item in enumerate(raw, start=1):
        if isinstance(item, dict):
            text = str(item.get("text") or item.get("criterion") or item.get("description") or "").strip()
            criterion_id = str(item.get("id") or f"c{index}")
            source = str(item.get("source") or "intent_contract")
        else:
            text, criterion_id, source = str(item).strip(), f"c{index}", "intent_contract"
        if text:
            rows.append({"criterion_id": criterion_id, "text": text, "source": source,
                         "priority": "REQUIRED", "inferred": False})
    constraints = spec.get("constraints") or {}
    constraint_rows = [{"name": str(k), "value": str(v), "source": "intent_contract"}
                       for k, v in sorted(constraints.items())]
    return "requirement_map", {
        "schema_version": "1.0", "mapper": "requirements_mapper", "criteria": rows,
        "constraints": constraint_rows,
        "required_deliverables": list(spec.get("required_deliverables") or []),
        "prohibited_actions": list(spec.get("prohibited_actions") or []),
        "must_preserve": list(spec.get("must_preserve") or []),
        "count": len(rows), "scope": "deterministic normalization of user-confirmed requirements only",
    }


def source_inventory(run: Run) -> tuple[str, dict]:
    """Build a metadata-only inventory; source content is not copied into this artifact."""
    sources = run.store.sources(run.rec["task_id"], with_text=False)
    by_kind = Counter(str(s.get("kind") or "unknown") for s in sources)
    by_status = Counter(str(s.get("extraction_status") or "unknown") for s in sources)
    items = [{
        "source_id": s.get("source_id"), "kind": s.get("kind"), "ref": s.get("ref"),
        "sha256": s.get("sha256"), "trust_class": s.get("trust_class"),
        "extraction_status": s.get("extraction_status"), "characters": s.get("chars", 0),
        "flags": list(s.get("flags") or []),
    } for s in sources]
    return "source_inventory", {
        "schema_version": "1.0", "inventory_id": "source_inventory", "total_sources": len(items),
        "by_kind": dict(sorted(by_kind.items())), "by_extraction_status": dict(sorted(by_status.items())),
        "sources": items,
        "limitations": ["Inventory contains source metadata, not a semantic assessment of source relevance."],
    }


def requirements_coverage_mapper(run: Run) -> tuple[str, dict]:
    """Create a lexical candidate map; it never declares a requirement satisfied."""
    import re
    requirements = run.input("requirement_map").get("criteria", [])
    verified = run.input("validation").get("verified", [])

    def terms(value: str) -> set[str]:
        return {t for t in re.findall(r"[a-z0-9]{3,}", value.lower()) if t not in {
            "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "must", "should",
        }}

    rows = []
    for criterion in requirements:
        q = terms(str(criterion.get("text", "")))
        matches = []
        for finding in verified:
            fterms = terms(str(finding.get("claim", "")))
            overlap = sorted(q & fterms)
            if overlap:
                matches.append({"finding_id": finding.get("id"), "shared_terms": overlap,
                                "overlap_count": len(overlap)})
        matches.sort(key=lambda x: (-x["overlap_count"], str(x["finding_id"])))
        rows.append({"criterion_id": criterion.get("criterion_id"), "criterion": criterion.get("text"),
                     "candidate_findings": matches[:5],
                     "lexical_status": "POSSIBLE_MATCH" if matches else "NO_LEXICAL_MATCH",
                     "interpretation": "Lexical candidate mapping only; not a semantic assessment or proof of requirement satisfaction."})
    return "coverage_matrix", {"schema_version": "1.0", "method": "DETERMINISTIC_LEXICAL_OVERLAP",
                                "criteria": rows, "semantic_verification": "NOT_PERFORMED"}
