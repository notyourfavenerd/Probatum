"""Assurance profile accessors; policy declarations live in shared contracts."""
from probatum.contracts.assurance import PROFILES, PROFILE_RANK
from probatum.contracts.domain import AssuranceProfile


def required_gates(profile: str) -> set[str]:
    return set(assurance_profile(profile).required_gates)


def family_assurance_profile(family_id: str, profile: str) -> AssuranceProfile:
    """Return the canonical family-specific assurance floor."""
    from probatum.contracts.assurance import FAMILY_GATES
    try:
        gates = set(FAMILY_GATES[family_id][profile])
    except KeyError:
        raise ValueError(f"no assurance gate profile for {family_id}/{profile}") from None
    return AssuranceProfile(profile_id=f"{family_id}:{profile}",
        description=f"{profile} assurance requirements for {family_id}",
        required_gates=sorted(gates), blind_required="blind" in gates,
        minimum_independence="DIFFERENT_PROVIDER" if "blind" in gates else "NONE")


def required_family_gates(family_id: str, profile: str) -> set[str]:
    """Return reviewed domain gates through the canonical assurance contract."""
    return set(family_assurance_profile(family_id, profile).required_gates)


def assurance_profile(profile: str) -> AssuranceProfile:
    """Return the canonical, validated assurance policy for a named profile."""
    try:
        policy = PROFILES[profile]
    except KeyError:
        raise ValueError(f"unknown assurance profile {profile}") from None
    return AssuranceProfile(
        profile_id=profile,
        description=policy["description"],
        required_gates=sorted(policy["required_gates"]),
        blind_required=bool(policy.get("blind_required", False)),
        minimum_independence="DIFFERENT_PROVIDER" if policy.get("blind_required") else "NONE",
    )
