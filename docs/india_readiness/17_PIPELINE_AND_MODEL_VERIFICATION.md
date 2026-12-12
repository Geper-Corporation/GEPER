# 17. Pipeline, model and report-output verification (what is demonstrated, what is not)

**Status (2026-12-08):** this is a read-and-trace audit of what the repository already documents and tests. No new clinical validation
was performed. **No AI model in GEPER has been clinically validated by this work or, as far as the repository shows, by anyone.**
"Integrated" and "executed once on synthetic input" are not "validated".

## 1. Models

| Model | Role | Enabled by default (`geper/config.py`) | GPU | Execution evidence in the repository | Clinical validation |
|---|---|---|---|---|---|
| AlphaMissense | PP3/BP4 missense evidence | Yes | No | Lookup table; integration scripts (`verify_alphamissense_integration.py`) | **None** (PP3 thresholds are not Pejaver-2022 calibrated, doc 02) |
| MMSplice | splice evidence | Yes | No | Batch verification script | **None** |
| SpliceFormer | splice evidence | Yes | No (CPU is normal) | Measured on CPU, synthetic input (`MODEL_HARDWARE_REQUIREMENTS.md` §2) | **None** |
| SpliceBERT | splice evidence | **No** (off; transformers 5.x load timeout) | No | Measured on CPU under transformers 4.56.2, synthetic input | **None** |
| Enformer | regulatory-effect evidence | Yes, but **CPU inference is opt-in** (`GEPER_ALLOW_CPU_LARGE_MODELS=1`) | Optional | Measured on CPU, synthetic input, 58 s per variant | **None**; scores are raw, uncalibrated (CHANGELOG) |
| Borzoi | regulatory-effect evidence | Same as Enformer | Optional | Measured on CPU, synthetic input, 75 s per variant | **None**; uncalibrated |
| **Evo2 (7B)** | sequence-likelihood evidence | opt-in | **Required, NVIDIA compute capability ≥ 8.0, ~24 GB** | **Never executed**: no GPU in any environment used, the `evo2` package was absent; cannot run on a T4 (`EVO2_T4_HARDWARE_FINDINGS.md`) | **None; untested at all** |
| ESM2, HyenaDNA, RNA-FM | embeddings / auxiliary | per config | partly | integration only | **None** |

**GPU-only and untested:** Evo2. It must not be described as validated, available in production or used in a report until it has been
run on suitable hardware and its output assessed by a qualified person. Every other model above runs on CPU, but running is not validation.

Behaviour that *is* verified in code and tests: an unsupported model is reported as `disabled` with the real reason, never substituted
for another; out-of-memory is recorded as `failed`, not `used` (`pipeline/models/capability.py`).

## 2. Pipeline properties

| Property | Evidence | Status |
|---|---|---|
| Genome-build handling | `PS1_PM5_ASSEMBLY_IDENTITY.md`; GI-DB build gate (doc 01); GRCh37 full-engine test | PARTIAL: the unhinted GRCh37 gene-resolution path and the rsID→ClinVar route are stated as not validated |
| Failed external lookups | gnomAD/ClinVar failures are recorded, not silently dropped (`PHASE2_GNOMAD_SUMMARY.md`); gnomAD response shape "mocked only" in one sandbox | PARTIAL |
| Negative results | `geper/report/negative_result.py`, `docs/NEGATIVE_RESULT_REPORTS.md`, subprocess test | IMPLEMENTED in code and CI; clinical wording not reviewed by a clinician |
| Provenance / reproducibility | `geper/pipeline/provenance.py`, `REPRODUCIBILITY_PROTOCOL.md`; pinned model checkpoints with integrity check | PARTIAL: no independent reproduction on a second site |
| Tenant and patient isolation | database row security; bound-role tests (clinical suite, including 1307 census tests run on the DPDP branch) | IMPLEMENTED in tests; no external penetration test |
| Audit logging | `@auditable` on every clinical method; guard tests pin it | IMPLEMENTED |
| Checkpoint / resume | not re-verified in this workstream | NOT VERIFIED |
| FASTQ → VCF | processing compose file exists; no clinical-grade validation (GIAB) run (doc 03) | NOT VALIDATED |

## 3. Doctor-facing and patient-facing report outputs

* The core engine (`geper/report/`) produces results JSON, a full clinician-oriented report (`report_generator.py`, 17 sections, with
  "DRAFT — NOT FOR PATIENT USE" banners for unreviewed cases) and a short PDF.
* A separate **doctor / patient unified report** (`build_unified_report`, `geper/report/unified_report.py`) exists **only** on PR #58's
  branch. It is not merged and no code calls it (doc 07, U-1 to U-6).
* The clinical platform's own patient portal serves only released, non-withdrawn, consented reports (tests `test_w135*`, DATA-16).
* **PR #66** adds the database-backed render gate that the unified module must call before rendering (closes U-1 to U-4 on the
  platform side).
* **Not done:** joining the unified module to the release path (U-5, U-6). That needs #58 merged or its module cherry-picked, plus a
  clinician's sign-off of patient-facing wording. Status: **ENGINEERING INCOMPLETE; blocked on #58 and founder decision F-6.**
