# GEPER — QA Documentation Pack

Structured QA cycle over the GEPER backend: clinical platform (API + PostgreSQL), GEPER interpretation engine, Kim sequencing pipeline, and the bridge. Date: 2026-12-07 · Base commit: `29eac0c`.

> **QA passing does not mean GEPER is clinically validated.** Clinical accuracy and clinical workflow approval require qualified clinical reviewers (`docs/review/CLINICAL_VALIDATION_PROTOCOL.md`).

## Verdict at a glance
**CONDITIONAL — ready for a controlled pilot / staging; not ready for unrestricted clinical use.**

| | |
|---|---|
| Automated tests run | ≈ 15,150 (≈ 250 new in `qa/`, the rest the repository's own suites) |
| Product-test failures | 0, except 17 known errors in the protected C3 test (QA-BUG-005) |
| High-severity defects | **None found** |
| Open defects | QA-BUG-001 future DOB accepted · QA-BUG-002 duplicate patients · QA-FINDING-003 audit log rewritable by table owner · QA-BUG-005 C3 end-to-end gate red · QA-BUG-010 failed QC can be reversed |
| Held under test | authentication & MFA, role gating, hospital-to-hospital isolation, injection resistance, QC gate, "VUS is never negative", report integrity hash, backup→restore, no PHI in logs |

### ⚠ What was NOT tested (read this)
**Partial end-to-end run added (later pass):** (a) HTTP clinical workflow test `qa/clinical_api/test_qa_e2e_workflow.py` passes (found QA-BUG-010); (b) the real engine ran on `geper/test_data/nuclear_test.vcf` (5 variants, exit 0, 36-page draft PDF; BRCA1/TP53 Pathogenic + Likely Benign, PRNP VUS; QC UNRESOLVED; Enformer/Borzoi/AlphaMissense/MMSplice/SpliceBERT skipped, `--ai-only`, network blocked, CPU). geper.in and `site/` are static, with no upload UI. Still **no full FASTQ → report → release run**.

**Original statement: no true end-to-end run was performed in the first pass.** Each layer was tested separately; one sample was never driven through *FASTQ → alignment → variant calling → annotation/AI → ACMG → report → approval → release → portal*. Blocked here by: no freebayes, no model weights/GPU, network to ClinVar/gnomAD blocked, no HTTP route that creates a report, and the repo's own real-engine test (C3) being red. Also not done: AI-model RAM/GPU profiling, high-load/soak tests, live kill-and-resume, human review of final PDFs. These need a staging stack with the real tools.

## The four deliverables
| # | Deliverable | File |
|---|---|---|
| 1 | Test Case Document — all scenarios (143) | [`TEST_CASE_DOCUMENT.md`](TEST_CASE_DOCUMENT.md) |
| 2 | Bug Report — every issue, with steps to reproduce | [`BUG_REPORT.md`](BUG_REPORT.md) |
| 3 | Test Execution Report — passed / failed / blocked | [`TEST_EXECUTION_REPORT.md`](TEST_EXECUTION_REPORT.md) |
| 4 | Final QA Sign-off — ready / not ready | [`FINAL_QA_SIGNOFF.md`](FINAL_QA_SIGNOFF.md) |

## One document per area
| # | Area | File |
|---|---|---|
| 1 | API testing | [`01_API_TESTING.md`](01_API_TESTING.md) |
| 2 | Authentication & security | [`02_AUTHENTICATION_AND_SECURITY.md`](02_AUTHENTICATION_AND_SECURITY.md) |
| 3 | Patient & hospital management | [`03_PATIENT_AND_HOSPITAL_MANAGEMENT.md`](03_PATIENT_AND_HOSPITAL_MANAGEMENT.md) |
| 4 | Genomic pipeline | [`04_GENOMIC_PIPELINE_TESTING.md`](04_GENOMIC_PIPELINE_TESTING.md) |
| 5 | QC | [`05_QC_TESTING.md`](05_QC_TESTING.md) |
| 6 | Variant & clinical interpretation | [`06_VARIANT_AND_CLINICAL_INTERPRETATION.md`](06_VARIANT_AND_CLINICAL_INTERPRETATION.md) |
| 7 | Reports | [`07_REPORT_TESTING.md`](07_REPORT_TESTING.md) |
| 8 | Clinical review | [`08_CLINICAL_REVIEW_TESTING.md`](08_CLINICAL_REVIEW_TESTING.md) |
| 9 | Database | [`09_DATABASE_TESTING.md`](09_DATABASE_TESTING.md) |
| 10 | Performance | [`10_PERFORMANCE_TESTING.md`](10_PERFORMANCE_TESTING.md) |
| 11 | Audit & logging | [`11_AUDIT_AND_LOGGING_TESTING.md`](11_AUDIT_AND_LOGGING_TESTING.md) |
| 12 | Recovery & reliability | [`12_RECOVERY_AND_RELIABILITY_TESTING.md`](12_RECOVERY_AND_RELIABILITY_TESTING.md) |

## Evidence model
1. **New QA tests** (`qa/`) — black-box where possible: real FastAPI app + real PostgreSQL. Primary evidence for areas 1–3, 5, 9, 10, 11. Lint-clean under the repo's ruff gate.
2. **Repository suites** re-run in this cycle (~700 test files), cited by file name.

Three defects are pinned as `xfail(strict=True)` tests: green while the defect exists, red when fixed — the cue to delete the marker.

## How to re-run
```bash
# private disposable PostgreSQL — never point at a database that holds data
eval "$(scripts/private_test_pg.sh start qa)"     # exports CLINICAL_TEST_DSN + DISPOSABLE/REQUIRE flags
pip install -e .                                  # REQUIRED first: makes `shared` importable in subprocesses (QA-ENV-008)

# new QA tests
python -m pytest qa/clinical_api -rA
( cd kim_pipeline && PYTHONPATH=. python -m pytest ../qa/pipeline/test_qa_fastq.py )
# GEPER-side tests need the Python 3.12 venv with CPU torch (see docs/TEST_ENVIRONMENT.md)
( cd geper && GEPER_DEV_INSECURE=1 python -m pytest -c pytest.ini \
    ../qa/pipeline/test_qa_interpretation.py ../qa/pipeline/test_qa_report.py ../qa/pipeline/test_qa_recovery.py )
python qa/pipeline/perf_pipeline.py fastq 1000000
( cd geper && python ../qa/pipeline/perf_pipeline.py vcf 1000000 )

# repository suites
python -m pytest clinical/tests -rs               # ~35–60 min; shard across clusters to go faster
( cd kim_pipeline && PYTHONPATH=. python -m pytest tests -rs )
( cd geper && GEPER_DEV_INSECURE=1 python -m pytest -c pytest.ini tests/ api/tests/ ../bridge/tests -rs )
```
**Rules that bit during this cycle:** one PostgreSQL cluster per runner (the clinical fixtures drop schemas); install `nginx` for `test_onb64_reverse_proxy_real`; don't wrap the clinical run in a short `timeout`.

## Recommended next steps
1. Fix QA-BUG-001, QA-BUG-002, QA-FINDING-003; decide QA-BUG-005 and the QC thresholds (30× / 90 % at 20× / Q30 85 % are unapproved placeholders).
2. Run a **real end-to-end drill on staging** (freebayes + weights + network + GPU), including kill/resume chaos and load.
3. Hand results to qualified clinical reviewers for concordance and workflow approval.


## QA suites in CI (added with the post-merge stabilisation)

The QA pack used to run only by hand (the commands above). `.github/workflows/pytest.yml` now runs it:

| QA suite | CI job |
|---|---|
| `qa/clinical_api` (143 probes, real PostgreSQL) | `qa/ pytest (clinical API, PostgreSQL)` |
| `qa/pipeline/test_qa_fastq.py` (19) | an extra step of `kim_pipeline/ pytest` |
| `qa/pipeline/test_qa_{interpretation,report,recovery}.py` (93) | its own job, `qa/ pytest (GEPER interpretation, report, recovery)` (not a step of `geper/ pytest`, whose single pytest command is pinned by `test_c3_ci_exclusion_guard.py`) |

Open findings stay pinned `xfail(strict=True)` (QA-BUG-002 today), so fixing one turns the build red until the marker is removed. The `clinical/` suite is sharded over four parallel jobs (`scripts/ci_shard.py`; the `clinical/ shard plan is a complete partition` job fails unless the shards partition the full collection); the check name `clinical/ pytest (PostgreSQL)` is kept by an aggregate job that needs every shard. Run one database per test run: `clinical/tests/db_guard.py::claim_database` stops a second run on the same database with exit code 4.
