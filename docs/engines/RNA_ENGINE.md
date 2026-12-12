# RNA engine (`analysis_type: rna`)

Code: `geper/engines/rna/`. Tests: `geper/tests/test_engine_rna_*.py`. Fixtures: `geper/tests/fixtures/engine_rna/`
(all SYNTHETIC; no patient data). Plan reference: `docs/GENOMIC_EXPANSION_AUDIT.md` section 3.D. Output format:
`docs/GENOMIC_RESULT_FORMAT.md` (`geper-genomic-result/1`).

## Status (four levels)

| Level | State |
|---|---|
| Implemented | **Yes**, for the three sub-analyses below, reading standard tool outputs. No aligner or caller is run by this engine. |
| Technically tested | **Yes**: 86 engineering tests on synthetic data (results below). |
| Analytically validated | **NO.** It would need truth sets this repository does not hold, for example published diagnostic RNA-seq cohorts with confirmed splice defects (such as the Kremer et al. 2017 / Cummings et al. 2017 cohorts), GTEx-based spike-in or simulated junction sets with known truth, and fusion benchmarks (such as the cell-line fusion truth sets used by the STAR-Fusion and Arriba authors). |
| Clinically validated | **NO.** No clinical validation study exists. |

The shared registry row for `rna` (`shared/analysis_registry.py`) still says `missing` / `not_validated`; this workstream does
not edit `shared/`. A proposed row is at the end of this document. Until a row is registered, `presented_section_state`
shows every RNA document as `unavailable` in a patient report.

## What the engine does

### 1. Splice junctions (STAR `SJ.out.tab` + a GTF annotation)

`SJ.out.tab` columns (STAR manual, "Output splice junctions"): chromosome; first and last intronic base (1-based); strand
(0 undefined, 1 +, 2 -); intron motif (0-6); annotated flag; unique reads; multi-mapping reads; maximum overhang.

* Classification is made against the **supplied annotation**, not STAR's column 6, because in two-pass mode STAR reports
  first-pass novel junctions as annotated (STAR manual). Classes: `annotated`, `exon_skipping` (both ends are splice sites
  of the same transcript and join exon i to exon j > i+1; skipped exons are listed with transcriptional exon numbers),
  `novel_exon_combination`, `cryptic_donor`, `cryptic_acceptor` (strand-aware: on + the donor is the intron's first base,
  on - its last base), `cryptic_site_strand_unknown`, `unannotated_both_ends`, `intergenic`.
* Usage (PSI-like, the psi5/psi3 idea of FRASER, split reads only): `donor_usage = n(J) / Σ n(junctions sharing J's donor)`,
  `acceptor_usage` likewise; n = uniquely mapped reads.
* An aberrant junction becomes a finding when it lies in an expressed gene, has `>= junction_min_unique_reads` unique reads
  and `max(donor_usage, acceptor_usage) >= junction_min_usage`.
* A gene is **expressed** when the unique junction reads over its introns reach `gene_min_junction_reads`. Otherwise it is
  `unanalysed_scope` with reason **"not expressed in this tissue"**, never negative. Single-exon genes are unanalysed
  ("no introns to assess").
* **Focus variants** (from DNA findings: `variant_id`, `chrom`, `pos`, optional `gene`): an aberrant event whose junction
  end is within `focus_window_bp` of the variant, or whose skipped exon contains it, gives the finding "RNA observation
  supporting aberrant splicing near variant X"; otherwise "RNA observation not supporting aberrant splicing near variant X"
  (`detected` when local junctions carry >= `junction_min_unique_reads`, else `uncertain`). Interpretation is always
  category `unclassified`, scheme "observation; no validated RNA interpretation standard implemented". A variant in a gene
  not expressed in the tissue is unanalysed with that reason.
* Records on contigs outside `analysed_contigs` (default 1-22, X, Y, MT) are listed per contig as out of scope; records on
  analysed contigs that the annotation lacks are `unsupported` (document becomes `unavailable`).

### 2. Expression outliers (gene x sample counts TSV)

First column gene id, then one column per sample; one column is the patient (`patient_sample`), the rest the reference cohort,
which must be processed identically from the same tissue. Median-of-ratios size factors (Anders & Huber 2010), log2(x+1),
then per gene a robust z-score of the patient against the cohort (median, 1.4826 x MAD; the patient is excluded from the
cohort statistics). An outlier needs `|z| >= expression_min_abs_z` and `|log2FC| >= expression_min_abs_log2fc`. Genes with
cohort median CPM below `expression_min_cohort_median_cpm` are "not expressed in this tissue"; genes with MAD = 0 cannot be
scored. Both are unanalysed scope.

**Cohort minimum.** A cohort smaller than `expression_min_cohort_size` is refused: no z-scores, every gene row counted
`unsupported`, a failing QC metric `expression_reference_cohort_size`, so the document derives `unavailable`. The default
is **50**, after Brechtmann et al. 2018 (OUTRIDER, Am J Hum Genet 103:907-917, doi:10.1016/j.ajhg.2018.10.025), whose
sample-size analysis found that 50-60 samples recalled most known pathogenic expression outliers, with larger cohorts
recommended for subtle ones. This engine is **not** OUTRIDER: it does not fit a negative-binomial model or an autoencoder
for hidden confounders.

### 3. Fusion transcripts (Arriba `fusions.tsv`; optional STAR-Fusion)

Parsed **by header name**. The Arriba column list was checked against the upstream documentation
(`documentation/05-Output-files.md`, repository commit `02bfd7d3`, 2025-08-21): `#gene1, gene2, strand1(gene/fusion),
strand2(gene/fusion), breakpoint1, breakpoint2, site1, site2, type, split_reads1, split_reads2, discordant_mates, coverage1,
coverage2, confidence, reading_frame, tags, retained_protein_domains, closest_genomic_breakpoint1/2, gene_id1/2,
transcript_id1/2, direction1/2, filters, fusion_transcript, peptide_sequence, read_identifiers`. Confidence `high` ->
`detected`; `medium`, `low` -> `uncertain`; anything else -> `invalid` record. STAR-Fusion
(`star-fusion.fusion_predictions.tsv`, by header: `#FusionName, JunctionReadCount, SpanningFragCount, LeftBreakpoint,
RightBreakpoint`, optional `LargeAnchorSupport`) has no confidence tier: `detected` when JunctionReadCount >=
`star_fusion_min_junction_reads` and LargeAnchorSupport is `YES_LDAS` (if present), else `uncertain`. Interpretation is
always `unclassified`: germline diagnostic interpretation of fusions is out of scope.

### 4. QC and the document

* `Log.final.out` metrics: `Number of input reads` (>=), `Uniquely mapped reads %` (>=), `Mismatch rate per base, %` (<=).
  Missing or unparsable -> `not_assessed` -> document `unavailable`. With junctions, an extra metric
  `sj_annotated_junction_read_fraction` (share of unique junction reads on annotated introns) catches a junction file from a
  different build or annotation.
* Completion is attested by STAR's `Finished on` line in `Log.final.out` (written at job completion), or by an explicit
  `completion_attested_by` from the caller; otherwise `not_attested`.
* Inputs carry sha256 and size; the annotation is recorded in `provenance` with name, version and sha256; the reference
  genome (`name`, `version`, optional `fasta_sha256`) and assembly (GRCh37/GRCh38) are required.
* Each scope entry carries `sub_analysis` (`splice_junctions`, `splice_junctions_focus`, `expression_outliers`, `fusions`). A
  sub-analysis whose input is absent is `unanalysed_scope` with the reason "... not supplied". Intron retention is always
  listed as unanalysed.
* Section state is derived by `shared/genomic_result.py`. Findings are `unclassified`, so a document with findings is
  `uncertain`. A `negative` can only arise when QC passed, completion is attested, every record was analysed and nothing
  was observed in the stated analysed scope; unsupplied sub-analyses stay listed as unanalysed.

### Refusals (`RnaInputError`, no document)

Missing tissue of origin; unsupported assembly; reference, annotation-info or GTF-header build contradicting the declared
assembly; GFF3 instead of GTF; malformed annotation exon lines; no contig shared between `SJ.out.tab` and the annotation;
missing required columns in fusion files; patient column absent from the matrix; any threshold without an explicit value
and `source`. Contig naming (`chr1` vs `1`, `chrM` vs `MT`) is harmonised explicitly on canonical names and recorded as a
limitation in the document.

## How to produce the inputs (not run by GEPER)

1. **STAR two-pass alignment** to the same assembly and annotation you pass to GEPER, e.g. `STAR --runMode genomeGenerate
   --sjdbGTFfile <gtf> ...`, then `STAR --genomeDir <idx> --readFilesIn R1 R2 --twopassMode Basic --outSAMtype BAM
   SortedByCoordinate --quantMode GeneCounts` (plus `--chimSegmentMin` and related chimeric options if Arriba will be run on
   STAR's chimeric output; see the Arriba workflow documentation). Outputs used: `SJ.out.tab`, `Log.final.out`;
   `ReadsPerGene.out.tab` (or featureCounts) to build the counts matrix.
2. **Counts matrix**: gene x sample raw counts for the patient and a reference cohort aligned and counted with the same
   pipeline, same annotation, same tissue.
3. **Arriba**: `arriba -x Aligned.sortedByCoord.out.bam -a <fasta> -g <gtf> -b <blacklist> -o fusions.tsv`; use the blacklist
   that matches the assembly.

## Configuration

`RnaConfig.from_mapping({...})` requires every threshold as `{"value": number, "source": "..."}`.
`RnaConfig.engineering_defaults()` is an explicit choice whose sources say "geper-rna engineering default (placeholder; not
derived from a validation study)", except the cohort minimum (Brechtmann et al. 2018):

| Threshold | Default |
|---|---|
| junction_min_unique_reads | 5 |
| junction_min_usage | 0.10 |
| gene_min_junction_reads | 10 |
| junction_min_annotated_read_fraction | 0.5 |
| focus_window_bp | 250 |
| expression_min_cohort_size | 50 |
| expression_min_cohort_median_cpm | 1.0 |
| expression_min_abs_z | 4.0 |
| expression_min_abs_log2fc | 1.0 |
| star_fusion_min_junction_reads | 5 |
| qc_min_input_reads | 20,000,000 |
| qc_min_uniquely_mapped_pct | 70 |
| qc_max_mismatch_rate_pct | 1.0 |

## Test results (2026-12-08, Python 3.13, this worktree)

| Command | Result |
|---|---|
| `cd geper && python -m pytest -q tests/test_engine_rna_*.py` | 86 passed, 0 skipped (also with `GEPER_BLOCK_NETWORK=1 GEPER_REQUIRE_DEPS=1`) |
| `python -m pytest -q shared/tests` | 201 passed |
| `ruff check` / `ruff format --check` on the new files | clean |
| `cd geper && mypy --strict engines/rna`; `mypy --config-file=mypy-wide.ini geper/engines/rna` | no issues (9 files) |

Test files: `test_engine_rna_parsers.py` (25: every parser incl. malformed lines -> invalid counts, gzip, header-name
parsing, QC parsing/failure/missing), `test_engine_rna_junctions.py` (21: annotated, exon skip on both strands, cryptic
donor/acceptor on both strands, strand inference, PSI math by hand, thresholds, expression scope, focus observations),
`test_engine_rna_expression.py` (10: size factors and robust z by hand, cohort refusal at 49 vs 50, planted under/over
outlier, negative case), `test_engine_rna_document.py` (27: golden document, `validate_document(doc) == []`, missing
sub-analyses, QC failure, cohort refusal, malformed records -> unavailable, chr vs bare contigs, assembly/annotation
mismatches refused, shifted-coordinate concordance failure, tissue required, explicit-threshold config, no ACMG code in any
finding, engine imports nothing from the ACMG pipeline, patient presentation gated, determinism),
`test_engine_rna_evaluation.py` (3).

**Synthetic labelled evaluation (SYNTHETIC simulator; not analytical validation).**

* Junctions: 400 simulated genes (15% unexpressed), planted exon skips and cryptic sites with usage 0.05-0.5, plus three
  noise classes (sub-threshold random junctions; 1-5% physiological skipping; artefact junctions above the read threshold).
  Result: 59 detectable planted events, 17 below threshold by design; 75 calls; TP 59, FP 13, FN 0; precision 0.819,
  recall 1.000. All 13 FP are the planted artefact class: the engine has no artefact model or cohort comparison, so an
  unannotated junction above the read threshold at otherwise unused sites is always reported.
* Expression: 2,000 genes x (patient + 79 cohort), Poisson counts with per-gene log-normal variability, 20 planted outliers
  (10 at 0.08x, 10 at 10x). TP 20, FP 0, FN 0. No batch or other confounders were simulated, so this says nothing about
  real cohorts.

**Benchmark** (same run, single process): GTF with 20,000 genes plus 300,000 junction rows parsed and analysed in 9.3 s;
expression for 20,000 genes x 101 samples in 0.23 s. The test's ceilings (120 s / 60 s) only guard against accidental
quadratic behaviour.

## Limitations

* Not validated (see the status table). Engineering tests on synthetic data only.
* Observations only: no ClinGen SVI RNA-based PVS1/PS3 ruleset is implemented, and nothing in this engine reads or writes an
  ACMG/AMP criterion (tested).
* Tissue-specific expression: genes not expressed in the sampled tissue (commonly blood or fibroblasts) cannot be assessed.
* NMD can remove aberrant transcripts; no NMD-inhibition status is recorded.
* Intron retention and cohort-based splicing outliers (FRASER-style) are not implemented; junction usage is within-sample.
* Expression outliers depend entirely on the reference cohort being processed identically from the same tissue; hidden
  confounders are not modelled.
* Fusions are mainly an oncology finding; no germline interpretation.
* Junction artefacts above the read threshold are reported (see the evaluation); there is no blacklist or panel of normals.

## Upstream tool licences (checked against the upstream repositories on 2026-12-08)

| Tool | Licence | Checked |
|---|---|---|
| STAR (Dobin) | MIT (`LICENSE`, "Copyright (c) 2019 Alexander Dobin") | github.com/alexdobin/STAR at `b1edc120` |
| Arriba (Uhrig) | MIT/Expat for code, executable, documentation and database files; `draw_fusions.R` is GPL-3.0 | github.com/suhrig/arriba at `02bfd7d3` |
| STAR-Fusion (Broad Institute) | BSD 3-clause style (`LICENSE`, "Copyright (c) 2015, STAR-Fusion, Broad Institute") | github.com/STAR-Fusion/STAR-Fusion at `2e701b64` |

GEPER does not bundle or execute any of them; it reads their output files. Reference data used with them (GENCODE, GTEx,
Arriba blacklists) have their own terms, not reviewed here.

## Proposed registry row (`shared/analysis_registry.py`, for the registry owner)

* implementation_state `partially_implemented`; validation_state `technically_tested`; supported_assemblies GRCh37, GRCh38.
* components: `geper/engines/rna/adapter.py` (document adapter), `annotation.py` (GTF), `junctions.py` (SJ.out.tab,
  classification, usage, focus), `expression.py` (robust z vs cohort), `fusions.py` (Arriba / STAR-Fusion), `qc.py`
  (Log.final.out), `config.py` (explicit thresholds).
* tests: the five `geper/tests/test_engine_rna_*.py` files.
* input_requirements: STAR SJ.out.tab + GTF (same assembly/annotation as alignment); STAR Log.final.out (required for QC);
  gene x sample counts TSV with >= 50 reference samples (optional); Arriba fusions.tsv or STAR-Fusion predictions
  (optional); tissue of origin (required).
* missing_features: alignment; intron retention; FRASER/OUTRIDER-style cohort models; artefact blacklist; ClinGen SVI RNA
  ruleset; allele-specific expression; inclusion in the unified report.
* evidence_sources: none beyond the supplied annotation and reference cohort.
