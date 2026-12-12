# GEPER master genomic capability matrix, missing-feature tracker and roadmap

Date: 2026-12-08. Branch `claude/geper-genomic-expansion-qwubkr` (PR #58).

This document is built from a code audit, not from the existing documentation. Four read-only audits traced the code
itself: the clinical API, database and reports; the upstream pipeline; interpretation and evidence; and tool and data
licences. Where documentation and code disagree, the code wins and the disagreement is listed in section 6.

It complements three existing documents:
- `docs/GENOMIC_EXPANSION_AUDIT.md`: the first audit and plan;
- `docs/GENOMIC_RESULT_FORMAT.md`: the shared format and the registry;
- `docs/engines/*.md`: one document per engine.

**Nothing in GEPER is analytically or clinically validated.** "Technically tested" means engineering tests run in CI.
It is not validation.

## 1. Status vocabulary

| Status | Meaning |
|---|---|
| IMPLEMENTED | Works end to end in the production path (FASTQ or VCF through to the clinical report). |
| PARTIALLY IMPLEMENTED | Some of the capability exists in the production path. |
| IMPLEMENTED BUT NOT INTEGRATED | Code and tests exist, but the production path does not call it. |
| MISSING | No code. |
| BLOCKED BY DATA | Cannot proceed without datasets, truth sets or lab-supplied resources. |
| BLOCKED BY LICENCE | The obvious tool or data is not licensed for commercial clinical use. |
| REQUIRES VALIDATION | Engineering is done; analytical or clinical validation is outstanding. |

A capability can carry several statuses. Every engine row below also REQUIRES VALIDATION.

## 2. The target workflow and where each step stands

```
FASTQ ─► QC ─► alignment ─► calling ─► [genomic extensions] ─► GEPER small-variant interpretation
                                              │                                     │
   external caller outputs (CNV/SV, STR, RNA, methylation) ──┐                     │
                                              ▼              ▼                     ▼
                               engines/workflow.py: analysis manifest ─► one document per layer
                                              │  (sample-QC gate)
                                              ▼
                     shared result format + analysis registry (validation gates)
                                              ▼
                       BIJ explainer ─► unified report (clinician / patient)
                                              ▼
                   clinical DB (tenant-isolated) ─► human review ─► release
```

| Step | Status | Where | Gap |
|---|---|---|---|
| FASTQ in | IMPLEMENTED | `kim_pipeline/main.py`, `bridge/run_combined.py` | — |
| BAM, CRAM, gVCF in | MISSING | `geper/pipeline/raw_input_validator.py` validates structure but is not wired in | No entry point takes a BAM or CRAM. FreeBayes never emits a gVCF. |
| Read QC | PARTIALLY IMPLEMENTED | `kim_pipeline/pipeline/qc/stage.py`, flagstat, `samtools coverage`/`depth` | No insert size, no Ti/Tv parsing, no het/hom ratio |
| Sample QC (sex, contamination, identity, relatedness, Ti/Tv, het/hom) | IMPLEMENTED; REQUIRES VALIDATION | `geper/engines/sample_qc/`, computed by the workflow and ordered by the bridge lab config | Contamination is CHARR from the VCF (needs a population AF field), not VerifyBamID2; the bridge does not carry declared sex, expected fingerprint or PED yet |
| Alignment | IMPLEMENTED | bwa / bwa-mem2, samtools markdup | No BQSR (acceptable for FreeBayes). minimap2 is not in the image although the docstrings claim it. |
| Small-variant calling | IMPLEMENTED | FreeBayes 1.3.10 | Single-sample only; `--min-alternate-fraction 0.2`, so no low-level mosaic calls |
| Genomic extensions (chrM pileup, idxstats, bcftools stats) | IMPLEMENTED; REQUIRES VALIDATION | `kim_pipeline/pipeline/genomic_extensions/` (sealed `extensions_manifest.json`) | Mapping/base-quality floors (20/20) are engineering defaults awaiting laboratory sign-off |
| Small-variant interpretation | IMPLEMENTED | `geper/pipeline/acmg_rules.py` | See section 3.3 |
| Engines to shared documents | IMPLEMENTED | `geper/engines/workflow.py` called by `bridge/combined_pipeline.run_genomic_analysis` (stage 3, `bridge/genomic_analysis.py`) | Only small_variant is ordered unless a laboratory analysis configuration (`--lab-analysis-config`) supplies engine settings; CNV/SV, repeat, RNA and methylation have no production caller input yet |
| Registry gates | IMPLEMENTED | `shared/analysis_registry.py` | — |
| BIJ explainer, unified report | IMPLEMENTED BUT NOT INTEGRATED | `geper/report/bij_explainer.py`, `unified_report.py` | No PDF; the clinical renderer subprocess cannot import `shared/` |
| Clinical storage of layer documents | IMPLEMENTED; REQUIRES VALIDATION | `clinical/migrations/0026_genomic_result_documents.sql`, `clinical/genomic_results.py`, worker hook `_store_genomic_results`, `GET /clinic/patients/{id}/genome/results[/{type}]` | The web submission worker runs `geper/main.py` directly, not the bridge, so nothing on that path writes `genomic_results/` yet; only a bridge run does. Validation state is producer-stamped; no retention or erasure design |
| Clinician view of layers | Being built | — | Only the CNV/SV chromosome map exists today |
| Patient view | MISSING (by policy) | Portal serves release metadata only | Must reuse the database release predicate, never a status supplied by the caller |
| Human review and release | IMPLEMENTED (small variants) | `clinical/data_access.py` approve and release gates | Layer documents are not covered by `content_hash`, so approval does not seal them yet |

## 3. Master capability matrix

Abbreviations:
- **S/M/L/XL**: complexity, from small to extra-large.
- **P0**: blocks clinical safety or several downstream analyses.
- **P1**: high value.
- **P2**: valuable.
- **P3**: later.

### 3.1 Variant analysis

| Capability | Status | Existing implementation | Missing | Dependencies / data | Recommended tools (licence) | Tests needed | Cx | Pri |
|---|---|---|---|---|---|---|---|---|
| SNVs / indels | IMPLEMENTED; REQUIRES VALIDATION | kim FreeBayes, `geper/pipeline/vcf_parser.py`, `acmg_rules.py`, `engines/small_variant/` adapter, `scripts/validation/vcf_concordance.py` | GIAB benchmark, stratified by difficult region | GIAB HG001–HG007 truth sets and stratification BEDs | hap.py / vcfeval (open) | concordance run, report in `docs/validation/` | M | P0 |
| CNV detection | MISSING | `clinical/genome_analysis/structural_vcf.py` ingests external VCFs | A read-depth caller | WGS read depth; a panel of normals for exomes | GATK-gCNV (Apache-2.0), CNVpytor (MIT), CNVkit (Apache-2.0), ExomeDepth (GPL-3, separate process) | synthetic and known-CNV samples | L | P1 |
| CNV interpretation | IMPLEMENTED BUT NOT INTEGRATED; REQUIRES VALIDATION | `engines/cnv_sv/riggs2020.py` (sections 1–3) | Sections 4–5; clinical review of the transcription; gnomAD-SV | ClinGen dosage (CC0), gnomAD-SV (CC0) | — | Riggs worked examples, ClinGen-curated CNVs | M | P1 |
| SV detection | MISSING | ingestion only | A caller | — | Delly (BSD-3), Manta **BLOCKED BY LICENCE** (PolyForm Strict) | known-SV truth set (GIAB HG002 SV) | L | P1 |
| SV interpretation | PARTIALLY IMPLEMENTED (DEL/DUP only) | `engines/cnv_sv/annotation.py` | INV/INS/BND/TRA classification | no validated standard exists | AnnotSV (GPL-3, separate) as a cross-check | — | M | P2 |
| Complex variants and MNVs | MISSING (they fail closed) | `vcf_parser.py` labels MNVs; `pvs1/utils.py` leaves them undetermined | Codon-level merging of phased adjacent SNVs | phase (GT/PS) | `bcftools norm --atom-overlaps` / VEP | in-cis vs in-trans codon tests | M | P2 |
| Mosaic variants | PARTIALLY IMPLEMENTED (flag only) | `engines/genome_wide/mosaicism.py` flags calls outside a configured VAF window | Calling below 0.2 VAF | deeper coverage; a mosaic-aware caller | Mutect2 (Apache-2.0) in tumour-only mode, DeepVariant (BSD-3) | dilution series | L | P2 |
| Low-frequency / subclonal | MISSING (out of germline scope) | — | — | — | — | — | — | P3 |
| Compound heterozygosity, phase-aware | PARTIALLY IMPLEMENTED; REQUIRES VALIDATION (`engines/family/`, workflow `family` supplementary) | GT and PS are not parsed (`vcf_parser.py`); PM3/BP2 are stubs | In-trans evidence from parents or read-backed phase | trio VCFs or a phased VCF | WhatsHap (MIT) for read-backed phasing | in-cis / in-trans / unknown cases | M | P0 |
| Trio / family / de novo | PARTIALLY IMPLEMENTED; REQUIRES VALIDATION (`engines/family/`; observations only, no ACMG criterion applied) | PS2/PM6/PP1/BS4 can never fire | Joint calling or gVCFs; PED input | parental samples | slivar (MIT), GATK CalculateGenotypePosteriors (Apache-2.0) | GIAB Ashkenazi trio (HG002/3/4) | L | P0 |

### 3.2 Genome-wide analysis

| Capability | Status | Existing | Missing | Data | Tools | Tests | Cx | Pri |
|---|---|---|---|---|---|---|---|---|
| ROH | PARTIALLY IMPLEMENTED; RESEARCH ONLY (registry layer `roh`, stored per case, clinician report under the research banner, never shown to the patient); REQUIRES VALIDATION | `engines/genome_wide/roh.py` + `adapter.py` (PLINK-style) | Validation of thresholds; exome support | — | bcftools roh (MIT option) as a second method | known consanguineous samples | S | P2 |
| UPD | PARTIALLY IMPLEMENTED (isodisomy pattern flag) | `roh.py` | Heterodisomy needs a trio | trio | UPDio (licence unverified) | trio UPD cases | M | P2 |
| Aneuploidy | PARTIALLY IMPLEMENTED; RESEARCH ONLY (registry layer `aneuploidy`; input from kim's idxstats artefact or the case) | `engines/genome_wide/aneuploidy.py` + `adapter.py` (idxstats screen) | Validation of thresholds; sex chromosomes | euploid control baseline | — | known trisomies | S | P2 |
| Copy-neutral LOH | PARTIALLY IMPLEMENTED (via ROH) | `roh.py` | Allele-balance segmentation | — | — | — | M | P3 |
| Chromosomal abnormalities (translocations, large rearrangements) | MISSING | BND pairing in `structural.py` | Detection and interpretation | — | Delly | — | L | P3 |
| Contamination | MISSING; being built (`engines/sample_qc/`) | adapter contamination only | Estimate from allele balance | population AF | VerifyBamID2 (MIT) as the reference method | titration series | M | P0 |
| Sample identity / swap | MISSING; being built | VCF sample name equals `@RG SM` only | Fingerprint concordance | lab SNP panel | somalier (MIT) | swapped-sample tests | M | P0 |
| Genetic sex check | MISSING; being built | — | X heterozygosity, Y depth | — | somalier / peddy (MIT) | XX/XY/XXY samples | S | P0 |
| Relatedness | MISSING; being built (KING-robust) | — | — | — | somalier | known pedigrees | M | P1 |

### 3.3 Interpretation and evidence

| Capability | Status | Existing | Missing | Notes | Cx | Pri |
|---|---|---|---|---|---|---|
| ACMG/AMP | IMPLEMENTED | `acmg_rules.py`: 16 criteria can fire; BP6 is reported but not scored; 11 can never fire (PS2, PS4, PM3, PM6, PP2, PP5, BS2, BP2, BP5, PP1, BS4) | Family, phase, constraint and case-level criteria | `ACMG_CRITERIA_COVERAGE.md` says 9 never fire; the code shows 11 (PP1/BS4 too) | — | — |
| PM2 strength | **Owner decision** | Fixed at Moderate (`acmg_rules.py` `_STRENGTH`) | ClinGen SVI recommends PM2_Supporting under the points system | Changing it changes classifications, so it is not changed here | S | P0 decision |
| PP3/BP4 calibration | **Owner decision** | Supporting only; uncalibrated Enformer/Borzoi can trigger PP3/BP4 on non-missense variants | Pejaver-calibrated strengths; restrict uncalibrated models to context only | Classification risk | M | P0 decision |
| Gene–disease validity | PARTIALLY IMPLEMENTED | ClinGen (CC0); Orphanet as annotation only | GenCC (licence unverified); inheritance mode is parsed but unused | OMIM removed (licence) | M | P1 |
| HPO phenotype prioritisation | PARTIALLY IMPLEMENTED | `case_prioritization.py` (gene-level Jaccard); PP4 by exact overlap | Information-content similarity, disease-level matching, inheritance fit | Exomiser is AGPL; LIRICAL is non-commercial (**BLOCKED BY LICENCE**) | M | P1 |
| Gene constraint (pLI/LOEUF) | MISSING | — | gnomAD constraint (CC0) | Unlocks PP2, PVS1 HI context, case ranking | S | P1 |
| Regulatory / non-coding | PARTIALLY IMPLEMENTED | Enformer/Borzoi/MMSplice scores | Promoter/enhancer/UTR annotation; calibration | ENCODE cCREs (open) | M | P2 |
| Reclassification / evidence updates | PARTIALLY IMPLEMENTED | `compare_reports.py` (manual diff) | ClinVar release pinning; re-analysis trigger; per-variant evidence history | ClinVar is live with no release pinning, so reruns cannot be reproduced | M | P1 |
| Literature evidence | MISSING | — | PubMed/LitVar retrieval for reviewer triage | NCBI E-utilities (public domain); never used as an ACMG criterion automatically | M | P3 |
| Pathway / network | MISSING | — | Reactome (CC BY 4.0), STRING (CC BY 4.0) | Triage aid only | M | P3 |
| Genotype–phenotype correlation | PARTIALLY IMPLEMENTED (PP4) | — | — | — | M | P2 |
| Pharmacogenomics | Excluded by owner ruling 2026-09-10 | Removed; leftover ClinVar star-allele type labelled context only | Any future version needs its own registry layer, gate and owner reversal | Do not re-add | — | Gated |

### 3.4 Mitochondrial genomics

| Capability | Status | Existing | Missing | Tools | Cx | Pri |
|---|---|---|---|---|---|---|
| Heteroplasmy (including low level) | IMPLEMENTED BUT NOT INTEGRATED; REQUIRES VALIDATION | `engines/mitochondrial/` | chrM pileup in production (kim stage being built); bridge call | Mutect2 mito mode / mutserve (MIT) as cross-checks | S | P1 |
| Haplogroup | MISSING | — | Classifier and PhyloTree data | HaploGrep3 (MIT; PhyloTree data terms unchecked) | M | P2 |
| mtDNA deletions / duplications | MISSING | — | Split-read detection | MitoSAlt (licence conflicting), eKLIPse **AGPL** | L | P2 |
| NUMT handling | MISSING (limitation recorded) | — | NUMT-aware realignment or a known-NUMT mask | — | M | P2 |
| mtDNA population / clinical databases | PARTIALLY IMPLEMENTED | gnomAD-mt | MITOMAP / HelixMTdb (**BLOCKED BY LICENCE**) | — | — | — |

### 3.5 Other omics

| Capability | Status | Existing | Missing | Blockers | Cx | Pri |
|---|---|---|---|---|---|---|
| Repeat expansions | IMPLEMENTED BUT NOT INTEGRATED | `engines/repeat_expansion/` (reads ExpansionHunter VCFs) | Genotyping | ExpansionHunter **BLOCKED BY LICENCE** (PolyForm Strict); open alternatives STRling (MIT), GangSTR (GPL-2, separate binary); thresholds await director sign-off | M | P1 |
| RNA splicing from reads | IMPLEMENTED BUT NOT INTEGRATED | `engines/rna/junctions.py` | Alignment step; artefact model | FRASER **BLOCKED BY LICENCE** (CC BY-NC); RNA cohorts **BLOCKED BY DATA** | L | P2 |
| Expression outliers | IMPLEMENTED BUT NOT INTEGRATED | `engines/rna/expression.py` (robust z; cohort of at least 50) | Confounder control | OUTRIDER **BLOCKED BY LICENCE**; reference cohort **BLOCKED BY DATA** | L | P2 |
| Differential expression | MISSING (not a diagnostic use case) | — | — | — | — | P3 |
| Gene fusions | IMPLEMENTED BUT NOT INTEGRATED | `engines/rna/fusions.py` (Arriba/STAR-Fusion) | — | Mostly oncology | S | P3 |
| RNA-based variant interpretation | MISSING by design | RNA observations never write ACMG criteria | ClinGen SVI RNA guidance as an owner-approved ruleset | — | M | P2 |
| DNA methylation, imprinting | IMPLEMENTED BUT NOT INTEGRATED | `engines/methylation/` | Lab regions and ranges | **BLOCKED BY DATA** (lab controls); MS-MLPA comparator | M | P2 |
| Episignatures | MISSING | — | — | EpiSign is a proprietary service (**BLOCKED BY LICENCE**) | XL | P3 |
| Long-read data | MISSING | modkit input only | minimap2, Clair3/DeepVariant, Sniffles2 | open licences; PacBio tools (TRGT, pbsv) are platform-restricted | XL | P2 |

### 3.6 Technical capabilities

| Capability | What it adds | Existing | Licence | Integration complexity | Pri |
|---|---|---|---|---|---|
| Open SV/CNV callers (Delly, GATK-gCNV, CNVpytor) | Detection for the CNV/SV layers | none | BSD-3 / Apache-2.0 / MIT | M–L (new kim stages, image size) | P1 |
| Open STR caller (STRling, GangSTR) | Repeat genotyping without ExpansionHunter | none | MIT / GPL-2 (separate binary) | M (needs a parser in `engines/repeat_expansion`) | P1 |
| QC tools (somalier, VerifyBamID2, mosdepth) | Reference methods for the sample-QC engine | none | MIT | S each | P1 |
| Phasing (WhatsHap) | Read-backed phase for compound heterozygosity and MNVs | none | MIT | M | P1 |
| Reference resources | Pinned GRCh38 analysis set with known checksums | The full-file sha256 is recorded but never compared with a known value | — | S | P1 |
| Transcript resources | MANE (geper), RefSeq GFF3 (kim) | present | NCBI public domain | — | — |
| Population data | gnomAD r4 / r2.1 / mt | present | CC0 | gnomAD-SV and constraint: S–M | P1 |
| Clinical evidence | ClinVar (live), ClinGen | present | public / CC0 | Release pinning: M | P1 |
| CADD / REVEL in kim's full-mode classifier | PP3/BP4 thresholds in `kim_pipeline/pipeline/acmg/classifier.py` | Not on the clinical path, which runs vcf_only and uses GEPER's ACMG | **Non-commercial** | Decision: remove or license before any full-mode use | P0 decision |
| Workflow orchestration | Stage chaining, checkpoint and resume | kim checkpoints with digest-bound resume; the bridge has no checkpoint | — | Nextflow (Apache-2.0) / Snakemake (MIT) are a rewrite, not recommended now | P3 |
| GPU acceleration | Faster model inference and calling | CUDA checks in geper models; the hyena-dna image only | Parabricks: NVIDIA agreement, unread | M | P3 |
| Scalable storage | Large BAM/CRAM handling, object storage | Local volumes; S3 Object Lock for final artefacts only, never tested against a real bucket | — | M | P2 |
| Duplicate ACMG engines | kim `pipeline/acmg/classifier.py` and geper `acmg_rules.py` | both exist | — | Retire kim's in favour of GEPER's (owner decision) | P2 |

## 4. Prioritised roadmap

Foundational work comes first: it unblocks several downstream analyses at once.

| Milestone | Deliverable | Unblocks | State |
|---|---|---|---|
| M1 | Workflow runner and analysis manifest | Every engine in production | **Done** (`engines/workflow.py`) |
| M2 | Sample-QC engine (sex, contamination, identity, relatedness, Ti/Tv) and its gate in the unified report | Clinical safety for every layer; trio analysis | **Done** (not validated); per-case inputs through the bridge outstanding |
| M3 | Kim genomic-extensions stage (chrM pileup, idxstats, bcftools stats) | Mitochondrial, aneuploidy, sample-QC inputs in production | **Done** (not validated) |
| M4 | Clinical storage of layer documents (migration 0026) and clinician read API | Layers visible to clinicians, tenant-isolated | **Done** (not validated); worker path does not yet produce documents |
| M5 | Family / phase engine (de novo, compound heterozygosity, Mendelian checks) | PS2/PM6/PM3/BP2 *evidence for reviewers* | **Done** as a workflow supplementary analysis; bridge does not yet accept per-case PED/parental VCFs |
| M6 | Bridge wiring: kim extensions → analysis manifest → runner → `genomic_results/` → worker storage | End-to-end integration | Bridge → runner → `genomic_results/` **done**; worker storage with M4 |
| M7 | Layer documents covered by approval (`content_hash` version 2) and a unified-report PDF through the renderer | Sealed multi-layer reports | Next |
| M8 | Patient view behind the database release predicate | Patient report | After M7 |
| M9 | GIAB concordance run and first `docs/validation/` report | First analytically validated layer | Needs data |
| M10 | Open callers: Delly / GATK-gCNV / STRling as kim stages | CNV, SV and STR detection | Needs image changes |
| M11 | gnomAD constraint and gnomAD-SV, ClinVar release pinning | PP2 context, CNV population evidence, reproducibility | — |

## 5. Owner decisions

Decided by the owner (implemented unless marked otherwise):

1. PM2 stays Moderate pending clinical review (no code change).
2. **Uncalibrated Enformer/Borzoi predictions never trigger PP3/BP4** (implemented: `ACMGRuleEngine._ensemble_models_all_calibrated`; a model that is uncalibrated or reports no calibration status contributes nothing; the raw score stays visible in the AI-model section).
3. CADD/REVEL stay outside the clinical and commercial paths until licensing is resolved (no code change; kim full-mode classifier unchanged and not a clinical path).
4. Genetic sex is not displayed by default (implemented: `show_genetic_sex` opt-in in the report gate).
5. ROH/UPD and aneuploidy are registry layers, research-only until validated (implemented: layer ids `roh` and `aneuploidy`; ordered like any layer; a threshold whose source is the engine's own engineering default makes the layer `unavailable`, never negative; mosaicism and family stay supplementary).
6. Repeat thresholds need laboratory-director sign-off; the Riggs transcription needs independent clinical review (external sign-off, open).
7. chrM quality floors stay 20/20 as configurable defaults pending laboratory confirmation.

Still open: the data-protection decision for any LLM explainer tier (D-AI-1).

## 6. Documentation that disagrees with the code

| Document | Says | Code |
|---|---|---|
| `geper/pipeline/raw_input_validator.py:6-12` | Alignment and calling are "not implemented anywhere" | kim_pipeline implements both |
| `kim_pipeline/.../runner.py:11` | "BWA-MEM or Minimap2" | minimap2 is removed from the image |
| `ACMG_CRITERIA_COVERAGE.md` | 9 criteria never fire | 11 never fire (PP1/BS4 also); several line citations have drifted |
| `clinical/final_report.py:9-10` | The slim image lacks the renderer | `Dockerfile.slim` ships the renderer closure |
| `clinical/genome_endpoints.py:55` | CNV/SV are "not_assessed; none is computed" | The Phase 2 map routes serve stored call sets |
| `shared/genomic_result.py:6-7` | "nothing imports this module" | The engines, the explainer and the unified report do |
| caller manifest `command` | Always `freebayes …` | `freebayes-parallel` may have run (`variant_calling/stage.py:108-115`) |
