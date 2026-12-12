# Additional genomic capabilities: evaluation and what was implemented

Date: 2026-12-08. Scope: section 3 of the genomic-expansion directive. Code: `geper/engines/genome_wide/`
(`roh.py`, `aneuploidy.py`, `mosaicism.py`, `common.py`). Tests: `geper/tests/test_engine_genome_wide_*.py` (75 tests).
**Nothing here is validated.** Every number below comes from synthetic data, and every result is an observation for a
qualified reviewer, not a test result.

## How the implemented analyses fit the shared format

`shared/genomic_result.py` has no analysis type for ROH, an aneuploidy screen or mosaicism flags, and none was invented
in `shared/`.

Each analysis returns a plain typed result with two methods:
- `to_findings()` gives findings in the shared finding shape. They are always **observations**: `call_status: uncertain`,
  and category `unclassified` (ROH, UPD pattern, mosaicism) or `uncertain` (aneuploidy). A finding is never `positive` or
  `benign`, and the confirmatory test is named.
- `to_section()` gives a self-describing section with `registry_status: "no_registry_layer"`.

`geper.engines.small_variant.attach_supplementary_sections` can attach those sections to a small-variant document. They
are kept out of its findings and section state. Tests check that the findings are valid in the shared finding shape, and
that attaching sections leaves the small-variant document's state and findings unchanged.

**Owner decision needed:** whether any of these becomes a registry layer. My recommendation is in section 9.

## 1. Pharmacogenomics: not implemented, by owner ruling

- **Evidence.** `kim_pipeline/pipeline/pgx/` was **deleted on 2026-09-10 (merge `51320e1`) by the human owner's ruling to
  remove pharmacogenomics from the clinical report and delete the computation**. It is recorded in
  `docs/BIJ_AI_CAPABILITY_AUDIT.md` (lines 128-130, 267-268, 695-696, 944), `README_INTEGRATION.md` (lines 152-155) and
  `VALIDATION_READINESS_RUBRIC.md` (v1.13.0 corrections, lines 507-532 and 1099-1107). The merge commit itself is not in
  this clone's history. The three documents are the record.
- **Feasibility.** Technically feasible: star-allele calling for CPIC genes, from WGS or array data.
- **Clinical value.** High where prescribing guidelines exist.
- **What re-adding it requires.** **The owner would have to reverse the 2026-09-10 decision.** It would also need a
  separate validation (GeT-RM reference materials) and a new registry layer.
- **What was implemented here.** Nothing, deliberately.

## 2. Mosaicism

- **Feasibility.** Partial. `geper_results.json` already carries per-call VAF with AD-derived depth. A flag for a VAF
  outside a germline-heterozygous window is cheap and honest. True detection of low-level mosaicism is a caller problem:
  FreeBayes in kim_pipeline runs with `--min-alternate-fraction` = **0.2**, read at run time from
  `kim_pipeline/config/default.yaml` (`variant_calling.min_alternate_fraction`). **Mosaic variants below a VAF of 0.2 are
  never called, so they cannot be detected or flagged.** Every result states this floor, read from the file and not
  hardcoded, and a test pins it to the YAML. Lowering the floor raises false positives and needs a caller and filter
  decision (kim_pipeline owner).
- **Clinical value.** Moderate to high (de novo mosaic disorders, parental mosaicism for recurrence risk), but only with
  orthogonal confirmation.
- **Validation resources needed.**
  - A dilution series (for example GIAB HG002 into HG001 at 1-50%) to establish the limit of detection.
  - Orthogonal confirmation by deep amplicon sequencing or ddPCR.
  - Depth-stratified VAF distributions of germline heterozygous calls from the laboratory's own runs, to set the window.
- **Implemented (`mosaicism.py`).**
  - `screen_results(geper_results, config=MosaicismConfig(...))` flags nuclear calls whose measured VAF, at depth of at
    least `min_depth`, is outside `[het_vaf_min, het_vaf_max]` and below `hom_vaf_min`. Each flag reads "possible
    mosaicism or artefact" (unclassified).
  - The config has **no defaults**: the window and the depth must be configured with a named source.
  - Mitochondrial calls are excluded (heteroplasmy belongs to the mitochondrial layer).
  - FORMAT/AF-only fractions without a depth are counted as not assessable.
  - Flags reuse the small-variant `finding_id`s, so they link to the findings.
  - Limitation: `geper_results.json` has no GT field, so "heterozygous" means "VAF below the homozygous minimum", and
    every flag says so.

## 3. Uniparental disomy (UPD) and runs of homozygosity (ROH)

- **Feasibility.**
  - ROH: feasible from WGS or SNP-array genotypes. **Exome data is sparse and clustered in exons. The method needs
    WGS-level or array-level density, so exome and panel inputs are refused.**
  - UPD: only **isodisomy** is visible, as extensive ROH on one chromosome. **Heterodisomy keeps heterozygosity and is
    not detectable without trio data.**
  - X and Y are not analysed: the platform never infers sex.
- **Clinical value.** Moderate. UPD of imprinted chromosomes (6, 7, 11, 14, 15, 20) causes recognisable syndromes. ROH
  can reveal parental relatedness and points to candidate regions for recessive disease. Results always need
  confirmation (trio genotyping or microarray; methylation testing for imprinting disorders).
- **Validation resources needed.** Samples with trio-confirmed or microarray-confirmed UPD, consanguineous samples with
  array ROH calls for comparison, and a laboratory-defined total-ROH reporting policy.
- **Implemented (`roh.py`).** `detect_roh` / `detect_roh_vcf` use a sliding window in the style of PLINK 1.9
  `--homozyg`.
  - Defaults are PLINK's published parameters: window 50 SNVs with at most 1 het and 5 missing; threshold 0.05; at least
    100 SNVs and 1000 kb; at most 50 kb per SNV; gaps up to 1000 kb.
  - Biallelic SNVs only; the FILTER values accepted are configurable.
  - Output: segments, total autosomal ROH and per-chromosome fractions.
  - QC: a minimum autosomal SNV count and a maximum missingness. These defaults are labelled engineering defaults, not
    clinically approved. When QC fails, nothing is observed.
  - The UPD **pattern** flag needs exactly one autosome with ROH covering at least 50% of its length, while the other
    autosomes together have at most 2% ROH. It reads "pattern compatible with uniparental isodisomy -- confirm with
    trio/microarray" (unclassified). Extensive ROH on several chromosomes is reported as a different pattern and is never a
    UPD flag.
  - Refusals: wrong assay, unsupported assembly, header contig lengths that contradict the declared assembly, a position
    beyond the chromosome end, unsorted input, mixed `chr` naming.

**Synthetic evaluation.** Data: variant-only genotypes at about 30 kb spacing (about 96,000 SNVs per genome), 60% of
calls heterozygous outside runs, 0.2% genotype error inside runs, 0.5% missing. Source:
`test_engine_genome_wide_roh.py::evaluate`.

| Measure | 12 genomes (CI test) | 40 genomes (seed 900) |
|---|---:|---:|
| Recall, planted runs 5-30 Mb (bp) | 0.996 | 0.995 |
| Recall, planted runs 2-5 Mb (bp) | none planted | 0.735 (at this density, 100 SNVs is about 3 Mb) |
| False-positive bp / called bp | 0.0011 | 0.0018 |
| Segments called in outbred genomes | 0 in 5 genomes | — |
| Whole-chromosome isodisomy (chr15) | flagged | — |
| Two whole chromosomes, or one plus high background | not flagged as UPD (multi-chromosome pattern) | — |

Runtime: 2.88 million SNVs in 3.6 s (one process).

## 4. Aneuploidy and chromosomal abnormalities

- **Feasibility.** Whole-chromosome dosage from WGS read depth is well established. `samtools idxstats` is already
  available, since samtools is in the Dockerfile. **Exome and panel data are refused**, because read counts there reflect
  capture design.
  - Sex chromosomes are **not assessed**: the platform never infers sex. They are always reported as unanalysed with that
    reason.
  - Not detectable: segmental changes (a CNV caller's job; see the `copy_number_variant` layer), balanced rearrangements,
    triploidy, and low-level mosaic aneuploidy.
- **Clinical value.** Moderate. A WGS sample with an unexpected trisomy or monosomy matters, but the result must be
  confirmed by karyotype or chromosomal microarray, and there is no prenatal use.
- **Validation resources needed.** Karyotyped or array-characterised samples (for example Coriell trisomy cell lines),
  euploid controls sequenced with the same protocol to build the baseline, and a mosaicism dilution series.
- **Implemented (`aneuploidy.py`).**
  - `screen(idxstats_text, assembly=, assay_type="wgs", config=AneuploidyConfig(...), baseline=None)`.
  - Method: density = mapped reads / chromosome length; ratio = density / autosomal median; then, optionally, divided by a
    baseline built with `build_baseline` from at least 3 euploid controls. A deviation larger than the configured
    threshold is flagged "possible whole-chromosome copy-number change -- confirm by karyotype/microarray" (uncertain).
  - The config has **no defaults**: deviation threshold, minimum reads and maximum number of deviating chromosomes, each
    with a named source.
  - More deviating chromosomes than allowed means QC fails ("likely technical") and nothing is flagged.
  - Refusals: wrong assay, unsupported assembly, chromosome lengths that contradict the declared assembly, a missing
    autosome, mixed naming, a baseline built for another assembly.
  - Without a baseline, a limitation states that mappability and GC differences remain. A test shows a synthetic
    hard-to-map chromosome is a false positive without a baseline and is corrected with one.

**Synthetic evaluation.** Data: `test_engine_genome_wide_aneuploidy.py::evaluate`. 600 million reads, a synthetic
per-chromosome mappability profile, 1% Gaussian count noise, a baseline from 10 synthetic controls, and a TEST-ONLY
threshold of 0.25.

| Measure | Result |
|---|---:|
| Euploid samples with any flag (false-positive rate), n = 200 | 0 / 200 |
| Full trisomy detected, each of 22 autosomes | 22 / 22 |
| 70% mosaic trisomy (ratio about 1.35) | 22 / 22 |
| 50% mosaic trisomy (ratio about 1.25, on the threshold) | 5 / 22 (0.23); with 2% noise 0.27 |
| 20% mosaic trisomy (ratio about 1.10) | 0 / 22: a known false negative, stated in the limitations |

Real data has GC bias, duplicates and mapping-quality effects that this simulation does not model. These rates are not
performance claims.

## 5. Somatic versus germline

**Out of scope.** GEPER is a germline interpretation platform:
- the caller runs diploid with a 0.2 alternate-fraction floor;
- ACMG/AMP criteria are germline criteria;
- tumour-normal calling, somatic classification (AMP/ASCO/CAP tiers) and tumour purity are absent, and should not be
  approximated.

The mosaicism flag is a germline-mosaicism **observation**, not somatic analysis. Adding somatic analysis would be a
separate product with its own caller, interpretation framework, registry layer and validation.

## 6. Long-read support

Which engines accept long-read outputs today:

| Component | Long reads? |
|---|---|
| kim_pipeline alignment | minimap2 with a configurable preset (`alignment.preset`, default `sr`). `map-ont` / `map-hifi` can be passed (`minimap2_runner.py`), but nothing in the pipeline is tuned or tested for long reads. |
| kim_pipeline calling | FreeBayes, short-read assumptions; not suitable for ONT error profiles. Long reads need a dedicated caller (for example DeepVariant or Clair3; licences to verify). |
| geper small-variant engine (`geper_results.json`) and this adapter | Read-technology agnostic: any VCF 4.x. The ACMG logic does not depend on the read technology. |
| CNV/SV ingestion (`clinical/genome_analysis/structural_vcf.py`) | Accepts an external caller's VCF, for example Sniffles2 or pbsv, as long as the caller is approved (`caller_approvals`). |
| `genome_wide.roh` | Technology agnostic (genotypes). |
| `genome_wide.aneuploidy` | Read counts from any WGS BAM. Long-read depth is lower, so the minimum read count must be configured for it. |
| Concordance tool | Technology agnostic. |

Feasibility: high for ingestion, low for in-house calling until a long-read caller is chosen. Validation needs GIAB HG002
long-read benchmarks (including the T2T-based Q100 small-variant and SV benchmarks).

## 7. Genome-wide and difficult regions

- **Feasibility.** Stratified benchmarking is straightforward once a run exists. The concordance tool accepts any BED, so
  per-stratum results come from running it once per GIAB genome-stratification BED (for example low-complexity, segmental
  duplications, low mappability, high/low GC, the MHC; GRCh37 and GRCh38 versions exist). For a validation study, use
  hap.py or vcfeval with `--stratification`. The tool is not haplotype-aware (`SMALL_VARIANT_ENGINE.md` section 2).
- **Clinical value.** High for honest reporting. The negative-result limitations already say that regions without
  coverage are not distinguished from regions without variants. Per-stratum recall is what quantifies that.
- **Validation resources needed.** The GIAB v3.x stratification BEDs for the chosen assembly, GIAB truth sets, and the
  laboratory's own runs. Medically relevant genes in difficult regions (for example the GIAB CMRG benchmark) need their own
  reporting.
- **Implemented.** Only the BED-restricted comparison and naming checks in `scripts/validation/vcf_concordance.py`. No
  stratification BED is committed (no genomic datasets in Git).

## 8. Summary

| Capability | Feasible | Clinical value | Implemented here | Validated |
|---|---|---|---|---|
| Pharmacogenomics | yes | high | **no: removed by owner ruling 2026-09-10** | no |
| Mosaicism | partial (caller floor 0.2) | moderate to high | flag from existing VAFs | no |
| UPD (isodisomy) / ROH | WGS and array only; heterodisomy impossible | moderate | ROH + UPD pattern flag | no |
| Aneuploidy | WGS only; sex chromosomes not assessed | moderate | read-depth screen | no |
| Somatic | out of scope | — | no | — |
| Long reads | ingestion yes; calling no | moderate | n/a (engines are VCF-agnostic) | no |
| Difficult regions | yes | high (for validation) | BED-restricted concordance | no |

## 9. Registry-layer recommendation (owner decision)

- **Mosaicism: no separate layer.** It is a property of small-variant calls. It belongs in the `small_variant` row (as a
  feature and a limitation, with the caller floor) and, once validated, as evidence on small-variant findings. A separate
  layer would split one call into two reports.
- **ROH / UPD: a layer only if the laboratory will report it.** If it will, ROH and UPD pattern flags should become a
  `homozygosity_upd` layer, because the result is genome-wide, has its own QC (density, missingness) and its own
  confirmatory pathway. This needs a new value in `shared.genomic_result.ANALYSIS_TYPES`, a registry row and a validation
  plan. Until then, the supplementary section is enough.
- **Aneuploidy: fold into `copy_number_variant`**, not a new layer. Whole-chromosome dosage is the largest CNV, and that
  layer already has the karyotype `not_assessed` rule, storage and the chromosome map. The screen would become one more
  component of that row once an owner of that layer agrees.
