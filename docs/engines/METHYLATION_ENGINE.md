# Methylation engine (`geper/engines/methylation/`)

Analysis type `methylation` (Phase 5b in `docs/GENOMIC_EXPANSION_AUDIT.md`, section 3.E). The engine reads methylation call
files produced outside GEPER, measures methylation over regions that the laboratory defines, compares each region with a
reference range that the laboratory supplies, and emits one `geper-genomic-result/1` document per sample. It builds the
document only through `shared.analysis_registry.build_result`.

## Status (four levels)

| Level | Status |
|---|---|
| Implemented | **Yes**, for the inputs and rules below. Episignatures are not implemented. |
| Technically tested | **Yes**: 107 engineering tests on synthetic data (see "Test results"). These show the code behaves as written. They do not show that results are correct for patients. |
| Analytically validated | **No.** Needed truth material: samples with confirmed imprinting disorders (loss or gain of methylation at imprinting control regions, including mosaic cases), orthogonally tested by MS-MLPA. Also needed: the laboratory's own normal-control cohort to set and verify each reference range, run with the same assay and pipeline. |
| Clinically validated | **No.** |

The registry row for `methylation` in `shared/analysis_registry.py` is not changed by this workstream (it still reads
`missing`). A proposed row is at the end of this document. Until the registry is updated, `presented_section_state`
shows every methylation document as `unavailable` (a test pins this).

## Module layout

| File | Content |
|---|---|
| `model.py` | Types, errors, gzip-aware reading, sha256 identities, primary chromosome lengths for GRCh37/GRCh38 (values copied from `clinical/genome_analysis/reference.py`, NCBI assembly reports) |
| `parsers.py` | Bismark `.cov`, Bismark CpG report, modkit bedMethyl, array beta values plus a probe manifest |
| `regions.py` | Laboratory region set (BED) and reference-range file |
| `qc.py` | QC configuration, conversion rate from Bismark reports, metric evaluation |
| `analysis.py` | Region index, aggregation, coverage-weighted fraction, range comparison, finding rules |
| `engine.py` | `run_methylation_analysis(...)`: files in, validated document out |

The engine is pure stdlib and needs no new dependency. It makes no network calls and has no import-time side effects.

## Inputs and how to produce them

All coordinates must be on the assembly declared for the run (`GRCh37` or `GRCh38`). The declaration is required.

| Format (`calls_format`) | Assay (`assay`) | How it is produced | What the engine reads |
|---|---|---|---|
| `bismark_cov` | `bisulfite_seq`, `em_seq` | `bismark_methylation_extractor --bedGraph` (or `coverage2cytosine`) after Bismark alignment of WGBS, RRBS, targeted bisulfite or EM-seq reads | 6 columns: chrom, start, end (1-based), methylation %, count methylated, count unmethylated. `.gz` is accepted (detected by magic bytes). The file carries no strand, so strands cannot be merged. |
| `bismark_cpg_report` | `bisulfite_seq`, `em_seq` | `coverage2cytosine` (`*.CpG_report.txt`) | 7 columns: chrom, pos (1-based), strand, count methylated, count unmethylated, C-context, trinucleotide. Only `CG` is used; other contexts are counted as skipped. With `merge_strands=True` (default), the reverse-strand C (pos+1) is summed into the forward C. |
| `modkit_bedmethyl` | `long_read_native` | `modkit pileup` on a modBAM (ONT or PacBio 5mC calls), ideally with `--cpg` and `--combine-strands` | The 18-column layout from the modkit documentation ("intro_pileup", read 2026-12-08). If the first record does not match it (column count, integer columns, strand, colour triple, score = Nvalid_cov), the file is refused. Methylated = Nmod for the chosen code (default `m`); unmethylated = Nvalid_cov − Nmod. Rows with other codes, or with a motif other than CG, are skipped. Space-separated columns from older modkit releases are accepted. |
| `array_beta` | `methylation_array` | Beta values exported from the array processing software (for example minfi or SeSAMe) | `probe_id <TAB> beta`, plus a laboratory-supplied probe manifest (`#assembly=` header; probe_id, chrom, 1-based pos). **No Illumina manifest is bundled.** `NA` is a no-call; a beta outside [0, 1] is invalid. |

Laboratory configuration (none is built in):

- **Region set** (BED): `#assembly=` header (required), then chrom, start (0-based), end, region_id, and optionally
  expected_cpgs (the number of CpGs on the reference in the region). The repository ships only a clearly synthetic
  example (`geper/tests/fixtures/engine_methylation/synthetic_regions_grch38.bed`). No imprinting control region
  coordinates are hardcoded.
- **Reference ranges** (TSV): `#assembly=` header (required), optional `#assay=`, `#range_set_id=`, `#version=`, then a
  header row `region_id lower upper source n_controls validated hypo_classification hypo_category hyper_classification
  hyper_category`. Bounds are fractions in [0, 1]. Only a `validated=yes` row may carry a classification.
- **QC configuration** (JSON): `threshold_source`, `min_cpg_depth`, `min_cpgs_per_region`, `min_conversion_rate`,
  `min_mean_cpg_depth`, `min_target_cpg_fraction_covered`. Unknown keys are refused, so a typo cannot silently turn off a
  threshold.
- **Conversion rate** (bisulfite, EM-seq, array): either a Bismark alignment report (`*_report.txt`) or splitting report
  (`*_splitting_report.txt`), from which `C methylated in CHH context: x%` is read and conversion ≈ 1 − x/100, or an
  explicit value with its source (for example from an unmethylated lambda spike-in, or array control probes).
- **Optional reference index** (`.fai`): primary chromosome lengths are checked against the declared assembly.

## Outputs

One `geper-genomic-result/1` document (`analysis_type: methylation`):

- `engine`: `geper-methylation` 0.1.0, ruleset `geper-methylation-region-range/1`, assay.
- `inputs`: every file with role, sha256 of the raw bytes and size. The call file also carries its parse statistics
  (valid, invalid, skipped by reason, the first 20 invalid lines).
- `qc.metrics`: `conversion_rate` (conversion assays), `mean_target_cpg_depth` and `target_cpg_fraction_covered`
  (sequencing), `target_cpg_fraction_covered` as probes with beta / manifest probes in targets (arrays).
- `analysed_scope`: one entry per analysed region (fraction, covered CpGs, comparison). `unanalysed_scope`: regions with
  too few covered CpGs, or all regions when analysis parameters are not configured, each with a reason.
- `findings`: per region, see rules. `raw_record` holds the exact fraction (`numerator/denominator`), read counts,
  and the range used.
- `provenance`: region set, range file and QC configuration, each with sha256 and version.
- `limitations`: fixed engine text plus run-specific text.

## Rules

1. A sequencing CpG is covered when depth ≥ `min_cpg_depth`. An array probe is covered when it has a beta value.
2. A region is analysed only with ≥ `min_cpgs_per_region` covered CpGs. Otherwise it goes to `unanalysed_scope` with
   the reason `insufficient_coverage:<n>_cpgs_at_depth>=<d><<min>`.
3. Region fraction: sequencing = Σ methylated / Σ depth over covered CpGs (coverage-weighted). Arrays = mean beta. The
   fraction is exact (`fractions.Fraction`). The range bounds are parsed as decimals, so boundary comparisons are exact.
4. The comparison is inclusive: lower ≤ fraction ≤ upper is within range.
5. Outside range → finding `detected`, "abnormal methylation (hypomethylation | hypermethylation) outside laboratory
   reference range", category `uncertain`. If the range row is `validated=yes`, the classification and category are
   copied from that row, and the range file (sha256, version) is the finding's evidence.
6. Within a validated range → no finding (the region can support `negative`). Within an unvalidated range → an
   `uncertain` / `unclassified` observation: an unvalidated range cannot support a normal result.
7. No range for the region → an `uncertain` / `unclassified` observation. It is never benign or negative.
8. Malformed input lines are counted in `record_counts.invalid`. Any invalid record makes the document `unavailable`.
9. A missing QC value or threshold → `not_assessed` → `unavailable`. QC failure → `unavailable`.
10. Refused outright (`MethylationInputError`): assembly not declared or not GRCh37/GRCh38; no reference {name, version};
    reference, region set, range file or array manifest declaring a different assembly; a call, region or probe
    position beyond the declared assembly's chromosome length (for example GRCh37 chr21 data declared as GRCh38); a `.fai`
    whose primary chromosome lengths contradict the assembly; a format that does not match the declared one or the assay;
    malformed configuration files; ranges for regions not in the region set.

The section state is derived by `shared.genomic_result`, never set by the engine.

## Test results (2026-12-08, Python 3.13.18, 4 CPUs)

`cd geper && python -m pytest -q tests/test_engine_methylation_*.py` → **107 passed, 0 skipped** (about 8 s).

| File | Tests | Covers |
|---|---|---|
| `test_engine_methylation_parsers.py` | 19 | each parser; gz equals plain; gzip found by magic bytes; malformed lines counted invalid; strand merging; modkit layout refusal (ENCODE 11-column bedMethyl, Bismark file); space-separated modkit; array no-calls, duplicates, out-of-range beta |
| `test_engine_methylation_analysis.py` | 47 | coverage-weighted vs mean-of-fractions; min depth and min CpGs; exact boundaries (0.40 and 0.60 inclusive, 0.3999 / 0.6001 outside, 2/5 reads == 0.4); overlapping regions; finding rules; region, range and QC config refusals; conversion from CHH; Bismark report parsing |
| `test_engine_methylation_golden.py` | 14 | golden documents (unvalidated and validated ranges); hand-checked normal, hypo, hyper, low-coverage and no-range regions; `negative` only with every region in a validated range; every format → `validate_document(doc) == []`; registry gate still refuses the layer |
| `test_engine_methylation_qc_reference.py` | 24 | low conversion (97%) → `unavailable`; missing conversion, missing config, partial config, missing expected CpGs → `not_assessed` → `unavailable`; malformed lines → `unavailable`; assembly and reference declaration required; GRCh37 region file refused for a GRCh38 run (and the reverse for ranges); position beyond chromosome length; `.fai` length mismatch |
| `test_engine_methylation_evaluation.py` | 2 | synthetic sensitivity/specificity (below) and its determinism |
| `test_engine_methylation_performance.py` | 1 | 2,000,000 CpGs |

**Synthetic evaluation.** All of it is simulated. 200 regions per class per depth. 10 CpGs per region, with a per-CpG true
level of class truth ± uniform(0.05). Reads per CpG are drawn as Binomial(depth, level). The range is [0.40, 0.60],
`min_cpg_depth` 1 and `min_cpgs_per_region` 5. The full engine runs on generated files. Seeded and deterministic.

| Depth per CpG | Specificity (normal 0.50) | Sensitivity, complete loss or gain (0.05 / 0.95) | Sensitivity, mosaic (0.30 / 0.70) |
|---|---|---|---|
| 5 | 0.865 | 1.000 | 0.927 |
| 10 | 0.945 | 1.000 | 0.970 |
| 20 | 1.000 | 1.000 | 0.992 |
| 30 | 0.995 | 1.000 | 0.998 |

This measures only read-sampling noise against a fixed range. It is not an analytical validation. Real data adds
PCR, mapping and CpG-density bias, tissue and age effects, milder mosaicism, and the uncertainty of a range estimated
from a finite control set.

**Performance.** A synthetic gzip Bismark coverage file with 2,000,000 CpGs and 2,000 regions takes 4.2–4.9 s
end to end (about 400,000–480,000 CpG/s) on this machine. Parsing is streamed, and only CpGs inside target regions are
kept in memory. A 28-million-CpG whole-genome file would take roughly 60–70 s by linear extrapolation. That figure was
not measured. The CI bound (240 s) only guards against noise.

Other checks: `cd .. && python -m pytest -q shared/tests` → 201 passed. `ruff check` and `ruff format --check` on the
engine, tests and fixtures are clean. `mypy --strict geper/engines/methylation` is clean (7 files). Tests are also clean
with `--strict --ignore-missing-imports`.

## Limitations

- **No episignatures.** No open, validated episignature classifier exists. Validated classifiers such as EpiSign are
  proprietary. None is built here, and a normal regional result says nothing about episignatures.
- **Reference ranges must come from laboratory controls** run with the same assay, tissue and pipeline. The engine
  contains no range. A result is only as reliable as the range and its `n_controls`.
- **Tissue specificity.** Blood methylation may not reflect the affected tissue.
- **Mosaic epimutations** can give fractions just outside, or inside, a range and can be missed. See the mosaic column
  above. That data is synthetic.
- **MS-MLPA** is the established clinical comparator for imprinting disorders. This engine has not been compared with
  it.
- Methylation alone does not distinguish an epimutation from a deletion, a duplication or uniparental disomy.
- Bisulfite and EM-seq read 5hmC as methylated.
- `bismark_cov` has no strand, so per-strand positions are counted separately. modkit input is assumed CpG-restricted
  when the mod-code column carries no motif. Array input has no depth and no detection p-values.
- Conversion from CHH methylation is an approximation. A spike-in measures it directly.
- `target_cpg_fraction_covered` needs `expected_cpgs` for every region (sequencing). GEPER does not read the reference
  FASTA to count CpGs.

## Upstream tools and licences

GEPER does not bundle, install or run any of these tools. It reads their output files. Licences were looked up on
2026-12-08 from the project pages only. The licence texts themselves were not reviewed, and nothing below has passed
`geper/LICENSE_AUDIT.md`.

| Tool | Licence as stated by the project | Note |
|---|---|---|
| Bismark (github.com/FelixKrueger/Bismark) | GitHub sidebar: "GPL-3.0 license" | Not verified from the licence file. |
| modkit (github.com/nanoporetech/modkit) | README: "Oxford Nanopore Technologies, Ltd. Public License, v. 1.0" | The terms were not read. They must be reviewed before a laboratory deploys modkit. |
| Illumina array manifests | not established | Not bundled. The laboratory supplies its own probe-coordinate manifest. |
| EM-seq | laboratory kit, not software | No software licence applies to GEPER. |

## Proposed registry row (not applied; `shared/` is outside this workstream)

- implementation_state `partially_implemented` (no episignatures); validation_state `technically_tested`.
- supported_assemblies `GRCh37`, `GRCh38`.
- components: `geper/engines/methylation/{model,parsers,regions,qc,analysis,engine}.py`.
- tests: the six `geper/tests/test_engine_methylation_*.py` files.
