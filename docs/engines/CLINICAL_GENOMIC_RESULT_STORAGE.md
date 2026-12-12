# Clinical storage of analysis-layer result documents (migration 0026)

The analysis layers (copy-number and structural variants, repeat expansions, mitochondrial, methylation, RNA, small variants) each
emit one `geper-genomic-result/1` document (format: [docs/GENOMIC_RESULT_FORMAT.md](../GENOMIC_RESULT_FORMAT.md), producer:
`shared/genomic_result.py`). This page covers how the clinical platform stores and serves those documents. Storing them does not
make a layer clinically validated. See "What this does not do" below.

## Pieces

| Piece | Where |
|---|---|
| Table, RLS, grants, immutability triggers | `clinical/migrations/0026_genomic_result_documents.sql` (rollback in `clinical/migrations_rollback/`, snapshot block in `clinical/schema.sql`) |
| Validator and canonicaliser (stdlib only, no import of `shared/` or `geper/`) | `clinical/genomic_results.py` |
| Writer (System role only) | `DataAccess.record_genomic_result_documents` |
| Readers (clinicians) | `DataAccess.list_patient_genomic_results`, `DataAccess.get_patient_genomic_results` |
| Routes | `GET /clinic/patients/{patient_id}/genome/results` and `GET /clinic/patients/{patient_id}/genome/results/{analysis_type}` in `clinical/genome_endpoints.py` |
| Worker hook | `InterpretationWorker._store_genomic_results` in `geper/api/submission_worker.py` |
| Pre-deployment check | `clinical/migration_preflight.py` (`prerequisite_findings`, version 26) |

## The worker's directory contract

After the worker has recorded a run (`record_pipeline_result`), it looks for

```
<output_dir>/genomic_results/<analysis_type>.json
```

`<output_dir>` is the engine's `--output-dir` (`<GEPER_SUBMISSION_OUTPUT_ROOT>/<submission id>`), and `<analysis_type>` is one of
`small_variant`, `copy_number_variant`, `structural_variant`, `repeat_expansion`, `mitochondrial`, `methylation` or `rna`.

- **No directory:** nothing happens. Every run before the layer runners existed behaves exactly as before.
- **Directory present:** every `*.json` file is read in file-name order and the whole set is stored as ONE batch for the sequencing
  run just recorded, all or nothing. Files that do not end in `.json` are ignored. An empty directory stores nothing.
- **A file is refused (and so is the whole batch)** when:
  - its name is not a known layer;
  - it is not a regular file (symbolic links are not followed);
  - it is larger than 32 MiB;
  - it is not valid JSON;
  - it is not an object whose `analysis_type` equals the file name.
- **Every document in the batch must:**
  - pass `clinical.genomic_results.validate_document`;
  - carry a `digest_sha256` that matches its canonical body;
  - share one `sample_id` and one `run_id` with the rest of the batch;
  - name a sample bound to this run (see "Sample binding" below).
- **Failure never changes the submission's outcome.** The small-variant record is already committed and the submission still
  completes. The worker logs the failure and records an order exception with reason `bij_ai_error_other`, through the same
  idempotent `record_failure_exception` path a cancelled run uses. That reason is not retried automatically. The data layer also
  writes a `genomic_results_recorded` audit row with outcome `error`.
- **A `genomic_results/` directory left by an earlier attempt is set aside** before the engine runs, like every other stale output
  (`_STALE_OUTPUT_NAMES`). Only documents written by the run being recorded are stored.

## Sample binding

The pipeline's `sample_id` is free text written by the producer. It is accepted for a run only if one of these holds:

1. It equals the run's platform sample UUID, `str(sequencing_runs.sample_id)`. This is the D-02 convention: the VCF sample column
   is the platform sample id. The binding is recorded as `platform_sample_id`.
2. It is one of the sample names in the run's recorded VCF header (`interpretations.run_document->'vcf_samples'` for that run's VCF).
   The binding is recorded as `vcf_header`.

Any other value is refused with `sample_id_not_bound_to_run`. Once a run has stored documents, a later batch for that run must use
the same `pipeline_sample_id`. Otherwise it is refused with `sample_id_differs_from_stored_documents`. The binding used is written
to the audit row. The pipeline `run_id` is stored, but it is not checked against anything, because no stored record holds it.

## Table `genomic_result_documents`

- **Columns.** One row per document: `org_id`, `id`, `sequencing_run_id`, `analysis_type`, `schema_version`,
  `pipeline_sample_id`, `pipeline_run_id`, `section_state`, `validation_state`, `digest_sha256`, `document` (JSONB),
  `supersedes_id`, `created_at` and `created_by`.
- **Envelope CHECK (`grd_document_envelope`).** Every indexed column must equal the matching field inside the document:
  - `schema_version`, `analysis_type`, `sample_id`, `run_id`, `section_state` and `digest_sha256`;
  - `validation_status.validation_state`;
  - `performed`, which must equal `section_state <> 'not_tested'`.

  The document must also be at most 32 MiB.
- **Supersede.** A re-analysis of the same run and layer inserts a new row whose `supersedes_id` is the current live row. Two
  unique indexes keep the chain linear: there is one first row per (organisation, run, layer), and each row is superseded at most
  once. Readers see only live rows. Storing a document whose digest equals the live one is refused as a duplicate.
- **Immutable.** UPDATE and DELETE triggers raise errors even for the table owner. No application role holds UPDATE, DELETE or
  TRUNCATE.
- **Grants.**
  - `clinical_web` has SELECT only.
  - `clinical_worker` has SELECT plus column-level INSERT.
  - `clinical_app`, `clinical_auth`, `clinical_retention` and `clinical_platform` have nothing.
- **Row-level security.** The table has the same three tenant policies as every organisation table (`tenant_bound`,
  `tenant_bound_retention`, `auth_all`). The DATA-11 census now counts 42 organisation tables.
- **Retention and erasure.** There is no retention policy and no erasure path for this table yet (see "Risks" below).

## Reads

- **Who.** Both routes are limited to `GENOME_READ_ROLES` (Orderer, Interpreter, Approver). The role gate runs before any
  existence check, so a refused caller gets the same 403 whatever the patient or layer.
- **Organisation scope.** Reads are scoped to the caller's organisation. Another organisation's patient looks exactly like a patient
  that does not exist (404).
- **Consent.** Reads are consent-gated by the same Policy C rule as the other genome reads (403 with the consent message).
- **Audit.** Every read is audited as `genome_read` on the patient, with no details.
- **List route.** Returns one entry per live layer, without the document. Each entry has: `id`, `sequencing_run_id`,
  `analysis_type`, `schema_version`, `section_state`, `validation_state`, `research_use_only`, `digest_sha256`, `created_at` and
  `supersedes_id`.
- **Per-layer route.** Returns the same fields plus `document`, `integrity_verified` and `integrity_problems`. The stored document
  is re-validated and its digest is recomputed on every read. If either check fails, `document` is `null` and the problems are
  listed. An unknown layer name returns 404.
- **`research_use_only`** is `true` unless `validation_state` is `clinically_validated` or the layer is `small_variant` (the
  validated pipeline). Each response also carries a fixed `research_use_only_note`.
- **No patient-portal route exists.** Patients never see these documents.

## What this does not do (risks)

- **Producer-stamped validation.** `validation_state` is taken from the document. A producer can stamp `clinically_validated`, and
  that clears the `research_use_only` flag for its layer. The clinical side does not cross-check it against a register of
  validated engine versions.
- **No re-derivation of findings.** `section_state` is checked for consistency with `performed`, but it is not re-derived from the
  findings.
- **No retention or erasure.** Rows cannot be deleted by any application role. Patient erasure and retention for this table still
  have to be designed.
- **No pipeline run check.** `pipeline_run_id` is stored but not verified against anything.
