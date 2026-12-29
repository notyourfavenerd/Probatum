# Probatum demo walkthrough

This guide explains the technical walkthrough included with the submission. It uses two tasks so the reviewer can see both a useful completed result and an assurance outcome that refuses to overclaim.

## What the demo is proving

The demo follows this loop:

```text
Describe → Confirm → Prepare context → Compile workflow → Execute → Check → Deliver or review
```

The first task demonstrates successful evaluated delivery. The second task injects a known unsupported claim to demonstrate failure visibility and human escalation.

The controlled fault is intentional. It is not presented as an ordinary user task.

## Task 1: customer complaint handling guide

### User goal

Prepare a guide for handling customer complaints.

### What the viewer should see

1. The user describes the task in ordinary language.
2. Probatum drafts the desired outcome and acceptance criteria.
3. The user confirms the exact contract.
4. Execution is unavailable before confirmation.
5. The task enters the source and execution stages.
6. The primary role produces the guide.
7. The evaluator checks the result against the confirmed criteria.
8. The deliverable appears beside the assurance record.

### Capabilities demonstrated

- Intent extraction and confirmation.
- Requirement normalization.
- Role-aware model routing.
- Registered workflow execution.
- Criterion-level evaluation.
- Deliverable and assurance-record presentation.
- User-visible limitations where a configured check is not available.

### What this does not claim

The successful task does not prove that every sentence is universally true. It shows that the configured gates for that task produced a recorded outcome and that the user can inspect the checks and limitations.

## Task 2: controlled unsupported-claim test

### Test condition

The run uses the built-in `unsupported_claim` demo fault. The fault adds a deliberately unsupported claim to the run so the assurance path can be observed.

### What the viewer should see

1. The system starts from a confirmed task contract.
2. The controlled fault is added explicitly for the demo.
3. The result is evaluated against the confirmed contract.
4. Evidence and requirement checks do not silently convert missing support into a pass.
5. `UNKNOWN` remains `UNKNOWN` when a check cannot establish an answer.
6. A failed mandatory criterion remains a failure.
7. The system records the limitation and recovery information.
8. The user can request human review of the deliverable.

### Capabilities demonstrated

- Fault-injection path for assurance testing.
- Deterministic quote, citation, requirement, and execution-integrity checks where applicable.
- Explicit `PASS`, `FAIL`, and `UNKNOWN` gate states.
- Bounded repair policy.
- Safe human review handoff.
- Assurance record disclosure of the injected condition.

### What this does not claim

This clip demonstrates detection and escalation. It explains bounded repair and re-checking, but it does not by itself prove that every possible failure in every provider or deployment will be detected.

## Architecture behind the screens

The two tasks use the same application-owned execution path:

```text
Confirmed intent
    ↓
Context and permission checks
    ↓
Task-family classification
    ↓
Validated workflow graph
    ↓
Registered capabilities and typed artifacts
    ↓
Persisted execution state and wave records
    ↓
Deliverable assembly
    ↓
Assurance checks, repair, or review
    ↓
Final disposition and assurance record
```

The model can generate task content and structured evaluation responses. Application code controls the capability registry, input and output contracts, permission grants, state transitions, artifact persistence, and final disposition.

## How to reproduce the controlled fault

The browser demo exposes a development-only fault selector after the task is ready to run. Select `Add one unsupported claim` and run the task.

The API request shape is:

```http
POST /tasks/{task_id}/run
Content-Type: application/json

{"demo_fault":"unsupported_claim"}
```

This path is intended for demonstrations and assurance tests. Do not use it as a production task input.

## Where to inspect the implementation

- Intent and task creation: `probatum/intent/` and `probatum/compiler/`
- Task-family contracts: `probatum/kernel/task_families.py`
- Registered capabilities: `probatum/orchestration/registry.py`
- Plan construction and validation: `probatum/orchestration/plan.py`
- Stateful execution and recovery: `probatum/orchestration/orchestrator.py`
- Tool permissions and action records: `probatum/tools/`
- Assurance controller and repair loop: `probatum/assurance/controller.py`
- Assurance gates and disposition: `probatum/assurance/gates.py` and `probatum/kernel/disposition.py`
- User-facing result and review flow: `probatum/api/static/app.js`
- End-to-end and fault regression coverage: `tests/` and `benchmark/`

## Reviewer interpretation

The first task answers: “Can Probatum produce useful work through a confirmed, inspectable workflow?”

The second task answers: “What does Probatum do when the result cannot be supported?”

The product claim is the combination: Probatum delivers work and shows the evidence and uncertainty needed to decide whether that work is ready to use.
