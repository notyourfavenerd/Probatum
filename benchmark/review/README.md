# Independent fixture review packet

## Purpose
Review the quality of benchmark fixture design before formal held-out evaluation. This is not a review of model outputs and does not certify Probatum.

## Reviewer procedure
1. Review each row in `fixture_review_template.csv` independently.
2. Read the request and the complete source packet. Judge whether the prompt is understandable and whether the source material is sufficient for the requested task.
3. Assess whether each mandatory criterion is explicitly supported by the request/source packet and whether each forbidden pattern correctly captures an unacceptable answer. Regex patterns are shown as authored; reviewers may flag overbroad or underbroad patterns.
4. Score the five design dimensions from 0–4: 0 absent/invalid, 1 major defect, 2 material limitations, 3 acceptable, 4 strong/unambiguous.
5. Mark `material_defect` as `yes` or `no`. Explain every score of 0, 1, or 4 and every material defect in `reviewer_rationale`.
6. Record reviewer identifier and date. Do not fill fields on behalf of another reviewer.

## Independence and holdout discipline
- Reviewers should not be involved in authoring the fixture they assess where avoidable.
- Keep reviewer judgments separate; do not reconcile disagreements silently. Record adjudication as a separate artifact.
- This packet reviews fixture construction. It does not authorize prompt/policy tuning against held-out model outputs.
- Freeze the exact reviewed `cases.json` and record its SHA-256 before running formal held-out evaluation. Any subsequent changes invalidate the prior holdout.

## Interpretation
A fixture can be rejected even if it is syntactically valid. In particular, reviewers should flag criteria that are not objectively testable, regexes that match incidental wording rather than meaning, ambiguous source authority, missing context, and prompts whose expected response cannot be determined from the supplied evidence.
