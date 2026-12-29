"""How extracted requirements are written into prompts. Shared by writers and reviewers."""


def requirements_text(spec: dict) -> str:
    """The extracted requirements that every writer and reviewer must see."""
    rows = [("MUST PRESERVE", spec.get("must_preserve")), ("PROHIBITED", spec.get("prohibited_actions")),
            ("REQUIRED DELIVERABLES", spec.get("required_deliverables")),
            ("VERIFICATION EXPECTATIONS", spec.get("verification_expectations")),
            ("CONSTRAINTS", [f"{k}: {v}" for k, v in (spec.get("constraints") or {}).items()])]
    return "".join(f"\n{label}: {'; '.join(map(str, items))}" for label, items in rows if items)
