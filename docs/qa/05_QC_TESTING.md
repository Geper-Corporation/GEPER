# 05 · QC Testing

**Method:** `qa/pipeline/test_qa_interpretation.py` against `geper/report/negative_result.py` (`evaluate_qc`, `qc_gate`, `classify_outcome`), plus existing `test_negative_result_*`, `test_fc_d6_analysis_completeness_gate`, `bridge` QC-contract tests.
**Verdict:** PASS. The gate is conservative by construction: *any unknown fact pushes away from "negative"*.

Thresholds are only used when explicitly configured (`GEPER_QC_MEAN_COVERAGE_DEPTH_PASS_MIN`, `…_BASES_AT_20X_PASS_MIN`, `…_Q30_SCORE_PASS_MIN`). Tests set 30 / 90 / 85 for the purpose of the test only — **these are not approved clinical thresholds** (the repo states they still need laboratory-owner approval).

| ID | Scenario | Expected | Result |
|---|---|---|---|
| QC-01 | All three metrics found and ≥ threshold, LIMS passed | `resolved` | **PASS** |
| QC-02 | Mean coverage 5× (< 30) | `blocked` | **PASS** |
| QC-03 | `bases_at_20x` = 50 % (< 90) | `blocked` | **PASS** |
| QC-04 | LIMS says *passed* but measurement fails | `blocked` + reason `lims_passed_contradicted_by_measurement` (measurement wins) | **PASS** |
| QC-05 | Measurements good but LIMS *not* passed | not `resolved` | **PASS** |
| QC-06 | Missing QC: `None`, `{}`, metric `None`, all `not_run`, one `not_run` | `unresolved` or `blocked`, never `resolved` | **PASS** (5/5) |
| QC-07 | Garbage values: NaN, ±inf, −1, `"high"`, `None`, `True` | never `resolved` | **PASS** (6/6) |
| QC-08 | No thresholds configured (even with perfect numbers) | `unresolved` (never invent a threshold) | **PASS** |
| QC-09 | `bases_at_20x` producer | Kim never computes it (`not_run`) → a Kim-only run can never reach a clean negative until a producer exists or the owner decides | **Confirmed (by design, documented)** — flag for product owner |
| QC-10 | Failed QC cannot proceed to a report | `qc_failed` outranks everything; `qc_failed` / `analysis_incomplete` documents are written as audit trail but are not recordable (`run_complete=false`) | **PASS** (`test_qc_fail_never_negative`; existing orchestrator tests) |
| QC-11 | Failed-QC sample at the HTTP layer | QC verdict `passed`/`failed` only (`pending`/`maybe` → 4xx); only Lab technician may record | **PASS** |

| QC-12 | Re-record a failed QC verdict as passed (HTTP, same technician) | refused or second-person approval | **PASS after fix — QA-BUG-010** (409; only a reasoned two-person correction can change it) |

## Observation
QC-09 is the most important operational point: with Kim as the producer, the "no variants in validated scope" outcome is unreachable by design. That is safe but must be a conscious product decision.
