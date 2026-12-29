from __future__ import annotations

from probatum.assurance.epistemics import build_claim_uncertainty_ledger
from probatum.orchestration.coordination import coordinate_wave
from probatum.kernel.recovery import classify_failure
from probatum.kernel.llm import ModelError
from probatum.capabilities.base import NodeHalt
from probatum.verifiers.evidence import Support
from probatum.assurance.reviewer_panel import check_support_panel


class SupportModel:
    def __init__(self, identity, verdict="SUPPORTED"):
        self.identity = identity
        self.verdict = verdict
        self.calls = 0

    def ask(self, system, user, schema):
        assert schema is Support
        self.calls += 1
        import re
        ids = re.findall(r"^(S\d+):", user, re.M)
        return Support(verdicts=[{"id": item, "verdict": self.verdict, "note": "test"} for item in ids])


def _ledger_inputs(verdict="SUPPORTED"):
    statements = [{"id": "S1", "text": "A product costs $10.", "cites": ["F1"], "verdict": verdict}]
    findings = [{"id": "F1", "claim": "A product costs $10", "source_id": 7,
                 "source_ref": "https://source.example/report", "quote": "The product costs $10."}]
    sources = [{"source_id": 7, "sha256": "a" * 64, "trust_class": "untrusted_web",
                "extraction_status": "OK", "flags": [], "ref": "https://source.example/report"}]
    return statements, findings, sources


def test_claim_uncertainty_ledger_links_claim_finding_and_source():
    statements, findings, sources = _ledger_inputs()
    ledger = build_claim_uncertainty_ledger(statements, findings, sources, {"status": "NOT_APPLICABLE"})
    assert ledger["status"] == "PASS"
    claim = ledger["claims"][0]
    assert claim["status"] == "MODEL_SUPPORTED"
    assert claim["evidence"][0]["source_sha256"] == "a" * 64
    assert any(edge["type"] == "ATTRIBUTED_TO" for edge in ledger["graph"]["edges"])
    assert "not deterministic proof" in claim["interpretation_limit"]


def test_claim_uncertainty_ledger_marks_insufficient_support_unknown():
    statements, findings, sources = _ledger_inputs("INSUFFICIENT")
    ledger = build_claim_uncertainty_ledger(statements, findings, sources, {"status": "NOT_APPLICABLE"})
    assert ledger["status"] == "UNKNOWN"
    assert ledger["claims"][0]["status"] == "INSUFFICIENT_SUPPORT"
    assert ledger["summary"]["uncertainty_reason_counts"]["MODEL_ASSESSMENT_INSUFFICIENT"] == 1


def test_claim_uncertainty_ledger_fails_on_revoked_source():
    statements, findings, sources = _ledger_inputs()
    sources[0]["extraction_status"] = "REVOKED"
    sources[0]["flags"] = ["source_revoked"]
    ledger = build_claim_uncertainty_ledger(statements, findings, sources, {"status": "NOT_APPLICABLE"})
    assert ledger["status"] == "FAIL"
    assert ledger["claims"][0]["status"] == "SOURCE_REVOKED"


def test_claim_uncertainty_ledger_marks_conflict_candidate_without_selecting_winner():
    statements, findings, sources = _ledger_inputs()
    findings.append({"id": "F2", "claim": "A product costs $12", "source_id": 8,
                     "source_ref": "https://other.example/report", "quote": "The product costs $12."})
    sources.append({"source_id": 8, "sha256": "b" * 64, "trust_class": "untrusted_web",
                    "extraction_status": "OK", "flags": []})
    reconciliation = {"status": "REVIEW_RECOMMENDED", "assessments": [{
        "finding_a_id": "F1", "finding_b_id": "F2", "relation": "CONTRADICTS", "severity": "MATERIAL"}]}
    ledger = build_claim_uncertainty_ledger(statements, findings, sources, reconciliation)
    assert ledger["status"] == "UNKNOWN"
    assert ledger["claims"][0]["status"] == "CONFLICT_CANDIDATE"
    assert ledger["claims"][0]["conflict_assessments"]


def test_claim_uncertainty_ledger_does_not_hide_unresolved_citation():
    statements, findings, sources = _ledger_inputs()
    statements[0]["cites"] = ["F404"]
    ledger = build_claim_uncertainty_ledger(statements, findings, sources, {"status": "NOT_APPLICABLE"})
    assert ledger["status"] == "UNKNOWN"
    assert "CITATION_NOT_RESOLVED" in {x["code"] for x in ledger["claims"][0]["uncertainty_reasons"]}


def test_review_panel_disagreement_never_majority_votes():
    primary = SupportModel("provider-a/model-a", "SUPPORTED")
    secondary = SupportModel("provider-b/model-b", "NOT_SUPPORTED")
    result = check_support_panel(primary, secondary, "A product costs $10 [F1].", {"F1": {"claim": "costs $10", "quote": "costs $10"}}, 1)
    assert result["statements"][0]["verdict"] == "INSUFFICIENT"
    assert result["panel"]["status"] == "DISAGREEMENT"
    assert result["panel"]["independence"] == "SEPARATE_PROVIDER"


def test_review_panel_same_model_does_not_call_second_reviewer():
    primary = SupportModel("same-provider/model", "SUPPORTED")
    secondary = SupportModel("same-provider/model", "NOT_SUPPORTED")
    result = check_support_panel(primary, secondary, "A product costs $10 [F1].", {"F1": {"claim": "costs $10", "quote": "costs $10"}}, 1)
    assert primary.calls == 1
    assert secondary.calls == 0
    assert result["panel"]["status"] == "SINGLE_REVIEWER"


def test_review_panel_agreement_is_reported_as_model_agreement_not_proof():
    primary = SupportModel("provider-a/model-a", "SUPPORTED")
    secondary = SupportModel("provider-a/model-b", "SUPPORTED")
    result = check_support_panel(primary, secondary, "A product costs $10 [F1].", {"F1": {"claim": "costs $10", "quote": "costs $10"}}, 1)
    assert result["statements"][0]["verdict"] == "SUPPORTED"
    assert result["panel"]["status"] == "MODEL_AGREEMENT"
    assert result["panel"]["independence"] == "SAME_PROVIDER_DIFFERENT_MODEL"
    assert "not proof" in result["panel"]["note"]


def test_wave_coordinator_surfaces_numeric_divergence_not_truth_claim():
    batch = [
        {"id": "specialist_a", "capability_id": "research_worker"},
        {"id": "specialist_b", "capability_id": "research_worker"},
    ]
    results = {
        "specialist_a": ("findings", {"findings": [{"id": "F1", "source_id": 1, "claim": "Acme revenue in 2025 was 10 million"}]}),
        "specialist_b": ("findings", {"findings": [{"id": "F2", "source_id": 2, "claim": "Acme revenue in 2025 was 12 million"}]}),
    }
    output = coordinate_wave(batch, results, "wave_test")
    assert output["status"] == "REVIEW_SUGGESTED"
    assert output["summary"]["potential_numeric_divergence_count"] == 1
    assert "not proof" in output["potential_divergences"][0]["interpretation"]


def test_wave_coordinator_does_not_treat_duplicate_claim_text_as_corroboration():
    batch = [
        {"id": "specialist_a", "capability_id": "research_worker"},
        {"id": "specialist_b", "capability_id": "research_worker"},
    ]
    results = {
        "specialist_a": ("findings", {"findings": [{"id": "F1", "source_id": 1, "claim": "Acme revenue was 10 million"}]}),
        "specialist_b": ("findings", {"findings": [{"id": "F2", "source_id": 2, "claim": "Acme revenue was 10 million"}]}),
    }
    output = coordinate_wave(batch, results, "wave_test")
    assert output["summary"]["exact_duplicate_claim_count"] == 1
    assert "not independent corroboration" in output["duplicate_claims"][0]["interpretation"]


def test_recovery_policy_retries_rate_limit_with_bounded_backoff():
    decision = classify_failure(ModelError("HTTP 429"), attempt=1, max_attempts=3)
    assert decision["category"] == "RATE_LIMITED"
    assert decision["action"] == "RETRY_BOUNDED"
    assert decision["delay_seconds"] == 2


def test_recovery_policy_does_not_retry_authentication_failure():
    decision = classify_failure(ModelError("HTTP 401"), attempt=1, max_attempts=3)
    assert decision["category"] == "PROVIDER_AUTHORIZATION"
    assert decision["action"] == "CONFIGURATION_REQUIRED"
    assert decision["retryable"] is False


def test_recovery_policy_escalates_after_retry_budget_exhausted():
    decision = classify_failure(ModelError("HTTP 503"), attempt=3, max_attempts=3)
    assert decision["action"] == "ESCALATE_RETRY_EXHAUSTED"
    assert decision["exhausted"] is True
    assert decision["delay_seconds"] == 0


def test_recovery_policy_sanitizes_secrets_from_error_summaries():
    decision = classify_failure(ModelError("network error: Bearer secret-token sk-1234567890abc"), 1, 3)
    assert "secret-token" not in decision["safe_error_summary"]
    assert "1234567890abc" not in decision["safe_error_summary"]


def test_node_halt_is_not_automatically_retried():
    decision = classify_failure(NodeHalt("required evidence missing"), 1, 3)
    assert decision["category"] == "INPUT_OR_EVIDENCE_BLOCKED"
    assert decision["retryable"] is False
    assert decision["action"] == "FAIL_PERMANENT"


def test_reconciliation_records_host_relationship_without_claiming_independence():
    from probatum.verifiers.reconciliation import PairAssessments, reconcile_evidence

    class PairModel:
        identity = "review.example/pair"
        def ask(self, system, user, schema):
            assert schema is PairAssessments
            import json, re
            match = re.search(r"PAIRS_JSON:\n(.+)$", user, re.S)
            rows = json.loads(match.group(1)) if match else []
            return PairAssessments(assessments=[{
                "finding_a_id": row["finding_a_id"], "finding_b_id": row["finding_b_id"],
                "relation": "CONSISTENT", "severity": "MINOR", "rationale": "No contradiction in excerpts."}
                for row in rows])

    findings = [
        {"id": "F1", "claim": "Acme revenue in 2025 was 10 million dollars", "source_id": 1,
         "source_ref": "https://one.example/report", "quote": "Revenue was 10 million dollars in 2025."},
        {"id": "F2", "claim": "Acme revenue in 2025 was 10 million dollars", "source_id": 2,
         "source_ref": "https://two.example/report", "quote": "Revenue was 10 million dollars in 2025."},
    ]
    source_catalog = [
        {"source_id": 1, "sha256": "a" * 64, "trust_class": "untrusted_web", "extraction_status": "OK"},
        {"source_id": 2, "sha256": "b" * 64, "trust_class": "untrusted_web", "extraction_status": "OK"},
    ]
    result = reconcile_evidence(PairModel(), findings, source_catalog)
    provenance = result["assessments"][0]["source_provenance"]
    assert provenance["origin_relation"] == "DISTINCT_HOST"
    assert provenance["independence_status"] == "NOT_ESTABLISHED"
    assert "independent ownership" in " ".join(result["limitations"])


def test_integration_assurance_record_contains_claim_ledger_and_coordination(tmp_path):
    import json
    from probatum.context.manager import Context
    from probatum.intent.intake import Intake
    from probatum.kernel.store import Store
    from probatum.orchestration.orchestrator import Orchestrator
    from probatum.assurance.controller import Assurance
    from tests.fakes import Producer, Evaluator, TEXT

    store = Store(str(tmp_path / "probatum-v014-integration.db"))
    producer, evaluator = Producer(), Evaluator()
    intake, context = Intake(store, producer), Context(store)
    task_id = intake.receive("Compare Tool A based on cost")
    intake.confirm(task_id, intake.draft(task_id)["version"])
    context.add_file(task_id, "comparison.txt", TEXT)
    context.finalize(task_id)
    Orchestrator(store, producer, planner_enabled=False).run(task_id)
    final = Assurance(store, producer, evaluator).run(task_id)
    record = next(json.loads(row["content"]) for row in store.artifacts(task_id)
                  if row["node_id"] == "assurance_record")

    assert final["state"] == "FINALIZED"
    assert "claim_uncertainty" in record["gate_results"]
    assert record["claim_uncertainty_ledger"]["claims"]
    assert record["execution_intelligence"]["coordination_waves"]
    assert record["checks_run"][-1]["gate"] == "claim_uncertainty"


def test_claim_ledger_keeps_unread_unrelated_sources_as_visible_limitations_without_blocking_supported_claims():
    statements, findings, sources = _ledger_inputs()
    ledger = build_claim_uncertainty_ledger(
        statements, findings, sources, {"status": "NOT_APPLICABLE"},
        ["12.txt was not read because the context limit was reached."],
    )
    assert ledger["status"] == "PASS_WITH_LIMITATIONS"
    assert ledger["summary"]["summary_uncertainties"]
    assert ledger["claims"][0]["status"] == "MODEL_SUPPORTED"
    from probatum.assurance.gates import gate_results
    from probatum.contracts import Check
    gates = gate_results(
        {"result": "PASS"},
        {"statements": [{"verdict": "SUPPORTED"}]},
        {"issues": []}, 1,
        {"status": "PASS"}, {"status": "PASS"}, {"status": "UNKNOWN"},
        {"status": "NOT_APPLICABLE"}, ledger,
    )
    assert gates["claim_uncertainty"] is Check.PASS
