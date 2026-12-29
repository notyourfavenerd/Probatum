"""Claim-level evidence graph and uncertainty ledger.

The ledger is deliberately epistemic rather than probabilistic. It records what
configured checks observed and why a claim remains uncertain; it does not assign
calibrated truth probabilities or convert model agreement into proof.
"""
from __future__ import annotations

import hashlib
import re
from collections import Counter
from typing import Any


def _digest(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def _reason(code: str, detail: str) -> dict[str, str]:
    return {"code": code, "detail": detail}


def build_claim_uncertainty_ledger(
    statements: list[dict],
    findings: list[dict],
    sources: list[dict],
    reconciliation: dict | None = None,
    source_limitations: list[str] | None = None,
) -> dict:
    """Build a deterministic, source-linked ledger for report statements.

    `SUPPORTED` is retained as MODEL_SUPPORTED, never VERIFIED. Quote presence
    is a separate deterministic check represented by the finding/source links.
    """
    reconciliation = reconciliation or {"status": "UNKNOWN", "assessments": []}
    by_finding = {str(row.get("id")): row for row in findings if row.get("id") is not None}
    by_source = {str(row.get("source_id")): row for row in sources if row.get("source_id") is not None}

    conflict_links: dict[str, list[dict]] = {}
    for assessment in reconciliation.get("assessments", []):
        relation = assessment.get("relation")
        if relation not in {"CONTRADICTS", "POTENTIALLY_INCONSISTENT", "UNCERTAIN"}:
            continue
        for finding_id in (assessment.get("finding_a_id"), assessment.get("finding_b_id")):
            if finding_id is not None:
                conflict_links.setdefault(str(finding_id), []).append({
                    "finding_a_id": assessment.get("finding_a_id"),
                    "finding_b_id": assessment.get("finding_b_id"),
                    "relation": relation,
                    "severity": assessment.get("severity", "UNKNOWN"),
                    "rationale": assessment.get("rationale", ""),
                })

    claims: list[dict] = []
    graph_nodes: list[dict] = []
    graph_edges: list[dict] = []
    counts: Counter[str] = Counter()
    unresolved_reasons: Counter[str] = Counter()

    for statement in statements:
        claim_id = str(statement.get("id") or f"claim_{len(claims) + 1}")
        cited_ids = [str(x) for x in statement.get("cites", [])]
        support = str(statement.get("verdict", "INSUFFICIENT")).upper()
        reasons: list[dict[str, str]] = []
        evidence_items: list[dict] = []
        linked_conflicts: list[dict] = []

        if not cited_ids:
            reasons.append(_reason("NO_CITATION", "The statement has no citation identifier."))
        for finding_id in cited_ids:
            finding = by_finding.get(finding_id)
            if finding is None:
                reasons.append(_reason("CITATION_NOT_RESOLVED", f"Citation {finding_id} is not present in the verified-finding ledger."))
                continue
            source_id = str(finding.get("source_id", ""))
            source = by_source.get(source_id)
            item = {
                "finding_id": finding_id,
                "source_id": source_id or None,
                "source_ref": finding.get("source_ref"),
                "quote_sha256": _digest(str(finding.get("quote", ""))),
                "source_sha256": source.get("sha256") if source else None,
                "trust_class": source.get("trust_class") if source else None,
                "extraction_status": source.get("extraction_status") if source else None,
                "source_flags": list(source.get("flags", [])) if source else [],
            }
            evidence_items.append(item)
            graph_nodes.append({"id": f"finding:{finding_id}", "type": "FINDING", "source_id": source_id or None})
            graph_edges.append({"from": f"claim:{claim_id}", "to": f"finding:{finding_id}", "type": "CITES"})
            if source is None:
                reasons.append(_reason("SOURCE_REFERENCE_UNRESOLVED", f"Finding {finding_id} refers to a source record that is unavailable."))
            else:
                graph_nodes.append({"id": f"source:{source_id}", "type": "SOURCE", "sha256": source.get("sha256")})
                graph_edges.append({"from": f"finding:{finding_id}", "to": f"source:{source_id}", "type": "ATTRIBUTED_TO"})
                flags = set(source.get("flags", []))
                extraction = str(source.get("extraction_status", "UNKNOWN")).upper()
                if extraction == "REVOKED" or "source_revoked" in flags:
                    reasons.append(_reason("SOURCE_REVOKED", f"Source {source_id} has been revoked; prior generated text requires reassessment."))
                elif extraction in {"TRUNCATED", "SNIPPET_ONLY", "OCR_REQUIRED", "PARTIAL"}:
                    reasons.append(_reason("SOURCE_EXTRACTION_INCOMPLETE", f"Source {source_id} has extraction status {extraction}."))
                if "possible_injection" in flags:
                    reasons.append(_reason("SOURCE_CONTAINS_POSSIBLE_INJECTION", f"Source {source_id} was flagged for possible prompt injection; it remains untrusted data."))
            linked_conflicts.extend(conflict_links.get(finding_id, []))

        # De-duplicate reasons and conflict assessments while preserving order.
        reason_seen = set()
        clean_reasons = []
        for reason in reasons:
            key = (reason["code"], reason["detail"])
            if key not in reason_seen:
                reason_seen.add(key)
                clean_reasons.append(reason)
        conflict_seen = set()
        clean_conflicts = []
        for conflict in linked_conflicts:
            key = (conflict.get("finding_a_id"), conflict.get("finding_b_id"), conflict.get("relation"))
            if key not in conflict_seen:
                conflict_seen.add(key)
                clean_conflicts.append(conflict)
        if clean_conflicts:
            clean_reasons.append(_reason("CROSS_SOURCE_RELATIONSHIP_REQUIRES_REVIEW", "A cited finding participates in a potential contradiction or uncertain cross-source relationship."))

        if any(x["code"] == "SOURCE_REVOKED" for x in clean_reasons):
            status = "SOURCE_REVOKED"
        elif clean_conflicts:
            status = "CONFLICT_CANDIDATE"
        elif any(x["code"] in {"SOURCE_REFERENCE_UNRESOLVED", "CITATION_NOT_RESOLVED"} for x in clean_reasons):
            status = "UNVERIFIABLE"
        elif support == "NOT_SUPPORTED":
            status = "MODEL_NOT_SUPPORTED"
            clean_reasons.append(_reason("MODEL_ASSESSMENT_NOT_SUPPORTED", "The configured evaluator judged the cited evidence not to support this statement."))
        elif support != "SUPPORTED":
            status = "INSUFFICIENT_SUPPORT"
            clean_reasons.append(_reason("MODEL_ASSESSMENT_INSUFFICIENT", "The configured evaluator could not establish support from the cited excerpts."))
        elif clean_reasons:
            status = "SUPPORTED_WITH_LIMITATIONS"
        else:
            status = "MODEL_SUPPORTED"

        counts[status] += 1
        for item in clean_reasons:
            unresolved_reasons[item["code"]] += 1
        graph_nodes.append({"id": f"claim:{claim_id}", "type": "CLAIM", "status": status})
        claims.append({
            "claim_id": claim_id,
            "text": statement.get("text", ""),
            "citations": cited_ids,
            "support_verdict": support,
            "support_basis": "MODEL_ASSESSMENT",
            "status": status,
            "evidence": evidence_items,
            "conflict_assessments": clean_conflicts,
            "uncertainty_reasons": clean_reasons,
            "interpretation_limit": "MODEL_SUPPORTED means only that the configured model judged the cited excerpts supportive; it is not deterministic proof of truth.",
        })

    rec_status = str(reconciliation.get("status", "UNKNOWN"))
    summary_reasons = []
    if rec_status == "UNKNOWN":
        summary_reasons.append(_reason("RECONCILIATION_INCOMPLETE", "Cross-source comparison was incomplete or inconclusive."))
    elif rec_status == "REVIEW_RECOMMENDED":
        summary_reasons.append(_reason("RECONCILIATION_REVIEW_RECOMMENDED", "Potential material cross-source discrepancies remain unresolved."))
    for limitation in (source_limitations or []):
        summary_reasons.append(_reason("SOURCE_COVERAGE_LIMITATION", str(limitation)))

    statuses = {claim["status"] for claim in claims}
    if not claims:
        gate_status = "UNKNOWN"
    elif statuses & {"SOURCE_REVOKED", "MODEL_NOT_SUPPORTED"}:
        gate_status = "FAIL"
    elif statuses - {"MODEL_SUPPORTED"} or rec_status in {"UNKNOWN", "REVIEW_RECOMMENDED"}:
        gate_status = "UNKNOWN"
    elif summary_reasons:
        # Unread/excluded material is retained as a visible coverage limitation,
        # but it must not automatically invalidate otherwise supported claims
        # that were checked against the sources actually used. Task-level
        # outcome policy will surface the limitation as COMPLETE_WITH_LIMITATIONS.
        gate_status = "PASS_WITH_LIMITATIONS"
    else:
        gate_status = "PASS"

    # Graph records may repeat source nodes when multiple findings cite the same
    # source. Make graph identity unique and deterministic.
    unique_nodes = {row["id"]: row for row in graph_nodes}
    unique_edges = {}
    for row in graph_edges:
        key = (row["from"], row["to"], row["type"])
        unique_edges[key] = row

    return {
        "schema_version": "1.0",
        "ledger_id": "claim_uncertainty_ledger",
        "status": gate_status,
        "epistemic_policy": "NO_CALIBRATED_PROBABILITIES; MODEL_ASSESSMENTS_ARE_NOT_PROOF",
        "summary": {
            "claims_total": len(claims),
            "status_counts": dict(sorted(counts.items())),
            "uncertainty_reason_counts": dict(sorted(unresolved_reasons.items())),
            "cross_source_reconciliation_status": rec_status,
            "summary_uncertainties": summary_reasons,
        },
        "claims": claims,
        "graph": {"nodes": list(unique_nodes.values()), "edges": list(unique_edges.values())},
        "limitations": [
            "This ledger binds report statements to verified-finding IDs and source snapshots, but semantic support remains a model assessment.",
            "Source trust labels and distinct source references do not independently establish source authority or editorial independence.",
            "The ledger can only assess claims and sources admitted by upstream extraction, retrieval and verification limits.",
        ],
    }
