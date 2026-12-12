"""Validated-analysis registry: what each GEPER analysis layer can do today, and whether it is validated.

One reviewed, static row per analysis layer (the layers of shared/genomic_result.py). Each row keeps two independent
axes apart, because collapsing them is how an unvalidated capability gets described as "supported":

  implementation_state   implemented | partially_implemented | missing
                         what code exists, with the components and the features that are and are not there
  validation_state       not_validated | technically_tested | analytically_validated | clinically_validated
                         what evidence exists: technically_tested = engineering tests exist and CI runs them (it says
                         nothing about correctness for patients); the two validated states need a validation study

``status_label`` combines them into the words a reader needs: ``clinically_validated`` only when the validation axis says
so, otherwise the implementation state.

How a row may change (enforced by shared/tests/test_analysis_registry.py)
  * Every component and test path must exist in the repository, under a tree the CI workflow runs.
  * ``analytically_validated`` / ``clinically_validated`` require ``validation_report`` naming an existing file under
    docs/validation/. No such file exists today, so NO layer is validated, including the small-variant pipeline (its
    clinical validation, VALIDATION_READINESS_RUBRIC.md domain D1, is unscored).
  * ``clinically_validated`` requires ``implemented``; a ``missing`` layer lists no components.

Reporting gates (``presented_section_state``)
  * Patient report: only layers ``validated_for_clinical_reporting``: clinically validated, or carrying a recorded
    ``clinical_reporting_basis``. Only the existing small-variant pipeline has one: its intended use is a draft
    classification that a qualified reviewer approves before release, which this registry records rather than changes.
  * Clinician report: additionally, layers that are at least ``technically_tested``, shown as research use only.

What this registry does NOT do
  No pre-existing pipeline, report or route imports it; only new engine and unified-report code does.

Pure stdlib; no I/O at import. ``python -m shared.analysis_registry`` prints the registry as JSON.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional, Tuple

from shared import genomic_result as gr

IMPLEMENTED = gr.IMPLEMENTED
PARTIALLY_IMPLEMENTED = gr.PARTIALLY_IMPLEMENTED
MISSING = gr.MISSING
IMPLEMENTATION_STATES = gr.IMPLEMENTATION_STATES

NOT_VALIDATED = gr.NOT_VALIDATED
TECHNICALLY_TESTED = gr.TECHNICALLY_TESTED
ANALYTICALLY_VALIDATED = gr.ANALYTICALLY_VALIDATED
CLINICALLY_VALIDATED = gr.CLINICALLY_VALIDATED
VALIDATION_STATES = gr.VALIDATION_STATES

REGISTRY_SCHEMA = "geper-analysis-registry/1"
VALIDATION_REPORT_DIR = "docs/validation/"
AUDIT = "docs/GENOMIC_EXPANSION_AUDIT.md"


@dataclass(frozen=True)
class Component:
    path: str  # repository-relative
    role: str


@dataclass(frozen=True)
class InputRequirement:
    format: str
    description: str
    required: bool


@dataclass(frozen=True)
class AnalysisCapability:
    analysis_type: str
    title: str
    implementation_state: str
    validation_state: str
    validation_report: Optional[str]
    supported_assemblies: Tuple[str, ...]
    input_requirements: Tuple[InputRequirement, ...]
    output_schemas: Tuple[
        str, ...
    ]  # existing schema/ruleset identifiers the layer already emits, then the shared format
    components: Tuple[Component, ...]
    implemented_features: Tuple[str, ...]
    missing_features: Tuple[str, ...]
    evidence_sources: Tuple[str, ...]
    limitations: Tuple[str, ...]
    tests: Tuple[str, ...]  # repository-relative engineering tests (not validation)
    audit_reference: str
    # Why results of a layer that is NOT clinically validated may still reach a clinical report: only the existing
    # small-variant pipeline has one (its intended use: draft classification for mandatory human review). None otherwise.
    clinical_reporting_basis: Optional[str] = None

    @property
    def status_label(self) -> str:
        if self.validation_state == CLINICALLY_VALIDATED:
            return CLINICALLY_VALIDATED
        return self.implementation_state

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["status_label"] = self.status_label
        return d


_NO_VALIDATION_LIMITATION = (
    "Not validated: no analytical or clinical validation study exists for this layer. Engineering tests show the code "
    "behaves as written, not that its results are correct for patients."
)

REGISTRY: Dict[str, AnalysisCapability] = {
    gr.SMALL_VARIANT: AnalysisCapability(
        analysis_type=gr.SMALL_VARIANT,
        title="Small variants (SNV, indel, MNV) with ACMG/AMP interpretation",
        implementation_state=IMPLEMENTED,
        validation_state=TECHNICALLY_TESTED,
        validation_report=None,
        supported_assemblies=("GRCh37", "GRCh38"),
        input_requirements=(
            InputRequirement(
                "VCF 4.x (.vcf / .vcf.gz)",
                "small-variant calls; symbolic ALTs and breakends are skipped and counted",
                True,
            ),
            InputRequirement(
                "FASTQ + reference FASTA", "via kim_pipeline (FreeBayes); the bridge accepts GRCh38 only", False
            ),
            InputRequirement(
                "caller manifest (geper-caller-manifest/1)", "required for any negative-result report", False
            ),
            InputRequirement("QC metrics JSON", "required for any negative-result report", False),
        ),
        output_schemas=(
            "geper_results.json (unversioned)",
            "geper-negative-result/1",
            "geper-findings-classification/1",
            gr.SCHEMA_VERSION,
        ),
        components=(
            Component("kim_pipeline/pipeline/variant_calling/stage.py", "FreeBayes calling + caller manifest"),
            Component("geper/pipeline/vcf_parser.py", "VCF parsing; unanalysed records counted"),
            Component("geper/pipeline/orchestrator.py", "per-variant evidence stages"),
            Component("geper/pipeline/acmg_rules.py", "ACMG/AMP criteria and combination"),
            Component("geper/report/findings_classification.py", "P/LP, VUS, benign, unclassified categories"),
            Component("geper/report/negative_result.py", "fail-closed negative-result pathway"),
            Component(
                "geper/engines/small_variant/adapter.py",
                "shared-format adapter, cross-checked against the existing pathway",
            ),
            Component(
                "scripts/validation/vcf_concordance.py", "truth-set concordance harness (not a hap.py replacement)"
            ),
            Component(
                "geper/engines/genome_wide/mosaicism.py", "mosaicism flag; detection floor read from the caller config"
            ),
        ),
        implemented_features=(
            "19 of 28 ACMG/AMP criteria evaluated per variant (ACMG_CRITERIA_COVERAGE.md)",
            "population, clinical, conservation, protein and splice-prediction evidence with per-source provenance",
            "fail-closed negative-result reports (QC thresholds, caller completion)",
            "geper-genomic-result/1 adapter; any disagreement with the existing pathway makes the section unavailable",
            "stdlib truth-set concordance tool (recall, precision, F1, genotype concordance by type and indel size)",
        ),
        missing_features=(
            "9 ACMG/AMP criteria never evaluated (PS2, PS4, PM3, PM6, PP2, PP5, BS2, BP2, BP5)",
            "gVCF, BAM and CRAM input",
            "analytical validation against GIAB HG001-HG007 with hap.py / vcfeval and stratification BEDs",
        ),
        evidence_sources=(
            "ClinVar",
            "dbSNP",
            "gnomAD",
            "ClinGen",
            "UniProt",
            "InterPro",
            "AlphaFold DB",
            "Ensembl/MANE",
            "HPO",
            "Orphanet",
        ),
        limitations=(
            _NO_VALIDATION_LIMITATION,
            "Structural variants, repeat expansions, deep-intronic/regulatory variants and low-level mosaicism are not excluded.",
            "Mosaic variants below the FreeBayes --min-alternate-fraction (0.2) are not called.",
        ),
        tests=(
            "geper/tests/test_findings_classification.py",
            "geper/tests/test_negative_result_reports.py",
            "geper/tests/test_acmg_net_points.py",
            "geper/tests/test_variant_normalization.py",
            "kim_pipeline/tests/test_pipeline_variant_calling.py",
            "geper/tests/test_engine_small_variant_adapter.py",
            "geper/tests/test_engine_small_variant_integration.py",
            "geper/tests/test_engine_genome_wide_mosaicism.py",
            "geper/tests/test_vcf_concordance.py",
        ),
        audit_reference=AUDIT + " section 1.1",
        clinical_reporting_basis=(
            "Existing intended use (GEPER_CLINICAL_PLATFORM_SPEC.md): a draft ACMG/AMP classification that a qualified "
            "reviewer must approve before release. Clinical validation (VALIDATION_READINESS_RUBRIC.md D1) is outstanding."
        ),
    ),
    gr.COPY_NUMBER_VARIANT: AnalysisCapability(
        analysis_type=gr.COPY_NUMBER_VARIANT,
        title="Copy-number variants",
        implementation_state=PARTIALLY_IMPLEMENTED,
        validation_state=TECHNICALLY_TESTED,
        validation_report=None,
        supported_assemblies=("GRCh37", "GRCh38"),
        input_requirements=(
            InputRequirement(
                "VCF 4.x, uncompressed, from an EXTERNAL approved caller",
                "<DEL> <DUP> <CNV> <CNn> with END or SVLEN; operator declares assembly and record_class 'cnv'",
                True,
            ),
        ),
        output_schemas=("structural_vcf/1 (call-set document)", gr.SCHEMA_VERSION),
        components=(
            Component("clinical/genome_analysis/structural.py", "CNV/SV records and validation"),
            Component("clinical/genome_analysis/structural_vcf.py", "external call-set ingestion"),
            Component("clinical/genome_analysis/visualization.py", "chromosome map layout"),
            Component("clinical/genome_endpoints.py", "clinician API"),
            Component(
                "clinical/migrations/0010_call_sets.sql", "immutable, tenant-scoped storage and caller approvals"
            ),
            Component("geper/engines/cnv_sv/riggs2020.py", "Riggs et al. 2020 CNV point scoring"),
            Component("geper/engines/cnv_sv/reference_data.py", "assembly-checked reference data loaders"),
            Component("geper/engines/cnv_sv/annotation.py", "gene overlap annotation"),
            Component("geper/engines/cnv_sv/adapter.py", "call set to geper-genomic-result/1"),
        ),
        implemented_features=(
            "ingestion and per-record validation (detected / uncertain / unsupported / invalid)",
            "assembly declaration checked against the VCF header",
            "storage with lifecycle, caller approval and retention",
            "clinician chromosome map",
            "Riggs et al. 2020 computable criteria (loss 1A/1B, 2A-2D, 2E no-exon, 2F-2H, 3A-3C; "
            "gain 1A/1B, 2A-2H, 2L, 3A-3C)",
            "benign never inferred from missing reference data or breakpoint uncertainty",
            "shared-format output; GRCh37 only with GRCh37 reference data (any build mismatch is refused)",
        ),
        missing_features=(
            "CNV detection (no caller in kim_pipeline)",
            "Riggs sections 4 and 5; PVS1 strength for loss 2E with exons and gain 2I; gain 2J/2K",
            "clinical review of the ruleset transcription",
            "population CNV frequency",
            "inclusion in the interpretation JSON and clinical PDF",
        ),
        evidence_sources=(
            "ClinGen dosage sensitivity (genes and regions; HI/TS score 3), deployer-supplied",
            "gene annotation (deployer-supplied, e.g. MANE)",
            "deployer-curated established benign CNV regions",
        ),
        limitations=(
            _NO_VALIDATION_LIMITATION,
            "A missing copy number is null, never 2; 'no call' is not 'normal'; karyotype is never inferred.",
            "Ruleset riggs2020_cnv/1 is transcribed_pending_clinical_review; classifications are partial Riggs scores "
            "(sections 4 and 5 are never evaluated).",
        ),
        tests=(
            "clinical/tests/test_genome_structural.py",
            "clinical/tests/test_genome_structural_storage.py",
            "clinical/tests/test_callset_dao.py",
            "clinical/tests/test_genome_map_endpoints.py",
            "geper/tests/test_engine_cnv_sv_support.py",
            "geper/tests/test_engine_cnv_sv_criteria.py",
            "geper/tests/test_engine_cnv_sv_reference.py",
            "geper/tests/test_engine_cnv_sv_golden.py",
            "geper/tests/test_engine_cnv_sv_adapter.py",
            "geper/tests/test_engine_cnv_sv_truthset.py",
            "geper/tests/test_engine_cnv_sv_performance.py",
        ),
        audit_reference=AUDIT + " section 3.A",
    ),
    gr.STRUCTURAL_VARIANT: AnalysisCapability(
        analysis_type=gr.STRUCTURAL_VARIANT,
        title="Structural variants (deletions, duplications, inversions, insertions, breakends, translocations)",
        implementation_state=PARTIALLY_IMPLEMENTED,
        validation_state=TECHNICALLY_TESTED,
        validation_report=None,
        supported_assemblies=("GRCh37", "GRCh38"),
        input_requirements=(
            InputRequirement(
                "VCF 4.x, uncompressed, from an EXTERNAL approved caller",
                "<DEL> <DUP> <INV> <INS> <BND> <TRA>, bracket and single breakends; operator declares record_class 'sv'",
                True,
            ),
        ),
        output_schemas=("structural_vcf/1 (call-set document)", gr.SCHEMA_VERSION),
        components=(
            Component("clinical/genome_analysis/structural.py", "SV records, breakend pairing"),
            Component("geper/engines/cnv_sv/annotation.py", "gene overlap and breakpoint annotation"),
            Component("geper/engines/cnv_sv/adapter.py", "call set to geper-genomic-result/1"),
            Component("geper/engines/cnv_sv/riggs2020.py", "DEL/DUP scoring as CNV loss/gain"),
            Component("clinical/genome_analysis/structural_vcf.py", "external call-set ingestion"),
            Component("clinical/genome_analysis/visualization.py", "chromosome map layout"),
            Component(
                "clinical/migrations/0010_call_sets.sql", "immutable, tenant-scoped storage and caller approvals"
            ),
        ),
        implemented_features=(
            "ingestion and per-record validation; raw record preserved",
            "breakend pairing without labelling a translocation the source did not call",
            "storage and clinician chromosome map",
            "gene-overlap and breakpoint-in-gene annotation with imprecision flags",
            "SV-class DEL/DUP scored as CNV loss/gain (Riggs et al. 2020, partial)",
            "shared-format output",
        ),
        missing_features=(
            "SV detection (no caller in kim_pipeline)",
            "interpretation of INV/INS/BND/TRA (left unclassified: no validated SV standard)",
            "population SV frequency",
            "inclusion in the interpretation JSON and clinical PDF",
        ),
        evidence_sources=(
            "ClinGen dosage sensitivity, deployer-supplied",
            "gene annotation (deployer-supplied)",
        ),
        limitations=(
            _NO_VALIDATION_LIMITATION,
            "Breakpoint imprecision is shown as a range; complex rearrangements are not resolved; no phasing.",
            "Breakend pairs are never labelled translocations unless the source called TRA.",
        ),
        tests=(
            "clinical/tests/test_genome_structural.py",
            "clinical/tests/test_genome_analysis.py",
            "clinical/tests/test_callset_lifecycle_db.py",
            "geper/tests/test_engine_cnv_sv_support.py",
            "geper/tests/test_engine_cnv_sv_criteria.py",
            "geper/tests/test_engine_cnv_sv_reference.py",
            "geper/tests/test_engine_cnv_sv_golden.py",
            "geper/tests/test_engine_cnv_sv_adapter.py",
            "geper/tests/test_engine_cnv_sv_truthset.py",
            "geper/tests/test_engine_cnv_sv_performance.py",
        ),
        audit_reference=AUDIT + " section 3.A",
    ),
    gr.MITOCHONDRIAL: AnalysisCapability(
        analysis_type=gr.MITOCHONDRIAL,
        title="Mitochondrial DNA variants and heteroplasmy",
        implementation_state=PARTIALLY_IMPLEMENTED,
        validation_state=TECHNICALLY_TESTED,
        validation_report=None,
        supported_assemblies=("GRCh38",),
        input_requirements=(
            InputRequirement("VCF with chrM records", "per-sample allele fraction read as heteroplasmy", True),
            InputRequirement(
                "gnomAD v3.1 chrM snapshot",
                "GEPER_MTDNA_GNOMAD_SNAPSHOT; without it frequency criteria are not_evaluated",
                False,
            ),
            InputRequirement(
                "samtools mpileup of chrM or per-strand count TSV",
                "single sample, `-r chrM -a -B -d 0`; input to geper/engines/mitochondrial",
                True,
            ),
            InputRequirement(
                "rCRS FASTA (NC_012920.1, 16,569 bp)", "checksummed; pileup bases checked against it", False
            ),
            InputRequirement(
                "caller and QC threshold configuration",
                "every threshold with its recorded source; no built-in defaults",
                True,
            ),
        ),
        output_schemas=("geper_results.json variant['mtdna']", gr.SCHEMA_VERSION),
        components=(
            Component("geper/pipeline/mtdna/population.py", "gnomAD-mt population evidence, heteroplasmy context"),
            Component("geper/pipeline/acmg_rules.py", "mtDNA compartment gate (McCormick et al. 2020)"),
            Component("geper/scripts/build_mtdna_snapshot.py", "integrity-checked snapshot builder"),
            Component("geper/engines/mitochondrial/pileup.py", "samtools mpileup / count-file parsing"),
            Component("geper/engines/mitochondrial/caller.py", "heteroplasmy calling rule, Wilson CI, detection limit"),
            Component("geper/engines/mitochondrial/interpretation.py", "gnomAD-mt evidence via the existing criteria"),
            Component("geper/engines/mitochondrial/engine.py", "adapter to geper-genomic-result/1"),
            Component("geper/engines/mitochondrial/reference.py", "GRCh38 chrM / rCRS only"),
        ),
        implemented_features=(
            "PM2_Supporting, BA1, BS1 from gnomAD-mt (McCormick et al. 2020 thresholds)",
            "heteroplasmy reported as context (homoplasmic / heteroplasmic / low-level)",
            "nuclear-only criteria and sources gated off for chrM",
            "low-level heteroplasmy detection from a chrM mpileup or count file, configured thresholds with sources",
            "Wilson 95% CI per call and per-position detection limit",
            "two-strand support check; rCRS 3107 and gnomAD-mt artefact-site flags",
            "analysed / unanalysed chrM scope by depth; configured QC metrics",
        ),
        missing_features=(
            "kim_pipeline does not produce the chrM pileup; the engine is not wired into the pipeline or reports",
            "haplogroup assignment",
            "MITOMAP and HelixMTdb (blocked; docs/MTDNA_EVIDENCE.md)",
            "mtDNA in-silico predictors; large mtDNA deletions",
            "mtDNA gene / region annotation (no offline rCRS gene table); indel left-normalisation",
        ),
        evidence_sources=("gnomAD v3.1 mitochondrial callset", "ClinVar (cross-reference only)"),
        limitations=(
            _NO_VALIDATION_LIMITATION,
            "Population evidence alone cannot reach Likely Pathogenic or Pathogenic; tissue heteroplasmy may differ from blood.",
            "NUMTs can produce false low-level heteroplasmy; homopolymer indels are artefact-prone.",
            "The detection limit depends on depth and the configured thresholds; it is recorded per position.",
        ),
        tests=(
            "geper/tests/test_mtdna_population_evidence.py",
            "geper/tests/test_mtdna_compartment_gate.py",
            "geper/tests/test_mtdna_chrom_normalization.py",
            "geper/tests/test_engine_mitochondrial_pileup.py",
            "geper/tests/test_engine_mitochondrial_caller.py",
            "geper/tests/test_engine_mitochondrial_reference.py",
            "geper/tests/test_engine_mitochondrial_document.py",
        ),
        audit_reference=AUDIT + " section 3.B",
    ),
    gr.REPEAT_EXPANSION: AnalysisCapability(
        analysis_type=gr.REPEAT_EXPANSION,
        title="Repeat expansions (short tandem repeats)",
        implementation_state=PARTIALLY_IMPLEMENTED,
        validation_state=TECHNICALLY_TESTED,
        validation_report=None,
        supported_assemblies=("GRCh37", "GRCh38"),
        input_requirements=(
            InputRequirement(
                "ExpansionHunter VCF (v3-v5), one sample",
                "genotypes from an external caller; GEPER does no STR genotyping. Assembly must be declared",
                True,
            ),
            InputRequirement("repeat genotype TSV", "documented alternative to the ExpansionHunter VCF", False),
            InputRequirement(
                "operator configuration",
                "read length and minimum locus coverage, each with its recorded source; no built-in defaults",
                True,
            ),
        ),
        output_schemas=(gr.SCHEMA_VERSION,),
        components=(
            Component("geper/engines/repeat_expansion/loci_catalogue.json", "versioned 6-locus threshold catalogue"),
            Component("geper/engines/repeat_expansion/catalogue.py", "catalogue loading and motif checks"),
            Component("geper/engines/repeat_expansion/parsers.py", "ExpansionHunter VCF and TSV parsing"),
            Component("geper/engines/repeat_expansion/interpret.py", "CI-based categories, read-length guard"),
            Component("geper/engines/repeat_expansion/engine.py", "adapter to geper-genomic-result/1"),
        ),
        implemented_features=(
            "catalogue of HTT, FMR1, DMPK, FXN, ATXN3, C9orf72 with a citation per threshold",
            "ExpansionHunter VCF and generic TSV parsing; motif / rotation / reverse-complement check",
            "categories decided on the confidence interval; boundary-spanning CI gives the more uncertain reading",
            "read-length guard: in-repeat or flanking support gives a lower bound only, with a confirmation note",
            "FXN biallelic logic (one expanded allele = carrier); FMR1 per allele, sex never inferred",
            "per-locus coverage QC; any requested locus left unanalysed blocks a negative section",
        ),
        missing_features=(
            "STR genotyping (an external caller is required)",
            "threshold verification and laboratory-director sign-off (catalogue is unverified)",
            "loci beyond the six; interruption, methylation and mosaicism assessment",
            "FXN borderline and DMPK sub-ranges; caller converters; inclusion in reports",
        ),
        evidence_sources=(
            "GeneReviews chapters NBK1305, NBK1384, NBK1165, NBK1281, NBK1196, NBK268647 (thresholds not yet verified)",
        ),
        limitations=(
            _NO_VALIDATION_LIMITATION,
            "Catalogue thresholds are unverified pending laboratory-director review; none may be used clinically.",
            "Short-read sizing beyond read length gives lower bounds only; orthogonal confirmation (PCR / Southern) required.",
            "Mosaicism, somatic instability and AGG interruptions are not assessed; PCR-free WGS is required.",
            "ExpansionHunter is licensed under PolyForm Strict 1.0.0 (noncommercial only).",
        ),
        tests=(
            "geper/tests/test_engine_repeat_expansion_catalogue.py",
            "geper/tests/test_engine_repeat_expansion_rules.py",
            "geper/tests/test_engine_repeat_expansion_parser.py",
            "geper/tests/test_engine_repeat_expansion_golden.py",
            "geper/tests/test_engine_repeat_expansion_evaluation.py",
        ),
        audit_reference=AUDIT + " section 3.C",
    ),
    gr.RNA: AnalysisCapability(
        analysis_type=gr.RNA,
        title="RNA sequencing (expression, splicing, fusions)",
        implementation_state=PARTIALLY_IMPLEMENTED,
        validation_state=TECHNICALLY_TESTED,
        validation_report=None,
        supported_assemblies=("GRCh37", "GRCh38"),
        input_requirements=(
            InputRequirement(
                "STAR SJ.out.tab and the GTF used for alignment", "junctions classified against the GTF", True
            ),
            InputRequirement(
                "STAR Log.final.out", "without it QC is not assessed and the section is unavailable", True
            ),
            InputRequirement("tissue of origin", "recorded; expression and splicing are tissue-specific", True),
            InputRequirement("gene counts TSV", "patient plus at least 50 reference samples, else refused", False),
            InputRequirement(
                "Arriba fusions.tsv or STAR-Fusion predictions", "fusion calls from an external caller", False
            ),
        ),
        output_schemas=(gr.SCHEMA_VERSION,),
        components=(
            Component("geper/engines/rna/adapter.py", "builds the geper-genomic-result/1 document"),
            Component("geper/engines/rna/annotation.py", "GTF parsing"),
            Component("geper/engines/rna/junctions.py", "junction classification, usage, focus variants"),
            Component("geper/engines/rna/expression.py", "robust z-score expression outliers"),
            Component("geper/engines/rna/fusions.py", "Arriba / STAR-Fusion parsing"),
            Component("geper/engines/rna/qc.py", "STAR Log.final.out QC"),
            Component("geper/engines/rna/config.py", "explicit thresholds with sources"),
        ),
        implemented_features=(
            "junction classification against the GTF (exon skipping, cryptic donor/acceptor, novel, unannotated)",
            "donor / acceptor usage; genes without enough junction reads listed as not expressed (unanalysed)",
            "focus-variant splicing observations (unclassified; no ACMG criteria written)",
            "robust z-score expression outliers; cohorts under 50 refused",
            "fusion confidence mapping (high = detected, otherwise uncertain)",
            "STAR QC; every threshold explicit with a source",
        ),
        missing_features=(
            "RNA-seq alignment (external STAR run required)",
            "intron retention",
            "cohort splicing / expression models (FRASER / OUTRIDER) and confounder correction",
            "artefact blacklist / panel of normals",
            "ClinGen SVI RNA ruleset (PVS1 / PS3); allele-specific expression",
            "inclusion in reports",
        ),
        evidence_sources=("supplied gene annotation", "supplied reference cohort"),
        limitations=(
            _NO_VALIDATION_LIMITATION,
            "Observations only: no ACMG criterion is applied. DNA-based splice PREDICTION belongs to the small-variant layer.",
            "Expression and splicing are tissue-specific; NMD can hide splice defects.",
            "Outlier calls depend on the reference cohort; confounders are not modelled.",
            "Artefact junctions above the read threshold are reported (no artefact model). Fusions are mainly oncology.",
        ),
        tests=(
            "geper/tests/test_engine_rna_parsers.py",
            "geper/tests/test_engine_rna_junctions.py",
            "geper/tests/test_engine_rna_expression.py",
            "geper/tests/test_engine_rna_document.py",
            "geper/tests/test_engine_rna_evaluation.py",
        ),
        audit_reference=AUDIT + " section 3.D",
    ),
    gr.METHYLATION: AnalysisCapability(
        analysis_type=gr.METHYLATION,
        title="DNA methylation (imprinting loci, episignatures)",
        implementation_state=PARTIALLY_IMPLEMENTED,
        validation_state=TECHNICALLY_TESTED,
        validation_report=None,
        supported_assemblies=("GRCh37", "GRCh38"),
        input_requirements=(
            InputRequirement(
                "methylation calls",
                "Bismark .cov / CpG report, modkit pileup bedMethyl, or array beta TSV with a lab probe manifest",
                True,
            ),
            InputRequirement(
                "lab region BED with #assembly", "the regions to analyse, supplied by the laboratory", True
            ),
            InputRequirement(
                "lab QC configuration (JSON)", "every threshold with its source; unknown keys refused", True
            ),
            InputRequirement(
                "conversion rate",
                "Bismark report or a stated value with source; required for bisulfite, EM-seq and arrays",
                False,
            ),
            InputRequirement(
                "lab reference-range TSV", "without it every region is an unclassified observation", False
            ),
            InputRequirement(".fai index", "checks chromosome lengths for the declared assembly", False),
        ),
        output_schemas=(gr.SCHEMA_VERSION,),
        components=(
            Component("geper/engines/methylation/parsers.py", "Bismark, modkit and array parsers"),
            Component("geper/engines/methylation/regions.py", "lab region and range files"),
            Component("geper/engines/methylation/qc.py", "conversion, depth and coverage QC"),
            Component("geper/engines/methylation/analysis.py", "per-region methylation and range comparison"),
            Component("geper/engines/methylation/engine.py", "adapter to geper-genomic-result/1"),
            Component("geper/engines/methylation/model.py", "data model"),
        ),
        implemented_features=(
            "Bismark coverage and CpG-report parsing with strand merging; modkit bedMethyl; array beta values",
            "coverage-weighted methylation fraction per lab region",
            "comparison with lab-supplied reference ranges; negative only within validated ranges",
            "conversion-rate, depth and coverage QC from lab configuration",
            "assembly declaration and chromosome-length checks",
        ),
        missing_features=(
            "episignatures",
            "CpG counting from the reference FASTA",
            "array control-probe QC",
            "lab region sets and reference ranges (supplied per laboratory)",
            "inclusion in reports",
        ),
        evidence_sources=("laboratory region set", "laboratory reference ranges"),
        limitations=(
            _NO_VALIDATION_LIMITATION,
            "Reference ranges must come from the laboratory's own controls; methylation is tissue-specific.",
            "Mosaic epimutations can be missed at low depth; MS-MLPA is the comparator method.",
            "5hmC is not distinguished from 5mC; copy-number change and UPD are not distinguished from epimutation.",
            "modkit output is under the Oxford Nanopore Public License 1.0; terms need review before deployment.",
        ),
        tests=(
            "geper/tests/test_engine_methylation_parsers.py",
            "geper/tests/test_engine_methylation_analysis.py",
            "geper/tests/test_engine_methylation_golden.py",
            "geper/tests/test_engine_methylation_qc_reference.py",
            "geper/tests/test_engine_methylation_evaluation.py",
            "geper/tests/test_engine_methylation_performance.py",
        ),
        audit_reference=AUDIT + " section 3.E",
    ),
    gr.ROH: AnalysisCapability(
        analysis_type=gr.ROH,
        title="Runs of homozygosity (consanguinity and UPD screen)",
        implementation_state=PARTIALLY_IMPLEMENTED,
        validation_state=TECHNICALLY_TESTED,
        validation_report=None,
        supported_assemblies=("GRCh37", "GRCh38"),
        input_requirements=(
            InputRequirement("single-sample genotype VCF", "autosomal biallelic SNVs with genotypes; assembly must be declared", True),
            InputRequirement("assay type and configuration", "wgs / array / exome / panel; windows and thresholds are configuration", True),
        ),
        output_schemas=(gr.SCHEMA_VERSION,),
        components=(
            Component("geper/engines/genome_wide/roh.py", "sliding-window ROH detection and single-chromosome pattern flag"),
            Component("geper/engines/genome_wide/common.py", "assemblies, chromosome naming, observation finding shape"),
            Component("geper/engines/genome_wide/adapter.py", "adapter to geper-genomic-result/1"),
        ),
        implemented_features=(
            "autosomal ROH segments from a genotype VCF with a sliding window",
            "single-chromosome extensive-ROH pattern compatible with uniparental isodisomy, flagged for confirmation",
            "QC on SNV count and genotype missingness; an unanalysed chromosome is listed, never read as clear",
        ),
        missing_features=(
            "validation of window and threshold choices against a laboratory cohort",
            "UPD confirmation (trio genotyping or microarray is required)",
            "heterodisomy and segmental UPD",
        ),
        evidence_sources=("laboratory configuration",),
        limitations=(
            _NO_VALIDATION_LIMITATION,
            "A run of homozygosity is an observation, not a diagnosis; it is never classified on its own.",
            "Exome and panel data are not evenly distributed and are refused or flagged by the assay check.",
            "Research use only until the thresholds are validated by the laboratory.",
        ),
        tests=("geper/tests/test_engine_genome_wide_roh.py", "geper/tests/test_engine_genome_wide_layers.py"),
        audit_reference=AUDIT + " section 3.G",
    ),
    gr.ANEUPLOIDY: AnalysisCapability(
        analysis_type=gr.ANEUPLOIDY,
        title="Whole-chromosome aneuploidy screen",
        implementation_state=PARTIALLY_IMPLEMENTED,
        validation_state=TECHNICALLY_TESTED,
        validation_report=None,
        supported_assemblies=("GRCh37", "GRCh38"),
        input_requirements=(
            InputRequirement("samtools idxstats output", "per-contig mapped read counts; assembly must be declared", True),
            InputRequirement("assay type and configuration", "wgs / array; thresholds are configuration", True),
            InputRequirement("laboratory baseline", "per-chromosome expected ratios from the laboratory's own controls", False),
        ),
        output_schemas=(gr.SCHEMA_VERSION,),
        components=(
            Component("geper/engines/genome_wide/aneuploidy.py", "read-fraction ratios against expected or baseline"),
            Component("geper/engines/genome_wide/adapter.py", "adapter to geper-genomic-result/1"),
        ),
        implemented_features=(
            "per-chromosome read-fraction ratios from idxstats",
            "deviation flags against a laboratory baseline or the length-based expectation",
            "QC on autosomal read count; findings are possible changes to confirm by karyotype or microarray",
        ),
        missing_features=(
            "validation of thresholds against laboratory controls",
            "mosaic aneuploidy and sex-chromosome interpretation",
            "GC and mappability correction",
        ),
        evidence_sources=("laboratory configuration", "laboratory baseline"),
        limitations=(
            _NO_VALIDATION_LIMITATION,
            "A deviation is a screening observation; confirmation by karyotype or microarray is required.",
            "Read-depth ratios are affected by capture, GC bias and mappability.",
            "Research use only until the thresholds are validated by the laboratory.",
        ),
        tests=("geper/tests/test_engine_genome_wide_aneuploidy.py", "geper/tests/test_engine_genome_wide_layers.py"),
        audit_reference=AUDIT + " section 3.G",
    ),
}


def capability(analysis_type: str) -> AnalysisCapability:
    """The registry row for a layer. Raises KeyError for an unknown layer (never a default row)."""
    return REGISTRY[analysis_type]


def validation_status(analysis_type: str) -> Dict[str, str]:
    """The stamp every genomic-result document carries: the layer's two registry axes at the time it was produced."""
    row = capability(analysis_type)
    return {
        "implementation_state": row.implementation_state,
        "validation_state": row.validation_state,
        "registry_schema": REGISTRY_SCHEMA,
    }


def build_result(**kwargs: Any) -> Dict[str, Any]:
    """``genomic_result.build_document`` with ``validation_status`` stamped from this registry. Engines use this."""
    return gr.build_document(validation_status=validation_status(kwargs["analysis_type"]), **kwargs)


def not_tested_result(analysis_type: str, *, sample_id: str, run_id: str, reason: str) -> Dict[str, Any]:
    return gr.not_tested_document(
        analysis_type,
        sample_id=sample_id,
        run_id=run_id,
        reason=reason,
        validation_status=validation_status(analysis_type),
    )


def validated_for_clinical_reporting(analysis_type: str) -> Tuple[bool, str]:
    """Whether results of this layer may appear as clinical findings (doctor report as findings; patient report after
    release), and why. Clinically validated layers may; so may a layer with a recorded ``clinical_reporting_basis``
    (only the existing small-variant pipeline). Unknown layers fail closed."""
    row = REGISTRY.get(analysis_type)
    if row is None:
        return False, "unknown_analysis_type"
    if row.implementation_state == MISSING:
        return False, "not_implemented"
    if row.validation_state == CLINICALLY_VALIDATED:
        return True, CLINICALLY_VALIDATED
    if row.clinical_reporting_basis:
        return True, "existing_intended_use_pending_validation"
    return False, "not_clinically_validated"


def research_display_permitted(analysis_type: str) -> Tuple[bool, str]:
    """Whether a clinician-facing report may SHOW this layer's findings under a 'not validated, research use only' banner:
    the layer must exist and be at least technically tested. Never applies to the patient report."""
    row = REGISTRY.get(analysis_type)
    if row is None:
        return False, "unknown_analysis_type"
    if row.implementation_state == MISSING:
        return False, "not_implemented"
    if row.validation_state == NOT_VALIDATED:
        return False, "not_technically_tested"
    return True, row.validation_state


AUDIENCE_CLINICIAN = "clinician"
AUDIENCE_PATIENT = "patient"


def presented_section_state(document: Dict[str, Any], audience: str = AUDIENCE_PATIENT) -> Tuple[str, Tuple[str, ...]]:
    """The state a report for ``audience`` may SHOW for one genomic-result document.

    * invalid document -> ``unavailable``; ``not_tested`` -> ``not_tested``.
    * patient: the derived state only for a layer ``validated_for_clinical_reporting``; otherwise ``unavailable``.
      (Whether the report has been released by a clinician is checked by the report builder, not here.)
    * clinician: as for the patient, and additionally the derived state of a ``research_display_permitted`` layer, with a
      ``research_use_only`` reason the renderer must show as a banner.
    The registry is read NOW, not the stamp inside the document (a stale stamp cannot widen what is shown).
    """
    if audience not in (AUDIENCE_CLINICIAN, AUDIENCE_PATIENT):
        raise ValueError(f"unknown audience {audience!r}")
    problems = gr.validate_document(document)
    if problems:
        return gr.STATE_UNAVAILABLE, ("invalid_document",) + tuple(problems)
    state = document["section_state"]
    reasons = tuple(document["section_state_reasons"])
    if state == gr.STATE_NOT_TESTED:
        return state, reasons
    allowed, why = validated_for_clinical_reporting(document["analysis_type"])
    if allowed:
        return state, reasons + (f"reporting_basis:{why}",)
    if audience == AUDIENCE_CLINICIAN:
        shown, level = research_display_permitted(document["analysis_type"])
        if shown:
            return state, reasons + ("research_use_only", f"validation_state:{level}")
    return gr.STATE_UNAVAILABLE, (f"analysis_{why}", f"derived_state:{state}")


def registry_document() -> Dict[str, Any]:
    return {
        "schema_version": REGISTRY_SCHEMA,
        "result_schema_version": gr.SCHEMA_VERSION,
        "layers": [REGISTRY[t].to_dict() for t in gr.ANALYSIS_TYPES],
    }


if __name__ == "__main__":
    print(json.dumps(registry_document(), indent=2))
