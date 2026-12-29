"""Quote validator: does each quoted passage exist in the saved source?"""
from probatum.capabilities.base import NodeHalt, Run
from probatum.validators.parsing import find_quote, norm

MIN_QUOTE = 15


def quote_validator(run: Run) -> tuple[str, dict]:
    """Checks only that each quote exists in the saved source. It does not check that the quote supports the claim."""
    texts = {s["source_id"]: (s["ref"], norm(s["text"])) for s in run.store.sources(run.rec["task_id"], with_text=True)}
    verified, rejected, checks = [], [], []
    for f in run.input("findings")["findings"]:
        ref, text = texts.get(f["source_id"], (None, None))
        quote = norm(f["quote"])
        context = find_quote(quote, text) if text is not None and len(quote) >= MIN_QUOTE else None
        reason = ("unknown source" if text is None else "quote too short" if len(quote) < MIN_QUOTE
                  else None if context else "quote not found in saved source")
        checks.append({"check_id": f"quote:{len(checks) + 1}", "expected_condition": "quote appears in saved source text",
                       "observed_value": reason or "found", "pass_state": "FAIL" if reason else "PASS"})
        if reason:
            rejected.append({**f, "reason": reason})
        else:
            verified.append({**f, "id": f"F{len(verified) + 1}", "source_ref": ref, "context": context})
    if not verified:
        raise NodeHalt("no finding could be tied to a passage in a saved source")
    return "validation", {"validator_id": "quote_validator", "validator_version": "1.0", "checks": checks,
                          "verified": verified, "rejected": rejected,
                          "scope": "quote existence only; claim support is checked separately"}
