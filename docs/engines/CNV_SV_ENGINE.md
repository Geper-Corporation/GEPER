# CNV / SV engine (`geper/engines/cnv_sv`)

Status, in the four levels this project uses:

| Level | Status |
|---|---|
| Implemented | **Yes, partially.** The computable criteria of Riggs et al. 2020 for copy-number losses and gains, gene-overlap annotation for SVs, and an adapter to `geper-genomic-result/1`. Not wired into any pipeline, report or route. |
| Technically tested | **Yes.** 153 engineering tests (`geper/tests/test_engine_cnv_sv_*.py`). They run on synthetic data and show the code does what it says. |
| Analytically validated | **No.** That needs an independent truth set, for example ClinGen-curated CNV classifications (the worked examples and supplementary cases in Riggs et al. 2020, and ClinGen CNV curation records) for the classifier, and GIAB HG002 SV benchmarks (v0.6 on GRCh37; the T2T-based HG002 Q100 SV benchmark on GRCh38) for breakpoint and gene annotation. A lab would also have to run its own approved CNV/SV caller. |
| Clinically validated | **No.** |

The CNV scoring ruleset `riggs2020_cnv/1` has status **`transcribed_pending_clinical_review`**. An engineer checked the point
values against the paper's text (below). No clinical scientist has reviewed the transcription or the combination policy.

## 1. What it does

```
VCF bytes ──structural_vcf.parse_structural_vcf──► call-set document (structural_vcf/1)
                                                          │  re-derived from the bytes and refused on mismatch
                                                          ▼
ReferenceBundle (explicit files, same assembly) ──► adapter.analyse_call_set
                                                          │  per record: annotation.annotate_record
                                                          │              riggs2020.score_cnv (losses / gains only)
                                                          ▼
                                      shared.analysis_registry.build_result → geper-genomic-result/1
```

| Module | Role |
|---|---|
| `reference_data.py` | Dataclasses for gene intervals, ClinGen dosage records (genes and regions), benign CNV regions, exon structures and functional elements. Includes loaders and an interval index. Every loader checks the file's declared assembly. |
| `riggs2020.py` | Point scoring per Riggs et al. 2020, Tables 1 (loss) and 2 (gain). It works in integer centipoints, so the 0.89 / 0.90 / 0.98 / 0.99 boundaries are exact. |
| `annotation.py` | Gene overlap (whole or partial), genes with a breakpoint inside them (using the confidence interval), imprecision flags and an event label. |
| `adapter.py` | QC evaluation, record counts, unanalysed scope, findings, limitations and provenance, then `build_result`. Also `not_tested(...)`. |

Entry points: `analyse_vcf(vcf_bytes=..., assembly=..., record_class="cnv"|"sv", reference=..., sample_id=..., run_id=...,
vcf_name=..., reference_genome={name, version[, assembly, fasta_sha256]}, qc_metrics=..., analysed_scope=...,
completion_attested_by=...)`, `analyse_call_set(callset_document=..., ...)`, `not_tested(analysis_type, ...)`.

## 2. Inputs

All inputs are explicit. Nothing is fetched at analysis time.

| Input | Required? | Notes |
|---|---|---|
| VCF bytes + call-set document | yes | `input.sha256` = sha256 of the VCF bytes. The document must equal what `structural_vcf/1` re-derives from those bytes (`CallSetMismatch` otherwise). |
| Assembly | yes | GRCh38 or GRCh37. **Every input must be on the same build.** A mismatch between call set, reference bundle, reference genome or any reference file header raises `AssemblyMismatch`. A reference file that does not state its build is refused. There is no liftover. MANE is GRCh38-only, so its loader refuses GRCh37. |
| Reference genome identity | yes | `{name, version}` at minimum (shared-format rule). |
| QC metrics | for any state other than `unavailable` | The call set has no QC of its own. The caller supplies `{name, value, threshold, comparison (>= or <=), threshold_source}`. A metric without a numeric value, threshold, comparison or source is `not_assessed`. No metrics means QC is `not_assessed`, so the section is `unavailable`. |
| Analysed scope | for any state other than `unavailable` | The caller's assay scope (`genome`, `chromosome` or `region` items). This engine cannot know it. |
| Completion attestation | for any state other than `unavailable` | Who attested that the external caller finished (for example, the caller manifest). |
| `ReferenceBundle` fields | optional each | `None` means "not supplied", and the criteria that need it are `not_evaluated`. An empty list means "supplied and empty". |

Reference data and where it comes from:

| Dataset | Loader | Source | Licence / terms |
|---|---|---|---|
| Gene intervals with biotype | `load_gene_intervals_tsv` (GEPER TSV with `##assembly=`), `load_mane_summary` (NCBI MANE summary; MANE Select rows count as protein-coding) | Deployer-provided (for example, Ensembl/GENCODE gene annotation, or the MANE summary GEPER already uses in `geper/pipeline/mane/`) | Not verified here; the existing `geper/DATA_SOURCE_LICENSE_AUDIT.md` covers MANE. |
| ClinGen dosage sensitivity (genes and recurrent regions, HI/TS scores, genomic location) | `load_clingen_dosage_tsv` reuses `geper/pipeline/clingen/utils.py::parse_dosage_row` for gene symbol and scores, and parses `Genomic Location` itself. It requires the preamble line "Genomic Locations are reported on GRCh3x". | ClinGen FTP gene and region curation lists (`ClinGen_gene_curation_list_GRCh38.tsv`, `ClinGen_region_curation_list_GRCh38.tsv`) | ClinGen's terms-of-use page (fetched 2026-12-08) says curated content is **CC0 1.0** and asks for attribution with an access date. The region-list column names (`ISCA ID`, `ISCA Region Name`) are written from the known file layout and tested only against a synthetic fixture. **Check them against a real download before use.** |
| Established benign CNV regions | `load_benign_regions_tsv` (GEPER TSV: id, chrom, start, end, loss/gain, source) | Deployer-curated. Riggs et al. use >1% population frequency for "common"; candidates include ClinGen benign regions and gnomAD-SV. | **gnomAD-SV licence not verified.** I found no gnomAD statement of CC0. The AWS Open Data registry lists gnomAD as "MIT; terms of use" and released "without restriction on use". Check gnomAD's own terms before adopting it. DGV and DECIPHER are licence-dependent (audit §3.A). |
| Exon structures (per HI gene: strand, exons, CDS bounds, optional "pathogenic variants in last exon") | `load_exon_structures_json` | Deployer-derived, for example MANE Select transcript structure | Same as the source used. |
| HI predictor counts | dict `{symbol: n}` | Deployer-provided | Not supplied by default, so loss 2H is `not_evaluated`. |
| Functional elements (optional) | `FunctionalElement` list | Deployer-provided | Used only for section 1. |

## 3. Criteria: implemented vs not_evaluated

Point values were checked on 2026-12-08 against the PMC full text of Riggs et al. 2020 (PMC7313390; doi
10.1038/s41436-019-0686-8), through an automated page summariser. Where the paper gives a range, the suggested default is
used. **One correction to the values in the brief: gain 2F is −1.00 (range 0 to −1.00), not −0.90.**

Copy-number **loss** (Table 1):

| Code | Points | Status in this engine |
|---|---|---|
| 1A / 1B | 0 / −0.60 | Computed from gene annotation, plus supplied functional elements and established ClinGen dosage regions. 1B is awarded when no annotated gene overlaps; the evidence records any functional-element or dosage data that was not supplied. Without gene annotation: not_evaluated. |
| 2A | +1.00 | Computed: complete overlap of a ClinGen HI-score-3 gene or region, or deletion of every exon of the gene's transcript. |
| 2B | 0 | Computed: partial overlap of an established HI region. |
| 2C-1 / 2C-2 | +0.90 / 0 | Computed when the exon structure is supplied (5' end, coding vs 5' UTR only, strand-aware). Otherwise not_evaluated. |
| 2D-1 / 2D-4 | 0 / +0.90 | Computed when the exon structure is supplied. |
| 2D-2 / 2D-3 | +0.90 / +0.30 | Computed when the exon structure **and** `last_exon_pathogenic_variants` are supplied. Otherwise not_evaluated. |
| 2E | PVS1 strength | Only the "no exon involved" case is scored (PVS1 not applicable, 0). Exonic intragenic deletions are **not_evaluated**: frame, NMD and critical-region assessment is not implemented. |
| 2F / 2G | −1.00 / 0 | Computed against supplied benign **loss** regions. |
| 2H | +0.15 | Computed when HI predictor counts are supplied (≥2 predictors). |
| 3A / 3B / 3C | 0 / +0.45 / +0.90 | Computed: protein-coding genes wholly or partially included, with bands 0–24, 25–34 and ≥35. |
| Section 4 (4A–4O), section 5 (5A–5H) | — | **Always not_evaluated.** They need case reports, literature, population frequency, de novo status, segregation or family history. |

Copy-number **gain** (Table 2):

| Code | Points | Status |
|---|---|---|
| 1A / 1B | 0 / −0.60 | As for loss. |
| 2A / 2B | +1.00 / 0 | Computed from ClinGen TS-score-3 genes and regions. |
| 2C / 2D / 2E / 2F / 2G | −1.00 / −1.00 / 0 / −1.00 / 0 | Computed against supplied benign **gain** regions and gene content. Same extent, or smaller with identical gene content, gives 2C. Smaller gives 2D or 2E, depending on whether a breakpoint interrupts a protein-coding gene. Larger gives 2F (no extra protein-coding genes) or 2G. A partial overlap gives 2G (conservative; the paper does not define partial overlaps with identical genes). |
| 2H | 0 | Computed: an established HI gene is fully contained. |
| 2I | PVS1 strength | **not_evaluated** (tandem orientation and reading frame are not assessed). |
| 2J / 2K | 0 / +0.45 | **not_evaluated** (they depend on the patient's phenotype). |
| 2L | 0 | Computed: a breakpoint lies in a protein-coding gene without an established HI or TS score. |
| 3A / 3B / 3C | 0 / +0.45 / +0.90 | Bands 0–34, 35–49 and ≥50. |
| Sections 4, 5 | — | Always not_evaluated. |

**Combination policy.** The paper only says points are summed, so this engine adds three rules, each recorded in the output and
pending clinical review:

- each code is counted once, at its strongest instance;
- mutually exclusive benign-comparison codes (loss 2F/2G; gain 2C–2G) count once, using the most negative applying instance;
  the others are marked `superseded`;
- different codes are added together.

**Classification and category.**

| Points | Classification | Shared-format category |
|---|---|---|
| ≥0.99 | Pathogenic | positive |
| 0.90 to 0.98 | Likely pathogenic | positive |
| −0.89 to 0.89 | Uncertain significance | uncertain |
| −0.90 to −0.98 | Likely benign | benign |
| ≤−0.99 | Benign | benign |

`<CNV>` records whose direction the source does not state are `unclassified`.

**A missing fact never yields benign.** For each CNV, the engine computes the lowest and highest score it could reach if every
not_evaluated criterion in sections 1–3 were scored. If the classification is LB or B but the upper bound would leave the
benign classes, the category is `uncertain`. Breakpoint uncertainty works the same way. Each call is re-scored at the outer
and inner limits of its CIPOS/CIEND intervals, and a benign category survives only if every interval is benign. A benign
class whose breakpoints are `IMPRECISE` without a stated interval is also reported as `uncertain`. Sections 4 and 5 are left
out of the bound; the document always states that they were not evaluated.

## 4. SV annotation

Every SV record gets an annotation:

- event label;
- genes overlapped, wholly contained and partially overlapped (DEL, DUP, INV);
- per breakpoint: position, confidence interval, precision, imprecise flag, and the genes the breakpoint window falls in;
- `genes_with_breakpoint_inside` (potentially disrupted genes);
- whether any breakpoint is imprecise or unquantified.

A breakend pair is **never** labelled a translocation. An interchromosomal BND is described as "breakend joining two
chromosomes (not labelled a translocation: the source did not call TRA)". Only a source TRA record is labelled
"translocation (as called by the source)". SV-class DEL and DUP are scored as losses and gains. INV, INS, BND and TRA get
interpretation `{scheme: "not interpreted: no validated SV standard implemented", category: "unclassified"}`.

## 5. Output (`geper-genomic-result/1`)

| Field | Content |
|---|---|
| `analysis_type` | `copy_number_variant` (record_class `cnv`) or `structural_variant` (`sv`) |
| `engine` | `{name: geper-cnv-sv-engine, version: 0.1.0, ruleset_version: riggs2020_cnv/1}` |
| `record_counts` | The call set's own counts. Any `unsupported` or `invalid` record makes the section `unavailable`: the shared fail-closed rule, deliberately not worked around. |
| `unanalysed_scope` | One `locus` item (`vcf_line:N`) per unsupported or invalid record, with the parser's reason |
| `findings` | One per detected or uncertain record: `locus`, `call_status`, `call` (validated record), `annotation`, `interpretation` (scheme, classification, category, ruleset, total_points, every criterion with status, points, reasons and evidence, score bounds, breakpoint sensitivity, notes), `evidence` (provenance of every reference dataset), `raw_record` (the VCF line) |
| `provenance` | One entry per reference dataset, with its sha256 and version where the file states one |
| `limitations` | Fixed engine limitations, plus each reference dataset that was not supplied |

## 6. Test results (2026-12-08, Python 3.13, this worktree)

| Command | Result |
|---|---|
| `cd geper && python -m pytest -q tests/test_engine_cnv_sv_*.py` | **153 passed**, 0 skipped (also with `GEPER_BLOCK_NETWORK=1 GEPER_REQUIRE_DEPS=1`) |
| `python -m pytest -q shared/tests` | **201 passed** |
| `ruff check` / `ruff format` on the engine and tests | clean |
| `MYPYPATH=geper:. mypy --strict --explicit-package-bases --follow-imports=silent geper/engines/cnv_sv/` | no issues (5 files) |

| Test file | Covers |
|---|---|
| `test_engine_cnv_sv_criteria.py` | Every computable criterion, positive and negative; threshold boundaries 0.99/0.98/0.90/0.89/−0.89/−0.90/−0.98/−0.99; point table; gene-count band boundaries (24/25/34/35, 34/35/49/50); missing-data rules; a property test that the total equals the sum of met criteria |
| `test_engine_cnv_sv_reference.py` | Loaders, including the existing real-shaped ClinGen and MANE fixtures; assembly refusals; GRCh37 supported with GRCh37 data; the interval index against brute force |
| `test_engine_cnv_sv_golden.py` | 29-CNV synthetic golden set against `golden_cnv_synthetic.expected.json`; synthetic SV set; the existing `clinical/tests/golden/structural_vcf_v1` VCFs end to end (parse, interpret, shared document, `validate_document(doc) == []`) |
| `test_engine_cnv_sv_adapter.py` | QC pass, fail and not_assessed; section states; integrity refusals; not_tested |
| `test_engine_cnv_sv_truthset.py` | FP/FN evaluation on a synthetic labelled set |
| `test_engine_cnv_sv_performance.py` | Benchmark |

**Synthetic truth-set evaluation. This is not a validation.** The set has 66 jittered CNVs in 11 designed scenarios. The labels
are what Riggs would assign given complete information; the reference data are synthetic.

| Class | TP | FN | FP | Sensitivity | Precision |
|---|---|---|---|---|---|
| Positive (P/LP) | 30 | 6 | 0 | 0.833 | 1.000 |
| Benign (LB/B) | 12 | 6 | 0 | 0.667 | 1.000 |

All false negatives come from withheld information, by design: an HI gene without exon structure, and a benign region missing
from the supplied list. A further test withholds each dataset in turn and shows that missing data never creates a positive or
benign call that the full data does not make. These numbers describe the engine's behaviour on its own fixtures. They say
nothing about clinical accuracy.

**Performance.** 10,000 synthetic CNVs (10 kb to 3 Mb) scored against 19,998 synthetic genes (one 2.3 Mb gene per
chromosome), 506 dosage records and 220 benign regions: index build 0.04 s, scoring 1.5–1.7 s on this container (single
thread). The test only asserts a bound of under 300 s.

## 7. Known limitations

- Not validated (§0). Sections 4 and 5 are never evaluated, so a classification here is a **partial** Riggs score. It is a
  draft for a qualified reviewer, not a report.
- The PVS1-based codes (loss 2E with exons, gain 2I) and the phenotype-based codes (gain 2J/2K) are not evaluated.
- "Established benign" is whatever list the deployer supplies. The engine does not compute population frequency.
- Section 1 cannot see regulatory elements unless they are supplied. 1B is awarded on gene absence and records that elements
  were not assessed.
- Symbolic records are read with the VCF anchor-base convention: the affected interval is POS+1..END. Callers that write the
  first affected base at POS shift by one base.
- chrX/chrY dosage depends on sex karyotype, which is never inferred. Losses and gains are scored as the source labelled them.
- There is no CNV/SV detection: calls come from an external, approved caller. No phasing. Complex rearrangements are not
  resolved. Inversions, insertions, breakends and translocations are annotated only.
- The ClinGen region-list column layout is tested only against a synthetic fixture.
