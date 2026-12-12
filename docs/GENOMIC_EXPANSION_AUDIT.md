# GEPER genomic expansion: repository audit, capability gap report and phased plan

Status: **Phase 1 deliverable (audit) and Phase 2 deliverable (prioritisation)**. Planning only. No code, schema, pipeline or
report behaviour was changed to produce this document. Nothing here is a clinical validation, and no capability listed as
"planned" may be described as supported until it passes the validation gate in §6.

Audit date: 2026-12-08. Branch: `claude/geper-genomic-expansion-qwubkr`, based on `4372231`.

Method: I read the modules named below and checked the citations; I did not infer behaviour from grep hits. Where this
document repeats a finding from an existing audit (`docs/BIJ_AI_CAPABILITY_AUDIT.md`, `docs/MTDNA_EVIDENCE.md`,
`docs/GENOME_ANALYSIS_PHASE2.md`), it cites that audit and does not restate it as new.

Baseline tests run in this environment (Python 3.13; CI runs 3.12):

| Suite | Result |
|---|---|
| `clinical/tests/test_genome_structural.py`, `test_genome_analysis.py` | 183 passed |
| `geper/tests/test_mtdna_population_evidence.py`, `test_mtdna_compartment_gate.py` | 76 passed, 197 subtests passed |

---

## 0. Two findings that change the brief

1. **Two of the five requested capabilities already exist in part.** Mitochondrial evidence (gnomAD-mt population criteria
   and heteroplasmy context) and CNV/SV ingestion, storage, validation and visualisation are both implemented and tested.
   Phase 3 is therefore an **extension** of existing modules, not a new build. Rebuilding either would duplicate working,
   reviewed code. That is forbidden by the brief, and it would discard the existing tenant-isolated `call_sets` storage
   (migration 0010).
2. **"Bij AI" is the name of the combined platform, not an AI assistant.** `docs/BIJ_AI_CAPABILITY_AUDIT.md` §0 records
   the owner's ratification that "Bij AI" names geper/ + kim_pipeline/ + bridge/ together. The repository has **no
   language model of any kind**: no anthropic, openai, langchain or ollama import, and no text generation. The two "AI"
   components are:
   - pretrained embedding models used as evidence inputs (HyenaDNA, Evo2, RNA-FM, ESM-2, AlphaMissense in geper/;
     DNABERT-2 and ESM-2 in `kim_pipeline/pipeline/ai/engine.py`, which is weighted 0.10 and marked
     `is_exploratory_only`);
   - a deterministic explainer, `geper/pipeline/explainability_engine.py`, which reorganises existing results into 14
     views and adds no new scoring or evidence lookups.

   Requirement 4 ("expand BIJ AI to explain findings, retrieve references, assist clinicians") is therefore a **new
   component**, and choosing where it runs is a data-protection decision (§5, D-AI-1).

---

## 1. What exists today (inventory)

### 1.1 Processing chain

| Step | Where | Notes |
|---|---|---|
| FASTQ → QC → alignment → small-variant calling | `kim_pipeline/pipeline/orchestration/runner.py:463` | Aligner: bwa / bwa-mem2 / minimap2 (`alignment/stage.py:119-150`). Caller: **FreeBayes only** (`variant_calling/stage.py`), then `bcftools norm`. Writes `caller_manifest.json`. |
| Bridge | `bridge/combined_pipeline.py` | Runs Kim `--mode vcf_only`, establishes the build (**GRCh38 only**, `bridge/assembly_identity.py:31`), derives a validated caller manifest, then runs `geper/main.py`. |
| Interpretation | `geper/pipeline/orchestrator.py:849` (`GeperPipeline.run`), `_process_variant` (:1722) | Per-variant evidence stages, then ACMG engine, confidence, conflicts, prioritisation and explainability. |
| Submission and recording | `geper/api/submission_worker.py`, `clinical/data_access.py` (`record_pipeline_result`) | One transaction; VCF re-hashed; duplicate key blocks double-recording. |
| Review and release | `clinical/data_access.py` (`submit_for_review` → `approve_report` → `release_report`) | Release to the portal at most once (migration 0009). |

**Inputs accepted.** `.vcf` / `.vcf.gz` (geper) and FASTQ (Kim). Not accepted: BAM, CRAM, gVCF, RNA-seq, methylation calls.

**Small-variant parser** (`geper/pipeline/vcf_parser.py`). Handles SNV, insertion, deletion and MNV, and splits
multi-allelic records. Skips symbolic ALTs (`<DEL>` …), breakends, `*`, IUPAC codes and malformed alleles, and counts
every skip in `unanalysed_summary`.

### 1.2 Capability inventory against the five requested layers

| Layer | Implemented | Not implemented |
|---|---|---|
| **A. Structural variants / CNV** | Ingestion of an **external** caller's VCF: `clinical/genome_analysis/structural_vcf.py` (`<DEL> <DUP> <CNV> <CNn> <INV> <INS> <BND> <TRA>`, bracket breakends). Operator-declared assembly checked against the header. Per-record status: detected / uncertain / unsupported / invalid. Immutable storage with caller approvals and lifecycle: migration 0010 (`caller_approvals`, `call_sets`, `call_set_events`). Chromosome map: `visualization.py`, `frontend/chromosome-explorer/`. Clinician API: `clinical/genome_endpoints.py`. Golden fixtures: `clinical/tests/golden/structural_vcf_v1/`. | **Detection** (no SV/CNV caller in Kim). **Interpretation**: no ClinGen/ACMG CNV scoring (Riggs et al. 2020), no gene-overlap annotation, no population SV frequency. Call sets are **not** in the interpretation JSON or the clinical PDF. Karyotype is always `not_assessed` (by design). |
| **B. Mitochondrial** | `geper/pipeline/mtdna/population.py`: gnomAD v3.1 chrM snapshot (integrity-checked), McCormick 2020 PM2_Supporting / BA1 / BS1. Heteroplasmy **context** from the VCF allele fraction (homoplasmic ≥ 0.95, heteroplasmic 0.10–0.95, low < 0.10). Compartment gate in `acmg_rules.py`: PVS1, PP3, BP4 and BP7 inapplicable; protein criteria gated for tRNA/rRNA genes. Per-finding mtDNA disclaimer. | **Low-level heteroplasmy detection in the in-house path.** FreeBayes runs diploid with `--min-alternate-fraction 0.2` (`freebayes_runner.py:66`, `kim_pipeline/config/default.yaml:128`), so chrM calls below 20% heteroplasmy are **never produced** by Kim. Only an external VCF can supply them. No haplogroup assignment. MITOMAP and HelixMTdb blocked (`docs/MTDNA_EVIDENCE.md`). No mt in-silico predictors (MitoTIP, APOGEE, HmtVar). No large mtDNA deletion detection. Known pathogenic variants (m.3243A>G, m.11778G>A) correctly remain VUS on population evidence alone. |
| **C. Repeat expansions** | **Nothing.** "CAG" appears only in codon tables. Every negative report already says repeat expansions "are not excluded" (`geper/report/negative_result.py:55-60`). | Everything: STR genotyping, a locus catalogue, normal / intermediate / premutation / full-mutation thresholds, interpretation. |
| **D. RNA** | Splicing **prediction from DNA** only: MMSplice → PP3/BP4/BP7; SpliceFormer and SpliceBERT → BP7 only, uncalibrated; SPiP unwired. SpliceAI was deliberately excluded for licence reasons (CC BY-NC), OpenSpliceAI likewise (GPL-3.0). `kim_pipeline/pipeline/rna/transcript.py` is a GFF3/GTF **annotation** parser, not RNA analysis. `geper/pipeline/rna_generator.py` only converts T→U for RNA-FM. | RNA-seq alignment, expression outliers, aberrant splicing from reads, allele-specific expression, fusion detection. No tool for any of these is installed (`Dockerfile`: bwa, samtools, bcftools, tabix, freebayes only). |
| **E. Epigenetic** | **Nothing.** I searched for bisulfite, bismark, methyl, CpG, episignature, imprint and epigen and found zero matches. | Everything. |

### 1.3 Shared infrastructure that new engines must reuse

| Need | Existing component | Reuse |
|---|---|---|
| Caller provenance | `shared/caller_manifest.py` (`geper-caller-manifest/1`: binary sha256, reference sha256, command, VCF sha256, optional HMAC) | Generalise as the input manifest for every engine. Do not invent a second manifest format. |
| Approved-tool registry | migration 0010 `caller_approvals` (propose by Administrator, approve/retire by Approver; `record_class IN ('cnv','sv')`) | Widen `record_class` through a new migration to cover `mt`, `str`, `rna`, `methylation`. This is the existing mechanism for "never mark supported until validated". |
| Evidence-source provenance | `geper/pipeline/provenance.py` (`DataSourceProvenance`), `database_manifest.py` (checksum-verified offline caches; **not yet wired into the orchestrator**) | Every new reference dataset (catalogues, population SV, dosage) goes through these. |
| Negative / uncertain wording | `geper/report/negative_result.py` (4 outcomes; a missing fact never yields a clean negative), `findings_classification.py` (P/LP, VUS, B/LB and unclassified kept distinct) | Extend the same fail-closed rule to each layer. |
| Gene dosage | ClinGen dosage-sensitivity file already loaded (`geper/pipeline/clingen/provider.py:110-143`) | Direct input to CNV scoring (Riggs 2020 sections 2–3). |
| Transcripts | MANE (`geper/pipeline/mane/`), Ensembl index | Gene overlap for CNV/SV, exon structure for RNA splicing calls. |
| Literature | `geper/utils/ncbi_eutils.py` (rate-limited E-utilities client) | Citation retrieval for the AI explainer. |
| Tenant isolation | Migrations 0021/0022 (database-authenticated tenant, deny-by-default RLS on org-scoped tables) | Every new table must be org-scoped and covered by `test_verify_data11_tenant_matrix.py`-style tests. |
| Readiness scoring | `VALIDATION_READINESS_RUBRIC.md` (evidence tiers A–D; D1 analytical/clinical validation currently 0) | The validation gate in §6 uses the same tiers. |

### 1.4 Gaps in shared infrastructure that block a unified report

1. **No "not tested" state.** The vocabulary has `StageStatus.NOT_RUN` per stage, `not_evaluated` per criterion,
   `not_assessed` for karyotype and `analysis_incomplete` per run. Nothing says "this assay or layer was not performed for
   this patient". Requirement 5 needs five distinct section states; today only three can be expressed, and inconsistently.
2. **The main results JSON has no versioned schema** (only `geper_version`). Sub-documents are versioned
   (`geper-negative-result/1`, `geper-findings-classification/1`). Adding layers to an unversioned document risks silently
   breaking consumers (`export_lims.py`, the clinical DB, the frontend).
3. **No capability registry.** Which layers are validated is spread across prose documents. Nothing in the code can refuse
   to render an unvalidated layer.
4. **CNV/SV results are not joined to the interpretation run.** They live in `call_sets` keyed by `sequencing_run_id`;
   the report builder never reads them.
5. **The build policy is split.** The engine accepts GRCh37 and GRCh38, the bridge accepts GRCh38 only, the clinical store
   needs a literal `##assembly=`, and Kim only warns. New engines should be **GRCh38-only** at first (the chrM rCRS
   coordinates already assume it), with the refusal made explicit.

---

## 2. Unified engine architecture (design)

> **Implemented in Step 1 (2026-12-08), with two changes from the design below; see `docs/GENOMIC_RESULT_FORMAT.md`.**
> 1. The names are `geper-genomic-result/1` in `shared/genomic_result.py`, and the registry is `shared/analysis_registry.py`.
> 2. The registry keeps implementation (`implemented` / `partially_implemented` / `missing`) and validation
>    (`not_validated` / `analytically_validated` / `clinically_validated`) as two separate axes, instead of the single
>    combined state in 2.2.
>
> The sections below are kept as the original design record.

### 2.1 Engine contract: `geper-engine-result/1`

Every analysis engine (existing small-variant, SV/CNV, mt, STR, RNA, methylation) produces one document of this shape.
Pure stdlib, defined once in `shared/engine_contract.py`, because `shared/` is already importable from every tree,
including the slim clinical image.

```
schema_version        "geper-engine-result/1"
engine                {id, version, ruleset_version}           e.g. {"str", "0.1.0", "str_catalogue/1"}
analysis_type         small_variant | structural | mitochondrial | repeat_expansion | rna | methylation
capability_state      from the registry at run time (2.2); copied in, never computed by the engine
assembly              "GRCh38" (refused otherwise, with a reason)
inputs                [caller-manifest-style records: name, sha256, size, producing tool + version + binary sha256]
qc                    {metrics: [{name, value, threshold, threshold_source, verdict}], verdict: pass|fail|not_assessed}
section_state         positive | negative | uncertain | unavailable | not_tested     (2.3)
findings              [{id, locus, call (engine-specific, typed), call_status: detected|uncertain|unsupported|invalid,
                        classification (only if a validated ruleset produced it), evidence: [{source, release, hash, detail}],
                        raw_record}]
analysed_scope        regions / loci / genes actually assessed, with coverage
unanalysed_scope      what was in the assay but could not be assessed, with a reason per item
limitations           fixed text owned by the engine + run-specific text
provenance            DataSourceProvenance records for every reference dataset used
```

Rules that every engine's tests must assert:

- A missing fact can never produce `negative`. This is the `negative_result.py` rule, applied per layer.
- `uncertain` is never rendered as `negative` or `positive`.
- Only `FILTER=PASS` (or the engine's equivalent) can be `detected`. This is the existing `structural_vcf` rule.
- Records are never merged, repaired or reordered. Raw input text is kept.
- An engine never writes to another engine's classification. **Small-variant ACMG logic is untouched.**

### 2.2 Capability registry

`shared/capability_registry.py` holds a static, reviewed table, one row per `(analysis_type, engine_version,
ruleset_version)`. Each row has a `capability_state` and the evidence for it:

| State | Meaning | Report behaviour |
|---|---|---|
| `not_implemented` | No engine | Section shows "not tested" only if the order requested it; otherwise absent. |
| `implemented_unvalidated` | Code and tests exist; Tier A/B engineering tests only | **Never rendered in a clinical report.** Research JSON only, watermarked. |
| `analytically_validated` | Benchmark against a truth set passed the predefined acceptance criteria (§6) | Rendered with its limitations once the clinical owner signs the validation report. |
| `clinically_validated` | Plus a clinical-concordance study signed by the laboratory director | Rendered. |

A row moves up only by a committed change to the registry that cites a validation report in `docs/validation/`. A test
fails if a row cites a missing file. At run time the registry is combined with the per-organisation approval of the
producing tool (`caller_approvals`, widened). Both must allow it.

### 2.3 Section states in the unified report

| State | Condition |
|---|---|
| `positive` | ≥ 1 finding classified at the reporting threshold by a validated ruleset |
| `negative` | Engine ran, QC passed against **explicitly configured** thresholds, analysed scope stated, no reportable finding |
| `uncertain` | Findings exist but none can be classified (VUS, intermediate alleles, non-PASS calls, outliers without a validated ruleset) |
| `unavailable` | Testing was ordered or attempted but could not be assessed: QC fail, missing input, engine error or unvalidated capability |
| `not_tested` | The layer's assay was not performed for this sample |

A unified report lists every layer once. A layer is rendered in full only for the first three states. `unavailable` and
`not_tested` render as a single line with the reason, which satisfies "clearly distinguish" without showing results that
were never validated.

### 2.4 Code placement

| Component | Location | Reason |
|---|---|---|
| Contract, registry | `shared/` | Importable everywhere, pure stdlib, already in the slim image path. |
| SV/CNV interpretation | `clinical/genome_analysis/` (extend) | Ingestion already lives here; keep one home. |
| mtDNA extensions | `geper/pipeline/mtdna/` (extend) | Existing module and tests. |
| New engines (STR, RNA, methylation) | `geper/engines/<type>/` | Modular install: each with its own `requirements-<type>.txt`, optional extra, own tests directory and import guard. |
| Tool runners (callers) | `kim_pipeline/pipeline/<type>/` | Matches the existing FASTQ→VCF split. Each writes a caller manifest. |
| Storage | New migrations `00NN_engine_results.sql` | Generalise `call_sets` to all layers (org-scoped, immutable, lifecycle events), not one table per layer. |
| Unified report | `geper/report/unified_report.py` + JSON section | Reads engine results. **Does not modify** `clinical_report_builder.py`'s small-variant sections. |

---

## 3. Gap analysis and plan, per layer

Licensing note for every tool and dataset named below: the repository already excluded SpliceAI (CC BY-NC) and OpenSpliceAI
(GPL-3.0). Each candidate must pass `geper/LICENSE_AUDIT.md` / `DATA_SOURCE_LICENSE_AUDIT.md` **before** adoption. Tools are
listed as candidates, not decisions, and **no licence below has been verified in this audit**.

### 3.A Structural variants and CNV — Phase 3a

| Item | Detail |
|---|---|
| Existing | Ingestion, validation, storage, map, API (§1.2). |
| Gap 1: interpretation | ClinGen/ACMG CNV technical standard (Riggs et al. 2020, Genet Med 22:245) point-based scoring for copy-number loss and gain. Inputs: gene content (MANE), ClinGen dosage HI/TS scores (**already loaded**), ClinGen recurrent regions, overlap with established benign CNVs, population frequency. Criteria needing case or segregation data stay `not_evaluated`, as in the SNV engine. |
| Gap 2: report join | Read validated `call_sets` for the run into an engine result. Render the SV/CNV section (§2.3). |
| Gap 3: detection | In-house calling from Kim BAMs. Candidates: CNVkit or GATK gCNV (exome/panel CNV), Manta or Delly (SV). Needs a panel-of-normals for CNVkit/gCNV, which is a data dependency. **Deferred** until truth data exists; external-caller ingestion remains the supported path. |
| Reference data | ClinGen dosage (have), ClinGen recurrent CNV BED, gnomAD-SV v4 sites (population), MANE (have), ClinVar SV records (have the client). DGV and DECIPHER are licence-dependent. |
| Truth sets for validation | GIAB HG002 SV v0.6 (GRCh37) and the T2T-based HG002 Q100 SV benchmark (GRCh38); ClinGen's own scored CNV examples from Riggs 2020 supplementary data for the classifier. |
| Tests | Golden classification per Riggs worked example; a property test that the score never exceeds the evidence; tenant matrix for any new table; "no call ≠ normal" regression. |
| Known limitations | Breakpoint imprecision; no phasing; translocations are not interpreted (no gene-fusion consequence without RNA); karyotype is never inferred. |

### 3.B Mitochondrial — Phase 3b

| Item | Detail |
|---|---|
| Existing | Population criteria, heteroplasmy context, compartment gate (§1.2). |
| Gap 1: low-level heteroplasmy detection | A dedicated chrM calling step in Kim. Candidate: GATK Mutect2 `--mitochondria-mode`, with the standard shifted-reference realignment for the control region. Emits AF per variant and writes a caller manifest. FreeBayes chrM calls are excluded from mt interpretation once this is available, so the two callers' outputs are never mixed. |
| Gap 2: haplogroup | Candidate: HaploGrep3 with PhyloTree 17 / 17.2. This turns `hap_defining_variant` from context into a decision input (McCormick 2020), behind its own ruleset version. |
| Gap 3: mt in-silico predictors | MitoTIP (tRNA) and APOGEE2 / HmtVar. Availability and licence unverified. PP3/BP4 stay inapplicable until then. |
| Gap 4: large mtDNA deletions | Candidates: MitoSAlt / eKLIPse. Needs deep chrM coverage; probably long-range-PCR or WGS only. |
| Blocked, needs a human | MITOMAP export under its terms; HelixMTdb availability (`docs/MTDNA_EVIDENCE.md`). |
| Truth data | Published mtDNA heteroplasmy benchmark mixtures (for example HG002/HG003 dilution series); McCormick 2020 pilot variants for the interpretation side. |
| Tests | Heteroplasmy calling at 1/2/5/10/20% with synthetic reads (limit of detection); a test that the chrM caller and FreeBayes calls are never merged; haplogroup golden cases; the existing `TestPopulationEvidenceAloneNeverReachesPathogenic` stays green. |
| Known limitations | Tissue specificity (blood under-represents some heteroplasmies, such as m.3243A>G, which declines in blood with age); NUMT contamination; maternal-inheritance data is not available to the engine. |

### 3.C Repeat expansions — Phase 4

| Item | Detail |
|---|---|
| Existing | None. |
| Feasibility | Short-read STR genotyping is reliable for repeats shorter than the read length and for flagging expansions beyond it. Exact sizing of large expansions (FMR1 full mutation, C9orf72, DMPK) **is not achievable from short reads**, and the clinical standard is repeat-primed PCR / Southern blot. The engine must therefore report *estimated* size ranges and "expansion suspected, confirm by orthogonal method", never a definitive size beyond read length. |
| Engine design | Catalogue-driven. A versioned locus table holds locus, gene, motif, GRCh38 coordinates, inheritance and normal / intermediate / reduced-penetrance / full-penetrance thresholds, each with its source citation. Starting set: HTT, FMR1, C9orf72, DMPK, ATXN1/2/3/7, CACNA1A, FXN, AR, PPP2R2B, TBP, CNBP, RFC1 (biallelic AAGGG). |
| Callers (candidates, licence to verify) | ExpansionHunter (Illumina; **check the current licence, which may restrict commercial use**); GangSTR; STRling (off-catalogue); TRGT (PacBio long reads). |
| Reference data | STRchive (catalogue with thresholds); gnomAD STR allele distributions; GeneReviews for thresholds (cite per locus). |
| Truth data | Coriell reference materials with known repeat sizes (for example the GeT-RM characterised HTT / FMR1 / C9orf72 panels). |
| Tests | Threshold boundary tests at every catalogue cut-off (n-1, n, n+1); "beyond read length" can never yield an exact size; a missing-coverage locus is `unavailable`, never `negative`. |
| Known limitations | Mosaicism; somatic instability; AGG interruptions (FMR1) not assessed; PCR-free WGS required for reliable results. |

### 3.D RNA — Phase 5a

| Item | Detail |
|---|---|
| Existing | DNA-based splice *prediction* only. |
| Feasibility constraint | Outlier methods (OUTRIDER for expression, FRASER for splicing) need a **cohort** of ~50 or more samples processed identically from the same tissue, or a matched reference such as GTEx (with batch caveats). A single patient RNA-seq sample cannot be analysed for outliers on its own. This is the largest data dependency in the plan. |
| Engine design | (1) Alignment: STAR two-pass, GRCh38 + GENCODE/MANE. (2) Targeted splice evidence: read-level junction counts at the patient's own DNA VUS (exon skipping, intron retention, cryptic sites), reported as observations. This feeds a future PVS1/PS3 RNA path only after a ClinGen-SVI RNA guidance ruleset is implemented and validated. (3) Expression and splicing outliers (OUTRIDER / FRASER2) when a cohort exists. (4) Fusions (STAR-Fusion or Arriba; licences to verify). Fusions are mainly oncology and are out of the germline-diagnostic scope unless the owner decides otherwise. |
| Reference data | GENCODE/MANE (have MANE), GTEx v8/v10 junction and expression references (licence/dbGaP terms to verify), a fusion artefact blacklist. |
| Truth data | Published diagnostic RNA-seq cohorts with confirmed splice defects; synthetic spike-ins for junction calling. |
| Tests | Junction-count determinism; a test that a splice observation never writes an ACMG criterion before the ruleset is registered; the tissue-of-origin field is mandatory. |
| Known limitations | Tissue-specific expression (a gene not expressed in blood or fibroblasts cannot be assessed, so it is `unanalysed_scope` per gene); NMD masks transcripts; cohort dependency. |

### 3.E Epigenetic / methylation — Phase 5b

| Item | Detail |
|---|---|
| Existing | None. |
| Feasibility | Clinically established uses are (a) imprinting-disorder loci (for example the H19/IGF2 and KCNQ1OT1 ICRs, SNRPN, MEG3) and (b) genome-wide episignatures. Validated episignature classifiers (for example EpiSign) are proprietary, and **no open validated classifier exists**, so (b) is research-only for the foreseeable future. |
| Engine design | Input: Bismark coverage files (bisulfite/EM-seq) or long-read modBAM via modkit summaries, chosen per assay. QC: bisulfite conversion rate, CpG coverage. Analysis: per-ICR methylation fraction against a reference range taken **from the laboratory's own controls**. No range is invented in code. |
| Reference data | Imprinting control region coordinates (GRCh38) with citations; laboratory control cohort. |
| Truth data | Samples with confirmed imprinting disorders, orthogonally tested by MS-MLPA. |
| Known limitations | Tissue specificity; mosaic epimutations; MS-MLPA remains the clinical comparator. |

---

## 4. Phase 2: prioritisation

Each dimension is scored 1–3 (3 = most favourable). The order follows the score, with dependencies first.

| Capability | Clinical value | Feasibility (code + tools) | Data available now | Order |
|---|---|---|---|---|
| Engine contract + capability registry + section states | Enabler (requirement 5) | 3: pure stdlib | 3: none needed | **1** |
| CNV interpretation (Riggs) + report join | 3: CNVs are a leading diagnostic class | 3: ingestion and dosage data exist | 2: Riggs examples are public; patient truth sets needed | **2** |
| mtDNA: dedicated chrM caller + haplogroup | 2 | 2: new Kim step | 2: public mixtures | **3** |
| Repeat-expansion engine | 3: HTT, FMR1, C9orf72 | 2: licence check is the risk | 2: Coriell / GeT-RM materials exist | **4** |
| BIJ AI explainer (deterministic first) | 2 | 3: extend `explainability_engine` | 3 | **5** (can run in parallel with 3–4) |
| In-house SV/CNV calling | 2 | 2 | 1: needs panel-of-normals | 6 |
| RNA targeted splice evidence | 2 | 2 | 1: no RNA data in repo | 7 |
| RNA outliers, fusions | 2 | 1: cohort required | 1 | 8 |
| Methylation imprinting loci | 1–2 | 2 | 1: needs lab controls | 9 |
| Episignatures | 2 | 1: no open validated method | 1 | Not planned |

---

## 5. BIJ AI explanation layer — Phase 6

### 5.1 Design

Two tiers. The first has no language model and can ship regardless of the provider decision:

1. **Deterministic explainer (extends `explainability_engine.py`).** Templated plain-language text for every finding and
   section state, generated only from fields in the engine results. It covers: what the finding is, which criteria fired
   and why, the confidence/QC level, what is missing (criteria `not_evaluated` with their reasons, `unanalysed_scope`),
   the guideline it was compared with (ACMG/AMP 2015, McCormick 2020, Riggs 2020, catalogue source), and the fixed
   limitation text. Citations come from `provenance` and the evidence lists, plus PubMed IDs already carried by ClinVar
   records.
2. **Optional language-model assistant (clinician-facing only, never patient-facing).** It answers questions about one
   report. Its context is **only** that report's JSON plus retrieved abstracts (E-utilities client). The output is a
   schema-constrained answer in which every sentence carries a pointer to a JSON path or a PMID. A post-check rejects any
   answer that:
   - mentions a variant, gene, class or number not present in the report;
   - uses diagnostic language ("confirms", "diagnosis of") for anything that is not a released P/LP finding;
   - proposes a different classification. The assistant may only say "a reviewer may wish to consider X evidence, which
     is not integrated".

   The assistant has **no write path**: no endpoint lets it modify a classification, a report or a review state. Every
   question and answer is audit-logged with the model id, the prompt hash and the report revision.

### 5.2 Decisions required before tier 2 (owner)

- **D-AI-1: data protection.** Sending report content to an external model provider transfers patient-linked data. It
  needs a legal basis, a data-processing agreement, a residency decision and tenant opt-in, or it must run on a
  self-hosted model. Until this is decided, only tier 1 is built.
- **D-AI-2: validation.** The assistant's outputs need their own evaluation set of clinician questions, scored for
  faithfulness and for refusals. Until that passes, tier 2 is `implemented_unvalidated` and hidden.

---

## 6. Validation gate (applies to every phase)

A layer moves past `implemented_unvalidated` only with a committed `docs/validation/<layer>_<version>.md` containing:

1. Intended use and scope (assay, tissue, variant types, size ranges).
2. A truth set with provenance, plus the acceptance criteria **fixed before the run**: sensitivity, precision, genotype or
   size concordance, limit of detection (heteroplasmy, mosaicism), reproducibility (replicates), and failure-mode handling.
3. A results table produced by a committed, re-runnable script (Tier A per `VALIDATION_READINESS_RUBRIC.md`).
4. Signatures from the clinical owner and laboratory director (the same two-person pattern as `caller_approvals`).

Engineering tests (unit, golden, property, tenant isolation, provenance) are required in every phase but **are not
validation**. Real-model, network and long-running checks use the existing opt-in markers (`real_model`, `live_network`).

---

## 7. Phase-by-phase execution plan

Every phase is a separate pull request. Each phase leaves existing behaviour byte-identical for runs that do not use the
new layer; a regression test compares `geper_results.json` on the existing fixtures before and after.

| Phase | Deliverable | Files | Dependencies | Exit criteria | Status |
|---|---|---|---|---|---|
| 1 | This audit | `docs/GENOMIC_EXPANSION_AUDIT.md` | none | Reviewed by owner | **Complete** |
| 2 | Prioritisation | §4 of this document | none | Owner agrees the order (§8) | **Complete, pending owner agreement** |
| 3.0 | Shared genomic result format, validated-analysis registry, section states | `shared/genomic_result.py`, `shared/analysis_registry.py`, `shared/tests/` | none (stdlib) | Format and registry tests; every layer registered, none validated | **Implemented, technically tested; engines and unified report produce/read it; not wired into the pipeline or PDF** (`docs/GENOMIC_RESULT_FORMAT.md`) |
| 3a | CNV interpretation + SV/CNV report section | `clinical/genome_analysis/cnv_classification.py`, report join, new migration widening `record_class` | ClinGen dosage + recurrent regions, gnomAD-SV | Riggs worked examples reproduce; tenant tests; no change to the SNV path | **Engine technically tested** in `geper/engines/cnv_sv/` (Riggs sections 1-3; ruleset pending clinical review). Report join, migration and tenant tests not started |
| 3b | chrM caller + haplogroup | `kim_pipeline/pipeline/mito/`, `geper/pipeline/mtdna/haplogroup.py` | Mutect2, HaploGrep3 (licences to verify) | Synthetic heteroplasmy LoD tests; caller manifest; no FreeBayes chrM mixing | **Caller rule technically tested** in `geper/engines/mitochondrial/` (mpileup input, synthetic LoD tests). Kim step, Mutect2 and haplogroup not started |
| 4 | STR engine | `geper/engines/repeat/`, `kim_pipeline/pipeline/str/`, catalogue file | STR caller (licence decision), STRchive | Threshold boundary tests; "beyond read length" guard | **Interpretation technically tested** in `geper/engines/repeat_expansion/`; thresholds unverified pending director sign-off; ExpansionHunter is PolyForm Strict (noncommercial). Genotyping step not started |
| 5a | RNA targeted splice evidence | `geper/engines/rna/`, `kim_pipeline/pipeline/rnaseq/` | STAR, GENCODE | Junction determinism; no ACMG writes | **Engine technically tested** on synthetic data in `geper/engines/rna/`; alignment step and real data not started |
| 5b | Methylation imprinting | `geper/engines/methylation/` | Bismark / modkit, lab controls | Conversion-rate QC; no invented ranges | **Engine technically tested** on synthetic data in `geper/engines/methylation/`; lab ranges and real data needed |
| 6 | Explainer tier 1 + unified report | `geper/pipeline/explainability_engine.py` (extend), `geper/report/unified_report.py` | Phase 3.0 | Five section states rendered; unvalidated layers never rendered clinically | **Implemented, technically tested**: deterministic explainer in `geper/report/bij_explainer.py` (not the explainability engine, which is untouched) and `geper/report/unified_report.py`; not wired into the API or PDF |
| 6b | LLM assistant | `geper/assistant/` | D-AI-1 | Faithfulness eval passes | Blocked on D-AI-1 |
| 7 | Benchmarking and validation | `docs/validation/`, `scripts/validation/` | Truth sets per layer | §6 per layer | Concordance tool `scripts/validation/vcf_concordance.py` built; no truth set run, no report in `docs/validation/` |

---

## 8. Decisions needed from the owner

1. Confirm the phase order in §4, in particular CNV interpretation before the in-house SV caller.
2. **GRCh38-only** for all new engines (GRCh37 refused with a reason)?
3. Licence policy for each tool candidate (ExpansionHunter, Mutect2/GATK, HaploGrep3, Manta/Delly, CNVkit, STAR, Arriba,
   STAR-Fusion, Bismark) before Phases 3b–5.
4. D-AI-1 / D-AI-2 (§5.2).
5. Whether fusion detection (mainly oncology) is in scope for a germline platform.
6. Sources of truth data. None of the RNA, methylation or STR truth samples are in the repository. They must not be
   committed, consistent with the existing "no genomic datasets in Git" rule.
7. Whether "unavailable" and "not tested" sections should appear on the **patient** portal view, or on the clinician
   report only.

---

## 9. What this audit did not do

- It did not run the full test suites (only the four SV and mtDNA files above), the real-model tests or the Postgres-backed
  clinical tests.
- It did not verify any third-party licence or dataset availability named as a candidate in §3. Each is marked as needing
  verification.
- It did not change any code.
