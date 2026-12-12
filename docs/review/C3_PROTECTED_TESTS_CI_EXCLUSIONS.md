# C3 protected tests: explicit-ID exclusion from the `geper/ pytest` CI job, with tracking

**Prepared by:** worker WP11 (final engineering freeze), 2026-11-29. **Authority:** the founder's confirmation of 2026-11-29 (section 1). **Scope:** the CI configuration of the `geper-tests` job and its documentation; no application code, no migration, no `clinical/` code and none of the eight protected C3 files was touched. **This document is not a clinical statement and not a clinical approval.**

**Tracking status: CLOSED** (resolution condition 1 of section 3 was met: the founder approved correcting the protected fixture; QA-BUG-005). **Owner: the founder.** **Opened: 2026-11-29.** **Closed: 2026-12-10 (uncommitted, awaiting review).**

> **HISTORICAL RECORD below.** Everything after this box describes the exclusion as it was. As of this correction: `geper/tests/c3_grch37_full_engine_driver.py` writes a VCF with FORMAT and exactly one platform-shaped sample column (`C3_SAMPLE_ID`, D-02 shape), so the real engine's run is signed by the production `signoff.approve` through the UNCHANGED RPT-10 gate; the one assertion in `test_sign_off_content_hash_and_determinism` that pinned hash version 2 (a sites-only document) now pins version 3 (a document that names a sample), the same value the replacement harness asserts (difference D1). The 18 `--deselect` options and `geper/tests/c3_ci_deselected_ids.txt` are REMOVED; `geper/tests/test_c3_ci_exclusion_guard.py` now pins the opposite state (no deselect, no -k/--ignore/-m, the new pins of the eight protected files, the driver's D-02 VCF and unmodified production sign-off call). The replacement harness is KEPT: it still characterises that a sites-only VCF is refused (`--sites-only`). Sites-only runs remain not signable; no gate was weakened. Evidence: the protected module 49 passed with real CPU torch (see `docs/qa/BUG_REPORT.md`, QA-BUG-005).

## 1. Decision record

| Item | Record |
|---|---|
| Decision | **CONFIRMED by the founder, 2026-11-29:** PRESERVE all 18 protected C3 tests (they stay in the repository, byte-identical, runnable locally, not retired) and exclude them in CI by **EXPLICIT TEST-ID DESELECTION only** (`--deselect <node id>`, one per id), with tracking for resolution (this document). No `-k` pattern, no `--ignore` of a file or directory, no marker or `-m` expression that could hide other tests. |
| Builds on | the founder's B1 decision (OPT-1a + OPT-3b, `B1_RPT10_DECISION_PACKAGE.md` section 9): the RPT-10 sample-identity gate stays exactly as built (an unlinked, sites-only run is NOT SIGNABLE), the eight protected C3 files stay byte-identical, a non-protected replacement harness supplies a platform sample identity. Option 2 of `C3_REPLACEMENT_HARNESS.md` section 8 (an id-listed deselect with a comment) is the option taken. |
| Why these tests are red in CI | the protected driver (`geper/tests/c3_grch37_full_engine_driver.py`) calls the production `signoff.approve` on a sites-only VCF (no FORMAT/sample column). The RPT-10 gate refuses it with `SignoffError ... (sample_identity_missing)`. 17 ids error with real torch for that reason; the 18th (`test_removing_one_recorded_clinvar_search_...`) never reaches the sign-off, passes with real torch and fails only without torch. |
| What was changed | `.github/workflows/pytest.yml` (the `Run pytest` step of `geper-tests`: 18 `--deselect` options, nothing else), `geper/tests/c3_ci_deselected_ids.txt` (new), `geper/tests/test_c3_ci_exclusion_guard.py` (new), this document (new), cross-references in `CI_READINESS_PACKAGE.md`, `B1_RPT10_DECISION_PACKAGE.md`, `C3_REPLACEMENT_HARNESS.md`. |
| What was not changed | the gate (`geper/review/signoff.py`), any application code, migrations, `clinical/`, the eight protected files (SHA-256 checked before and after, and pinned by the guard test), the other CI jobs, `geper/pytest.ini`. |

Consequence stated plainly: id 18 passes when real torch is installed, so where the CI image has torch its deselection also removes one passing test from the job. It is part of the founder-confirmed list of 18 and is kept in it; narrowing the list is a founder decision and is not made here.

## 2. The 18 excluded ids

Node ids are repository-root-relative here (the form of `C3_REPLACEMENT_HARNESS.md` section 8 and of `geper/tests/c3_ci_deselected_ids.txt`). The CI job runs from `geper/`, so its `--deselect` ids drop the leading `geper/` (section 4).

| # | Node id | Protected file | Failing mode | Same-named replacement test (runs in the same CI job) | Replacement status |
|---|---|---|---|---|---|
| 1 | `geper/tests/test_c3_grch37_full_engine.py::TestAnUnrecordedRequestStopsTheRealEngine::test_removing_one_recorded_clinvar_search_aborts_the_run_and_names_the_request` | `geper/tests/test_c3_grch37_full_engine.py` | FAIL without torch (`ModuleNotFoundError: No module named 'torch'` in the driver subprocess); **passes with real torch** (never reaches the sign-off) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestAnUnrecordedRequestStopsTheRealEnginePlatformIdentity::test_removing_one_recorded_clinvar_search_aborts_the_run_and_names_the_request` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 2 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_document_level_facts` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_document_level_facts` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 3 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_hgvs_c_is_reported_on_the_ensembl_transcript_not_on_nm_007294` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_hgvs_c_is_reported_on_the_ensembl_transcript_not_on_nm_007294` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 4 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_lims_json_and_csv` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_lims_json_and_csv` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 5 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_pdfs_never_present_the_own_record_as_an_anchor` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_pdfs_never_present_the_own_record_as_an_anchor` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 6 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_ps1_pm5_status_anchors_and_explicit_own_record_exclusion` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_ps1_pm5_status_anchors_and_explicit_own_record_exclusion` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 7 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_sign_off_content_hash_and_determinism` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_sign_off_content_hash_and_determinism` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 8 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_exclusion_reason_is_recorded_in_the_json_document` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_the_exclusion_reason_is_recorded_in_the_json_document` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 9 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_own_record_is_not_independent_evidence_in_the_structured_result` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_the_own_record_is_not_independent_evidence_in_the_structured_result` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 10 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_production_geper_report_md_never_presents_the_own_record_as_an_anchor` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_the_production_geper_report_md_never_presents_the_own_record_as_an_anchor` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 11 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_reviewed_markdown_never_presents_the_own_record_as_an_anchor` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_the_reviewed_markdown_never_presents_the_own_record_as_an_anchor` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 12 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_run_completed_on_recorded_data_only` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngine::test_the_run_completed_on_recorded_data_only` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 13 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngineCoordinateIdentityPath::test_ps1_pm5_outcomes_equal_the_predictions_and_the_default_run` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngineCoordinateIdentityPath::test_ps1_pm5_outcomes_equal_the_predictions_and_the_default_run` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 14 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngineCoordinateIdentityPath::test_the_own_record_is_excluded_on_its_grch37_coordinates` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngineCoordinateIdentityPath::test_the_own_record_is_excluded_on_its_grch37_coordinates` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 15 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngineCoordinateIdentityPath::test_the_run_completed_on_recorded_data_only` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch37FullEngineCoordinateIdentityPath::test_the_run_completed_on_recorded_data_only` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 16 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch38Control::test_reports_do_not_present_the_own_record_as_an_anchor_in_grch38_either` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch38Control::test_reports_do_not_present_the_own_record_as_an_anchor_in_grch38_either` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 17 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch38Control::test_same_ps1_pm5_outcomes_as_grch37_and_as_the_predictions` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch38Control::test_same_ps1_pm5_outcomes_as_grch37_and_as_the_predictions` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |
| 18 | `geper/tests/test_c3_grch37_full_engine.py::TestGrch38Control::test_the_control_completed_and_used_only_the_declared_sources` | `geper/tests/test_c3_grch37_full_engine.py` | ERROR in `setUpClass` with real torch: `SignoffError: ... (sample_identity_missing)`; ERROR without torch (`ModuleNotFoundError: No module named 'torch'`) | `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py::TestPlatformIdentityGrch38Control::test_the_control_completed_and_used_only_the_declared_sources` | FIXED AND VERIFIED locally with real torch (35 pass); not verified on GitHub |

Replacement coverage, id by id and with the one disclosed difference (D1: the replacement asserts content-hash version 3, the protected test pins the stale value 2): `C3_REPLACEMENT_HARNESS.md` section 4. The pairing of the 18 names is enforced by `test_every_protected_driver_test_has_a_replacement_of_the_same_name` (needs torch and a database) and, from the source text without either, by `geper/tests/test_c3_ci_exclusion_guard.py`.

## 3. Tracking and resolution conditions

**Tracking status: OPEN.** Owner: the founder. The exclusion stays until one of the following happens; nothing else removes it, and engineering does not remove it on its own.

1. **A founder-approved change of the protected harness** (the eight protected files are protected: a change needs the founder's explicit approval, a new hash baseline and an update of `geper/tests/test_c3_ci_exclusion_guard.py` and of the replacement harness's own hash pin). `C3_REPLACEMENT_HARNESS.md` section 4.2 records that a harness change alone would not turn `test_sign_off_content_hash_and_determinism` green (it pins content-hash version 2; D1).
2. **A retirement decision** by the founder: the protected tests are retired in favour of the replacement harness, which covers all 18 ids (`C3_REPLACEMENT_HARNESS.md` option 3). This is a later, explicit act; it has not been taken.
3. **Clinical approving an unlinked-run policy** (row C-15 of `APPROVAL_TRACKER.md`, section CL-4 of `B6_CLINICAL_DECISION_REGISTER.md`: whether any run with no sample identity may ever be signed, and as what). Under OPT-1a the software answer today is "never"; if Clinical decided otherwise and the founder changed the gate accordingly, the protected harness could run unchanged.

When any of the three happens, remove the 18 `--deselect` lines, `geper/tests/c3_ci_deselected_ids.txt` and the guard test (or rewrite them to the new state) in the same change, and close this document with the date and the decision. Until then the guard test fails if the workflow, the id list, this document or the protected files drift from the 18.

## 4. Commands

**Run the 18 locally** (the protected tests are not deselected by `geper/pytest.ini`; the shared test environment has no torch, so expect 1 failed + 17 errors; with real torch 17 errors and the 18th passing; no database is needed):

```bash
cd <repo-root>
export PYTHONPATH=<repo-root> GEPER_DEV_INSECURE=1
$PY -m pytest -p no:cacheprovider -q --no-header -rfE $(cat geper/tests/c3_ci_deselected_ids.txt)
# or the whole protected file (49 tests: 31 pass + the 18 without torch; 32 pass + 17 errors with real torch)
cd geper && $PY -m pytest -c pytest.ini tests/test_c3_grch37_full_engine.py -p no:cacheprovider -q --no-header -rfE
```

**The CI deselect fragment** (the `Run pytest` step of the `geper-tests` job, working directory `geper/`; this is the whole command, `-c pytest.ini ...` unchanged):

```
python -m pytest -c pytest.ini tests/ api/tests/ ../bridge/tests -v -rs \
  --deselect tests/test_c3_grch37_full_engine.py::TestAnUnrecordedRequestStopsTheRealEngine::test_removing_one_recorded_clinvar_search_aborts_the_run_and_names_the_request \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_document_level_facts \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_hgvs_c_is_reported_on_the_ensembl_transcript_not_on_nm_007294 \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_lims_json_and_csv \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_pdfs_never_present_the_own_record_as_an_anchor \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_ps1_pm5_status_anchors_and_explicit_own_record_exclusion \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_sign_off_content_hash_and_determinism \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_exclusion_reason_is_recorded_in_the_json_document \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_own_record_is_not_independent_evidence_in_the_structured_result \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_production_geper_report_md_never_presents_the_own_record_as_an_anchor \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_reviewed_markdown_never_presents_the_own_record_as_an_anchor \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_run_completed_on_recorded_data_only \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngineCoordinateIdentityPath::test_ps1_pm5_outcomes_equal_the_predictions_and_the_default_run \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngineCoordinateIdentityPath::test_the_own_record_is_excluded_on_its_grch37_coordinates \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch37FullEngineCoordinateIdentityPath::test_the_run_completed_on_recorded_data_only \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch38Control::test_reports_do_not_present_the_own_record_as_an_anchor_in_grch38_either \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch38Control::test_same_ps1_pm5_outcomes_as_grch37_and_as_the_predictions \
  --deselect tests/test_c3_grch37_full_engine.py::TestGrch38Control::test_the_control_completed_and_used_only_the_declared_sources
```

**The guard** (no torch, no database): `cd geper && $PY -m pytest -c pytest.ini tests/test_c3_ci_exclusion_guard.py -q`.

## 5. What the exclusion does NOT mean

* It does **not** mean the protected behaviour is validated by CI. The 18 protected tests do not run in CI; they are preserved and runnable locally, and locally they fail by design.
* The CI coverage of the same behaviour is the **replacement harness** (`geper/api/tests/test_c3_grch37_full_engine_platform_identity.py`, 35 tests, run by the same job; it needs the job's real CPU torch and PostgreSQL service). It has **not been run on GitHub**: every statement about the job's result is a local measurement (`CI_READINESS_PACKAGE.md`).
* It does **not** weaken the RPT-10 gate, accepts no unlinked run for sign-off and decides nothing for Clinical.
* It is **not clinical validation** and not an approval of anything. These are software-behaviour checks on recorded data.
* It hides **nothing else**: every other test of the job still runs, and the guard test fails if a `-k`, `--ignore`, `-m` expression or another `--deselect` appears in the geper job.

## 6. Not excluded: seven model-stack failures observed outside CI (NOT VERIFIED on 2026-11-29; RESOLVED 2026-11-30, see the update at the end of this section)

The campaign worker C2 ran the CI command with real torch and the optional model stack in a scratch environment and observed **7 failures that are not in the baseline of 18** (register row ONB-67, which words them as the mmsplice test, four Enformer/Borzoi/SpliceFormer integration/plugin tests and two never-crashes tests (7 in all; the earlier wording said five integration tests: corrected at the final freeze to match C2's id list, which is the authority and is listed below); evidence `verify2/C2.md` section 2.3, `campaign_evidence/C2/ci_style_torch_full.log`, `ci_torch_failed_ids.txt`). They are **not deselected and not hidden** (on 2026-11-29 they were also untouched; the five that were test defects were fixed on 2026-11-30, see the update below). They passed or were skipped in the shared environment. [SUPERSEDED 2026-11-30: whether CI's own image runs them was NOT VERIFIED on 2026-11-29; the first real run answered it, see the update below.] Ids as C2 recorded them (relative to `geper/`):

```
tests/test_pipe12_pinned_references_mmsplice.py::test_an_installed_mmsplice_of_another_version_is_refused[None]
tests/test_borzoi_plugin.py::TestBorzoiLoadImpl::test_license_guard_allows_johahi_repo
tests/test_new_plugins_integration.py::TestEnformerAndBorzoiEnabledTogetherThroughManager::test_both_plugins_load_and_predict_independently
tests/test_spliceformer_integration.py::TestSpliceFormerEnabledAlongsideEnformerAndBorzoiThroughManager::test_all_three_plugins_load_and_predict_independently
tests/test_spliceformer_integration.py::TestSpliceFormerEnabledAlongsideEnformerAndBorzoiThroughManager::test_spliceformer_failing_to_load_does_not_affect_enformer_or_borzoi
tests/test_new_plugins_integration.py::TestBothPluginsDisabledByDefault::test_manager_predict_never_crashes_for_either
tests/test_spliceformer_integration.py::TestSpliceFormerRegisteredAlongsideEnformerAndBorzoi::test_manager_predict_never_crashes_for_any_of_the_three
```

C2's classification: the first (mmsplice `[None]`) is an environment-dependent latent test defect (it fails where the pinned mmsplice is installed); the next four (the Borzoi license-guard test and three integration tests) are tests that reach the fail-closed PIPE-12 checkpoint gate when the optional Borzoi/Enformer/SpliceFormer packages are installed (intended product behaviour; they are normally hidden by `skipUnless`); the last two ("never crashes") pass alone and fail only in the full real-package run (order-dependent, not explained). These are open items for whoever verifies the first real CI run; they are not part of the founder's decision above.

**UPDATE 2026-11-30 (WP15; register ONB-67, now FIXED AND VERIFIED; evidence: the log of the first real GitHub Actions run, workflow `pytest` run 673, and worker D's `WD.md`, both in the session scratchpad outside the repository).**

* **In the real CI environment** (the `geper/ pytest` job: torch 2.7.1+cpu real, transformers 4.56.2, no enformer-pytorch, borzoi-pytorch or mmsplice) the seven ids gave **3 PASSED** (the mmsplice `[None]` test and the two never-crashes tests) and **4 SKIPPED** (the optional Enformer/Borzoi packages are not installed there), **0 failed**; the job passed. CI cannot show the defects below because the optional packages are absent from it.
* **Ids 1 to 5 were TEST DEFECTS, not product defects** (reproduced locally by worker D with the optional packages installed): the four integration/plugin tests were written before the fail-closed PIPE-12 checkpoint-digest gate and mocked only `from_pretrained`, so the gate refused an unpinned or MagicMock repository id; the mmsplice `[None]` test inherited 'mmsplice not installed' from the machine and fails where the pinned mmsplice 2.4.0 is installed. FIXED in commit 15e491b (test files only; the gate is replaced with the repository's existing `mock.patch` convention, the installed-version lookup is pinned, cache directories are temporary; no skip decorator, no product file); 8 sibling tests of the same class were made hermetic. Verified: CI-faithful environment 66 passed, 22 skipped (five files); with the optional packages at the lock versions installed, offline, 88 passed, 0 failed.
* **Ids 6 and 7 (the two never-crashes tests) are EXPLAINED AS ENVIRONMENT, with no edit:** with the optional packages installed AND a reachable HuggingFace host they download the pinned checkpoints and run a real CPU forward pass that exceeds the 300 s per-test ceiling; the network guard refuses only non-loopback sockets and the sandbox's proxy is on loopback. Offline they pass; in CI the packages are absent. Residual: not proved with real weights; an optional hardening is tracker E-24.
* The seven ids remain outside the 18 and are still **not** deselected. No product defect was found.

## 7. Verification of this change (local; nothing was run on GitHub)

See the engineering record `verify2/WP11.md` (exact commands, counts and SHA-256). In short: `actionlint` 1.7.12 clean on the workflow; the guard and the negative controls pass; the 18 ids are deselected by the exact CI argument form and nothing else is. **Not verified: a real GitHub run of the job.**

## 8. The 18 ids, one per line (the machine-readable copy is `geper/tests/c3_ci_deselected_ids.txt`)

```
geper/tests/test_c3_grch37_full_engine.py::TestAnUnrecordedRequestStopsTheRealEngine::test_removing_one_recorded_clinvar_search_aborts_the_run_and_names_the_request
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_document_level_facts
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_hgvs_c_is_reported_on_the_ensembl_transcript_not_on_nm_007294
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_lims_json_and_csv
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_pdfs_never_present_the_own_record_as_an_anchor
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_ps1_pm5_status_anchors_and_explicit_own_record_exclusion
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_sign_off_content_hash_and_determinism
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_exclusion_reason_is_recorded_in_the_json_document
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_own_record_is_not_independent_evidence_in_the_structured_result
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_production_geper_report_md_never_presents_the_own_record_as_an_anchor
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_reviewed_markdown_never_presents_the_own_record_as_an_anchor
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngine::test_the_run_completed_on_recorded_data_only
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngineCoordinateIdentityPath::test_ps1_pm5_outcomes_equal_the_predictions_and_the_default_run
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngineCoordinateIdentityPath::test_the_own_record_is_excluded_on_its_grch37_coordinates
geper/tests/test_c3_grch37_full_engine.py::TestGrch37FullEngineCoordinateIdentityPath::test_the_run_completed_on_recorded_data_only
geper/tests/test_c3_grch37_full_engine.py::TestGrch38Control::test_reports_do_not_present_the_own_record_as_an_anchor_in_grch38_either
geper/tests/test_c3_grch37_full_engine.py::TestGrch38Control::test_same_ps1_pm5_outcomes_as_grch37_and_as_the_predictions
geper/tests/test_c3_grch37_full_engine.py::TestGrch38Control::test_the_control_completed_and_used_only_the_declared_sources
```
