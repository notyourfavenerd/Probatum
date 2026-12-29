"""Kernel context contracts stay aligned with executable capability manifests."""
from probatum.kernel.task_families import TASK_FAMILIES
from probatum.orchestration.registry import REGISTRY


def test_every_family_context_capability_contract_matches_runtime_registry():
    for family_id, family in TASK_FAMILIES.items():
        expected = family.capability_contract()
        cap = REGISTRY.get(family.extractor_capability)
        assert cap is not None, family_id
        assert expected["version"] == cap.version, family_id
        assert expected["kind"].lower() == cap.kind, family_id
        assert expected["required_context"] == list(cap.required_context), family_id
        assert expected["required_input_artifact_kinds"] == list(cap.required_input_artifact_kinds), family_id
        assert expected["optional_input_artifact_kinds"] == list(cap.optional_input_artifact_kinds), family_id
        assert expected["tool_scopes"] == list(cap.tool_scopes), family_id
        assert expected["risk_class"] == cap.risk_class, family_id
        assert expected["side_effect_level"] == cap.side_effect_level, family_id
