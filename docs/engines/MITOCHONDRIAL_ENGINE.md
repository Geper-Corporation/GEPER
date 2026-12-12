# Mitochondrial engine (`geper/engines/mitochondrial/`)

Detects mtDNA heteroplasmy from per-position allele counts on GRCh38 chrM (rCRS) and emits one `geper-genomic-result/1`
document (`analysis_type: mitochondrial`). It closes gap 1 of `docs/GENOMIC_EXPANSION_AUDIT.md` section 3.B in part: the
in-house FreeBayes path runs with `--min-alternate-fraction 0.2` (`kim_pipeline/config/default.yaml`), so it never calls
chrM variants below 20 %. This engine reads read counts directly and applies an explicit, configured rule.

It is not wired into kim_pipeline, the orchestrator, any report or any route. Nothing that existed before imports it.

## Status

| Level | State |
|---|---|
| Implemented | **Yes** (synthetic and repository data only). Parsing, calling, QC, scope, population evidence, shared-format adapter. |
| Technically tested | **Yes**: `geper/tests/test_engine_mitochondrial_*.py` (pileup tokens, caller, Wilson CI, strand check, thresholds, LoD grid, sampled sensitivity, false positives, fixtures, QC failure, reference refusal, end-to-end, benchmark). |
| Analytically validated | **NO.** Needs truth material with known heteroplasmy: dilution / mixture series of characterised cell lines or samples (for example HG002/HG003-style mixtures at 1-50 %), commercial or NIST-style mtDNA reference materials, and orthogonal confirmation (ddPCR or deep amplicon sequencing) of the measured fractions; across the sequencing assays and depths it would be used on. |
| Clinically validated | **NO.** Needs a clinical study of interpretation (for example the McCormick et al. 2020 pilot variants and expert-curated mtDNA cases), with tissue and NUMT effects characterised. |

The registry row for `mitochondrial` is not changed by this engine (shared/ is owned elsewhere); a proposed update is in the
hand-off report.

## Input

1. **A single-sample `samtools mpileup` of chrM** (6 columns). Recommended command:

   ```bash
   samtools mpileup -r chrM -a -B -Q <minBQ> -q <minMQ> -d 0 -f GRCh38.fa sample.bam > sample.chrM.pileup
   ```

   `-a` writes zero-depth positions (positions missing from the file are treated as depth 0 anyway); `-B` disables BAQ
   (which suppresses true low-level variants near indels); `-d 0` removes the default depth cap (8,000), which would
   otherwise truncate deep mtDNA coverage; `-Q`/`-q` are the base- and mapping-quality filters, chosen by the laboratory
   (the engine does not re-filter; record the command in `producer`). Do not use `-s`, `-O` or `--output-extra`.

   Tokens handled: `.` `,` `ACGTN` `acgtn` `^`+mapq char `$` `+N<seq>` `-N<seq>` `*` `#` `>` `<`. Every other symbol,
   a quality column whose length differs from the base symbols, a non-chrM contig, a position outside 1-16,569, or
   positions out of order is an error (nothing is skipped).
2. **Or a counts TSV**: header `pos ref A_fwd A_rev C_fwd C_rev G_fwd G_rev T_fwd T_rev [DEL_fwd DEL_rev]`. No indels.
3. **Reference**: `reference_from_fasta(path)` (records the FASTA sha256 and checks every pileup reference base against it)
   or `grch38_chrm()`. Only GRCh38 chrM / rCRS NC_012920.1, 16,569 bp, contig `chrM`/`MT`/`NC_012920.1`. Any other assembly
   or length (for example the 16,571 bp hg19 chrM) is refused with `ReferenceError_`.
4. **Caller configuration** (`CallerConfig`, no defaults): `min_depth`, `min_alt_reads`, `min_heteroplasmy`,
   `min_strand_alt_reads`, `source`.
5. **QC configuration** (`QcConfig`, optional): `min_mean_depth`, `min_fraction_at_min_depth`, `source`. Without it QC is
   `not_assessed` and the section is `unavailable`.
6. **gnomAD-mt snapshot** (optional): an `MtPopulationProvider` (for example `MtPopulationProvider.from_environment()` with
   `GEPER_MTDNA_GNOMAD_SNAPSHOT`). Without it population evidence is recorded `not_consulted`.

## Rules

* Depth at a position = A/C/G/T observations + deleted-base placeholders (`*`, `#`), both strands; `N` and reference skips
  are excluded.
* A position with depth >= `min_depth` is **analysed**; the rest are `unanalysed_scope` regions with reason
  "depth below threshold". Nothing is concluded about them; they can never make the section negative.
* An allele (SNV, or an insertion/deletion anchored at the position) is **called** when alt reads >= `min_alt_reads` and
  allele fraction >= `min_heteroplasmy`. The finding carries the fraction, the Wilson 95 % interval, per-strand counts, the
  position's detection limit and the heteroplasmy context from `pipeline.mtdna.population.heteroplasmy_context`
  (homoplasmic >= 0.95, heteroplasmic 0.10-0.95, low-level < 0.10, with the < 20 % caution). Thresholds are not restated.
* `call_status` is `detected` only when each strand has >= `min_strand_alt_reads` alt reads and no flag applies; otherwise
  `uncertain` with the reason. Flags: the rCRS `N` placeholder at 3107; a gnomAD-mt `artifact_prone_site` / `indel_stack`
  FILTER on the called allele (taken from the snapshot, `population.UNRELIABLE_FILTERS`; no hand-made list).
* **Detection limit** at depth d = max(`min_heteroplasmy`, max(`min_alt_reads`, 2 x `min_strand_alt_reads`) / d): the
  lowest fraction the rule can call there. It is reported per finding and, as the worst value, per analysed region.
* **Interpretation**: PM2_Supporting / BA1 / BS1 come from the existing `ACMGRuleEngine._mtdna_population_criteria`
  (McCormick et al. 2020) applied to `MtPopulationProvider.lookup`. Category `benign` only when BA1 is triggered;
  `uncertain` when population evidence was consulted but BA1 was not met; `unclassified` when it was not available or the
  site is filtered. Never `positive`: population evidence alone cannot support pathogenicity (owner decision 1,
  `docs/MTDNA_EVIDENCE.md`). ACMG is not re-implemented.
* **QC**: `mean_chrM_depth` (mean over all 16,569 positions) and `fraction_chrM_at_min_depth`, each with its configured
  threshold and source. The section state is derived by `shared/genomic_result.py`, never by the engine.

## Output

`engines.mitochondrial.run(...)` returns a document built by `shared.analysis_registry.build_result`, validated by
`validate_document`. Inputs record the sha256 and size of the exact pileup/counts file. Provenance records the input hash, the
caller thresholds and their source, the gnomAD-mt snapshot (release and body sha256) or `not_consulted`, and the sources
that were not consulted (gene annotation, PhyloTree, MITOMAP/HelixMTdb). Each finding's `raw_record` is the full
per-position count record.

## Measured on synthetic data (not validation)

Configuration used by the tests (engineering only, not a recommended clinical setting): `min_depth` 100, `min_alt_reads` 10,
`min_heteroplasmy` 0.03, `min_strand_alt_reads` 3.

Rule detection limit: 100x -> 10 %; 200x -> 5 %; >= 334x -> 3 %; < 100x -> not analysed.

Noise-free expected counts (`test_lod_grid_detects_exactly_when_rule_says`): every cell of AF {1, 2, 5, 10, 20, 50, 100 %}
x depth {50, 100, 500, 1000, 2000, 5000} is called exactly when the rule says it should.

Sampled sensitivity (`test_sampled_sensitivity_table`; alt reads ~ Binomial(depth, AF), strands ~ Binomial(alt, 0.5),
200 replicates per cell, seed 20261208). Fraction of replicates called:

| AF \ depth | 50 | 100 | 500 | 1000 | 2000 | 5000 |
|---|---|---|---|---|---|---|
| 1 % | 0 | 0 | 0 | 0 | 0 | 0 |
| 2 % | 0 | 0 | 0.045 | 0.030 | 0.005 | 0 |
| 5 % | 0 | 0.015 | 0.990 | 1 | 1 | 1 |
| 10 % | 0 | 0.560 | 1 | 1 | 1 | 1 |
| 20 % | 0 | 1 | 1 | 1 | 1 | 1 |
| 50 % | 0 | 1 | 1 | 1 | 1 | 1 |
| 100 % | 0 | 1 | 1 | 1 | 1 | 1 |

Near the threshold the measured fraction is noisy: a true 2 % variant is occasionally measured at >= 3 % and called, and
a true 10 % variant at 100x was missed in 44 % of replicates. The model has no NUMTs, alignment error or strand-specific
artefacts, so real sensitivity and specificity will be lower; these numbers are an upper bound for the rule.

False positives: a whole-chrM pileup at 1000x with 0.5 % uniform sequencing error produces no call; 1.5 % total error at
1000x and 5000x over 2,000 sampled sites per depth produces none.

Benchmark (`test_performance_full_chrm_at_5000x`, this environment, Python 3.13): a 166 MB pileup of all 16,569 positions
at 5,000x is hashed, parsed, called and turned into a validated document in about 1 s (0.8-1.0 s measured).

## Limitations

* **Not validated** (above). Thresholds in the tests are engineering values; a laboratory must set and justify its own.
* **NUMTs**: nuclear mitochondrial segments aligned to chrM can mimic low-level heteroplasmy; not detected or removed.
* **Tissue**: heteroplasmy is that of the tissue sequenced (blood can under-represent, for example, m.3243A>G).
* **No haplogroup** (no PhyloTree data); `hap_defining_variant` stays context.
* **No large-deletion or rearrangement detection**; no copy-number of mtDNA.
* **Indels** are anchored where the pileup reports them, without left-normalisation; homopolymer tracts (m.302-316,
  m.16182-16194) are artefact-prone. The control-region circular junction (m.16569/m.1) is not realigned.
* **Gene/region annotation is not reported**: the repository holds no authoritative offline rCRS gene table (the
  kim_pipeline MT GFF3 is fetched from NCBI at run time).
* **MITOMAP and HelixMTdb** are blocked (`docs/MTDNA_EVIDENCE.md`); no mtDNA in-silico predictors.
* Not connected to kim_pipeline: the pileup must be produced separately, and its FreeBayes chrM calls must not be merged
  with this engine's calls when it is wired in.

## Tests

```bash
cd geper && python -m pytest -q tests/test_engine_mitochondrial_*.py tests/test_mtdna_*.py
cd .. && python -m pytest -q shared/tests
```
