"""Shared assurance policy declarations.

Kept in the contracts layer so execution planning and assurance evaluation use
one source of truth without introducing an orchestration/assurance import cycle.
"""
PROFILES = {
    "LIGHT": {
        "description": "Low-risk formatting and simple transformations.",
        "required_gates": {"citations", "alignment", "execution_audit"},
        "blind_required": False,
    },
    "STANDARD": {
        "description": "Research, analysis and document production.",
        "required_gates": {"quotes", "citations", "claim_support", "review", "alignment", "execution_audit", "evidence_reconciliation", "claim_uncertainty"},
        "blind_required": False,
    },
    "STRICT": {
        "description": "Complex multi-step tasks requiring adversarial independent review.",
        "required_gates": {"quotes", "citations", "claim_support", "review", "alignment", "execution_audit", "blind", "evidence_reconciliation", "claim_uncertainty"},
        "blind_required": True,
    },
}

PROFILE_RANK = {"LIGHT": 0, "STANDARD": 1, "STRICT": 2}


# Family-specific gates are not interchangeable with research citation gates.
# The domain checks below are the assurance floors for the three v0.16 families;
# STRICT adds a context-isolated blind evaluation.
FAMILY_GATES = {
    "reasoned_answer": {
        "LIGHT": {"execution_audit", "intent_alignment"},
        "STANDARD": {"execution_audit", "intent_alignment"},
        "STRICT": {"execution_audit", "intent_alignment", "blind"},
    },
    "content_transformation": {
        "LIGHT": {"execution_audit", "literal_fidelity", "semantic_fidelity"},
        "STANDARD": {"execution_audit", "literal_fidelity", "semantic_fidelity"},
        "STRICT": {"execution_audit", "literal_fidelity", "semantic_fidelity", "blind"},
    },
    "structured_data_analysis": {
        "LIGHT": {"execution_audit", "data_integrity", "narrative_review", "supported_scope"},
        "STANDARD": {"execution_audit", "data_integrity", "narrative_review", "supported_scope"},
        "STRICT": {"execution_audit", "data_integrity", "narrative_review", "supported_scope", "blind"},
    },
    "project_planning": {
        "LIGHT": {"execution_audit", "plan_structure", "plan_only_boundary", "intent_alignment"},
        "STANDARD": {"execution_audit", "plan_structure", "plan_only_boundary", "intent_alignment"},
        "STRICT": {"execution_audit", "plan_structure", "plan_only_boundary", "intent_alignment", "blind"},
    },
}
