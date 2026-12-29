"""Gateway and clarification. The model proposes; this code decides the state."""
import uuid
import hashlib
import re
from datetime import datetime, timezone

from pydantic import BaseModel, Field

from probatum.contracts import Criterion, IntentContract, IntentStatus
from probatum.contracts.domain import Clarification
from probatum.kernel.budget import model_usage_context
from probatum.kernel.llm import Model, ModelRouter
from probatum.kernel.model_selection import classify_task_complexity, is_high_risk_request
from probatum.kernel.state import IllegalTransition
from probatum.kernel.store import Conflict, Store
from probatum.kernel.tasks import carry, task_from

SYSTEM = """You turn a user's task request into a useful draft intent contract. Your job is to REMOVE
friction, not conduct an interview.

INFER reasonable, conventional, low-risk details from the request and use reversible defaults.
Record meaningful defaults in permitted_assumptions, and label them as defaults rather than as
preferences the user explicitly stated. Do not ask about ordinary preferences, formatting, tone,
level of detail, audience, budget, team size, dates or other details when a reasonable default can
be used, the request already implies the answer, or the information can be discovered from
supplied/authorized context. Do not ask users to restate information they have already provided.

Ask a clarification ONLY when all of these are true:
1. A specific fact is genuinely missing or contradictory.
2. There is no safe, reasonable default or permitted way to resolve it.
3. Guessing could materially change the requested outcome, create a safety/privacy/legal/
   financial risk, or cause an irreversible/external action to happen incorrectly.
4. The task cannot responsibly proceed without this answer. If it can proceed while noting a
   limitation, proceed and record that limitation in a relevant constraint or verification
   expectation instead of asking.

Ask at most ONE concise, specific, decision-critical question in this draft. Ask the single
most important question first. Never ask a list of interview questions or ask for information
merely because it might make the result slightly better. Before asking, inspect the full request,
all answers/corrections and the previous question-and-answer history. Never repeat, paraphrase,
repackage or ask again for something already answered. If an earlier answer resolves the issue,
use it. If a separate critical issue remains, ask about that issue only.

Put reversible defaults in permitted_assumptions. Extract explicit constraints, must-preserve
details, prohibited actions, deliverables and verification expectations only when supported by
the request or answers. Never invent authorization, permissions, user preferences, source facts
or acceptance requirements."""


class Draft(BaseModel):
    desired_outcome: str = Field(min_length=1)
    acceptance_criteria: list[str] = Field(min_length=1)
    decision_critical_unknowns: list[str] = Field(default_factory=list)
    permitted_assumptions: list[str] = Field(default_factory=list)
    constraints: dict = Field(default_factory=dict)
    must_preserve: list[str] = Field(default_factory=list)
    prohibited_actions: list[str] = Field(default_factory=list)
    required_deliverables: list[str] = Field(default_factory=list)
    verification_expectations: list[str] = Field(default_factory=list)
    authorized_tools: list[str] = Field(default_factory=list)
    required_approvals: list[str] = Field(default_factory=list)


_QUESTION_STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "before", "can", "could", "do",
    "does", "for", "from", "how", "i", "if", "in", "is", "it", "me", "my", "of",
    "on", "or", "please", "should", "that", "the", "there", "this", "to", "what",
    "when", "where", "which", "who", "will", "with", "would", "you", "your",
    "comparison", "analysis", "project", "task", "result", "output", "report", "document", "use", "need", "want",
}


def _question_terms(value: str) -> set[str]:
    return {word for word in re.findall(r"[a-z0-9]+", str(value).lower())
            if len(word) > 2 and word not in _QUESTION_STOPWORDS}


def _is_repeat_question(candidate: str, previous: list[str]) -> bool:
    """Catch exact and strongly overlapping repeats; semantic repeats are also guarded by prompt history."""
    candidate_terms = _question_terms(candidate)
    if not candidate_terms:
        return False
    normalized = " ".join(re.findall(r"[a-z0-9]+", candidate.lower()))
    for old in previous:
        old_normalized = " ".join(re.findall(r"[a-z0-9]+", str(old).lower()))
        if normalized == old_normalized:
            return True
        old_terms = _question_terms(old)
        if not old_terms:
            continue
        overlap = len(candidate_terms & old_terms)
        # Be conservative: suppress only very close lexical variants, not questions
        # that merely share a broad topic word.
        smaller = min(len(candidate_terms), len(old_terms))
        if overlap and overlap / smaller >= 0.85 and smaller <= 2:
            return True
        if overlap >= 2 and overlap / smaller >= 0.8:
            return True
    return False


class Intake:
    def __init__(self, store: Store, model: Model, fast_model: Model | None = None):
        self.store, self.model, self.fast_model = store, model, fast_model

    def _model_for_request(self, request: str) -> Model:
        """Use FAST only for short, low-risk intake; standard remains the fallback."""
        if self.fast_model is None or is_high_risk_request(request):
            return self.model
        complexity = classify_task_complexity({"brief": request})
        if complexity["level"] != "SIMPLE" or len(request) > 800:
            return self.model
        return ModelRouter(self.fast_model, self.model, role="intent_fast")

    def receive(self, text: str, owner_id: str = "local-user") -> str:
        task_id = uuid.uuid4().hex
        self.store.create(task_id, text, owner_id)  # recorded before any model call
        return task_id

    def draft(self, task_id: str, answer: str | None = None) -> dict:
        rec = self.store.get(task_id)
        if rec["state"] not in ("GATEWAY_RECORDED", "INTENT_DRAFTED", "CLARIFICATION_REQUIRED"):
            raise IllegalTransition(f"cannot redraft in {rec['state']}")
        answers = rec.get("answers", []) + ([answer] if answer else [])
        if answer:  # save the user's words even if the model call then fails
            previous_contract = rec.get("contract") or {}
            unknowns = previous_contract.get("decision_critical_unknowns", [])
            question = unknowns[0] if unknowns else "Additional clarification or correction"
            self.store.add_clarification(Clarification(
                clarification_id="cl_" + uuid.uuid4().hex[:16], task_id=task_id,
                tenant_id=rec.get("tenant_id") or f"tenant:{rec.get('owner_id', 'local-user')}",
                question=question, answer=answer, answered_by=rec.get("owner_id", "local-user"),
                answered_at=datetime.now(timezone.utc).isoformat(),
                applies_to_contract_version=max(1, int(previous_contract.get("version", 1))),
            ))
            self.store.save(task_id, rec["version"], rec["state"], carry(rec, answers=answers), "user answer")
            rec = self.store.get(task_id)
        clarification_history = self.store.clarifications(task_id)
        history_lines = [f"{index}. Previously asked: {item.question}\n   User answered: {item.answer}"
                         for index, item in enumerate(clarification_history, 1)]
        prompt = (
            f"REQUEST:\n{rec['original_request']}\n\n"
            "ANSWERS AND CORRECTIONS (in order):\n"
            + ("\n".join(f"- {item}" for item in answers) or "- none")
            + "\n\nPREVIOUS CLARIFICATION HISTORY (already resolved; do not ask again):\n"
            + ("\n".join(history_lines) or "- none")
            + "\n\nRe-evaluate the request using all information above. Ask only if a separate, "
              "unresolved decision-critical fact still prevents responsible progress."
        )
        task_owner = str(rec.get("owner_id") or "local-user")
        selected_model = self._model_for_request(rec["original_request"])
        with model_usage_context(task_id, task_owner, str(rec.get("tenant_id") or f"tenant:{task_owner}")):
            d = selected_model.ask(SYSTEM, prompt, Draft)
        previous_questions = [item.question for item in clarification_history]
        # One question at a time keeps intake conversational. The model sees the full
        # Q&A history; this final guard catches exact and near-verbatim repeats.
        fresh_questions = [q.strip() for q in d.decision_critical_unknowns
                           if isinstance(q, str) and q.strip()
                           and not _is_repeat_question(q.strip(), previous_questions)]
        unknowns = tuple(fresh_questions[:1])
        previous_version = int((rec.get("contract") or {}).get("version", 0))
        contract = IntentContract(
            contract_id="ic_" + uuid.uuid4().hex[:16], version=previous_version + 1, task_id=task_id,
            original_request=rec["original_request"],
            original_request_hash=hashlib.sha256(rec["original_request"].encode()).hexdigest(),
            desired_outcome=d.desired_outcome,
            acceptance_criteria=tuple(Criterion(id=f"c{i}", text=t) for i, t in enumerate(d.acceptance_criteria, 1)),
            constraints=d.constraints, must_preserve=tuple(d.must_preserve),
            prohibited_actions=tuple(d.prohibited_actions), required_deliverables=tuple(d.required_deliverables),
            verification_expectations=tuple(d.verification_expectations), authorized_tools=tuple(d.authorized_tools),
            required_approvals=tuple(d.required_approvals), clarification_answers=tuple(answers),
            decision_critical_unknowns=unknowns, permitted_assumptions=tuple(d.permitted_assumptions),
            intent_status=IntentStatus.CLARIFICATION_REQUIRED if unknowns else IntentStatus.DRAFT)
        task = task_from(rec)
        if task.state != "INTENT_DRAFTED":
            task.move("INTENT_DRAFTED", "model draft")
        if unknowns:
            task.move("CLARIFICATION_REQUIRED", "open questions")
        self.store.save(task_id, rec["version"], task.state,
                        carry(rec, answers=answers, contract=contract.model_dump(mode="json")), "intent drafted")
        return self.store.get(task_id)

    def confirm(self, task_id: str, version: int, confirmed_by: str = "local-user") -> dict:
        """Only the user confirms, and only the exact version they were shown."""
        rec = self.store.get(task_id)
        if rec["version"] != version:
            raise Conflict("draft changed; review it again")
        if list((rec.get("contract") or {}).get("clarification_answers", [])) != rec.get("answers", []):
            raise Conflict("your last answer has not been applied to this draft yet; retry before confirming")
        task = task_from(rec)
        task.move("INTENT_CONFIRMED", "user confirmed")
        contract = IntentContract.model_validate({**rec["contract"], "intent_status": "CONFIRMED",
                                                  "confirmed_by": confirmed_by,
                                                  "confirmed_at": datetime.now(timezone.utc).isoformat(),
                                                  "confirmed_version": rec["contract"]["version"]})
        self.store.save(task_id, version, task.state,
                        carry(rec, contract=contract.model_dump(mode="json")), "user confirmed")
        return self.store.get(task_id)
