# 06 · Variant & Clinical Interpretation Testing

**Method:** `qa/pipeline/test_qa_interpretation.py` (ACMG `_combine`, outcome classification, VUS rule) plus existing `geper/tests` (ACMG, ClinVar, gnomAD, ClinGen, evidence).
**Verdict:** PASS for the logic tested. **This is software verification only, not clinical validation:** classification correctness against curated truth sets needs qualified clinical reviewers (see `docs/review/CLINICAL_VALIDATION_PROTOCOL.md`).

| ID | Scenario | Expected | Result |
|---|---|---|---|
| INT-01 | PVS1 + PS1 | Pathogenic | **PASS** |
| INT-02 | PVS1 + PM2 | Likely Pathogenic (or Pathogenic) | **PASS** |
| INT-03 | BA1 stand-alone | Benign | **PASS** |
| INT-04 | BA1 together with a strong pathogenic criterion | Uncertain Significance + review (contradiction, never auto-Benign) | **PASS** |
| INT-05 | PS1 vs BS1 (conflict) | Uncertain Significance (no over-call) | **PASS** |
| INT-06 | No criteria triggered | Uncertain Significance | **PASS** |
| INT-07 | Criterion `not_evaluated` (no data) | does not count towards a class | **PASS** |
| INT-08 | Single supporting-strength pathogenic (PP3) | Uncertain Significance | **PASS** |
| INT-09 | **VUS-only result is never labelled negative:** `reportable_variant_count` counts VUS as reportable, and `classify_outcome` *raises* if asked for a negative with reportable variants | yes | **PASS** |
| INT-10 | Benign / Likely Benign only | `no_reportable_variants` (not a clean negative; variants remain in the JSON) | **PASS** |
| INT-11 | Variant with *no usable class* | counted as reportable (fail-safe) | **PASS** |
| INT-12 | Unrecognised class string (`"garbage"`) | counted as reportable (was: **not** reportable) | **FIXED** QA-OBS-009: only exact `Benign` / `Likely Benign` are left out; any other string, like `None`, is reportable (`geper/report/negative_result.py`; regression `geper/tests/test_qa_obs_009_unknown_acmg_class_is_reportable.py`) |
| INT-13 | Missing ClinVar / gnomAD evidence | "not evaluated"/failed lookup is *not* treated as "absent" | **PASS** via existing `test_gnomad_lookup_failure_not_absent`, `test_clinvar_failed_lookup_wording`, `test_clinvar_c2_remediation` |
| INT-14 | ACMG/AMP output completeness and point system | recorded `net_points`, trace, per-criterion rationale | **PASS** via `test_acmg_net_points` and `ACMG_CRITERIA_COVERAGE.md` |
| INT-15 | Real-model scores (AlphaMissense, ESM2, MMSplice …) | stable | **NOT RUN** with weights; recorded-fixture and `real_model`-marked tests are deselected by default |

## For the clinical reviewers (not QA-closable)
Concordance against ClinVar expert-panel calls, threshold calibration (e.g. PP3/BP4 score cut-offs), and gene-specific rule specifications.
