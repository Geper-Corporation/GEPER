# Shared genomic result format and validated-analysis registry (Step 1)

Status: **implemented as stdlib modules with tests; not wired into any pipeline, report or route.** This is Step 1
("Phase 3.0") of `docs/GENOMIC_EXPANSION_AUDIT.md`. Nothing here changes how GEPER interprets or reports a variant.

| File | What it is |
|---|---|
| `shared/genomic_result.py` | Document format `geper-genomic-result/1`, the five section states and the fail-closed derivation rule, a validator and builder, an integrity digest, and the mapping from the existing small-variant categories to section states. |
| `shared/analysis_registry.py` | One reviewed row per analysis layer: implementation state, validation state, input requirements, output schemas, components, features present and missing, evidence sources, limitations and tests. Also the clinical-reporting gate. `python -m shared.analysis_registry` prints it as JSON. |
| `shared/tests/test_genomic_result.py` | Section states, missing-fact rules, validation refusals and the small-variant mapping. |
| `shared/tests/test_analysis_registry.py` | The registry cannot claim more than the repository holds; the gate; nothing in production imports these modules yet. |
| `shared/tests/test_genomic_result_alignment.py` | Goes RED if the shared vocabulary drifts from the existing modules it reuses. |

Why `shared/`: it is already importable from geper/, clinical/, kim_pipeline/ and bridge/, and the modules are pure stdlib,
so they add no dependency to any image.

## 1. Two separate axes: implemented vs validated

The registry never folds "the code exists" into "the result is correct".

| Axis | Values | Meaning |
|---|---|---|
| `implementation_state` | `implemented`, `partially_implemented`, `missing` | What code exists. |
| `validation_state` | `not_validated`, `technically_tested`, `analytically_validated`, `clinically_validated` | What evidence exists that the output is correct. `technically_tested` means engineering tests (unit, golden, synthetic positive/negative, QC-failure, reference handling, performance) run in CI; it is **not** validation. |
| `status_label` | `clinically_validated` if the validation axis says so; otherwise the implementation state | The single word for a reader. |

Current registry (2026-12-08):

| Layer | Status label | Validation | What exists | What is missing |
|---|---|---|---|---|
| `small_variant` | implemented | technically_tested (+ recorded reporting basis) | FreeBayes calling, VCF parsing, 19/28 ACMG criteria, fail-closed negative pathway; `geper/engines/small_variant` adapter cross-checked against the existing pathway; truth-set concordance tool; mosaicism flag | 9 ACMG criteria; gVCF/BAM/CRAM input; GIAB analytical validation |
| `copy_number_variant` | partially_implemented | technically_tested | External-caller ingestion, storage, map, API; `geper/engines/cnv_sv` Riggs 2020 scoring (sections 1-3) | Detection; Riggs sections 4-5; clinical review of the transcription; population frequency; report inclusion |
| `structural_variant` | partially_implemented | technically_tested | As CNV, plus breakend pairing and gene/breakpoint annotation; DEL/DUP scored as CNV | Detection; interpretation of INV/INS/BND/TRA; population frequency; report inclusion |
| `mitochondrial` | partially_implemented | technically_tested | gnomAD-mt criteria, compartment gate; `geper/engines/mitochondrial` low-level heteroplasmy caller from mpileup | Pipeline wiring (no chrM pileup produced); haplogroup; MITOMAP/HelixMTdb; predictors; large deletions |
| `repeat_expansion` | partially_implemented | technically_tested | `geper/engines/repeat_expansion`: 6-locus catalogue (unverified, pending director sign-off), ExpansionHunter VCF/TSV, CI-based categories | STR genotyping; threshold verification; more loci; interruptions/mosaicism; report inclusion |
| `rna` | partially_implemented | technically_tested | `geper/engines/rna`: junctions vs GTF, robust-z expression outliers (cohort >= 50), fusion parsing, STAR QC; observations only | Alignment; intron retention; FRASER/OUTRIDER models; artefact model; ClinGen SVI RNA rules |
| `methylation` | partially_implemented | technically_tested | `geper/engines/methylation`: Bismark/modkit/array parsers, lab regions and ranges, conversion/depth QC | Episignatures; CpG counting from reference; array control QC; lab ranges |

**No layer is clinically or analytically validated**, the small-variant pipeline included: its clinical validation
(`VALIDATION_READINESS_RUBRIC.md` domain D1) is unscored. That matches what the repository already says about itself; its
reports remain drafts for mandatory human review.

Rules enforced by `test_analysis_registry.py`:

- every component and test path exists;
- a validation state above `not_validated` requires `validation_report` to name an existing file under `docs/validation/`;
- `clinically_validated` requires `implemented`;
- a `missing` layer lists no code, and a non-missing layer lists code, tests, features and input requirements;
- every unvalidated, non-missing layer carries the "Not validated" limitation;
- a snapshot test pins the table above. Changing a layer's state means editing that test in the same commit as the
  evidence for the change.

## 2. Document format `geper-genomic-result/1`

One document per analysis layer per sample.

| Field | Content |
|---|---|
| `schema_version` | `geper-genomic-result/1` |
| `analysis_type` | One of the seven layers |
| `performed`, `not_tested_reason` | `false` + reason → `not_tested`; such a document may carry no inputs, findings or scope |
| `sample_id`, `run_id` | The pipeline's opaque identifiers; no patient identity |
| `engine` | `{name, version, ruleset_version}`; required when performed |
| `assembly` | `GRCh37` or `GRCh38`; required when performed (the registry states which builds each layer supports) |
| `inputs` | `[{role, name, sha256, size_bytes, ...producer}]`, mirroring `geper-caller-manifest/1` identities |
| `completion` | `{status: completed / failed / not_attested, attested_by}` |
| `qc` | `{verdict: pass / fail / not_assessed, metrics: [{name, value, threshold, comparison, threshold_source, verdict}]}` |
| `analysed_scope`, `unanalysed_scope` | `[{kind, id, reason?}]`; every unanalysed item needs a reason |
| `record_counts` | `{detected, uncertain, unsupported, invalid}`: the per-record outcomes of `structural_vcf` |
| `findings` | `[{finding_id, locus, call_status: detected / uncertain, interpretation: {scheme, classification, category, ruleset}, evidence: [provenance], raw_record}]` |
| `provenance` | A subset of `DataSourceProvenance` fields: `source, status, version, release_date, content_hash, hash_algorithm, notes` |
| `limitations` | Text |
| `section_state`, `section_state_reasons` | Derived by the module, never trusted from a producer |
| `digest_sha256` | sha256 of the canonical JSON (the `caller_manifest` convention). It detects damage and naive edits; it is not a signature. |

## 3. Section states and the fail-closed rule

The first state that applies wins:

1. **not_tested**: `performed` is false.
2. **unavailable**: any of the following (each has its own reason code):
   - QC failed or was not assessed;
   - any QC metric lacks an explicitly configured threshold and its source;
   - completion was not attested;
   - no inputs recorded;
   - no analysed scope stated;
   - any `unsupported` or `invalid` input record left unanalysed;
   - any finding without an interpretation category;
   - any malformed part.
3. **positive**: a `detected` finding with category `positive`.
4. **uncertain**: findings that are not benign (`uncertain`, `unclassified`, or a positive interpretation of a non-PASS
   call). A positive interpretation of a non-PASS call is never promoted to positive.
5. **negative**: everything established, and every finding (if any) benign.

This is `geper/report/negative_result.py`'s rule ("a missing fact never yields a clean negative") applied per layer.
`validate_document` refuses a document whose declared `section_state` differs from what its facts derive.

**Small-variant mapping** (`small_variant_section_state`) reads the existing outputs and recomputes nothing:

| `findings_classification` category | `negative_result` outcome | Section state |
|---|---|---|
| `qc_failed`, `analysis_incomplete` | any | unavailable |
| `pathogenic_or_likely_pathogenic`, `mixed_pathogenic_and_vus` | any | positive |
| `vus_only`, `insufficient_evidence` | any | uncertain |
| `no_findings`, `no_reportable_findings` | `no_variants_in_validated_scope` / `no_reportable_variants` | negative |
| `no_findings`, `no_reportable_findings` | anything else, or none | unavailable |
| unknown | any | unavailable |

## 4. Clinical presentation gate

`presented_section_state(document)` is what a unified report will call:

- an invalid document → `unavailable`;
- `not_tested` → `not_tested`;
- any other state of a layer that `validated_for_clinical_reporting` refuses → `unavailable` (findings are not shown, and
  the derived state is kept in the reasons for audit);
- otherwise the derived state.

Two audiences (`AUDIENCE_PATIENT`, `AUDIENCE_CLINICIAN`):

- **patient**: only a `clinically_validated` layer, or a layer with a recorded `clinical_reporting_basis`. Today that is
  `small_variant` alone, on its existing basis (a draft for mandatory review), which keeps today's reports unchanged.
- **clinician**: additionally a `technically_tested` layer, always labelled RESEARCH USE ONLY with its validation state in
  the reasons.

The gate reads the registry when the report is built; a stale `validation_status` stamp inside a document cannot widen it.

## 5. Resolved: the small-variant gate

Option (a) of the earlier decision was taken: `small_variant` is `technically_tested`, not clinically validated, and
carries `clinical_reporting_basis` = its existing intended use (draft for mandatory review). Existing reports are unchanged;
every new layer is withheld from patients until it is clinically validated.

## 5a. Extension: `supplementary_sections`

`geper/engines/small_variant/adapter.attach_supplementary_sections` may add a top-level `supplementary_sections` list
(ROH / UPD pattern, aneuploidy screen, mosaicism flag from `geper/engines/genome_wide`) and re-seal the digest. They never
change `findings` or `section_state`, and `geper/report/unified_report.py` does not render them: no registry layer covers
them yet, so they reach neither report. Promoting ROH/UPD to its own layer needs a new analysis type, a registry row and a
validation plan.

## 6. What is not wired yet

- The engines under `geper/engines/` produce documents from caller outputs; none is called by kim_pipeline, the clinical API or the PDF report yet.
- It does not change `acmg_rules.py`, `findings_classification.py`, `negative_result.py`, `structural_vcf.py`, the clinical
  database or any report. `test_nothing_in_the_existing_pipeline_imports_these_modules_yet` proves no production module
  imports the new code.
- It does not add database storage for genomic-result documents. That needs a migration and tenant-isolation tests, and
  belongs with the first phase that produces them.

## 7. Verification (2026-12-08, after the six engines were merged)

| Check | Result |
|---|---|
| `python -m pytest shared/tests/` | 201 passed |
| Engine, report and reused suites (`geper/tests/test_engine_*`, `test_bij_explainer.py`, `test_unified_report.py`, `test_mtdna_*`, `test_vcf_concordance.py`, `test_findings_classification.py`, `test_negative_result_reports.py`) | 912 passed, 217 subtests, 0 skipped |
| `ruff check` | clean |
| `mypy --config-file=mypy-wide.ini` (all engines and both report modules added) | clean, 231 files |
| Full geper / clinical suites | run in CI on PR #58 (local interpreter is Python 3.13; the suite requires 3.11-3.12) |
