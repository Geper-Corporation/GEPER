# Proposed historical-manifest updates (FOR REVIEW; nothing applied)

Status: **PROPOSAL ONLY. No historical manifest, report or evidence file has been modified.** Applying any of this needs explicit authorisation.

## 1. Manifests that exist

* `docs/review/ENGINEERING_HANDOFF_PACKAGE_v1.sha256` (257 entries; 34 differ from the working tree)
* `docs/review/evidence/onb57/MANIFEST_0023_derived.sha256` (1366 entries; 210 differ)

Most differences were **already present on master** before this branch (drift from earlier merged work). Only
entries marked "this branch" below are caused by this QA work. Do not treat the drift as new regressions.

## 2. Entries changed by this branch (handoff manifest)

| File | Old (in handoff manifest) | New (this branch) |
|---|---|---|
| `geper/tests/c3_grch37_full_engine_driver.py` | `9d35edcd7a83f1c649c41025f2c21f3f6136c6f541136bb88c9f7d5dd57ed0bf` | `a322fb86537f58df292216f97e1999afdfb4779aa36a14e31aa16c321240e048` |
| `geper/tests/test_c3_grch37_full_engine.py` | `877e865581d0c54665698f0ef1397e3845a964ae7c5cfbe345f292b65f2a1915` | `caa18c8c1a322e1113f5236fe6956a463fa433144372c0759592eca47747ba01` |
| `geper/tests/c3_platform_identity_driver.py` | `48beb47018d8eab77863b43756e559d3c3aa83602abd96e9ac052df94aae5e77` | `13d816c3eb420fc6644fbb79b2b15a52beb11ca09e200c9f42a037151b4d6e58` |
| `geper/tests/test_c3_ci_exclusion_guard.py` | `d53388af0c85d642b10afee7413e545709473967793265411fb51a066a03c5a7` | `a3d8b05b1afa4c18f24285cf86c62dbac860a8b99623d0de876d999b7c29e571` |
| `geper/api/tests/test_c3_grch37_full_engine_platform_identity.py` | `04d3afb2efa149347b47eb1337aed7e39d0f1f868e974735dca389bb8e303344` | `a839516551eba54ce44fbd8bf52723f52f64d5dcca2bc024a6dd2000177d0419` |
| `docs/review/C3_PROTECTED_TESTS_CI_EXCLUSIONS.md` | `551fb128abd23cecebf634172172ffb1376a65788fabc99f6b1c35c933436616` | `8dece9c351b9b4fca3a7865b47ed21b11408f142dd66a8fd8d5b59a835b2642e` |
| `geper/tests/c3_ci_deselected_ids.txt` | `dfee0cb1a54077006e22207b0d0702cee1cf2ac9adf52666e2803a2dde24004d` | `REMOVED` |
| `clinical/tests/test_b11_http_real_login_bound_roles.py` | `aa3d89c8a7ba4c4f35e37bb1476528cc8b7e32cb3c4c6be659f5db47514a00e5` | `daf70b87a6025198a27c9f2b56f6191361184f526ba39ea1307634bca648d046` |
| `docs/review/B5_LEGAL_PRIVACY_DECISION_REGISTER.md` | `45f8049a98168bacc65227bdab4be29969ad5cea5e6e302cd06e699a81fba82d` | `087c04485135bd4fb56a553f53662ee5ec62c69cdd800c9e0e408d7361faac78` |

Other handoff entries changed by this branch: `clinical/app.py`, `clinical/platform_access.py`,
`clinical/tests/test_onb_db_platform_functions.py`, `clinical/tests/test_onb_db_privileges.py`.
Recompute each with `sha256sum` at the time of regeneration.

## 3. Entries that would be removed or added

* Remove: `geper/tests/c3_ci_deselected_ids.txt` (the 18 C3 deselections were removed; the file was deleted).
* Add (new in this branch, untracked): migrations 0034 to 0037 and rollbacks, new tests, and these review docs.

Untracked/added paths currently in the worktree:

* `clinical/client_context_dependency.py`
* `clinical/migrations/0034_audit_log_client_context.sql`
* `clinical/migrations/0035_sample_qc_failure_is_final.sql`
* `clinical/migrations/0036_patient_duplicate_decisions.sql`
* `clinical/migrations/0037_organisation_timezone.sql`
* `clinical/migrations_rollback/0034_audit_log_client_context.rollback.sql`
* `clinical/migrations_rollback/0035_sample_qc_failure_is_final.rollback.sql`
* `clinical/migrations_rollback/0036_patient_duplicate_decisions.rollback.sql`
* `clinical/migrations_rollback/0037_organisation_timezone.rollback.sql`
* `clinical/request_context.py`
* `clinical/tests/test_india_dob_organisation_timezone.py`
* `clinical/tests/test_qa_bug_002_duplicate_patient_decision.py`
* `clinical/tests/test_qa_bug_010_failed_qc_is_final.py`
* `clinical/tests/test_qa_obs_004_client_context_on_audit_rows.py`
* `clinical/tests/test_qa_retention_for_client_context_and_decision_records.py`
* `docs/review/AUDIT_RETENTION_DECISION_LEGAL_PRIVACY.md`
* `docs/review/ORGANISATION_COUNTRY_TIMEZONE_VERIFICATION.md`
* `docs/review/QA_BUG_003_INDEPENDENT_REVIEW_PACKAGE.md`
* `geper/tests/test_qa_obs_007_streaming_orchestration.py`
* `geper/tests/test_qa_obs_007_vcf_parser_memory.py`
* `kim_pipeline/tests/test_qa_env_008_shared_package_preflight.py`
* `qa/clinical_api/test_qa_obs_006_login_benchmark.py`
* `qa/clinical_api/test_qa_obs_006_login_concurrency.py`

## 4. Prose documents that quote old hashes (would need a note, not a silent edit)

`FINAL_CLOSURE_MISSION_REPORT.md`, `DATA11_INDEPENDENT_ASSESSMENT_PACKAGE.md`, `MIGRATION_0012_0013_REVIEW_CHECKLIST.md`,
`APPROVAL_TRACKER.md`, `CI_SHARDING_AND_QA_JOBS_VERIFICATION.md`, `EXTERNAL_ONLY_REQUIREMENTS.md`.
Recommendation: leave them as historical records and add a dated addendum pointing at the regenerated manifest.

## 5. Generator

`scripts/build_handoff_manifest.py` was already edited on this branch to stop listing the deleted ids file.
Regenerate only after the branch is committed, so the manifest matches committed content.
