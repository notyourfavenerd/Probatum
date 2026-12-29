"""Citation validator: is every sentence tied to a verified finding?"""
import re

from probatum.capabilities.base import Run
from probatum.kernel.requirements import requirements_text
from probatum.validators.parsing import CITE, sentences


def citation_validator(run: Run) -> tuple[str, dict]:
    ids = {f["id"] for f in run.input("validation")["verified"]}
    return "validation", check_citations(run.input("report")["markdown"], ids, given_text(run.rec))


FIGURE = re.compile(r"[$\u20ac\u00a3\u20a6\u00a5\u20b9]\s?\d(?:[\d,.]*\d)?|\d(?:[\d,.]*\d)?\s?(?:%|(?:USD|EUR|GBP|NGN)\b)")


def figures(text: str) -> set[str]:
    return {re.sub(r"\s", "", f) for f in FIGURE.findall(text)}


def given_text(rec: dict) -> str:
    """What the user supplied: a report may repeat these figures without a citation."""
    spec = rec.get("spec") or {}
    return "\n".join([rec.get("original_request", ""), *spec.get("clarifications", []),
                      *(c["text"] for c in spec.get("criteria", [])), requirements_text(spec)])


def check_citations(md: str, ids: set[str], given: str = "") -> dict:
    cited = set(CITE.findall(md))
    unknown = sorted(cited - ids)
    # anything bracketed that names a finding but is not exactly [F<n>], such as [F1, F9] or [F1-F3]
    malformed = [b for b in re.findall(r"\[[^\[\]]*\bF\s*\d[^\[\]]*\]", md) if not CITE.fullmatch(b)]
    found = sentences(md)
    uncited = [s["raw"][:80] for s in found if not s["cites"] and not s["exempt"]]
    # headings and 'Not covered' need no citation, but a new price or percentage there is a claim
    known = figures(given)
    hidden = [s["raw"][:80] for s in found if s["exempt"] and not s["cites"] and figures(s["text"]) - known]
    empty = [s["raw"][:80] for s in found if s["cites"] and not re.search(r"[^\W_]", s["text"])]

    def check(cid, expected, bad, ok):
        return {"check_id": cid, "expected_condition": expected, "observed_value": " | ".join(bad[:10]) or ok,
                "pass_state": "FAIL" if bad else "PASS"}
    checks = [check("citations_exist", "every [F#] is a verified finding", unknown, "all exist"),
              check("has_citations", "report cites at least one finding", [] if cited else ["none cited"], f"{len(cited)} cited"),
              check("citation_format", "each citation is exactly [F#]", malformed, "all well formed"),
              check("every_sentence_cited", "every sentence outside headings and 'Not covered' has a citation", uncited, "all cited"),
              check("no_uncited_figures", "headings and 'Not covered' add no uncited price or percentage", hidden, "none"),
              check("no_empty_citation", "every citation is attached to a claim", empty, "none")]
    bad = [c["check_id"] for c in checks if c["pass_state"] == "FAIL"]
    return {"validator_id": "citation_validator", "validator_version": "1.2", "checks": checks,
            "result": "FAIL" if bad else "PASS", "blocking_findings": bad,
            "scope": "citation integrity and coverage only; says nothing about whether claims are true"}
