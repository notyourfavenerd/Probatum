"""Deterministic coordination record for a committed DAG execution wave.

This is not a semantic truth judge or a majority-voting system. It checks
handoff declarations and surfaces repeated/divergent specialist findings for
the later evidence-verification and reconciliation stages.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict

from probatum.orchestration.registry import CAPS


def _normal(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", (value or "").lower()))


def _tokens(value: str) -> set[str]:
    return {x for x in _normal(value).split() if len(x) > 2}


def _numbers(value: str) -> set[str]:
    return set(re.findall(r"(?<![A-Za-z])\d+(?:[.,]\d+)?%?", value or ""))


def coordinate_wave(batch: list[dict], results: dict[str, object], wave_id: str) -> dict:
    participants = []
    claims = []
    for node in batch:
        node_id = str(node["id"])
        result = results.get(node_id)
        cap = CAPS[node["capability_id"]]
        if isinstance(result, BaseException):
            participants.append({
                "node_id": node_id, "capability_id": node["capability_id"], "capability_version": cap.version,
                "status": "FAILED", "error_class": type(result).__name__,
                "handoff_status": "NO_OUTPUT",
            })
            continue
        kind, content = result
        declared = set(cap.output_artifact_kinds)
        handoff_ok = not declared or kind in declared
        participants.append({
            "node_id": node_id, "capability_id": node["capability_id"], "capability_version": cap.version,
            "status": "SUCCEEDED", "output_kind": kind,
            "handoff_status": "DECLARED_OUTPUT" if handoff_ok else "UNDECLARED_OUTPUT",
            "output_sha256": hashlib.sha256(json.dumps(content, sort_keys=True, default=str).encode("utf-8")).hexdigest(),
        })
        for index, finding in enumerate(content.get("findings", []) if isinstance(content, dict) else []):
            if not isinstance(finding, dict) or not str(finding.get("claim", "")).strip():
                continue
            claims.append({
                "node_id": node_id,
                "finding_id": str(finding.get("id") or f"{node_id}:F{index + 1}"),
                "source_id": str(finding.get("source_id") or ""),
                "claim": str(finding.get("claim", ""))[:500],
                "normalized": _normal(str(finding.get("claim", ""))),
                "tokens": _tokens(str(finding.get("claim", ""))),
                "numbers": _numbers(str(finding.get("claim", ""))),
            })

    exact_duplicates = []
    numeric_divergences = []
    for i, left in enumerate(claims):
        for right in claims[i + 1:]:
            if left["node_id"] == right["node_id"]:
                continue
            if left["normalized"] and left["normalized"] == right["normalized"]:
                exact_duplicates.append({
                    "left_node": left["node_id"], "right_node": right["node_id"],
                    "left_finding_id": left["finding_id"], "right_finding_id": right["finding_id"],
                    "relationship": "DUPLICATE_CLAIM_TEXT",
                    "interpretation": "Repeated claim text is not independent corroboration.",
                })
            elif len(left["tokens"] & right["tokens"]) >= 2 and left["numbers"] and right["numbers"] and left["numbers"] != right["numbers"]:
                numeric_divergences.append({
                    "left_node": left["node_id"], "right_node": right["node_id"],
                    "left_finding_id": left["finding_id"], "right_finding_id": right["finding_id"],
                    "left_numeric_tokens": sorted(left["numbers"]),
                    "right_numeric_tokens": sorted(right["numbers"]),
                    "shared_terms": sorted(left["tokens"] & right["tokens"]),
                    "relationship": "POTENTIAL_NUMERIC_DIVERGENCE",
                    "interpretation": "Candidate for source-aware reconciliation; this lexical signal is not proof of contradiction.",
                })

    invalid_handoffs = [p for p in participants if p["handoff_status"] == "UNDECLARED_OUTPUT"]
    status = "HANDOFF_INVALID" if invalid_handoffs else "REVIEW_SUGGESTED" if numeric_divergences else "COORDINATED"
    return {
        "schema_version": "1.0",
        "wave_id": wave_id,
        "status": status,
        "participants": participants,
        "summary": {
            "participant_count": len(participants),
            "successful_count": sum(p["status"] == "SUCCEEDED" for p in participants),
            "failed_count": sum(p["status"] == "FAILED" for p in participants),
            "exact_duplicate_claim_count": len(exact_duplicates),
            "potential_numeric_divergence_count": len(numeric_divergences),
            "invalid_handoff_count": len(invalid_handoffs),
        },
        "duplicate_claims": exact_duplicates,
        "potential_divergences": numeric_divergences,
        "coordination_policy": "DETERMINISTIC_HANDOFF_AND_OVERLAP_SIGNALS; NO_VOTING_OR_TRUTH_ADJUDICATION",
        "limitations": [
            "Claim overlap and numeric-token differences are candidate signals only; scope, units, date, population and definitions require evidence-aware comparison.",
            "Repeated wording is not independent corroboration. Distinct agents may share the same source or model assumptions.",
            "This record does not replace quote validation, evidence support review or cross-source reconciliation.",
        ],
    }
