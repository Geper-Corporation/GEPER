# Small-variant engine: shared-format adapter and concordance tool

Status (2026-12-08): **implemented and technically tested. Not analytically validated. Not clinically validated.**
Nothing here changes how GEPER calls, annotates or classifies a variant. No existing module imports this code, and the
ACMG logic, orchestrator and report builders are byte-identical.

| File | What it is |
|---|---|
| `geper/engines/small_variant/adapter.py` | Turns what the existing pipeline already wrote into a `geper-genomic-result/1` document (`analysis_type: small_variant`). |
| `scripts/validation/vcf_concordance.py` | A stdlib CLI and library that compares a query VCF with a truth VCF (for example GIAB) inside optional confident regions. |
| `geper/tests/test_engine_small_variant_adapter.py` | Unit, refusal and golden tests (48). |
| `geper/tests/test_engine_small_variant_integration.py` | Tests on documents built by the real `json_builder`, `ACMGRuleEngine`, `findings_classification` and `negative_result` modules, plus a regression on existing repository fixtures (8). |
| `geper/tests/test_vcf_concordance.py` | Concordance-tool tests on synthetic truth and query VCFs (27). |
| `geper/tests/fixtures/engine_small_variant/` | Synthetic fixtures: a `geper_results.json`-shaped document, its VCF, a QC metrics JSON and the golden output. No patient data. |

## 1. The adapter

### Inputs

| Input | Required | Used for |
|---|---|---|
| `geper_results.json`, or the negative-result document the orchestrator writes in its place for an empty VCF | yes | findings, QC assessment, findings category, negative outcome, provenance, unanalysed records |
| separate negative-result document | no | its outcome is cross-checked against any outcome embedded in the results |
| caller manifest (`geper-caller-manifest/1`) | no | completion attestation, sample and run identity, reference FASTA checksum, VCF checksum |
| the VCF | no | checksum; validating the caller manifest against the actual file |
| QC metrics JSON | no | recorded as an input; each value is cross-checked against what the run recorded |

Entry points: `adapt_files(results_path, negative_result_path=, caller_manifest_path=, qc_metrics_path=, vcf_path=, sample_id=, run_id=)`
and `adapt_results(mapping, ...)`. Every file read is recorded in `inputs` with its sha256 and size.

### What it copies (it recomputes nothing)

- **Classification.** Each finding's class comes from `variants[].interpretation.acmg_evaluation.classification`, the same
  field `findings_classification.variant_class` reads. P and LP map to `positive`, VUS to `uncertain`, B and LB to `benign`.
  Anything else (missing, an engine error, an unknown spelling) maps to `unclassified`, which is never treated as benign.
  The class sets are pinned to `findings_classification.PLP/VUS/BENIGN` by a test.
- **Criteria.** The criteria the engine marked triggered, not triggered and not evaluated (with the not-evaluated category)
  go into the finding's `interpretation`. Every data source an evaluated criterion cites becomes an `evidence` entry. Each
  entry carries that source's provenance from the run (status, version, notes) and the criteria that cite it. A cited
  source with no provenance record is entered as `unknown` with a note. Nothing is invented.
- **Provenance.** The run's `DataSourceProvenance` records are mapped to the shared subset. A status the shared format
  does not know becomes `unknown`, with the original value kept in `notes`.
- **QC.** The verdicts `negative_result.evaluate_qc` recorded (`qc_assessment`, or `negative_result.qc`) are copied. A
  threshold is carried only when it was explicitly configured (`GEPER_QC_*_PASS_MIN`). A recorded `pass` without a
  configured threshold is downgraded to `not_assessed`. If the run recorded no assessment, the three run metrics appear as
  `not_assessed`. The adapter applies no thresholds of its own.
- **Unanalysed records.** `vcf_records_not_analysed.by_reason` maps to `record_counts`. `invalid_position`,
  `missing_ref_alt` and `invalid_allele_sequence` count as `invalid`; symbolic alleles, `*` and other skips count as
  `unsupported`. A total with no reasons counts as `unsupported`.
- **Call status.** Only `FILTER=PASS` gives a `detected` call. Any other filter value, including `.`, gives an
  `uncertain` call. The shared derivation never promotes an uncertain call to a positive section state.
- **Completion.** `completed` requires two things:
  - a caller manifest that the adapter has just validated against the VCF, or the run's own recorded
    `negative_result.analysis.caller_attestation` with `valid: true`;
  - `run_complete: true`, plus `run_status.status == "complete"` for a variant run.
  Otherwise completion is `not_attested`, with the reasons listed.

### The fail-closed cross-check

The adapter computes two section states:

1. the shared derivation of the document's own facts (`shared.genomic_result.derive_section_state`);
2. the existing pathway's answer, `small_variant_section_state(findings_classification.category, negative_result.outcome)`.

It also checks that the per-class counts recorded in `findings_classification.counts` equal the findings it read, and
that any embedded and separate negative outcomes agree.

The document always carries a QC metric `existing_pathway_agreement` (threshold 1, with its source named). On any
disagreement the metric is `fail`, the section is `unavailable`, and the disagreement is written into `limitations`. A
disagreement is never resolved in either direction. The tested cases are:

| Case | Shared derivation | Existing pathway | Document |
|---|---|---|---|
| P/LP present, caller completion attested, QC passed | positive | positive | **positive** |
| P/LP present, no caller attestation | unavailable | positive | **unavailable** (disagreement recorded) |
| All benign, everything established, but no negative-result pathway ran | negative | unavailable | **unavailable** (the shared rules alone would have said negative) |
| All benign, `negative_result.outcome = no_reportable_variants` | negative | negative | **negative** |
| Empty VCF, real negative document with validated attestation and QC passed | negative | negative | **negative** |
| P/LP call with `FILTER != PASS` | uncertain | positive | **unavailable** |
| Recorded counts differ from findings | any | any | **unavailable** |
| QC failed | unavailable | unavailable | **unavailable** (agreement passes) |

### Refusals (`AdapterRefusal`, machine reason codes)

The adapter refuses to build a document when:
- the assembly is missing or unsupported (only GRCh37 and GRCh38 are accepted);
- the assembly in the results conflicts with the caller manifest or the separate negative document;
- VCF checksums disagree across the caller manifest, the VCF file and `run_fingerprint`;
- the sample is ambiguous or conflicting (multi-sample without `sample_id`, a sample that is not in the VCF header, or a
  manifest sample that differs);
- a run id conflicts with the manifest;
- a variant result is malformed;
- the input is not JSON, or is not a results or negative-result document.

### What it does not do

- It does not call variants, evaluate ACMG criteria, apply QC thresholds or decide what anyone may see. The registry gate
  (`presented_section_state`) still decides that, and a test checks it.
- `run_id` defaults to the manifest's run id. Without a manifest it defaults to `geper-results-<sha256 prefix>`.
- It does not left-align or re-normalise variants. Loci are copied exactly as the pipeline recorded them.
- Mitochondrial variants in `geper_results.json` stay in this document (the existing category counts include them). Their
  `locus.compartment` is `mitochondrial`.
- `attach_supplementary_sections(doc, sections)` adds genome-wide observation sections (ROH, aneuploidy screen,
  mosaicism flags; see `ADDITIONAL_CAPABILITIES.md`) under a `supplementary_sections` key and re-seals the digest. They do
  not enter `findings`, `record_counts` or the section state. That key is an extension of the shared format, pending an
  owner decision on registry layers.

## 2. Concordance tool (`scripts/validation/vcf_concordance.py`)

```
python scripts/validation/vcf_concordance.py --truth HG002_GRCh38_benchmark.vcf.gz --query run.vcf.gz \
    --regions HG002_GRCh38_benchmark.bed --json-out concordance.json --md-out concordance.md
# options: --truth-sample/--query-sample, --include-filtered,
#          --query-chrom-map/--regions-chrom-map add_chr|strip_chr|two-column-file
python scripts/validation/vcf_concordance.py --benchmark 500000     # synthetic timing run
```

It reports TP, FP and FN, plus the following:
- recall (sensitivity) = TP / (TP + FN);
- precision = TP / (TP + FP);
- F1;
- genotype concordance: the fraction of TPs whose ALT dosage agrees.

These are reported overall and by type: SNV, MNV, complex, INDEL, and INS/DEL in size bins of 1-5, 6-15, 16-49 and 50+ bp.
Output is JSON (schema `geper-vcf-concordance/1`, with input sha256s) and Markdown.

**Normalisation is minimal, and every report says so.**
- Multi-allelic records are split, keeping the sample's dosage per ALT.
- The common suffix is trimmed, then the common prefix (keeping one base), and POS is adjusted.
- There is **no left-alignment** (that needs the reference) and **no haplotype-aware matching**. An indel written at a
  different position inside a repeat is not matched, and a test shows this.
- It does not replace hap.py or vcfeval (GA4GH benchmarking). For a validation study, run `bcftools norm -f ref.fa -m -any`
  on both files and use hap.py or vcfeval. This tool is a fast, dependency-free cross-check and regression harness.

Further handling:
- Symbolic ALTs, `*` and breakends are skipped and counted.
- Non-PASS records are skipped and counted unless `--include-filtered` is given.
- `./.` and `0/0` calls are not variants.
- A variant counts as inside the confident regions only if `[POS-1, POS-1+len(REF))` lies wholly inside one BED interval.
- **`chr1` and `1` are never equated silently.** Naming that differs between truth, query and regions, or is mixed within a
  file, is refused unless a mapping is given.

**Benchmark (synthetic data, 2026-12-08).** Conditions: 4-vCPU x86_64 container, Python 3.13.18, single process,
uncompressed VCFs.

| Variants per VCF | Generate | Compare (read both + match) | Peak RSS (generate + compare) |
|---:|---:|---:|---:|
| 100,000 | 0.16 s | 0.56 s | not measured |
| 500,000 | 1.18 s | 2.68 s | 319 MB |

The synthetic pair has about 2% FN, 2% FP and 1% genotype swaps. The 500k run gave recall 0.9798, precision 0.9796 and
genotype concordance 0.9901, which matches what was planted.

## 3. Test results

| Command | Result |
|---|---|
| `cd geper && python -m pytest -q tests/test_engine_small_variant_*.py tests/test_engine_genome_wide_*.py tests/test_vcf_concordance.py` | 158 passed, 0 skipped |
| same, with `GEPER_BLOCK_NETWORK=1 GEPER_REQUIRE_DEPS=1`, plus `test_findings_classification.py` and `test_negative_result_reports.py` | 193 passed |
| `python -m pytest -q shared/tests` | 201 passed |
| `ruff check` and `ruff format` on every new file | clean |
| `mypy --strict` on `geper.engines.small_variant`, `geper.engines.genome_wide` and the concordance script | clean (not added to `mypy.ini` / `mypy-wide.ini`, which this workstream does not own) |

Every document produced in these tests passes `shared.genomic_result.validate_document(doc) == []`. A golden test pins the
full document for the synthetic fixture (regenerate with `GEPER_UPDATE_ENGINE_GOLDEN=1` and review the diff). The only
`geper_results`-shaped documents already in the repository are the legacy content-hash fixtures. They adapt to valid
documents with every variant `unclassified` and the section `unavailable`, as a fail-closed regression.

## 4. Status of the small-variant layer

| Level | Status | Evidence |
|---|---|---|
| Implemented | **Yes** | FreeBayes calling (kim_pipeline), VCF parsing, 19/28 ACMG criteria, fail-closed negative pathway, and now this shared-format adapter |
| Technically tested | **Yes** | the existing suites plus the 83 tests above (adapter 56, concordance 27) |
| Analytically validated | **No** | No truth-set run exists. The concordance tool makes one possible with GIAB HG001-HG007 (NIST small-variant benchmark VCFs and confident-region BEDs for GRCh37 and GRCh38; confirm the current release, v4.2.1 at the time of writing) and the laboratory's own replicate runs. A study then needs hap.py/vcfeval, acceptance criteria fixed in advance, stratification (for example GIAB difficult regions), and a signed `docs/validation/small_variant_<version>.md`. |
| Clinically validated | **No** | `VALIDATION_READINESS_RUBRIC.md` domain D1 is unscored. GIAB is a genotype truth set and does not satisfy the classification-concordance criterion 1a. |

## 5. Limitations

- The adapter is only as complete as the document it reads. Older documents without `findings_classification`,
  `run_complete` or `qc_assessment` always come out `unavailable`.
- Evidence-source matching is by name. The ACMG engine's source labels (for example `transcript_cds`, or `ClinGen` when
  the run has two ClinGen records) often have no single provenance record, and are then `unknown` with a note.
- The concordance tool is not haplotype-aware (see section 2).
- Nothing here is validated. Engineering tests show the code behaves as written, not that results are correct for patients.
