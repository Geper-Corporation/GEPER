# Sample QC engine (`geper/engines/sample_qc/`)

A **sample-level QC gate**: from one sample's VCF (plus, optionally, `samtools idxstats`, a fingerprint panel and an expected
fingerprint, a PED file and other samples' VCFs) it computes sample-identity and sample-quality metrics and emits one
`geper-sample-qc/1` document with a verdict `pass` / `fail` / `not_assessed`.

Before this engine the pipeline had no sex check, contamination estimate, identity fingerprint, relatedness check, Ti/Tv or
het/hom-alt ratio anywhere. kim_pipeline runs FASTQ statistics, `samtools flagstat`, `samtools coverage/depth` and
`bcftools stats` counts only.

**It is a QC gate, not an analysis layer.** The document holds metrics, never findings, never a section state and never a
`call_status`. A `pass` means only that the configured checks found no problem. It is never a negative test result.
`validate_sample_qc` refuses a document that carries `findings` or `section_state`.

**Wiring.** `geper/engines/workflow.py` runs it when the analysis manifest's `sample_qc` block carries engine inputs
(`config`, optional `vcf` defaulting to the small-variant VCF, `idxstats`, `declared_sex`, `fingerprint_panel`,
`expected_fingerprint`, `ped`, `related_vcfs`). The document is written to the bundle as `sample_qc.json`, and its verdict
gates the unified report: on FAIL every performed layer is presented as unavailable. A configured gate that cannot run
(missing config or VCF, refused input) is a FAIL, never a pass. The bridge fills `vcf` from GEPER's VCF and `idxstats` from
Kim's verified extension artefact when the laboratory configuration has `sample_qc.config`; per-case inputs (declared sex,
expected fingerprint, PED) are not yet carried by the bridge, so those metrics are not assessed there. No registry row:
the gate is not an analysis layer.

## Status

| Level | State |
|---|---|
| Implemented | **Yes.** All eight metrics, configuration, document, validation and fingerprint export. Pure stdlib (no pysam, no numpy), streaming over plain or gzip/bgzip VCF. |
| Technically tested | **Yes**, on SYNTHETIC data only: `geper/tests/test_engine_sample_qc_*.py` (172 tests). |
| Analytically validated | **NO.** See "What validation needs" below. |
| Clinically validated | **NO.** |

## Public API

```python
from engines.sample_qc import run_sample_qc, validate_sample_qc, make_fingerprint, SampleQcConfig, SampleQcRefusal

run_sample_qc(
    *,
    sample_id: str,
    run_id: str,
    assembly: str,                       # "GRCh37" | "GRCh38"
    reference: str,                      # reference label or path, recorded as given
    vcf_path: str,                       # .vcf, .vcf.gz or .vcf.bgz; single- or multi-sample
    idxstats_path: str | None = None,    # samtools idxstats output
    config: SampleQcConfig | Mapping[str, Any],
    declared_sex: str | None = None,     # "female"/"XX", "male"/"XY", "unknown"/"not_recorded"/"" (others refused)
    fingerprint_panel_path: str | None = None,
    expected_fingerprint_path: str | None = None,
    ped_path: str | None = None,
    related_vcf_paths: Sequence[str] = (),
) -> dict                                # a geper-sample-qc/1 document

validate_sample_qc(doc) -> list[str]     # [] when valid
make_fingerprint(*, vcf_path, panel_path, sample_id, assembly, vcf_sample=None,
                 absent_site_policy="missing", filter_policy="pass_only", out_path=None) -> str
```

Sample selection: if `sample_id` is a column of the VCF that column is used. A single-column VCF is used whatever its column
name (recorded as `vcf_sample_column`). A multi-sample VCF without a `sample_id` column is refused.

Refusals (`SampleQcRefusal`, with machine reason codes) cover: a malformed VCF record (with file and line number), mixed
`chr`/bare naming, `##contig` lengths contradicting the assembly, a gzip file without a `.gz`/`.bgz` suffix, truncated
gzip, an unknown sample, a missing input file, a malformed idxstats / panel / fingerprint / PED file, an assembly mismatch
between inputs, an unrecognised declared sex, and a sample name that appears in more than one VCF. `ConfigError` covers an
invalid configuration. A missing OPTIONAL input never raises. The metrics that need it are `not_assessed`.

## Document `geper-sample-qc/1`

```json
{
  "schema_version": "geper-sample-qc/1",
  "kind": "sample_qc_gate",
  "engine": {"name": "geper.engines.sample_qc", "version": "0.1.0"},
  "sample_id": "S1", "vcf_sample_column": "S1", "run_id": "RUN-1",
  "assembly": "GRCh38", "reference": "...", "declared_sex": "female",
  "inputs": [{"role": "vcf|idxstats|fingerprint_panel|expected_fingerprint|ped|related_vcf",
              "name": "<basename>", "sha256": "<64 hex>", "size_bytes": 123}],
  "config": {"config_id": "...", "vcf": {"filter_policy": "pass_only"}, "metrics": {"...": {}}},
  "vcf_scans": [{"file": "...", "samples": ["..."], "records": 0, "records_passing_filter_policy": 0,
                 "records_on_non_primary_contigs": 0}],
  "metrics": [
    {"name": "titv_ratio", "value": 2.04, "threshold": {"min": 1.8, "max": 2.3},
     "comparison": "min <= value <= max (absent bound not applied)", "threshold_source": "LAB SOP ...",
     "required": true, "verdict": "pass|fail|not_assessed", "reasons": ["..."], "method": "...", "detail": {}}
  ],
  "verdict": "pass|fail|not_assessed",
  "blocking_reasons": ["<metric>:<reason>", "required_metric_not_assessed:<metric>:<reasons>", "no_metric_assessed"],
  "limitations": ["..."],
  "digest_sha256": "<sha256 of canonical JSON without this key>"
}
```

`metrics` always holds exactly these eight names, in this order: `titv_ratio`, `het_hom_alt_ratio`, `snv_count`,
`indel_count`, `genetic_sex`, `contamination`, `fingerprint`, `relatedness`. A metric missing from the configuration is
still reported, as `not_assessed` with reason `metric_not_configured`.

**Verdict rule.** Any metric `fail` gives `fail`. Otherwise, any `required` metric `not_assessed` gives `not_assessed`.
Otherwise, if no metric was assessed at all, the verdict is `not_assessed`. Otherwise it is `pass`. `blocking_reasons`
lists the reasons behind the verdict.

**Digest.** `digest_sha256` is `shared.genomic_result.document_digest(doc)`: sha256 over canonical JSON (sorted keys, no
whitespace, ASCII) of the document without `digest_sha256`, the same convention as caller manifests. It detects damage
and naive edits. It is not a signature.

**`validate_sample_qc`** checks the required keys, the schema version, the assembly, the inputs (role, name, sha256 and
size), that exactly the eight metric names are present, the per-metric shape, that an assessed metric has a
`threshold_source` and a `fail` has a reason, that the verdict and `blocking_reasons` follow from the metrics, that no
`findings` / `section_state` / `analysis_type` / `call_status` key is present, and the digest.

## Configuration (`SampleQcConfig.from_mapping`)

The engine has **no built-in acceptance thresholds**. Every configured metric must name its `threshold_source` and can set
`required` (default false). Unknown keys at any level are refused. Numbers are type- and range-checked, and paired
thresholds must be configured together and ordered.

| Metric | Keys (besides `required`, `threshold_source`) |
|---|---|
| `titv_ratio`, `het_hom_alt_ratio` | `min`, `max`, `min_sites` (default 1) |
| `snv_count`, `indel_count` | `min`, `max` |
| `genetic_sex` | `min_x_sites` + `x_het_max_xy` < `x_het_min_xx`; `min_autosomal_reads` + (`y_ratio_max_xx` < `y_ratio_min_xy`) and/or (`x_ratio_max_xy` < `x_ratio_min_xx`) |
| `contamination` | `min_sites` (mandatory), `max`, `min_depth`, `max_depth`, `min_gq`, `af_info_field`, `allow_uncorrected` (default false) |
| `fingerprint` | `min_sites` (mandatory), `min_concordance`, `absent_site_policy` (`missing` default, or `hom_ref`) |
| `relatedness` | `min_sites` (mandatory), `absent_site_policy` |

Top level: `config_id` (optional label), `vcf.filter_policy` (`pass_only`, the default, or `pass_or_missing`, which also
accepts FILTER `.`), `metrics`.

## Metrics: what, how, sources

All variant metrics use records on primary chromosomes that pass the filter policy. Malformed records refuse the file.
Genotypes that cannot be used (missing, haploid, polyploid or allele index > 1, unparseable) are **counted** in each
metric's `detail.excluded`, never skipped silently.

### 1. Ti/Tv and het/hom-alt; SNV and indel counts

* Ti/Tv = transitions / transversions over biallelic autosomal SNVs where the sample carries the alternate allele.
* het/hom-alt = heterozygous / homozygous-alternate genotypes over the same SNVs.
* `snv_count` and `indel_count` count biallelic records on autosomes, X and Y where the sample carries the alternate
  allele. Symbolic, MNP and complex records are reported as `other_variant_types`. If no record passed the filter policy,
  the counts are `not_assessed`: an empty VCF never passes a count check.
* Expected values depend on the assay (WGS against exome), the caller, the filters and ancestry. The laboratory sets the
  ranges from its own runs.

### 2. Genetic sex check

* **Output:** the karyotypic sex category consistent with the data: `XX-consistent`, `XY-consistent` or `ambiguous`, or
  `not_assessed` when there is no usable evidence. It never infers gender. It never infers a category from missing data.
* **Evidence 1, chrX heterozygosity:** het / (het + hom-alt) over biallelic SNVs on chrX **outside the pseudoautosomal
  regions**. Haploid chrX calls are counted and not used, because they come from a caller that already assumed a ploidy.
* **Evidence 2, `samtools idxstats` (optional):** chrX and chrY read density (mapped reads / length) divided by the pooled
  autosomal density (sum of mapped autosomal reads / sum of autosomal lengths). Lengths are checked against the assembly.
  The idxstats parser is reused from `geper/engines/genome_wide/aneuploidy.py`.
* Each evidence is called XX, XY or ambiguous against the configured thresholds. If all the evidence agrees, that is the
  category. Any disagreement gives `ambiguous` (for example 47,XXY, 45,X, mosaicism, contamination, or a technical
  problem).
* **Verdict:** declared female/XX against XY-consistent, or declared male/XY against XX-consistent, is a **FAIL** (a
  possible sample swap, which can also have a biological or record-keeping explanation that a reviewer resolves).
  `ambiguous`, no declared sex, and `not_assessed` all give `not_assessed`. A match passes.
* **PAR coordinates** (1-based inclusive). Source: Genome Reference Consortium, Human Genome Overview, "Pseudoautosomal
  regions" tables for GRCh38.p14 and GRCh37.p13 (https://www.ncbi.nlm.nih.gov/grc/human), read on 2026-12-08:

  | Assembly | chrX PAR1 | chrX PAR2 | chrY PAR1 | chrY PAR2 |
  |---|---|---|---|---|
  | GRCh38 | 10,001-2,781,479 | 155,701,383-156,030,895 | 10,001-2,781,479 | 56,887,903-57,217,415 |
  | GRCh37 | 60,001-2,699,520 | 154,931,044-155,260,560 | 10,001-2,649,520 | 59,034,050-59,363,566 |

  chrX:2,699,521-2,781,479 is PAR in GRCh38 and non-PAR in GRCh37. A test uses exactly this window to show that the declared
  assembly matters.

### 3. Contamination estimate

* **Method:** CHARR, "Contamination from Homozygous Alternate Reference Reads" (Lu W, Gauthier LD, Poterba T, Giacopuzzi E,
  Goodrich JK, Stevens CR, King D, Daly MJ, Neale BM, Karczewski KJ. *CHARR efficiently estimates contamination from DNA
  sequencing data.* Am J Hum Genet 2023;110(12):2068-2076. doi:10.1016/j.ajhg.2023.10.011, PMID 38000370; preprint
  bioRxiv doi:10.1101/2023.06.28.545801, PMC10327099). At a true hom-alt site the expected reference allele balance is
  `c * p` (c = contamination, p = reference-allele frequency in the contaminating population). CHARR is the mean over
  hom-alt sites of `RR / (p * (RR + AR))`. The pooled form `sum(RR) / sum(p * (RR + AR))` is the paper's approximate MLE
  and is also reported. Lu et al. use autosomal biallelic SNVs with GQ >= 20 and 20 <= DP <= 100. Here the depth and GQ
  bounds are configured, not built in.
* **Population AF:** `af_info_field` names the INFO field holding the alternate-allele frequency (p = 1 - AF). Without it,
  only the **uncorrected** balance `sum(RR) / sum(RR + AR)` can be computed. That estimates `c * mean(p)`, an
  UNDER-estimate, so it is reported but judged only when the laboratory sets `allow_uncorrected: true`. A test shows a true
  5 % contamination passing a 3 % limit on the uncorrected value. That is why the default is off.
* **Not a replacement for VerifyBamID2** (a read-level, ancestry-aware likelihood). Known weaknesses: the estimate deflates
  at high contamination, because contaminated hom-alt sites turn into het calls and drop out (as the paper also reports);
  sequencing error and mapping artefacts add a floor; the AF source must match the contaminant's ancestry; and
  loss-of-heterozygosity or mosaic regions bias the estimate.

### 4. Identity fingerprint

* **Panel** (TSV, laboratory-designed): a `#assembly=GRCh37|GRCh38` line, an optional `#chrom pos ref alt` header, then
  biallelic SNV rows. Duplicate sites and non-SNVs are refused.
* **Fingerprint file** (`make_fingerprint` writes it, and an orthogonal assay can be converted to it): `##geper-fingerprint/1`,
  then `#assembly=`, `#sample_id=` and `#panel_sha256=` lines, then `chrom pos ref alt genotype`, where genotype is the
  alternate-allele dosage 0/1/2 or `.`.
* Genotypes come only from biallelic records whose REF/ALT match the panel and that pass the filter policy. Allele
  mismatches, multiallelic and filtered records are counted. A panel site absent from the VCF is a **no-call** unless the
  laboratory sets `absent_site_policy: hom_ref`. That setting is only correct for gVCF-derived or forced-genotyping calls.
* Comparison uses sites called in both fingerprints. Fewer informative sites than `min_sites` gives `not_assessed`, and
  concordance below `min_concordance` is a FAIL. Up to 200 discordant sites are listed. The panel's discriminating power is
  the laboratory's design responsibility. No random-match probability is computed.

### 5. Relatedness (KING-robust) against the PED

* **Estimator:** Manichaikul A, Mychaleckyj JC, Rich SS, Daly K, Sale M, Chen WM. *Robust relationship inference in
  genome-wide association studies.* Bioinformatics 2010;26(22):2867-2873. doi:10.1093/bioinformatics/btq559, PMID 20926424.
  The between-family (robust) form, read from the equation image in PMC3025716, is
  `phi = (N_AaAa - 2 N_AA,aa) / (2 N_Aa(i)) + 1/2 - 1/4 (N_Aa(i) + N_Aa(j)) / N_Aa(i)`. Here i is the individual with fewer
  heterozygous sites (the paper uses the smaller heterozygosity to guard against inflation). Inputs are PASS biallelic
  autosomal SNVs genotyped in both samples.
* **Classes** (Table 1 of the paper, "derived using powers of 2", read from the table images in PMC3025716; the same ranges
  are quoted in the KING manual at https://www.kingrelatedness.com/manual.shtml):
  phi > 2^-1.5 (0.354) is duplicate/MZ twin; (0.177, 0.354] is first degree; (0.0884, 0.177] is second degree;
  (0.0442, 0.0884] is third degree; anything lower is "unrelated" (meaning beyond third degree). Parent-offspring and full
  siblings are both first degree. The IBS0 fraction is reported for a reviewer (it is near 0 for parent-offspring) but is not
  used to split the class.
* **Declared relationships:** the PED kinship coefficient (`ped.py`: standard recursion, founders unrelated, individuals
  in different families unrelated) is put through the same class ranges. A class mismatch for any genotyped pair listed in
  the PED is a **FAIL** with the pair, both classes and the kinship value. Pairs where a sample is not in the PED are
  reported with status `not_declared` and not compared. No PED, fewer than two genotyped samples, or a declared pair with
  too few sites gives `not_assessed`.
* **Inputs:** a jointly called multi-sample VCF (pairs within the file, where `./.` is missing), and/or `related_vcf_paths`
  (pairs across files). Across files, a site absent from one file is missing under the default policy. A VCF with **no
  explicit hom-ref call** cannot be compared under that policy and is `not_assessed`, because intersecting variant-only
  sites inflates kinship. `absent_site_policy: hom_ref` treats absence as hom-ref; filtered calls are never turned into
  hom-ref.
* **`ped.py`** is a minimal, strict PED parser, available for reuse by the family-analysis work. It refuses short lines,
  duplicate individual IDs (IDs must be unique across the file because they are matched to VCF sample names), parents not
  listed in the same family, a father recorded female or a mother recorded male, self-parenthood and loops.

## Synthetic results (engineering evidence only, not validation)

Generators: `geper/tests/fixtures/engine_sample_qc/synthetic_vcf.py`. They use HWE genotypes from AF ~ U(0.05, 0.95),
independent sites (no LD), binomial reads at depth 40 with a configurable symmetric error rate, and a simulated caller
(alt fraction < 0.15 gives 0/0, > 0.85 gives 1/1, anything between gives 0/1). Thresholds are TEST-ONLY.

**Contamination (CHARR with the true AF, 20,000 autosomal sites, 3 seeds per level):**

| True c | Error 0: CHARR (3 seeds) | Error 0.2 %: CHARR | Uncorrected balance (error 0) |
|---|---|---|---|
| 0 | 0.0000, 0.0000, 0.0000 | 0.0103, 0.0107, 0.0106 | 0.0000 |
| 0.005 | 0.0045, 0.0056, 0.0055 | 0.0160, 0.0160, 0.0170 | 0.0015 |
| 0.01 | 0.0106, 0.0097, 0.0103 | 0.0199, 0.0200, 0.0208 | 0.0029 |
| 0.02 | 0.0194, 0.0197, 0.0206 | 0.0297, 0.0320, 0.0294 | 0.0058 |
| 0.05 | 0.0502, 0.0498, 0.0500 | 0.0591, 0.0607, 0.0604 | 0.0143 |
| 0.10 | 0.0895, 0.0892, 0.0868 | 0.0975, 0.1003, 0.1009 | 0.0248 |
| 0.20 | 0.1174, 0.1184, 0.1178 | 0.1216, 0.1266, 0.1226 | 0.0297 |

With no sequencing error, CHARR is within ±20 % of c up to 5 %. It deflates at 10-20 %, as the paper describes. A 0.2 %
symmetric error rate adds a floor of about 0.01: the per-site `1/p` weighting amplifies reference reads from errors at
sites with a rare reference allele. The laboratory's threshold must be set above its own clean-sample floor. The tests
assert ±20 % at 1, 2 and 5 % with no error, and a floor between 0.002 and 0.02 with error.

**Relatedness (joint VCF, 20,000 independent sites, seed 101):** every class was recovered. Duplicate 0.500. Parent-
offspring 0.246-0.256 (IBS0 = 0). Full siblings 0.247 (IBS0 0.020). Half-siblings, grandparent and avuncular 0.122-0.130.
Half-avuncular 0.062 (third degree). Unrelated pairs -0.008 to 0.002. All PED-declared pairs agreed.

**Genetic sex:** XX and XY were recovered from the VCF alone, from idxstats alone, and from both. XX VCF evidence with XY
depth evidence (an XXY-like pattern) gives `ambiguous`. Declared/inferred mismatches FAIL. No chrX sites and no idxstats
gives `not_assessed`. In the GRCh37/GRCh38 PAR test, an XY sample with diploid sites in chrX:2.70-2.78 Mb is XY-consistent
under GRCh38 and not XY-consistent under GRCh37.

**Fingerprint:** same sample: concordance 1.0 over 120 sites. A swap with a sibling, a parent or an unrelated sample gives
concordance < 0.8 and FAILs.

**Performance:** pure-Python streaming, one pass over the main VCF for every per-sample metric. A 1,000,000-record
single-sample gzip VCF (7.7 MB) took **4.35 s** end to end (Python 3.13, this development container, measured
2026-12-08). The test suite runs a 200,000-record version (about 1 s), with a generous bound. Relatedness across separate
VCFs holds one dictionary entry per autosomal SNV per sample in memory, which is significant for multi-million-site WGS
VCFs.

## Limitations

* Synthetic engineering tests only. Real data have LD, mapping artefacts, reference bias and caller-specific genotype
  behaviour that the generators do not model.
* Sex check: chrY depth thresholds depend on mappability and must come from the laboratory's own known-sex samples.
  Exome and panel data give few non-PAR chrX sites. Sex-chromosome aneuploidy and mosaicism give `ambiguous`, never a
  diagnosis.
* Contamination: see section 3. Not a replacement for VerifyBamID2.
* Relatedness: beyond third degree is "unrelated"; parent-offspring and siblings are not separated; MZ twins and duplicates
  cannot be told apart; admixed or population-stratified pairs can give negative kinship. Pairs not listed in the PED are
  not judged, so an undeclared duplicate between two samples absent from the PED is reported but does not FAIL.
* Fingerprint: the quality of the identity check depends entirely on the panel design (number of sites, allele frequencies,
  independence) and on how the expected fingerprint was produced.
* Multi-allelic records are excluded from every metric and counted.

## What validation needs

* **Ti/Tv, het/hom-alt, counts:** the laboratory's own run history per assay (WGS, exome, panel) and caller version to set
  ranges. GIAB samples (HG001-HG007) give expected values on known material.
* **Sex check:** samples with known karyotype, including sex-chromosome aneuploidies (for example Coriell 47,XXY, 45,X and
  47,XXX cell lines), across each assay, to set the chrX heterozygosity and chrX/chrY depth thresholds and to measure how
  often `ambiguous` occurs.
* **Contamination:** titration series of two characterised samples (for example GIAB HG001 into HG002 at 0.5-10 %),
  compared with VerifyBamID2 on the same BAMs, the laboratory's clean-sample floor, and an AF source matched to the
  population tested.
* **Fingerprint:** panel design with a computed random-match probability, and concordance between the fingerprint and an
  orthogonal assay (SNP array or a TaqMan/amplicon panel) on the same samples, including deliberately swapped pairs.
* **Relatedness:** known pedigrees (for example the GIAB Ashkenazi trio HG002/HG003/HG004, the Han Chinese trio
  HG005/HG006/HG007, and CEPH/Platinum pedigree NA12878 family) and real duplicates, on the assay the laboratory uses
  (exome kinship is noisier than WGS).
* **End to end:** document review, threshold sign-off by the laboratory director, and a decision on how a `fail` or
  `not_assessed` QC gate holds or releases reporting (an owner decision: this engine only produces the verdict).

## Files

* `geper/engines/sample_qc/`: `vcf.py`, `config.py`, `metrics.py`, `sex.py`, `contamination.py`, `fingerprint.py`,
  `ped.py`, `relatedness.py`, `engine.py`.
* `geper/tests/test_engine_sample_qc_support.py`, `test_engine_sample_qc_input.py`, `test_engine_sample_qc_metrics.py`,
  `test_engine_sample_qc_identity.py`, `test_engine_sample_qc_document.py`.
* `geper/tests/fixtures/engine_sample_qc/` (SYNTHETIC): `synthetic_vcf.py`, `family.ped`, `malformed_short_record.vcf`,
  `panel_grch38.tsv`, `README.md`.
