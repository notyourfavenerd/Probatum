"""Deterministic execution auditor.

Checks are intentionally narrow: this auditor can prove state/lineage integrity
and rule compliance, not that an LLM's semantic conclusion is true.
"""
import hashlib
import json

from probatum.orchestration.plan import validate_plan, validate_family_plan


def _snapshot_intact(source: dict) -> bool:
    if source.get("extraction_status") == "REVOKED":
        revocation = (source.get("metadata") or {}).get("source_revocation") or {}
        return (not source.get("text", "") and "source_revoked" in source.get("flags", [])
                and revocation.get("original_sha256") == source.get("sha256"))
    content = hashlib.sha256(source["text"].encode()).hexdigest()
    meta = source.get("metadata") or {}
    if source["kind"] == "pdf_page" and "page_content_sha256" in meta:
        # Extracted PDF pages are identified by file, page and content together.
        identity = f"{meta.get('pdf_sha256')}:{meta.get('page_number')}:{content}"
        return (content == meta["page_content_sha256"]
                and hashlib.sha256(identity.encode()).hexdigest() == source["sha256"])
    return content == source["sha256"]


def audit_execution(rec: dict, store) -> dict:
    findings: list[dict] = []

    def add(check_id: str, passed: bool | None, detail: str):
        findings.append({"check_id": check_id, "status": "PASS" if passed is True else "FAIL" if passed is False else "UNKNOWN",
                         "detail": detail})

    plan = rec.get("plan") or {}
    try:
        validate_plan(plan)
        if plan.get("task_family"):
            validate_family_plan(plan)
        add("plan_integrity", True, "persisted plan matches the reviewed task-family topology, is acyclic and references registered pinned capabilities")
    except Exception as exc:
        add("plan_integrity", False, f"plan validation failed: {type(exc).__name__}: {exc}")

    nodes = {str(n.get("id")): n for n in plan.get("nodes", [])}
    missing_required = [n.get("id") for n in plan.get("nodes", [])
                        if n.get("required", True) and n.get("status") != "SUCCEEDED"]
    add("required_nodes", not missing_required, "all required nodes succeeded" if not missing_required else f"required nodes not successful: {missing_required}")

    bad_deps = []
    for node in plan.get("nodes", []):
        if node.get("status") == "SUCCEEDED":
            for dep in node.get("depends_on", []):
                if str(dep) not in nodes or nodes[str(dep)].get("status") != "SUCCEEDED":
                    bad_deps.append({"node": node.get("id"), "dependency": dep})
    add("dependency_integrity", not bad_deps, "all successful nodes had successful dependencies" if not bad_deps else str(bad_deps))

    artifact_rows = store.artifacts(rec["task_id"], latest_only=False)
    corrupt = []
    by_artifact_id = {int(a["artifact_id"]): a for a in artifact_rows}
    if len(by_artifact_id) != len(artifact_rows):
        corrupt.append("duplicate artifact identifiers")
    for artifact in artifact_rows:
        digest = hashlib.sha256(artifact["content"].encode()).hexdigest()
        if digest != artifact["sha256"]:
            corrupt.append(f"hash:{artifact['artifact_id']}")
    for node in plan.get("nodes", []):
        if node.get("status") != "SUCCEEDED":
            continue
        artifact_id = node.get("artifact_id")
        artifact = by_artifact_id.get(int(artifact_id)) if artifact_id is not None else None
        if artifact is None:
            corrupt.append(f"missing-artifact-id:{node.get('id')}:{artifact_id}")
        elif str(artifact["node_id"]) != str(node.get("id")):
            corrupt.append(f"wrong-node-artifact:{node.get('id')}:{artifact_id}")
    add("artifact_integrity", not corrupt,
        "every successful node points to its exact immutable artifact and every artifact hash matches"
        if not corrupt else str(corrupt))

    source_rows = store.sources(rec["task_id"], with_text=True)
    bad_sources = [s["source_id"] for s in source_rows if not _snapshot_intact(s)]
    add("source_snapshot_integrity", not bad_sources,
        "all source text snapshots match their content hashes" if not bad_sources else f"mismatched source IDs: {bad_sources}")

    revocation_reader = getattr(store, "source_revocations_for_task", None)
    if callable(revocation_reader):
        revocations = revocation_reader(rec["task_id"])
        add("source_revocation_awareness", None if revocations else True,
            ("no source revocations affect this task" if not revocations else
             f"{len(revocations)} source revocation event(s) affect this task; existing deliverable artifacts were not automatically regenerated and require reassessment"))
    else:
        # Older test adapters and third-party store implementations may not yet
        # expose the revocation query. Missing capability is UNKNOWN, never PASS.
        add("source_revocation_awareness", None,
            "store adapter cannot establish whether source revocations affect this task")

    events = store.audit_events(rec["task_id"])
    valid_chain = True
    previous = "GENESIS"
    expected_sequence = 1
    for event in events:
        if event["sequence"] != expected_sequence or event["previous_hash"] != previous:
            valid_chain = False
            break
        material = json.dumps({"task_id": rec["task_id"], "sequence": event["sequence"],
                               "event_type": event["event_type"], "actor_type": event["actor_type"],
                               "actor_id": event["actor_id"], "payload": event["payload"],
                               "previous_hash": previous, "at": event["at"]},
                              sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256(material.encode()).hexdigest()
        if digest != event["event_hash"]:
            valid_chain = False
            break
        previous = event["event_hash"]
        expected_sequence += 1
    add("event_chain_integrity", valid_chain, "append-only task event hash chain verified" if valid_chain else "event chain hash mismatch")

    # Tool action transitions are separate from task lifecycle events, but are
    # hash-bound and must pair a persisted STARTED record with one terminal state.
    try:
        action_records = store.tool_actions(rec["task_id"])
        grouped_actions = {}
        for action in action_records:
            grouped_actions.setdefault(action.action_id, []).append(action)
        tool_errors, tool_unknown = [], []
        for action_id, sequence in grouped_actions.items():
            if sequence[0].status != "STARTED" or len(sequence) > 2:
                tool_errors.append(f"invalid action lifecycle:{action_id}")
                continue
            if len(sequence) == 1:
                tool_unknown.append(f"unfinished action:{action_id}")
                continue
            if sequence[1].status not in {"SUCCEEDED", "FAILED", "UNKNOWN"}:
                tool_errors.append(f"invalid terminal state:{action_id}")
            first, last = sequence[0], sequence[-1]
            identity_first = (first.task_id, first.tool_id, first.tool_version, first.scope, first.idempotency_key,
                              first.request_sha256, first.authorized_by, first.user_grant_id)
            identity_last = (last.task_id, last.tool_id, last.tool_version, last.scope, last.idempotency_key,
                             last.request_sha256, last.authorized_by, last.user_grant_id)
            if identity_first != identity_last or not first.authorized_by:
                tool_errors.append(f"action identity or authorization mismatch:{action_id}")
            if not first.user_grant_id:
                tool_unknown.append(f"legacy action has no persisted user-grant reference:{action_id}")
            else:
                try:
                    grants = store.tool_grant_history(rec["task_id"], rec["owner_id"])
                    matching = [grant for grant in grants if grant.grant_id == first.user_grant_id and grant.status == "GRANTED"]
                    if not matching:
                        tool_errors.append(f"action references missing user grant:{action_id}")
                    else:
                        grant = matching[0]
                        if (grant.owner_id != first.authorized_by or grant.tool_id != first.tool_id
                                or grant.tool_version != first.tool_version
                                or not set(first.scope.split(",")).issubset(set(grant.scopes))
                                or grant.created_at > first.started_at
                                or (grant.expires_at and grant.expires_at <= first.started_at)):
                            tool_errors.append(f"action grant lineage mismatch:{action_id}")
                        revoked_before_action = any(g.grant_id == grant.grant_id and g.status == "REVOKED"
                                                    and g.revoked_at and g.revoked_at <= first.started_at
                                                    for g in grants)
                        if revoked_before_action:
                            tool_errors.append(f"action used a previously revoked grant:{action_id}")
                except Exception as exc:
                    tool_unknown.append(f"grant history unavailable:{type(exc).__name__}")
            if last.status == "UNKNOWN":
                tool_unknown.append(f"unknown outcome:{action_id}")
        tool_state = False if tool_errors else None if tool_unknown else True
        add("tool_action_integrity", tool_state,
            "tool action ledger hashes, authorization identities and STARTED-to-terminal transitions verified"
            if tool_state is True else "; ".join(tool_errors or tool_unknown))
    except Exception as exc:
        add("tool_action_integrity", None, f"tool action ledger could not be verified: {type(exc).__name__}")


    # User grants are a separate immutable, hashed ledger. Verify that every
    # grant begins with GRANTED and has at most one terminal REVOKED event.
    try:
        grant_events = store.tool_grant_history(rec["task_id"], rec["owner_id"])
        grants_by_id = {}
        for grant in grant_events:
            grants_by_id.setdefault(grant.grant_id, []).append(grant)
        grant_errors = []
        for grant_id, sequence in grants_by_id.items():
            if sequence[0].status != "GRANTED" or len(sequence) > 2:
                grant_errors.append(f"invalid grant lifecycle:{grant_id}")
                continue
            first = sequence[0]
            if any((item.task_id, item.tenant_id, item.owner_id, item.tool_id, item.tool_version,
                    item.scopes, item.granted_by, item.created_at) !=
                   (first.task_id, first.tenant_id, first.owner_id, first.tool_id, first.tool_version,
                    first.scopes, first.granted_by, first.created_at) for item in sequence[1:]):
                grant_errors.append(f"grant identity changed:{grant_id}")
            if len(sequence) == 2 and sequence[1].status != "REVOKED":
                grant_errors.append(f"invalid grant terminal state:{grant_id}")
            if first.owner_id != first.granted_by or first.task_id != rec["task_id"]:
                grant_errors.append(f"grant ownership mismatch:{grant_id}")
        add("tool_grant_integrity", not grant_errors,
            "explicit user-grant ledger hashes, ownership and revocation transitions verified"
            if not grant_errors else "; ".join(grant_errors))
    except AttributeError:
        add("tool_grant_integrity", None, "store adapter does not expose the tool-grant ledger")
    except Exception as exc:
        add("tool_grant_integrity", None, f"tool grant ledger could not be verified: {type(exc).__name__}")

    # Recovery metadata is deterministic process evidence. It verifies that a
    # retryable node was not marked permanent and that the configured attempt
    # ceiling was not exceeded; it does not judge whether a retry will succeed.
    recovery_errors = []
    if plan.get("active_execution_wave"):
        recovery_errors.append("active execution wave remained open at assurance time")
    for node in plan.get("nodes", []):
        attempts = int(node.get("attempts", 0) or 0)
        history = node.get("recovery_history", []) or []
        for decision in history:
            try:
                attempt = int(decision.get("attempt", 0))
                maximum = int(decision.get("max_attempts", 0))
            except (TypeError, ValueError):
                recovery_errors.append(f"invalid recovery decision for node {node.get('id')}")
                continue
            if attempt < 1 or maximum < 1 or attempt > maximum or attempt > attempts:
                recovery_errors.append(f"recovery attempt bounds invalid for node {node.get('id')}")
            if decision.get("action") == "RETRY_BOUNDED" and attempt >= maximum:
                recovery_errors.append(f"retry was allowed after attempt budget exhaustion for node {node.get('id')}")
        if node.get("status") == "FAILED_RETRYABLE":
            last = history[-1] if history else {}
            if last.get("action") != "RETRY_BOUNDED":
                recovery_errors.append(f"retryable node {node.get('id')} has no retryable recovery decision")
    add("recovery_policy_integrity", not recovery_errors,
        "recovery decisions respect attempt budgets and no execution wave remains open"
        if not recovery_errors else str(recovery_errors))

    statuses = {f["status"] for f in findings}
    overall = "FAIL" if "FAIL" in statuses else "PASS" if statuses == {"PASS"} else "UNKNOWN"
    return {"schema_version": "1.0", "auditor_id": "execution_auditor", "method": "DETERMINISTIC",
            "status": overall, "checks": findings,
            "scope": "state, plan, dependency, artifact/source hash and event-chain integrity; semantic correctness is assessed separately"}
