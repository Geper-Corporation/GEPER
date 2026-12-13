# GEPER LIMS Export -- Field Mapping

`report/export_lims.py` exports an existing `geper_results.json` (from a
prior GEPER run -- this never re-runs the pipeline) into a generic,
standards-adjacent format meant for a downstream LIMS/lab-management
system to ingest. This document is the field-by-field mapping that code
implements, kept in sync with it deliberately so that when a real
hospital/lab's actual LIMS spec eventually shows up, adapting this is a
mapping exercise against the table below, not a rewrite.

## Why this format, not HL7 FHIR

Two options were considered (per the task this module was built for): the
HL7 FHIR Genomics Reporting Implementation Guide, or a plain structured
export. Researched live (not assumed) before choosing:

- The IG is at **STU3** (v3.0.0, published 2024-12-12) -- Standard for
  Trial Use, **not** Normative. v4.0.0 is already an active ci-build,
  meaning the spec itself is still moving under implementers' feet.
- The IG's own home page states plainly: *"The Clinical Genomics Working
  Group understands that this guide is not complete, and implementers
  might identify additional concepts and data elements."*
- Adoption found: eMERGE and CSER (large, federally-funded US research
  consortia), the Sync for Genes pilot program, and Molit (one small
  German non-profit, ~2 years in production). No evidence of adoption by
  commercial/community diagnostic labs generally, and none found for
  India specifically -- GEPER's actual target market (see
  `report/summary.py`'s own DPDP Act framing).
- Implementing it properly needs LOINC codes per genomic Observation
  type, HGVS-validated `Coding` elements, SNOMED CT terms,
  ClinVar/ClinGen `CodeableConcept`s, and nested
  `Observation.component` hierarchies across Variant/Genotype/
  DiagnosticImplication/MolecularConsequence profiles -- real
  engineering investment spent validating against a spec with no real
  target implementer to confirm it against, since (per this task's own
  framing) there is no pilot customer's actual format to build to yet.

**Decision:** a plain, exhaustively-documented export (this table +
`report/export_lims.py`) -- universally ingestable (every LIMS can parse
JSON/CSV; not every LIMS has FHIR tooling), and using standards-adjacent
values wherever GEPER already produces them for free (ISO 8601
timestamps, real HGVS nomenclature, verbatim ACMG/AMP 2015 classification
terms, real external accessions) so a future FHIR crosswalk is a mapping
exercise against this table, not a rewrite.

## Governance gate: review/sign-off required before export

Round 30 part 2: `export_lims_json`/`export_lims_csv` (and the pure
`build_lims_export` they both call) refuse to run at all unless the
source `geper_results.json`'s `review_status` field is exactly
`"reviewed"` -- raising `utils.exceptions.LIMSExportBlockedError` and
writing an `action: "export_blocked"` entry to a `geper_signoff_audit.log`
alongside the requested export path (see `report/export_lims.py
::_require_reviewed`). A LIMS is an automated downstream consumer that
never opens the PDF a human clinician would see the DRAFT/OVERRIDDEN
status on, so this gate exists precisely so an unreviewed -- or
subsequently clinician-overridden -- run's classification can never
reach a hospital's LIMS silently.

When the exporter is given the run directory (`run_dir=`; the CLI always supplies the directory of the results JSON) the
run's sign-off publication must also be complete: `geper_signoff_manifest.json` has to exist and the full PDF, short PDF
and results JSON it lists must still match it, and the document being exported must equal that results file, or the
export is refused (`export_blocked`, as above). A library call that
passes only a document and no `run_dir` cannot be checked this way.

`review_status` starts `"draft"` (set by `report/json_builder.py` at
generation time) and only ever changes via `review/signoff.py`:
`approve()` sets it to `"reviewed"` (plus `reviewed_by`/`reviewed_at`);
`override()` sets it to `"overridden"` -- deliberately re-blocking
export even on a previously-approved run, since the prior sign-off no
longer covers content a clinician has since changed. A fresh
`approve()` call after an `override()` is what makes a run
export-eligible again. `review_status`/`reviewed_by`/`reviewed_at` are
NOT themselves part of the `LIMSExport` schema below -- they gate
whether an export happens at all, rather than being data a LIMS needs
mapped.

## Clinical report status (linked runs only; `export_format_version` 1.1.0)

A report's retraction, amendment or re-analysis can be recorded in the clinical
platform AFTER the run was signed off. The signed `geper_results.json` is never
changed (its SHA-256 is in the signed manifest), so a stale file cannot be trusted to
say whether the report has since been retracted. For a run linked to a clinical record
(`clinical_link.json` beside `geper_results.json`) the export therefore reads the
report's CURRENT status from the clinical platform at export time and carries it.

**Contract change, additive only.** `export_format_version` is `"1.0.0"` for an
unlinked run, and the export is byte-for-byte what it has always been. For a linked run
it is `"1.1.0"` and the JSON gains one top-level object, `report_status`; the CSV gains
the `report_*` columns after the existing ones. A consumer that ignores unknown fields is
unaffected; a strict consumer must accept version `1.1.0`.

```json
"report_status": {
  "source": "clinical_platform",
  "checked_at": "2026-04-06T09:00:00+00:00",
  "report_id": "...", "report_state": "approved",
  "is_retracted": true,
  "is_amendment": false, "is_superseded": false,
  "is_reanalysis": false, "has_been_reanalysed": false,
  "retraction": {
    "issued_at": "...", "issued_basis": "released",
    "retracted_at": "...", "retracted_by": "...", "reason": "...",
    "replacement": { "report_id": "...", "retained": false }
  },
  "banners": ["*** THIS REPORT HAS BEEN RETRACTED. ... ***"]
}
```

- `retraction` is `null` unless the report is retracted. `replacement` is `null` when
  the retraction names none; `retained: false` means retention has removed the
  replacement and it must not be looked for.
- `banners` is the exact text the report documents print; `checked_at` is when the
  clinical platform was asked.
- A retracted report may still be exported (ruling E3: the retraction travels with
  it), and `is_retracted: true` is the machine-readable form of that.
- CSV columns: `report_status_checked_at`, `report_is_retracted`, `report_retracted_at`,
  `report_retraction_reason`, `report_replacement_report_id`,
  `report_replacement_retained`, `report_is_amendment`, `report_is_superseded`,
  `report_is_reanalysis`, `report_has_been_reanalysed`, `report_revision_banners`
  (banners joined by ` | `). Run-level, repeated in every row.

**Why `1.1.0` although the change is additive.** The table below says to bump the version
on a breaking change only. This bump is deliberate and departs from that: `report_status` carries
a retraction, and a consumer that ignores unknown fields *and* ignores the version would drop it
without any signal. A consumer that keys on `export_format_version` now notices; one that rejects
`1.1.0` fails visibly instead of silently losing the status. Unlinked exports keep `1.0.0`.

**Compatibility with a receiving LIMS is NOT verified.** This repository contains no consumer
implementation, ingest specification, schema file or sample from any receiving system, and this
document's own opening section records that no target LIMS format is known. Before a linked run is
exported to a real system, confirm with that system's owner that it (1) accepts
`export_format_version` `1.1.0` (or does not reject unknown versions), (2) accepts, or safely
ignores, the `report_status` object and the extra CSV columns, (3) surfaces `is_retracted` and
acts on it, and (4) understands `replacement.retained: false` as "the replacement no longer exists".
GEPER's own tests prove what GEPER writes, not what a receiver does with it.

**Fail closed.** If the run is linked and its status cannot be read and validated --
no clinical credentials, a failed login, a report that is not in the link's
organisation or does not belong to the link's interpretation, an unreadable or
inconsistent revision record -- the export is refused (`LIMSExportBlockedError`) and an
`export_blocked` entry is written to the run's audit log. A linked report is never
exported without its status. The review/sign-off requirement above still applies first.
The CLI takes the same clinical flags as `geper-signoff`
(`--clinical-email`, `--clinical-password-env`, `--clinical-totp`) and, for a linked run,
the clinical service's address (`--clinical-url https://...`, or `GEPER_CLINICAL_URL`): the status is
read through the service's authenticated HTTPS API, never a database connection, and without an
address a linked export is refused like any other unreadable status.

**Known limit.** The library functions cannot tell that a document belongs to a linked
run unless they are told where the run lives (`run_dir=`). The CLI always does. A caller
that builds an export from a bare document, with no `run_dir`, gets the unlinked
behaviour.

## Clinician overrides (`export_format_version` 1.2.0)

A clinician can replace GEPER's own ACMG class for a variant: `review/signoff.py::override()` on a local
run, or an upheld disagreement on the clinical platform, which `report/final_render_cli.py::apply_upheld_overrides`
layers onto the signed results. Either way the signed `geper_results.json` carries the override record at
`candidate_interpretation["acmg_classification"]["clinician_override"]` (the effective one) and the full history in
`variants[i]["overrides"]` (oldest first), and the signed PDFs show the override's class.

**The reported class is the signed class.** `classification.acmg_classification` (CSV `acmg_classification`) is
`review/signoff.py::effective_classification(variant_result)` -- the same function the report renderers use: the
override's `new_classification` when an override exists, otherwise GEPER's own class. Before 1.2.0 the export always
sent GEPER's own class, so a reviewed result reached the LIMS with its pre-review class.

**Nothing is hidden.** An overridden finding additionally carries, in `classification`:

| Export field | CSV column | GEPER source | Notes |
|---|---|---|---|
| `classification_source` | `classification_source` | -- | `"clinician_override"` (CSV: `"engine"` on a row without an override). |
| `engine_acmg_classification` | `engine_acmg_classification` | `...["acmg_classification"]["classification"]` | GEPER's own class, before review. |
| `clinician_override.original_classification` | `override_original_classification` | override record | The class the reviewer replaced, as recorded at override time. |
| `clinician_override.new_classification` | `override_new_classification` | override record | Equals the reported `acmg_classification`. |
| `clinician_override.reason` | `override_reason` | override record | Verbatim. |
| `clinician_override.clinician_id` | `override_clinician_id` | override record | Who signed the override. |
| `clinician_override.timestamp` | `override_timestamp` | override record | ISO 8601, when the override was recorded. |
| `clinician_override.variant_id` | *(not in CSV)* | override record | |
| `clinician_override.clinical` | *(not in CSV)* | override record | Linked runs only: the clinical-platform claim ids `override()` recorded; `null` otherwise. |
| `override_history[]` | `override_count` (count only) | `variants[i]["overrides"]` | Every override, oldest first, same shape as `clinician_override`; the last entry is the effective one. |

`triggered_criteria` and `not_evaluated_criteria_count` remain the engine's evidence: an override changes the class,
not the evidence GEPER evaluated.

**Contract change.** `export_format_version` is `"1.2.0"` whenever at least one finding carries an override; it is
a superset of 1.1.0, so `report_status` is still present exactly when the run is linked. The override fields are
emitted only on overridden findings (a non-overridden finding in the same export serialises exactly as before), and
the CSV gains the `_CSV_OVERRIDE_COLUMNS` above, appended after every other column (after the `report_*` columns of a
linked run), empty on rows without an override. An export with no override anywhere is byte-for-byte what
1.0.0/1.1.0 produced, version string included. Like 1.1.0 this bump is deliberate although the fields are additive:
the meaning of `acmg_classification` on an overridden finding changed (signed class rather than engine class), and a
consumer that keys on the version should notice; one that rejects `1.2.0` fails visibly. The same "compatibility with a
receiving LIMS is NOT verified" caveat as 1.1.0 applies.

## Format

- **JSON** (`export_lims_json`): one file per run, nested, matches the
  `LIMSExport` schema below exactly (`report/export_lims.py`'s Pydantic
  models -- validated at construction, the same validation-at-a-boundary
  convention `pipeline/stage_schemas.py` already uses elsewhere in this
  codebase).
- **CSV** (`export_lims_csv`): flattened, exactly one row per variant
  finding, for LIMS/lab-management systems that ingest tabular data
  rather than nested JSON (common for smaller diagnostic labs without an
  HL7/FHIR interface). List-valued fields are semicolon-joined into a
  single cell. Column order is a fixed, documented contract
  (`_CSV_COLUMNS` in `export_lims.py`) -- matches this table's row order.

Every field below is either a real value traced to a real
`geper_results.json` key, or explicit `null`/empty. **Never** a fabricated
default -- an export field a downstream LIMS could misread as a real
result is worse than an honest `null`.

## Run-level fields

| Export field (JSON path) | CSV column | GEPER source | Notes |
|---|---|---|---|
| `export_format` | -- | constant `"geper_lims_export"` | Format identifier, for a downstream system (or future migration script) to detect which mapping this file follows. |
| `export_format_version` | -- | `"1.0.0"`; `"1.1.0"` for a linked run; `"1.2.0"` when any finding carries a clinician override | Bump on any breaking change to this table; a downstream LIMS should key its parser off this, not just the file extension. See "Clinical report status" and "Clinician overrides" above. |
| `run.sample_id` | `sample_id` | `document["vcf_samples"]` (joined), else the input VCF's filename stem | GEPER has no first-class Sample ID concept (see `report/summary.py::_derive_sample_id`, reused directly here -- not re-derived). A real deployment should supply its own authoritative sample ID. |
| `run.run_id` | `run_id` | caller-supplied override, else derived from `document["generated_at"]` | Reuses `report/summary.py::_derive_run_id` directly, so a JSON export and a PDF generated from the same `geper_results.json` (and no explicit `run_id`) get the *same* run ID. |
| `run.input_vcf` | -- | `document["input_vcf"]` | Verbatim. |
| `run.reference_assembly` | `reference_assembly` (CSV repeats the same value in every row of a given export; empty cell when `null`) | `document["assembly"]` | e.g. `"GRCh38"`; `null` if the assembly preflight never resolved one. CSV column added 2026-09-11 under the ruling "put the build on every rendered surface" -- until then the CSV was the one surface that omitted it. Appended as the last CSV column, after the `variant_allele_fraction` pair, so existing column positions are unchanged. |
| `run.variant_count` | -- | `document["variant_count"]` | |
| `run.geper_code_version` | -- | `document["code_version"]` | GEPER's own code version (`pipeline/provenance.py::get_geper_code_version`) -- for reproducibility, not a clinical field. |
| `run.generated_at` | -- | `document["generated_at"]` | ISO 8601 UTC, verbatim -- GEPER already stores it that way. |
| `run.caveats[]` | `run_caveats` (semicolon-joined; CSV repeats the same value in every row of a given export) | `document["caveats"]` | Statements qualifying the whole run rather than any one finding -- currently just `RESEARCH_USE_DISCLAIMER`, with more queued (see `report/json_builder.py`). `[]` for a pre-`428a77d` document with no such field, never a fabricated placeholder. Appended as the last CSV column so existing column positions are unchanged for anything already parsing this file. |

## Per-finding fields

> **Key rename, 2026-08-22 — action required before 2026-11-22.**
> The per-variant object formerly published as `variants[i]["clinical_report"]`
> is now `variants[i]["candidate_interpretation"]`. The old key is still
> emitted, pointing at the **same object**, as a deprecated alias, and is
> scheduled for removal after the next release (target 2026-11-22).
>
> The rename is not cosmetic: GEPER produces a draft classification for a
> qualified human to review and sign off, and does not independently provide
> a final clinical interpretation (EJ-01). A key named `clinical_report` tells
> every downstream consumer the opposite.
>
> **Why you must act rather than wait for a failure.** Every consumer of this
> document reads the key defensively — `.get("clinical_report") or {}` is the
> shape used throughout GEPER's own code, and integrations tend to mirror it.
> When the alias is removed, that pattern does not raise: it yields an empty
> object and the integration carries on reporting nothing, silently. Migrate
> on the date, not on the first error, because there will not be a first error.


`findings[]` -- one entry per `document["variants"][i]`, in the same
order. `finding_number` (1-based) is stable across export runs against
the same file and matches the "Finding N" numbering GEPER's own PDF/
Markdown reports already use for the same variant, so a reviewer can
cross-reference this export against those reports directly.

### Variant identity

| Export field | CSV column | GEPER source | Notes |
|---|---|---|---|
| `variant.chromosome` | `chromosome` | `variants[i]["variant"]["chrom"]` | |
| `variant.position` | `position` | `variants[i]["variant"]["pos"]` | 1-based, VCF convention. |
| `variant.reference_allele` | `reference_allele` | `variants[i]["variant"]["ref"]` | |
| `variant.alternate_allele` | `alternate_allele` | `variants[i]["variant"]["alt"]` | |
| `variant.variant_type` | `variant_type` | `variants[i]["variant"]["variant_type"]` | `"SNV"` \| `"insertion"` \| `"deletion"` \| `"MNV"`. |
| `variant.vcf_id` | -- | `variants[i]["variant"]["id"]` | The VCF record's own `ID` column. |
| `variant.vcf_filter_status` | -- | `variants[i]["variant"]["filter"]` | |
| `variant.genomic_hgvs` | `genomic_hgvs` | `variants[i]["normalization"]["hgvs_g"]` | HGVS.g -- always computed when variant normalization succeeded (`pipeline/hgvs_utils.py::to_hgvs_g`). `null` if normalization was disabled/failed. |
| `variant.coding_hgvs` | `coding_hgvs` | `variants[i]["normalization"]["hgvs_c"]` | HGVS.c -- only when a transcript structure resolved for this variant (`pipeline/hgvs_utils.py::to_hgvs_c`). `null` for intergenic variants or when transcript resolution failed. |
| `variant.protein_hgvs` | `protein_hgvs` | `variants[i]["alphamissense"]["protein_variant"]`, only when `alphamissense["found"]` | **Honest gap, stated plainly:** GEPER's `pipeline/hgvs_utils.py` supports computing HGVS.p (`to_hgvs_p`/`to_hgvs_p_for_substitution`), but no orchestrator stage currently calls it for every variant -- confirmed by grepping `pipeline/orchestrator.py` for both function names (zero call sites as of this writing). The one place a real protein change already flows into `geper_results.json` is AlphaMissense's own precomputed catalogue match, available only for missense variants AlphaMissense actually scored. `null` for every other variant -- never independently computed or guessed here. |
| `variant.protein_hgvs_source` | `protein_hgvs_source` | derived | `"alphamissense_catalogue"` when `protein_hgvs` is populated; `null` otherwise. Exists so a downstream consumer never mistakes an AlphaMissense-sourced protein change for a GEPER-computed one. |
| `variant.variant_allele_fraction` | `variant_allele_fraction` | derived from `variants[i]["variant"]["variant_allele_fractions"]` | **Within-sample read support (NABL 112A Issue 01, s.7.8.5(b)(iii)) -- NOT the population allele frequency.** Do not confuse this with `evidence.gnomad_global_af` below: that is how common the variant is in the general population (and feeds PM2/BS1); this is what fraction of THIS patient's reads carry it (used for zygosity and somatic mosaicism). Computed as `AD[alt]/sum(AD)` from the VCF's per-sample `FORMAT/AD`, falling back to `FORMAT/AF` when AD is absent. `INFO/AF` is never read -- in a VCF that key is a cohort/population estimate, and GEPER already parses it as exactly that elsewhere. Populated **only** when exactly one sample carries a real fraction; `null` in every other case, with `variant_allele_fraction_status` saying which. Appended, together with its status column, as the two CSV columns immediately after `run_caveats` (since 2026-09-11 followed only by `reference_assembly`) so existing column positions are unchanged for anything already parsing this file -- the same reason, and the same precedent, as `run.caveats`. |
| `variant.variant_allele_fraction_status` | `variant_allele_fraction_status` | derived | **Required; never `null`.** One of `"found"` (a real number is in the value column), `"not_run"` (nothing was ever measured -- the VCF carried no genotype columns, or FORMAT declared neither AD nor AF; this is an absence of measurement, NOT a fraction of zero), `"error"` (FORMAT was present but malformed/unusable for every sample), or `"multiple_samples"` (more than one sample carries a real fraction, so no single cell can represent them -- read the per-sample values from `geper_results.json`). This column is what makes the three empty-value cases distinguishable: `csv.DictWriter` writes `null` as an empty cell, so a consumer reading only the value column cannot tell "never measured" from "measurement failed". **A consumer must branch on this column, not on whether the value is blank.** |
| `variant.variant_allele_fraction_sample` | -- | derived | The VCF sample column name the fraction came from. Present whenever the status is `"found"`, `null` otherwise -- a fraction never travels without the sample it was measured in, because an unlabelled number on a multi-sample run reads as though it applied to the whole record. |
| `variant.variant_allele_fraction_reason` | -- | derived | Human-readable explanation of a non-`"found"` status, verbatim from the parser (e.g. which FORMAT field was malformed). `null` when a fraction was found. |
| `variant.zygosity` | -- | `variants[i]["variant"]["zygosity"]["status"]` | `"heterozygous"` (one copy) \| `"homozygous"` (both copies) \| `"not_determined"`. Read from the single sample's GT only. Never `"hemizygous"`: the platform does not know the patient's sex, so a one-allele GT is `"not_determined"`. A document from before this field reads as `"not_determined"`. JSON export only (no CSV column, so existing CSV column positions are unchanged). |
| `variant.zygosity_genotype` | -- | `variants[i]["variant"]["zygosity"]["genotype"]` | The GT text the zygosity was read from, e.g. `0/1`; `null` when there was none. |
| `variant.zygosity_reason` | -- | `variants[i]["variant"]["zygosity"]["reason"]` | Why zygosity is not determined, or a note (e.g. the other copy is a different ALT allele); `null` otherwise. |

### Gene

| Export field | CSV column | GEPER source | Notes |
|---|---|---|---|
| `gene.symbol` | `gene_symbol` | `variants[i]["interpretation_result"]["gene_symbol"]` | Resolved from ClinGen's or UniProt's own gene-symbol lookup (see `pipeline/interpretation_result.py::build_interpretation_result`) -- `null` if neither resolved one for this variant. |

### ACMG classification

**Explicitly separate from, and never influenced by, `case_prioritization` below** -- see that section's own note.

| Export field | CSV column | GEPER source | Notes |
|---|---|---|---|
| `classification.acmg_classification` | `acmg_classification` | `review/signoff.py::effective_classification`: the clinician override's `new_classification` if one exists (see "Clinician overrides"), else `variants[i]["candidate_interpretation"]["acmg_classification"]["classification"]` | The REPORTED (signed) class. Verbatim ACMG/AMP 2015 term: `"Pathogenic"` \| `"Likely Pathogenic"` \| `"Uncertain Significance"` \| `"Likely Benign"` \| `"Benign"` \| `null`. Never remapped to a different vocabulary here. |
| `classification.triggered_criteria[].code` etc. | `triggered_acmg_criteria` (semicolon-joined codes) | `...["acmg_classification"]["triggered_criteria"]` | Each entry: ACMG criterion code (e.g. `"PS3"`), strength, direction. |
| `classification.interpretation_outcome` | *(not in CSV)* | `variants[i]["candidate_interpretation"]["interpretation_outcome"]` | `"interpreted"` \| `"insufficient_evidence"` \| `"review_required"` \| `null`, verbatim. JSON export only: the CSV header is a fixed contract and was not extended. |
| `classification.review_required_reasons[]` | *(not in CSV)* | `variants[i]["candidate_interpretation"]["review_required_reasons"]` | Why `review_required` fired, verbatim (e.g. `"ba1_contradicted_by_strong_pathogenic_evidence"`: BA1 stand-alone benign triggered alongside strong/very-strong pathogenic evidence, classified Uncertain Significance pending expert review). Empty list when it did not fire. JSON export only. |
| `classification.not_evaluated_criteria_count` | `not_evaluated_criteria_count` | `...["acmg_classification"]["not_evaluated_count"]` | How many of the 28 ACMG/AMP criteria couldn't be evaluated for this variant due to missing evidence (e.g. no functional-evidence source available) -- see `pipeline/acmg_rules.py` for per-criterion reasons (not carried into this export; see `geper_results.json` itself for the full detail this summarizes). |

### Confidence (Phase 3) and Priority (Phase 4)

| Export field | CSV column | GEPER source | Notes |
|---|---|---|---|
| `confidence.pending` / `.score` / `.label` | `confidence_pending` / `confidence_score` / `confidence_label` | `variants[i]["candidate_interpretation"]["confidence"]` | `pending=true` means confidence scoring did not complete for this variant -- `score`/`label` stay `null` in that case, never a fabricated default. |
| `priority.pending` / `.score` / `.category` / `.rank` | `priority_pending` / `priority_score` / `priority_category` / `priority_rank` | `variants[i]["candidate_interpretation"]["priority"]` | `rank` is 1-indexed, batch-relative (`pipeline/prioritization_engine.py::rank_batch`) -- `null` until every variant in the run has been scored. |

### Case-level phenotype-driven ranking (`pipeline/case_prioritization.py`)

**Deliberately a separate object, never merged into `classification` above:** this is a continuous, HPO-phenotype-driven reviewer-triage signal, not an ACMG criterion -- it must never be misread by a downstream LIMS as affecting clinical classification. `null` for the whole object when the patient supplied no HPO terms for this run at all (the feature simply didn't run) -- not a forced/fabricated ranking.

| Export field | CSV column | GEPER source | Notes |
|---|---|---|---|
| `case_prioritization.case_rank` | `case_rank` | `variants[i]["case_prioritization"]["case_rank"]` | 1 = best phenotype/evidence match in this batch. `null` if this variant's priority score was itself unavailable (`tier="not_scored"`). |
| `case_prioritization.case_rank_score` | `case_rank_score` | `...["case_rank_score"]` | 0-100 combined score (see `pipeline/case_prioritization.py`'s own docstring for the weighting rationale). `null` for the `no_gene_hpo_data`/`not_scored` tiers -- never backfilled with a fake 0. |
| `case_prioritization.phenotype_match_score` | `phenotype_match_score` | `...["phenotype_match"]["score"]` | 0-100; `null` specifically means "this gene has no HPO-curated phenotype data at all" -- distinct from a genuine `0.0` (checked, no overlap with the patient's observed terms). |
| `case_prioritization.tier` | `case_prioritization_tier` | `...["tier"]` | `"phenotype_matched"` \| `"no_gene_hpo_data"` \| `"not_scored"` -- see `pipeline/case_prioritization.py::rank_case`'s docstring for the full tier semantics, including why `no_gene_hpo_data` variants rank after every `phenotype_matched` one regardless of raw priority score. |
| `case_prioritization.reason` | -- | `...["reason"]` | Human-readable explanation, always present. |

### Population frequency

| Export field | CSV column | GEPER source | Notes |
|---|---|---|---|
| `population_frequency.gnomad_queried` | *(JSON only -- not a CSV column)* | derived from `variants[i]["gnomad"]` | `true` unless gnomAD was skipped/errored for this variant. |
| `population_frequency.gnomad_found` | `gnomad_found` | `variants[i]["gnomad"]["found"]` | |
| `population_frequency.gnomad_global_af` | `gnomad_global_af` | `variants[i]["gnomad"]["global_af"]` | `null` if gnomAD wasn't queried, found nothing, or reported no frequency. |
| `population_frequency.dbsnp_rsid` | `dbsnp_rsid` | `variants[i]["dbsnp"]["rsid"]`, only when `dbsnp["found"]` | Allele-matched rsID only -- never a co-located-but-different-allele rsID (see `database/dbsnp_client.py`'s module docstring for why that distinction matters). |

### Clinical databases

| Export field | CSV column | GEPER source | Notes |
|---|---|---|---|
| `clinical_database.clinvar_significance` | `clinvar_significance` | `variants[i]["clinvar"]["primary_record"]["clinical_significance"]`, only when `match_status == "matched"` | Allele-matched ClinVar record only -- never a co-located, non-matching variant's classification (see `database/clinvar_client.py`'s module docstring for the real bug this distinction fixes). |
| `clinical_database.clinvar_review_status` | `clinvar_review_status` | `...["primary_record"]["review_status"]` | ClinVar's own review-status string (e.g. "criteria provided, multiple submitters"). |
| `clinical_database.clingen_gene_validity` | `clingen_gene_validity` | `variants[i]["clingen"]["clinical_validity_summary"]`, only when `clingen["found"]` | Gene-level (not variant-level) clinical validity classification (e.g. "Definitive"). |
| `clinical_database.clinvar_evidence_policy` | *(not in CSV)* | `variants[i]["clinvar"]["evidence_policy"]` | Version tag of the ClinVar record-type policy (`clinvar-single-allele-v1`). `null` for a run produced before the policy existed: such a run may have attributed a haplotype or diplotype record to the variant (see `CLINVAR_RECORD_TYPES.md`). JSON export only. |
| `clinical_database.clinvar_individual_record_count` | *(not in CSV)* | `...["clinvar"]["matched_record_count"]` | Number of individual-variant records (recognised single-allele type, one component, allele-matched, with a classification) -- the only records that can feed `clinvar_significance`. JSON export only. |
| `clinical_database.clinvar_individual_records_conflict` | *(not in CSV)* | `...["clinvar"]["individual_records_conflict"]` | `true` when several individual-variant records carry different classifications. No classification is chosen then: `clinvar_significance` and `clinvar_review_status` are `null`. JSON export only. |
| `clinical_database.clinvar_context_record_count` | *(not in CSV)* | `len(...["clinvar"]["context_records"])` | Records that CONTAIN this allele but are not an individual-variant classification (haplotype, diplotype, star allele, record with no classification of its own, unrecognised type). Context only. JSON export only. |
| `clinical_database.clinvar_context_records[]` | *(not in CSV)* | `...["clinvar"]["context_records"][:10]` | Up to 10 of those records, each with `accession`, `record_type` (ClinVar's own, e.g. `Diplotype`), `record_role`, `title`, `clinical_significance`, `review_status`. Never used for classification, confidence, priority, BP6, PS1/PM5 or conflicts. The full list is in `geper_results.json`. JSON export only. |
| `clinical_database.clinvar_reviewer_attention` | *(not in CSV)* | `reviewer_attention_text(variants[i]["clinvar"])` | Text raising reviewer attention when several individual-variant records carry conflicting classifications (`null` otherwise). Display/attestation only: it feeds no ACMG criterion, score or threshold. JSON export only. |
| `clinical_database.clinvar_non_matching_record_count` | *(not in CSV)* | `len([r for r in ...["clinvar"]["records"] if r["variant_match"] is not True])` | Records at this genomic position that are a different variant (or an unconfirmed match). Never evidence about this variant. JSON export only. |
| `clinical_database.clinvar_record_type_warnings[]` | *(not in CSV)* | `...["clinvar"]["record_type_warnings"]` | Records that contain this allele but whose ClinVar record type is missing, unknown, not text or inconsistent with the component count: `accession`, `uid`, `record_type`, `component_count`, `reason`, `treated_as` (`context_only`). JSON export only. |
| `findings[].context_data_sources` | *(not in CSV)* | `candidate_interpretation["context_data_sources"]` | Sources whose data was retrieved but is context only (e.g. `ClinVar` when only haplotype/diplotype records contain the allele). Not evidence; `evidence_sources` lists contributing sources only. JSON export only. |

### Evidence, recommendations, and quality flags

| Export field | CSV column | GEPER source | Notes |
|---|---|---|---|
| `supporting_evidence[]` | -- | `variants[i]["candidate_interpretation"]["supporting_evidence"]` | Free-text evidence statements, already deduplicated by Phase 2 (`pipeline/interpretation_result.py`). |
| `conflicting_evidence[]` | -- | `...["conflicting_evidence"]` | |
| `recommendations[]` | -- | `...["recommendations"]` | |
| `evidence_sources[]` | `evidence_sources` (semicolon-joined) | `...["evidence_sources"]` | Which external sources actually contributed evidence to this variant's classification (e.g. `["ClinVar", "dbSNP", "ClinGen"]`). |
| `stage_errors[]` | `stage_errors` (semicolon-joined) | `variants[i]["errors"]` | Non-fatal, per-stage failures recorded during this variant's processing (e.g. a single BLAST timeout) -- present even when `interpretation_available` is `true`, since GEPER's own "best-effort partial evidence is still a success" policy means a variant can be fully classified despite one stage failing. |
| `interpretation_available` | `interpretation_available` | derived | `false` when `variants[i]["interpretation_result"]` is missing or itself an `{"error": ...}` record (the ACMG aggregation engine failed for this variant) -- when `false`, `classification`/`confidence`/`priority` all stay at their honest empty defaults (never fabricated), while `variant`/`gene` identity and `case_prioritization` (a genuinely independent signal -- see above) are still populated when available, so a reviewer knows *which* variant failed and *why*, not just that one did. |

## Documented design boundaries: what this export doesn't carry, and why

Three fields exist in `geper_results.json` and reach every other renderer
-- the full PDF, the short PDF, and the Markdown report -- but are
intentionally out of scope for this export today: run-level QC metrics,
patient consent, and per-variant `candidate_interpretation` limitations. Verified
field-by-field against real generated output (render-and-diff, not
schema inspection alone): none of the three appears anywhere in either
the LIMS JSON or the flattened CSV.

This follows directly from the minimalism strategy above ("Why this
format, not HL7 FHIR"): the mapping table is a deliberate minimum
against an unknown target spec, not an attempt at full document
fidelity. **Out of scope by design, pending a real target LIMS spec --
not "considered and rejected on merit."** Nothing in this project
enumerates these three fields individually and rules them out; the
minimalism strategy is what excludes them, not a field-by-field review.
If a real pilot customer's LIMS spec asks for any of them, adding it is
a mapping extension against this table (see "Extending this mapping"
below), not a reversal of a decision.

### QC metrics

`geper_results.json["qc_metrics"]` (mean coverage depth, %>20x, Q30)
reaches the full PDF's QC table and JSON verbatim, but neither
`LIMSRun` nor `LIMSFinding` carries it -- absent from both LIMS JSON
and CSV.

### Patient consent

`geper_results.json`'s `patient_consent` object (DPDP Act 2023
clinical-reporting/research flags + timestamp) reaches the full PDF,
the short PDF, and Markdown, and JSON carries it verbatim -- four of
the five outputs a completed run can produce. LIMS is the sole
omission. **One caveat that sets this boundary apart from the other
two:** consent has a regulatory character (DPDP Act 2023), not only a
clinical one. If a downstream LIMS ever becomes a processing
destination for personal data in its own right, whether it must carry
the consent record is a compliance question, not a
mapping-completeness one -- outside what this boundary settles.
Documented here with that caveat attached rather than closed flat.

### Per-variant limitations

`candidate_interpretation["limitations"]` -- which leads with
`RESEARCH_USE_DISCLAIMER`, the same constant `run.caveats` above
carries -- is fully present in `geper_results.json`'s per-variant
record, but `LIMSFinding` has no `limitations` field. **This is the
mildest of the three, and the export is not left unqualified by its
absence**: the draft-classification/mandatory-review qualification a
LIMS most needs already reaches it at run level, via `run.caveats`
above (shipped in `457dd5b`; verified present in both LIMS formats).
What's missing is
the per-variant *restatement* of that qualification, plus any
variant-specific limitation text -- not the qualification itself. Read
"limitations missing" here as "not duplicated per finding," not as
"this export ships unqualified."

## Regenerating this export

```bash
python -m report.export_lims path/to/geper_results.json --json out.json --csv out.csv
```

Runs entirely against an already-written `geper_results.json` -- no
pipeline re-run, no model weights, no network access.

## Extending this mapping

When a real hospital/lab's LIMS spec is known:

1. Add new columns/fields to `report/export_lims.py`'s Pydantic models
   and `_CSV_COLUMNS`, each still tracing to a real `geper_results.json`
   key (or explicit `null`) -- never a fabricated placeholder.
2. Update this table to match.
3. Bump `EXPORT_FORMAT_VERSION` in `export_lims.py` if the change is
   breaking (a field renamed/removed, not just added).
4. If the target turns out to genuinely require HL7 FHIR, this table is
   the crosswalk source: each row's "GEPER source" column is already the
   traceability audit a FHIR `Provenance`/`DiagnosticReport` mapping
   would need anyway.


### Calls not assessed

`calls_not_assessed` (top level of the JSON export; omitted when every call was assessed) carries `geper_results.json`'s
`vcf_calls_not_assessed`: calls the sequencer could not make -- a no-call genotype (`./.`, `.`, or a partial one such as
`0/.`) or a record whose FILTER is not `PASS`/`.`. They were not analysed, are never findings, and must never be read as a
negative result. Fields: `total` and `by_reason` (exact counts; reasons `no_call`, `partial_no_call`, `failed_filter`),
`calls` (each with chromosome, position, alleles, genotype, `vcf_filter_status`, `reasons`, `reason_text`; the parser lists
at most the first 1000) and `calls_truncated`. The CSV has no per-call rows; the run-level sentence reaches every CSV row
through `run_caveats`.
