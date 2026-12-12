# Family engine (`geper/engines/family`)

Family-based and phase-aware analysis of a proband-father-mother trio. It produces **observations for a reviewer**. It
never applies an ACMG/AMP criterion and never classifies a variant. Every observation says so:

> not applied to ACMG/AMP classification; requires reviewer assessment (PS2/PM6/PM3/BP2 candidates)

`geper/pipeline/acmg_rules.py` is unchanged and still reports PS2, PM3, PM6 and BP2 as never integrated. No registry layer
exists for this analysis; adding one is an owner decision. The engine is pure stdlib, streams plain or gzip VCF.

**Wiring.** `geper/engines/workflow.py` runs it as the `family` supplementary analysis of an analysis manifest
(`{"ped", "vcf" | "vcfs", "config", "gene_intervals"}`; the proband is always the manifest's sample). The section is
attached to the small-variant document; the unified report does not render supplementary sections. The bridge does not yet
build a `family` block: parental VCFs and the PED are per-case inputs, not part of the laboratory configuration.

## Public API

```python
from engines.family import analyse_family

section = analyse_family(
    *,
    ped_path: str,
    proband_id: str,
    vcf_paths: str | Sequence[str] | Mapping[str, str],
    assembly: str,                       # "GRCh37" | "GRCh38"
    config: Mapping[str, {"value": number, "source": str}],
    gene_intervals_path: str | None = None,
    results_json_path: str | None = None,
) -> dict
```

`vcf_paths` takes one of two forms:

- one multi-sample VCF whose sample columns are the PED IDs: a path, a one-element sequence, or a mapping whose values
  are all the same path;
- `{PED ID: single-sample VCF}` for the proband, father and mother.

The returned dict is a supplementary section. `geper.engines.small_variant.attach_supplementary_sections(document,
[section])` attaches it without changing the document's findings or section state.

Malformed input is refused with an exception, and nothing is repaired. Each refusal is a `ValueError` carrying
machine-readable `reasons`:

- `PedRefusal` for the pedigree;
- `ConfigRefusal` for the thresholds;
- `FamilyRefusal` for VCFs, assembly, gene sources, or a proband missing from the PED.

Three cases return a section with `status: "unavailable"` and no observations, rather than raising:

- a parent missing from the PED;
- a parental sample or VCF missing;
- failed trio QC.

## Section schema `geper-family-observations/1`

| key | content |
|---|---|
| `analysis`, `section` | `"family_segregation"` |
| `schema` | `"geper-family-observations/1"` |
| `engine` | `{name: "geper.engines.family", version}` |
| `registry_status` | `"no_registry_layer"` |
| `status`, `status_reasons` | `completed` or `unavailable` (+ machine reasons) |
| `statement` | plain-language summary. When unavailable, it says this is *not* a negative finding. When completed with no de novo candidate, it says this is not evidence of absence. |
| `acmg_note`, `applied_to_acmg_classification` | the note above; `false` |
| `assembly`, `proband_id`, `pedigree` | as supplied/parsed |
| `input` | `mode` (`multi_sample` / `single_sample_vcfs`), per-role `coverage` (`joint_multi_sample` / `all_sites_or_gvcf` / `variant_only`), VCF sample names, site count |
| `qc` | `verdict` (`pass`/`fail`/`not_run`), `reasons`, `metrics` (Mendelian error rate, informative sites, up to 100 inconsistent example sites) |
| `observations[]` | `observation_id`, `type`, `statement`, `inheritance_pattern_consistency`, `locus`, per-role `genotypes` (GT, phase set, GQ, DP, AD, allele balance, FILTER, source), `filters[]` (`name`, `value`, `threshold`, `comparison`, `passed` true/false/null), `filters_passed`, `flags`, `acmg_note`, `applied_to_acmg_classification: false`, `reviewer_criteria_to_consider` |
| `filtered_candidates[]` | candidates whose pattern matched but which failed at least one filter, with `failed_filters` |
| `findings[]` | one `geper-genomic-result/1` observation finding per observation (`call_status: uncertain`, category `unclassified`) |
| `unanalysed[]` | `{id, reason[, count, examples]}`: Y, MT, de novo status undetermined, variant-only parental inputs, proband ploidy anomalies, skipped record classes, genes over the compound-het cap, compound het without a gene source |
| `limitations[]` | listed below |
| `inputs[]` | `{role, name, sha256, size_bytes}` for the PED, VCF(s), gene intervals and results JSON |
| `config` | every threshold with its source |
| `par_source` | citation of the PAR table |

Observation `type`s:

| type | criteria for the reviewer to consider |
|---|---|
| `possible_de_novo` | PS2/PM6 |
| `possible_de_novo_hemizygous` | PS2/PM6 |
| `recessive_homozygous_both_parents_heterozygous` | PM3 |
| `x_linked_hemizygous_maternal_carrier` | none |
| `compound_heterozygous_candidate` | PM3 when a pair is in trans; BP2 when only in-cis pairs are present |

## Method

1. **PED** (`ped.py`) uses the standard 6 columns. The following are refused:
   - a line without exactly 6 columns;
   - an invalid sex or phenotype code;
   - a duplicate individual;
   - more than one family;
   - a parent ID with no row of its own;
   - a father coded female, or a mother coded male;
   - one person given as both parents, or as their own parent;
   - an ancestry cycle.

   Proband sex comes from the PED and is never inferred.
2. **Ingestion** (`genotypes.py`):
   - It reuses the VCF header reader, file opening, chromosome canonicalisation and contig-length assembly check from
     `geper/engines/genome_wide/common.py`. That module's genotype iterator is single-sample and GT-only, so GT/GQ/DP/AD/PS
     parsing lives here.
   - Sites are keyed by normalised (chrom, pos, ref, alt). Normalisation canonicalises `chr` and trims shared suffix and
     prefix. It does **not** left-align, because that needs the reference.
   - Multi-allelic records, symbolic alleles and non-primary contigs are counted and not analysed.
   - **Three single-sample VCFs:** a site absent from a member's VCF is **unknown**. The one exception is a gVCF or
     all-sites file, detected by `##GVCFBlock`, `##ALT=<ID=NON_REF>` or `<ID=*>` in the header, or by reference records in
     the body. If a called hom-ref reference record covers the whole REF span of the site, the member is hom-ref there.
     The block's GQ and `MIN_DP`/`DP` are used, and per-allele read counts are then unknown.
   - **One multi-sample VCF:** `./.` is unknown.
3. **Mendelian consistency** per site:
   - Autosomes and PARs are diploid.
   - On non-PAR X, a male proband is haploid and must carry a maternal allele. A diploid homozygous call there is read as
     haploid; a heterozygous call is a ploidy anomaly and is listed as unanalysed.
   - A female proband takes one allele from the father (haploid) and one from the mother.
   - Y and MT are not evaluated.
   - **Trio QC:** the error rate is computed over high-quality autosomal sites only: all three members called,
     FILTER PASS or `.`, and GQ and depth at or above the configured minima. Too few informative sites, or a rate above
     the maximum, gives the status `unavailable`. A simulated sample swap fails this check in the tests.
4. **De novo candidates** need:
   - the proband heterozygous (hemizygous ALT for non-PAR X in a male);
   - every transmitting parent explicitly hom-ref. Mother only for male non-PAR X.

   Filters, from config:
   - proband FILTER, GQ, depth and allele balance (a window; a minimum for a hemizygous call);
   - each parent's FILTER, GQ, depth and alt allele fraction (maximum).

   Any failed filter moves the site to `filtered_candidates`. A missing GQ, depth or proband AD fails. A parental AB is
   *not evaluable* (`passed: null`, flagged) when the hom-ref call comes from a reference block or has no AD. Any parental
   alt read count above 0 adds the flag `parental_alt_reads_present`: possible parental mosaicism, contamination or error.
   A pattern with an unknown parent is counted under `de_novo_status_undetermined`, never reported as de novo.
5. **Inherited patterns**, at the Mendelian quality thresholds:
   - recessive homozygous: autosome or PAR, proband hom-alt, both parents heterozygous;
   - X-linked: male proband hemizygous outside the PARs, mother heterozygous.
6. **Compound heterozygosity**:
   - **Gene assignment** comes from:
     - a BED-coordinate interval file (`chrom start end gene`, with a mandatory `#assembly=GRCh37|GRCh38` line);
     - and/or `geper_results.json` (`variants[].variant.{chrom,pos,ref,alt}`). The gene is read with the small-variant
       adapter's precedence: `interpretation.gene`, then `interpretation_result.gene_symbol`, then `variant.gene`. When this
       file is given, only its variants are grouped.
   - **Candidate variants:** heterozygous calls in the proband that meet the quality thresholds.
   - **Parental origin** is one of: paternal, maternal, de_novo_pattern, ambiguous_both_parents_carry, undetermined, or
     mendelian_inconsistent.
   - **Pair phase:**
     - (a) transmission: paternal + maternal gives *in trans*; the same parent gives *in cis*;
     - (b) read-backed: both proband GTs phased (`|`) with the **same PS** gives in trans or in cis from haplotype
       positions. Phased GTs without PS, or with different PS, are not used;
     - (c) otherwise the pair is `phase_unknown`.

     When (a) and (b) disagree, the pair is `conflicting_evidence`. In trans is never reported without evidence.
   - A gene with more variants than `comphet_max_variants_per_gene` is listed as unanalysed.

## Configuration

There are no defaults. Each key is `{"value", "source"}`, and an unknown key is refused:

- `de_novo_min_child_gq`, `de_novo_min_child_dp`;
- `de_novo_child_min_ab`, `de_novo_child_max_ab`, `de_novo_hemizygous_min_ab`;
- `de_novo_min_parent_gq`, `de_novo_min_parent_dp`, `de_novo_max_parent_ab`;
- `mendelian_min_gq`, `mendelian_min_dp`, `mendelian_max_error_rate`, `mendelian_min_informative_sites`;
- `comphet_max_variants_per_gene`.

The values in the tests are labelled `TEST-ONLY synthetic threshold, not laboratory-approved`. Choosing production
values is a laboratory decision.

## Pseudoautosomal regions (verified)

The coordinates are 1-based inclusive. They are taken from the Genome Reference Consortium, *Human Genome Overview*
(<https://www.ncbi.nlm.nih.gov/grc/human>), pseudoautosomal-region table, read 2026-12-08:

| assembly | X PAR1 | X PAR2 | Y PAR1 | Y PAR2 |
|---|---|---|---|---|
| GRCh38.p14 | 10,001-2,781,479 | 155,701,383-156,030,895 | 10,001-2,781,479 | 56,887,903-57,217,415 |
| GRCh37 | 60,001-2,699,520 | 154,931,044-155,260,560 | 10,001-2,649,520 | 59,034,050-59,363,566 |

## Limitations

- **Single-sample calling is not joint calling.** The kim pipeline runs FreeBayes per sample. A parent's variant-only
  VCF says nothing about the sites it omits, so those sites are unknown. Reliable de novo calling needs joint genotyping
  of the trio (or a multi-sample FreeBayes run), or per-sample gVCFs / all-sites VCFs. With variant-only parental VCFs,
  the engine reports de novo status as undetermined instead of producing false de novo candidates. It may also fail trio
  QC for lack of informative sites.
- **No read-backed phasing tool in the pipeline.** PS-based phase is used only when an upstream tool wrote it.
  [WhatsHap](https://github.com/whatshap/whatshap) would add read-backed (and pedigree-aware) phasing. Its licence is MIT
  ("Copyright (c) 2014 Tobias Marschall, Marcel Martin, Murray Patterson, Alexander Schönhuth and WhatsHap contributors",
  per its LICENSE file, read 2026-12-08). Adding it is a pipeline change outside this engine and needs a
  THIRD_PARTY_NOTICES entry.
- Transmission phase is undetermined when both parents carry the variant, when a parental genotype is unknown or
  low-quality, and for de novo variants.
- There is no reference-based left-alignment. Multi-allelic and symbolic records are not analysed: run
  `bcftools norm -f ref.fa -m-` first.
- Y and MT are not analysed. Sex comes from the PED and is never inferred. Sex-chromosome aneuploidy is not considered.
  Female X-linked homozygous patterns are not reported.
- The following are not assessed:
  - CNVs and SVs;
  - uniparental disomy (Mendelian errors clustered on one chromosome are not examined; see
    `geper/engines/genome_wide/roh.py` for the isodisomy pattern);
  - gonadal mosaicism;
  - relatedness and kinship.

  A high Mendelian error rate fails QC but is not diagnosed as a sample swap or misattributed parentage.
- Testing is engineering only, on synthetic trios. The analysis is **not validated**.

## Validation still needed

- **Reference trio:** the GIAB Ashkenazi trio HG002 (son), HG003 (father) and HG004 (mother). See Zook *et al.*,
  *Extensive sequencing of seven human genomes to characterize benchmark reference materials*, Sci Data 3:160025 (2016),
  PMID 27271295. Use the GIAB benchmark VCFs and high-confidence regions. Measure:
  - the Mendelian error rate within high-confidence regions;
  - de novo recall and precision against a published curated HG002 de novo set (to be selected and cited by the
    validation plan);
  - phase accuracy against the GIAB phased benchmark.
- **Input forms:** run the same trio through the production calling path. Compare FreeBayes per-sample variant-only
  input with joint calling and with gVCF input. Quantify how much is lost to undetermined status.
- **Additional trios** with orthogonally confirmed (Sanger) de novo, compound heterozygous and X-linked variants, plus
  sample-swap and contamination challenges.
- Laboratory-approved thresholds with recorded sources, an owner decision on a registry layer, and a report rendering
  plan. `unified_report.py` does not render supplementary sections.

## Tests

`geper/tests/test_engine_family_ped.py`, `test_engine_family_inputs.py` and `test_engine_family_analysis.py` use the
synthetic fixtures in `geper/tests/fixtures/engine_family/`. `synth.py` generates them and documents the planted truth.

```
cd geper && python3 -m pytest -q -c pytest.ini tests/test_engine_family_ped.py tests/test_engine_family_inputs.py tests/test_engine_family_analysis.py
MYPYPATH=geper:. mypy --strict --explicit-package-bases --follow-imports=silent geper/engines/family
```

On the synthetic truth set, the engine:

- recalls all 4 planted de novos (2 autosomal, 1 PAR, 1 hemizygous X) with 0 false positives;
- filters the de novo pattern with a low-depth parent;
- reports a parental no-call as undetermined;
- gets compound-het phase right in all 4 genes (in trans by transmission, in cis, unknown, in trans by read-backed PS);
- produces identical results for multi-sample and three-VCF input.

A 100,000-site trio runs in about 4-5 s locally.
