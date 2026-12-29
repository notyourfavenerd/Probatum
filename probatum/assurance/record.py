"""The Outcome Assurance Record (blueprint 7.9), built from the saved evidence."""
from probatum.assurance.gates import rid


FAULTS = {"unsupported_claim": "an unsupported sentence was added to the first draft on purpose to test detection",
          "source_unavailable": "one source was treated as unavailable during research on purpose to test honest reporting"}


def tool_action_summary(store, task_id: str) -> dict:
    """Return a redacted, hash-bound summary of tool operations for the OAR."""
    records = store.tool_actions(task_id)
    grouped: dict[str, list] = {}
    for action in records:
        grouped.setdefault(action.action_id, []).append(action)
    items = []
    total_cost = 0
    for action_id, states in grouped.items():
        started = states[0]
        final = states[-1]
        total_cost += int(started.cost_units or 0)
        items.append({
            "action_id": action_id, "tool_id": started.tool_id, "tool_version": started.tool_version,
            "scope": started.scope, "status": final.status, "authorized_by": started.authorized_by,
            "user_grant_id": started.user_grant_id, "approval_ref": started.approval_ref, "request_sha256": started.request_sha256,
            "result_sha256": final.result_sha256, "provider": started.provider,
            "cost_units": started.cost_units, "cost_unit": started.cost_unit,
            "started_at": started.started_at, "finished_at": final.finished_at,
            "reconciliation_status": final.reconciliation_status, "error_type": final.error_type,
        })
    return {"tool_action_count": len(items), "tool_actions": items,
            "usage": {"total_cost_units": total_cost,
                      "cost_breakdown": _cost_breakdown(items)},
            "external_side_effects": "none" if all(_is_read_scope(x["scope"]) for x in items)
                                     else "write-capable action(s) recorded; inspect approvals and reconciliation"}

def _is_read_scope(scope: str) -> bool:
    return all(part.endswith(":read") for part in str(scope).split(",") if part)

def _cost_breakdown(items: list[dict]) -> dict:
    result = {}
    for item in items:
        key = f"{item['provider'] or 'unknown'}:{item['cost_unit']}"
        result[key] = result.get(key, 0) + int(item.get("cost_units", 0))
    return result


def build_record(rec, A, src, producer_id, quotes, final, g, crit, review, ind, limits, recovery, outcome, reasons,
                 required_gates=None, assurance_profile="STANDARD"):
    md = A[rid("write", final)]["markdown"]
    views = {c["id"]: c for c in review["criteria"]}
    first = A["write"]["markdown"]
    return {
        "schema_version": "1.1", "task_id": rec["task_id"], "final_status": outcome, "status_reasons": reasons,
        "assurance_profile": assurance_profile, "required_gates": list(required_gates or []),
        "task_family": rec.get("spec", {}).get("task_family", "research_report"),
        "task_family_classification": rec.get("spec", {}).get("task_family_classification", {}),
        "desired_outcome": rec["contract"]["desired_outcome"], "round_used": final,
        "requirements": [{**c, "disposition": crit[c["id"]].value if c["id"] in crit else "UNKNOWN",
                          "reviewer_note": views.get(c["id"], {}).get("note", "")} for c in rec["spec"]["criteria"]],
        "deliverable": {"markdown": md, "findings_cited": sorted({c for s in A[rid("support", final)]["statements"] for c in s["cites"]})},
        "evidence": {"verified": list(quotes.values()), "rejected": A["quote_check"]["rejected"],
                     "statements": A[rid("support", final)]["statements"]},
        "checks_run": [
            {"gate": "quotes", "result": g["quotes"].value, "scope": "each quote exists in the saved source text (whole words and numbers, after whitespace and quote-mark normalisation)"},
            {"gate": "citations", "result": g["citations"].value, "scope": "every sentence outside headings and Not covered cites a verified finding"},
            {"gate": "claim_support", "result": g["claim_support"].value, "scope": "model judgement, per statement, of whether the cited quotes support it"},
            {"gate": "review", "result": g["review"].value, "scope": "model review against the request; blocking issues fail the gate"},
            {"gate": "alignment", "result": g["alignment"].value, "scope": "all user criteria are represented in the review mapping"},
            {"gate": "execution_audit", "result": g["execution_audit"].value, "scope": "state, plan, dependency, artifact/source hash and event-chain integrity"},
            {"gate": "blind", "result": g["blind"].value, "scope": "isolated adversarial evaluation; required only by STRICT profile"},
            {"gate": "evidence_reconciliation", "result": g["evidence_reconciliation"].value,
             "scope": "model-assessed relationships between comparable findings from different sources; material candidates remain unresolved until human review"},
            {"gate": "claim_uncertainty", "result": g["claim_uncertainty"].value,
             "scope": "claim-by-claim citation, source provenance, support assessment, revocation and conflict ledger; MODEL_SUPPORTED is not proof of truth"}],
        "review_issues": review["issues"],
        "intent_alignment": A.get(rid("alignment", final), {"status": "UNKNOWN"}),
        "execution_audit": A.get(rid("execution_audit", final), {"status": "UNKNOWN"}),
        "blind_evaluation": A.get(rid("blind", final), {"status": "UNKNOWN"}),
        "evidence_reconciliation": A.get("evidence_reconciliation", {"status": "UNKNOWN", "assessments": [], "candidate_conflicts": []}),
        "claim_uncertainty_ledger": A.get(f"claim_uncertainty_{final}", {"status": "UNKNOWN", "claims": [], "limitations": ["Claim uncertainty ledger was not produced."]}),
        "gate_results": {k: v.value for k, v in g.items()},
        "evaluation": {"evaluator_type": "model", "evaluator": review["evaluator"], "producer": producer_id,
                       "independence_level": ind, "note": "model evaluation, not human attestation"},
        "tools_and_actions": {"web_sources": sum(s["kind"] == "web" for s in src), "files": sum(s["kind"] == "file" for s in src),
                              "external_side_effects": "none",
                              "web_copies": "page text as returned by the search provider, not fetched independently"},
        "recovery": recovery,
        "execution_intelligence": {
            "workflow_policy": rec.get("plan", {}).get("workflow_intelligence", {}),
            "last_scheduling_decision": rec.get("plan", {}).get("last_scheduling_decision", {}),
            "dependency_recovery_history": rec.get("plan", {}).get("dependency_recovery_history", []),
            "coordination_waves": [
                {"artifact_node_id": key, **value}
                for key, value in A.items() if key.startswith("coordination_wave_")
            ],
            "recovery_decisions": [
                {"node_id": node["id"], "attempts": node.get("attempts", 0),
                 "failure_category": node.get("failure_category"),
                 "recovery_action": node.get("recovery_action"),
                 "history": node.get("recovery_history", [])}
                for node in rec.get("plan", {}).get("nodes", []) if node.get("recovery_history")
            ],
        },
        "retries": [{"node": n["id"], "attempts": n["attempts"]} for n in rec["plan"]["nodes"] if n["attempts"] > 1],
        "deviations": ([{"type": "demo_fault_injected", "detail": FAULTS[rec["demo_fault"]]}] if rec.get("demo_fault") else []),
        "skill": rec.get("skill"),
        "first_draft_markdown": first if final != 1 or recovery else None,
        "limitations": limits}


def persist_canonical_assurance(store, task_id: str, record: dict, version_tag: str = "final") -> dict:
    """Validate an OAR and persist its checks as artifact-bound canonical records."""
    from probatum.contracts.domain import CheckResult, OutcomeAssuranceRecord

    canonical = OutcomeAssuranceRecord.model_validate(record)
    artifacts = store.artifacts(task_id, latest_only=True)
    by_node = {item["node_id"]: item for item in artifacts}
    final = record.get("round_used")
    if final is None:  # non-research families have one round and fixed node names
        deliverable = "render" if "render" in by_node else "narrative"
        gate_nodes = {
            "literal_fidelity": "fidelity", "semantic_fidelity": "render", "data_integrity": "validate",
            "narrative_review": "narrative", "supported_scope": "profile", "plan_structure": "plan_validate",
            "plan_only_boundary": "plan_validate", "intent_alignment": "render",
            # these judge the deliverable as a whole and save no artifact of their own
            "execution_audit": deliverable, "blind": deliverable,
        }
    else:
        gate_nodes = {
            "quotes": "quote_check", "citations": rid("check", final), "claim_support": rid("support", final),
            "review": rid("review", final), "alignment": rid("alignment", final),
            "execution_audit": rid("execution_audit", final), "blind": rid("blind", final),
            "evidence_reconciliation": "evidence_reconciliation",
            "claim_uncertainty": f"claim_uncertainty_{final}",
        }
    check_types = {
        "quotes": "VALIDATOR", "citations": "VALIDATOR", "literal_fidelity": "VALIDATOR",
        "data_integrity": "VALIDATOR", "plan_structure": "VALIDATOR", "plan_only_boundary": "VALIDATOR",
        "claim_support": "VERIFIER", "evidence_reconciliation": "VERIFIER", "claim_uncertainty": "VERIFIER",
        "execution_audit": "AUDITOR", "blind": "BLIND", "review": "EVALUATOR",
        "alignment": "ALIGNMENT", "intent_alignment": "ALIGNMENT", "semantic_fidelity": "EVALUATOR",
        "narrative_review": "EVALUATOR", "supported_scope": "VALIDATOR",
    }
    evaluation = record.get("evaluation", {}) or {}
    independence = str(evaluation.get("independence_level") or "NOT_ESTABLISHED")
    sources = record.get("source_refs", []) or []
    evidence_refs = [x.get("source_id") for x in sources if x.get("source_id") is not None]
    for item in record.get("checks_run", []) or []:
        gate = str(item.get("gate") or item.get("check_id") or "unknown_check")
        raw_status = str(item.get("result", item.get("status", "UNKNOWN"))).upper()
        status = raw_status if raw_status in {"PASS", "FAIL", "UNKNOWN", "NOT_APPLICABLE"} else "UNKNOWN"
        # No substitute subject: a result must never be attached to another artifact.
        artifact = by_node.get(gate_nodes.get(gate, ""))
        if artifact is None:
            # A PASS without an immutable subject is not an auditable check.
            status = "UNKNOWN"
        check_type = check_types.get(gate, "AUDITOR" if "audit" in gate else "VALIDATOR")
        method = "DETERMINISTIC"
        if check_type in {"EVALUATOR", "BLIND", "ALIGNMENT", "VERIFIER"}:
            method = "MODEL"
        if gate in {"execution_audit", "data_integrity", "literal_fidelity", "plan_structure", "plan_only_boundary"}:
            method = "DETERMINISTIC"
        check_id = f"{task_id}:{version_tag}:{gate}"
        findings = []
        if status != "PASS":
            findings.append({"summary": (f"Assurance gate {gate} returned {status}." if artifact else
                                           f"Assurance gate {gate} had no immutable artifact subject and is therefore UNKNOWN."),
                             "scope": item.get("scope", "")})
        check = CheckResult(
            check_id=check_id, check_type=check_type,
            subject_artifact_id=artifact.get("artifact_id") if artifact else None,
            subject_hash=artifact.get("sha256") if artifact else None,
            status=status, severity="BLOCKING" if status == "FAIL" else "MAJOR" if status == "UNKNOWN" else "INFO",
            findings=findings, evidence_refs=evidence_refs, method=method,
            independence=independence if method == "MODEL" else "NOT_APPLICABLE",
            limitations=list(record.get("limitations", []) or []),
        )
        store.add_check_result(task_id, check)
    return canonical.model_dump(mode="json")
