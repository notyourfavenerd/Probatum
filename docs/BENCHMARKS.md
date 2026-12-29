# Benchmark Methodology

## Purpose

Probatum's benchmark harness is intended to make selected failure modes measurable and repeatable. It complements unit, contract, integration, security, and browser tests; it does not replace them or establish general factual accuracy.

## Fixture corpus

The current `benchmark/cases.json` contains **25 synthetic fixtures** across six task families:

| Task family | Fixtures |
|---|---:|
| `research_report` | 10 |
| `structured_document_analysis` | 3 |
| `software_project_review` | 3 |
| `content_transformation` | 3 |
| `structured_data_analysis` | 3 |
| `project_planning` | 3 |
| **Total** | **25** |

The split is 13 development cases and 12 held-out cases. Every family is represented in both splits. The corpus is small and hand-authored; it is a diagnostic set, not a statistically representative sample of real user tasks.

The held-out fixtures are provisional until independently reviewed and frozen. Do not tune prompts, policy, scoring, or workflows against held-out model results. If held-out cases are inspected during tuning, they no longer function as an independent holdout and should be replaced before formal evaluation.

## Metrics and interpretation

The harness reports measures including:

- mandatory requirement completion;
- false completion, including completion-like outcomes with seeded unsupported claims or unmet mandatory requirements;
- seeded unsupported-claim escape rate;
- expected-outcome conformance for fixtures with prohibited outcomes;
- clarification precision/recall;
- model-call count and elapsed time.

Benchmark summaries can include 95% Wilson intervals for binomial rates. These intervals describe sampling uncertainty for the observed fixture proportion; they do not remove selection bias or make a small curated corpus representative. Publish the numerator, denominator, sample size, interval, provider/model identity, run date, fixture hash, family composition, and errors for any reported result.

Task-family labels are corpus coverage tags. The current harness does not independently establish runtime classification precision/recall. A seeded fault test demonstrates behavior on that specific planted failure; it is not a general failure-detection rate.

## Reproduce checks

```bash
python -m benchmark.run --dry-run
pytest tests/test_benchmark.py -q
pytest -q
```

A dry run validates the fixture and harness path. It is **not** a model-backed benchmark result. A comparative run requires separately configured producer and evaluator endpoints (and optional blind reviewer configuration). Keep credentials out of result files. Review and redact output before publication.

## Human evaluation

The human review rubric is at [`benchmark/rubrics/human_review_v1.md`](../benchmark/rubrics/human_review_v1.md). The fixture-design review instructions and template are in [`benchmark/review/`](../benchmark/review/). Independent fixture review and a human panel evaluation have not been completed for this package; no human benchmark score is claimed.

Reviewers score intent fidelity, requirement coverage, evidence support, unsupported-claim control, context handling, outcome calibration, usefulness, and trust transparency. Reviewers should record rationales and evidence spans for extreme scores and material defects.

## Test evidence boundaries

Repository tests use deterministic fixtures and fake providers where appropriate. They establish behavior for the tested inputs and mocks. They do not prove that a live model provider, search provider, PostgreSQL cluster, S3-compatible store, or hosted deployment is healthy. A timed-out test suite is not a passing suite. Report only test groups that actually completed.

## Release interpretation

A zero observed error rate on a small fixture set is not a guarantee of zero real-world risk. Do not claim statistical power, absolute accuracy, general hallucination elimination, or public-beta readiness based only on these fixtures.
