"""Bounded repair: rewrite once from the problems found, then every check runs again."""
from probatum.kernel.requirements import requirements_text
from probatum.agents.schemas import Report
from probatum.assurance.gates import rid
from probatum.kernel.llm import Model

MAX_REPAIRS = 1

REPAIR = """REPAIR the report. Rewrite it using ONLY the supported findings. Remove or correct every statement listed
under PROBLEMS. Every sentence, bullet and table row must cite like [F2], one id per pair of brackets. Do not add new claims or uncited sentences. Keep headings short and keep a '## Not covered' section."""


def problems(A: dict, r: int) -> list[str]:
    bad = [f'{s["id"]}: {s["text"]} ({s["verdict"]}: {s["note"]})' for s in A[rid("support", r)]["statements"] if s["verdict"] != "SUPPORTED"]
    bad += [f'review: {i["issue"]}' for i in A[rid("review", r)]["issues"] if i["severity"] == "BLOCKING"]
    bad += [f'citation check {c["check_id"]} failed: {c["observed_value"]}'
            for c in A[rid("check", r)]["checks"] if c["pass_state"] == "FAIL"]
    return bad


def repair_report(producer: Model, md: str, bad: list[str], quotes: dict, spec: dict | None = None) -> Report:
    facts = "\n".join(f'{k}: {v["claim"]}' for k, v in quotes.items())
    return producer.ask(REPAIR, f"REPORT:\n{md}\n\nPROBLEMS:\n" + "\n".join(bad) + f"\n\nFINDINGS:\n{facts}{requirements_text(spec or {})}", Report)
