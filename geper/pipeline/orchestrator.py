"""
GEPER pipeline orchestrator.

Wires every stage together in the order specified by the project spec:

    Parse VCF
      -> Extract chrom/pos/REF/ALT
      -> Generate DNA sequence context
      -> Route intelligently (HyenaDNA / Evo 2)
      -> Generate RNA sequence when required -> RNA-FM
      -> Generate protein sequence when required -> ESM-2
      -> BLAST
      -> ClinVar
      -> dbSNP
      -> Merge all outputs -> unified interpretation
      -> JSON output
      -> Human-readable report

Graceful degradation: a failure in any *external* stage (BLAST,
ClinVar, dbSNP, or an individual model) is caught, logged, and
recorded in the variant's `errors` list rather than aborting the
entire run -- one bad network call should not lose results for every
other variant. A failure in VCF parsing itself is fatal, since there
is nothing to process without it.
"""

import itertools
import dataclasses
import json
import os
from contextlib import nullcontext
from typing import Any, Dict, Iterator, List, Optional, Tuple

from utils.profiling import StageProfiler
from component_identity import SHORT_NAME

from config import CONFIG
from database.blast_client import BLASTClient
from database.clinvar_client import ClinVarClient
from database.dbsnp_client import DbSNPClient
from models import MODEL_REGISTRY as _BASE_MODEL_REGISTRY
from models.alphamissense import catalogue_cache_path as alphamissense_catalogue_cache_path
from models.alphamissense import resolve_genome_label as alphamissense_resolve_genome_label
from pipeline.assembly_validator import canonical_assembly, mito_only_exemption_reason, validate_assembly
from pipeline import resume_guard
from pipeline.acmg_rules import (
    mtdna_alphamissense_skip_result,
    mtdna_ensemble_skip_result,
    mtdna_gnomad_skip_result,
    mtdna_mmsplice_skip_result,
    mtdna_splice_plugin_skip_result,
    non_protein_coding_gene_reason,
)
from pipeline.alphafold.lookup import AlphaFoldLookup
import pipeline.clingen.bootstrap as clingen_bootstrap
from pipeline.clingen.lookup import ClinGenLookup
import pipeline.hpo.bootstrap as hpo_bootstrap
import pipeline.mane.bootstrap as mane_bootstrap
import pipeline.ensembl.bootstrap as ensembl_bootstrap
import pipeline.orphanet.bootstrap as orphanet_bootstrap
import pipeline.uniprot.bootstrap as uniprot_bootstrap
from pipeline.functional_evidence.lookup import FunctionalEvidenceLookup
from pipeline.hpo.lookup import HPOLookup
from pipeline.orphanet.lookup import OrphanetLookup
from pipeline.conservation.lookup import ConservationLookup
from annotation.indigenomes import IndiGenomesLookup
from annotation.thousand_genomes_sas import ThousandGenomesSASLookup
from pipeline.gnomad.lookup import GnomadLookup
from pipeline.gnomad.provider import dataset_id_for_build as gnomad_dataset_id_for_build
from pipeline.gnomad.utils import normalize_build as gnomad_normalize_build
from pipeline.interpretation import InterpretationEngine
from pipeline.case_prioritization import rank_case
from pipeline.hpo.ontology import get_shared_ontology
from pipeline.interpro.lookup import InterProLookup
from pipeline.models.ensemble import EnsembleManager
from pipeline.models.manager import ModelManager, PluginUnavailableError
from pipeline.models.mmsplice.loader import MMSpliceModel
from pipeline.models.mmsplice.service import MMSpliceService
from pipeline.models.pending_plugins import build_default_registry
from pipeline.models.status import build_ai_model_status, rollup_run_status
from pipeline.prioritization_engine import rank_batch
from pipeline.protein_translator import ProteinTranslator
from pipeline import offline_bundle
from pipeline.provenance import (
    NOT_READ_MARKER,
    TOOL_SOURCE_ALIGNER,
    TOOL_SOURCE_BCFTOOLS,
    TOOL_SOURCE_CALLER,
    TOOL_SOURCE_HTSLIB,
    TOOL_SOURCE_SAMTOOLS,
    TOOL_SOURCE_TABIX,
    RetrievalMode,
    RunProvenanceCollector,
    VersionStatus,
    capture_blast_local_tool_versions,
    capture_ensembl_release,
    capture_tool_version,
    parse_vcf_tool_stamps,
    finalize_model_checkpoint_provenance,
    get_geper_code_version,
    get_model_checkpoint_identifiers,
    local_file_provenance,
    local_file_stamp,
    read_dataset_provenance_sidecar,
    reset_loaded_model_artifacts,
    verify_loaded_model_artifacts,
)
from pipeline.ps1_pm5.lookup import ClinVarCodonLookup
from pipeline.pvs1.lookup import TranscriptLookup
from pipeline.pvs1.utils import canonical_protein_position, transcript_from_result
from pipeline.hgvs_utils import is_mitochondrial_chrom, to_hgvs_c, to_hgvs_g
from pipeline.variant_normalization import normalize_variant
from pipeline.variant_peptides import (
    ESM2_SPECIAL_TOKENS,
    SKIP_CONSTRUCTION_ERROR,
    SKIP_PROTEIN_UNCHANGED,
    PeptideSkip,
    VariantPeptides,
    build_variant_peptides,
)
from pipeline.rna_generator import RNAGenerator
from pipeline.run_status import EXIT_DEGRADED, assess_run_status, record_run_status_on_disk
from pipeline.router import HYENADNA, SequenceRouter
from pipeline.sequence_context import SequenceContextGenerator
from pipeline.uniprot.lookup import UniProtLookup
from pipeline.vcf_parser import Variant, VCFParser
from report import findings_classification, negative_result
from report.json_builder import JSONResultBuilder, build_variant_result
from report.summary import _parse_patient_meta, _parse_qc_metrics, generate_pdf
from report.summary_short import generate_short_pdf
from report.report_generator import ReportGenerator
from utils.clinvar_records import record_type_warning_message
from utils.service_health import HEALTH
from utils.exceptions import (
    AssemblyMismatchError,
    ExternalAPIError,
    ModelInferenceError,
    ModelLoadError,
    PipelineError,
    SequenceGenerationError,
    VCFParsingError,
)
from utils.device_utils import log_environment_versions
from utils.logger import get_logger
from utils.model_cache import ModelCache
from utils.output_paths import ensure_writable_output_dir

logger = get_logger(__name__)

# Extended model registry: every model in `models.MODEL_REGISTRY` plus
# MMSplice. Built here (not inside `models/__init__.py`) specifically
# to avoid a circular import between the `models` package and
# `pipeline.models.mmsplice` -- see the long comment in
# `models/__init__.py` for the exact cycle this sidesteps. Every other
# reference to `MODEL_REGISTRY` in this file (startup validation,
# `_model_availability`, `_filter_available_models`, etc.) uses *this*
# extended dict, so MMSplice participates in exactly the same
# lifecycle (availability probing, startup smoke-test, run-summary
# reporting) as every pre-existing model, with zero changes to any of
# that shared logic.
MODEL_REGISTRY: Dict[str, Any] = {**_BASE_MODEL_REGISTRY, "mmsplice": MMSpliceModel}

# Short, cheap-to-embed dummy sequences used for startup validation
# (issue: "verify every loaded model using a short dummy sequence
# before processing any variants"). DNA models get a DNA sequence,
# RNA-FM gets an RNA sequence, ESM-2 gets a tiny protein sequence --
# each is real, valid input for its model's alphabet, not a
# placeholder that would itself fail tokenization.
_DUMMY_DNA_SEQUENCE = "ACGTACGTACGTACGTACGTACGTACGTACGT"
_DUMMY_RNA_SEQUENCE = "ACGUACGUACGUACGUACGUACGUACGUACGU"
_DUMMY_PROTEIN_SEQUENCE = "MAKLVQST"
# AlphaMissense isn't a sequence model (see models/alphamissense.py) --
# its "dummy input" is a syntactically well-formed lookup key. Startup
# validation only needs the round-trip (tabix binary + catalogue
# reachable) to succeed; a "not found" result for this placeholder
# coordinate is a perfectly valid PASS, same as a real variant with no
# catalogue hit.
_DUMMY_ALPHAMISSENSE_KEY = "1:100000:A:T"

# MMSplice's startup smoke-test doesn't need a real exon -- it's purely
# proving all 5 Keras submodels loaded and can run end to end (see
# MMSpliceModel._infer_impl). Long enough (300bp) that the default
# (100, 100) overhang used when no `overhang=` kwarg is supplied (the
# generic startup path below calls `instance.predict(dummy_sequence)`
# with no kwargs) leaves a non-empty "exon" in the middle.
_DUMMY_MMSPLICE_SEQUENCE = "ACGT" * 75

_DUMMY_SEQUENCE_BY_MODEL = {
    "hyenadna": _DUMMY_DNA_SEQUENCE,
    "evo2": _DUMMY_DNA_SEQUENCE,
    "rna_fm": _DUMMY_RNA_SEQUENCE,
    "esm2": _DUMMY_PROTEIN_SEQUENCE,
    "alphamissense": _DUMMY_ALPHAMISSENSE_KEY,
    "mmsplice": _DUMMY_MMSPLICE_SEQUENCE,
}

# Friendly display names for the run summary (issue #7).
_MODEL_DISPLAY_NAMES = {
    "hyenadna": "HyenaDNA",
    "evo2": "Evo2",
    "rna_fm": "RNA-FM",
    "esm2": "ESM2",
    "alphamissense": "AlphaMissense",
    "mmsplice": "MMSplice",
    "enformer": "Enformer",
    "borzoi": "Borzoi",
    "spliceformer": "SpliceFormer",
    "splicebert": "SpliceBERT",
}

# Report review round 8 rejected every chrM variant here outright (see
# git history for `_MITOCHONDRIAL_OUT_OF_SCOPE_REASON`/
# `_mitochondrial_out_of_scope_result`, removed in round 14, B2): gnomAD's
# nuclear-only callset and the nuclear-trained splice models (MMSplice/
# Enformer/Borzoi/SpliceFormer/SpliceBERT) were firing on mtDNA they have
# no validity for, specifically because nothing else could (no transcript
# resolved for chrM at the time, so the criteria that correctly gate on
# transcript resolution stayed silent while the two that didn't gate on it
# fired on out-of-distribution inputs). Round 14 fixed transcript
# resolution (B1) and replaced the whole-variant rejection with
# per-criterion, per-evidence-source compartment gating instead -- see
# `_process_variant`'s `is_mtdna_variant` gate and
# `pipeline/acmg_rules.py::ACMGRuleEngine.evaluate`'s own compartment gate.
# The generic `out_of_scope` result shape / `_classify_variant_result`
# bucket / report-renderer branches below are NOT removed -- they were
# never mtDNA-specific in the code, only in their one prior caller, and
# remain legitimate infrastructure for a future genuinely-unassessable
# variant class (e.g. an unsupported contig or structural-variant type).

# Maps a `FunctionalEvidenceResult.consulted_sources` entry (see
# `pipeline/functional_evidence/models.py`) onto the `KNOWN_SOURCES`
# provenance name it corresponds to, and the note to record alongside
# it -- kept here rather than inline so the functional-evidence
# provenance-capture block below (`_run_functional_evidence_stage`'s
# caller) stays a plain loop.
_FUNCTIONAL_EVIDENCE_PROVENANCE_NAME = {
    "ClinGen ERepo": "Functional evidence (ClinGen ERepo)",
    "MaveDB": "Functional evidence (MaveDB)",
}
_FUNCTIONAL_EVIDENCE_PROVENANCE_NOTE = {
    "ClinGen ERepo": "No source-wide API version exposed; individual records carry their own 'publishedDate'.",
    "MaveDB": "No source-wide API version exposed; individual score sets carry their own 'publishedDate'/'modificationDate'.",
}


def _vcf_chunk_size() -> int:
    """QA-OBS-007: records held at once while streaming the input VCF (`GEPER_VCF_CHUNK_SIZE`); never below 1."""
    return max(1, int(CONFIG.VCF_CHUNK_SIZE))


class GeperPipeline:
    """End-to-end orchestrator for the GEPER variant analysis pipeline."""

    def __init__(
        self,
        blast_mode: Optional[str] = None,
        blast_local_db: Optional[str] = None,
        blast_reference_fasta: Optional[str] = None,
        species: str = "human",
        assembly: Optional[str] = None,
        output_dir: Optional[str] = None,
        ai_only: Optional[bool] = None,
        enable_profiling: Optional[bool] = None,
        blast_disk_cache: Optional[bool] = None,
        blast_enable_prefetch: Optional[bool] = None,
        mmsplice_enable_prefetch: Optional[bool] = None,
        patient_meta_path: Optional[str] = None,
        qc_metrics_path: Optional[str] = None,
        phenotype_result: Optional[Dict[str, Any]] = None,
        negative_result_report: bool = False,
        variant_caller_completed: Optional[bool] = None,
        caller_attestation: Optional[Dict[str, Any]] = None,
        case_evidence: Optional[Any] = None,
    ):
        log_environment_versions()

        # AI-only mode disables BLAST entirely -- no NCBI submission,
        # no local blastn subprocess, no disk-cache I/O -- and relies
        # on the DNA/RNA/protein models + ClinVar/dbSNP/AlphaMissense
        # alone. Defaults to CONFIG.AI_ONLY_MODE (env-configurable) so
        # both the CLI and programmatic callers share one source of
        # truth unless a caller explicitly overrides it.
        self.ai_only = CONFIG.AI_ONLY_MODE if ai_only is None else ai_only
        self.blast_enable_prefetch = (
            CONFIG.api.BLAST_ENABLE_PREFETCH if blast_enable_prefetch is None else blast_enable_prefetch
        )
        self.mmsplice_enable_prefetch = (
            CONFIG.mmsplice.ENABLE_PREFETCH if mmsplice_enable_prefetch is None else mmsplice_enable_prefetch
        )

        # A recognised spelling is canonicalised here so every stage that reads `sequence_context_gen.assembly`
        # sees 'GRCh37'/'GRCh38'; an unrecognised one is kept as given and refused by `validate_assembly` in `run()`.
        self.sequence_context_gen = SequenceContextGenerator(
            species=species, assembly=canonical_assembly(assembly) or assembly
        )
        self.router = SequenceRouter()
        self.rna_generator = RNAGenerator()
        self.protein_translator = ProteinTranslator()
        self.blast_client = BLASTClient(
            mode=blast_mode,
            local_db_path=blast_local_db,
            reference_fasta=blast_reference_fasta,
            disabled=self.ai_only,
            enable_disk_cache=blast_disk_cache,
        )
        self.clinvar_client = ClinVarClient()
        self.dbsnp_client = DbSNPClient()
        self.gnomad_client = GnomadLookup()
        # India-deployment feature: IndiGenomes (~1000+ Indian genomes,
        # CSIR-IGIB) population-frequency evidence -- see
        # annotation/indigenomes.py's module docstring for why this is
        # a live-query-only integration (no local-index counterpart).
        # RETIRED from the active query path as of 2026-08-08 (see
        # `config.py::IndiGenomesConfig`'s docstring and
        # `DATA_SOURCE_LICENSE_AUDIT.md` -- IndiGenomes' own terms
        # restrict commercial use, which GEPER has not licensed). This
        # client is still constructed (cheap -- no network I/O at
        # construction time) and `_run_indigenomes_stage` below still
        # exists, but `process_variant` no longer calls it -- kept only
        # so the integration can be reinstated later without rebuilding
        # it from scratch.
        self.indigenomes_client = IndiGenomesLookup()
        # SOLE source for the Indian Population Frequency report
        # section as of 2026-08-08 (see `config.py
        # ::ThousandGenomesSASConfig`'s docstring) -- originally an
        # honest FALLBACK used only when IndiGenomes was confirmed
        # offline; now runs unconditionally, every variant, since
        # IndiGenomes itself is no longer queried at all (see above).
        self.thousand_genomes_sas_client = ThousandGenomesSASLookup()
        self.conservation_client = ConservationLookup()
        self.clingen_client = ClinGenLookup()
        # HPO gene-phenotype annotation (see pipeline/hpo/). Gene-level,
        # like ClinGen -- reuses the gene symbol that stage already
        # resolved (see `_run_hpo_stage`) rather than issuing a second
        # Ensembl gene lookup.
        self.hpo_client = HPOLookup()
        # Orphanet rare-disease gene-disorder annotation (see
        # pipeline/orphanet/). Gene-level, same reuse as HPO above --
        # runs after ClinGen for the same reason.
        self.orphanet_client = OrphanetLookup()
        # Transcript structure for the ACMG/AMP PVS1 rule. Runs after
        # ClinGen because it reuses the gene symbol that stage already
        # resolved, rather than issuing a second Ensembl gene lookup.
        self.transcript_client = TranscriptLookup()
        # PS1/PM5's shared evidence source: every ClinVar record with a
        # missense protein change at a variant's own codon. Runs after
        # the transcript stage since it needs that stage's structure to
        # compute the codon's genomic span.
        self.clinvar_codon_client = ClinVarCodonLookup()
        # PS3/BS3's evidence source (see pipeline/functional_evidence/):
        # ClinGen Evidence Repository (primary) + MaveDB (secondary)
        # functional-assay evidence for this exact variant. Runs after
        # the transcript stage since MaveDB matching needs the coding
        # HGVS notation that stage's structure makes possible.
        self.functional_evidence_client = FunctionalEvidenceLookup()
        # Biological evidence layer (UniProt -> InterPro/Pfam -> AlphaFold
        # DB), run in that order since InterPro/AlphaFold are both keyed
        # by the UniProt accession the UniProt stage resolves.
        self.uniprot_client = UniProtLookup()
        self.interpro_client = InterProLookup()
        self.alphafold_client = AlphaFoldLookup()

        # MMSplice's variant-level service (exon lookup, eligibility,
        # window construction, caching, interpretation) is constructed
        # lazily in `_run_mmsplice_stage`, wrapped around the *same*
        # `MMSpliceModel` instance startup validation / `_model_instances`
        # uses -- never a second, independently-loaded copy of the 5
        # Keras submodels. See `_run_mmsplice_stage`.
        self._mmsplice_service: Optional[MMSpliceService] = None

        self.interpretation_engine = InterpretationEngine()
        self.report_generator = ReportGenerator()

        # Enformer + Borzoi splicing/regulatory AI ensemble (Objectives
        # 3/4/7): one process-wide ModelManager over the "new models"
        # plugin registry (see pipeline/models/pending_plugins.py),
        # wrapped in an EnsembleManager that combines whichever of
        # Enformer/Borzoi are actually available. Both plugins are
        # config-gated off by default (CONFIG.splicing.ENABLE_ENFORMER /
        # ENABLE_BORZOI) -- when off (or their optional pip packages
        # aren't installed), `_run_ensemble_stage` below degrades to "no
        # ensemble evidence" for every variant, exactly like every other
        # optional model in this pipeline; it never raises.
        self.model_registry = build_default_registry()
        self.model_manager = ModelManager(registry=self.model_registry)
        self.ensemble_manager = EnsembleManager(manager=self.model_manager)

        # Per-stage wall-clock profiler (see utils/profiling.py). Wraps
        # every external-call / model-inference stage; never reads or
        # alters what the wrapped stage returns.
        self.enable_profiling = CONFIG.ENABLE_PROFILING if enable_profiling is None else enable_profiling
        self.profiler = StageProfiler()

        self.output_dir = output_dir or CONFIG.OUTPUT_DIR
        # Round 19: creates AND verifies --output-dir is genuinely
        # writable (a bare `os.makedirs(exist_ok=True)` only ever
        # confirms the path exists, never that it's currently
        # writable) -- raises PipelineError immediately if not, before
        # any model load or network call below. See
        # `utils/output_paths.py::ensure_writable_output_dir`'s own
        # docstring for the real run this is fixing: 51 minutes of
        # processing, all 6 variants successfully completed, discarded
        # at the very last line because the output path had become
        # unwritable.
        ensure_writable_output_dir(self.output_dir)
        # Optional path to a patient-metadata JSON file for the clinical
        # PDF report's header (report/summary.py::generate_pdf). None by
        # default -- the report then renders the safe "De-identified /
        # Research Sample" fallback. A missing/corrupt file at this path
        # never crashes the pipeline (see generate_pdf's docstring); the
        # PDF stage itself is also wrapped in try/except in run() below.
        self.patient_meta_path = patient_meta_path

        # Optional path to a QC-metrics JSON sidecar (mean coverage
        # depth, bases at >20x, Q30) for the clinical PDF's Sequencing
        # Quality Control Metrics table (report/summary.py::generate_pdf,
        # ::_parse_qc_metrics). None by default -- this is the normal
        # case for `main.py --vcf` run directly against a hospital's own
        # VCF, where GEPER never touched any upstream FASTQ/BAM and
        # genuinely has no run-level QC to report; the table renders
        # each metric "Not applicable" rather than a gap to fill. Only
        # `bridge/combined_pipeline.py`'s FASTQ->Report workflow (which
        # actually ran kim_pipeline's alignment/QC stages) supplies this.
        self.qc_metrics_path = qc_metrics_path
        # Opt-in negative-result pathway (report/negative_result.py, docs/NEGATIVE_RESULT_REPORTS.md). False (default) keeps the
        # historical fail-closed behaviour: a VCF with no records aborts with PipelineError. When True, a well-formed zero-record
        # VCF yields a distinct negative-result document instead; `variant_caller_completed` is the caller's attestation that the
        # upstream variant caller finished (a plain VCF cannot prove it) -- None/False never yields a clean negative.
        self.negative_result_report = bool(negative_result_report)
        self.variant_caller_completed = variant_caller_completed
        # The verdict of validating the caller manifest (shared/caller_manifest.py): recorded in the document so a reader can see
        # what the completion attestation rests on. `variant_caller_completed` is derived from it by the CLI, never self-declared.
        self.caller_attestation = caller_attestation

        # Patient-observed HPO phenotype terms (see pipeline/hpo/utils.py::
        # build_phenotype_result), the input ACMG's PP4 rule
        # (acmg_rules.py::ACMGRuleEngine._pp4) compares against each
        # variant's gene-level HPO evidence. None by default -- the same
        # "no input supplied" state every prior run was already in, so
        # PP4 continues to report "not_evaluated" exactly as before
        # unless a caller explicitly supplies phenotype terms (CLI:
        # --hpo-terms / --phenotype-file).
        self.phenotype_result = phenotype_result

        # Laboratory-asserted case-level ACMG evidence (pipeline/case_evidence.py::CaseEvidenceSet; CLI:
        # --case-evidence). None by default, so the nine case-level criteria stay "not_evaluated" exactly as before.
        self.case_evidence = case_evidence

        if self.ai_only:
            logger.info(
                "AI-only mode is ON: BLAST is disabled for this pipeline "
                "instance (no NCBI submission, no local blastn call, no "
                "BLAST disk-cache activity). Interpretation relies on the "
                "DNA/RNA/protein foundation models plus ClinVar/dbSNP/"
                "AlphaMissense only."
            )

        # Model instances are constructed lazily (on first routing hit)
        # and cached process-wide via ModelCache inside BaseGenomicModel.
        self._model_instances: Dict[str, Any] = {}

        # The assembly the caller explicitly asked for (may be None).
        # Preserved separately from `self.sequence_context_gen.assembly`
        # so `run()` can tell the difference between "user requested
        # this build" and "we auto-detected it from the VCF header" when
        # doing the preflight assembly validation (issue #5).
        self._cli_assembly = assembly

        # Probed once per process: which models can even be attempted
        # in this environment (e.g. is HyenaDNA's standalone package
        # installed?). Lets the router's selections be filtered
        # up-front instead of re-attempting and re-failing a known-
        # missing model on every single variant (issue #2 / #9).
        self._model_availability: Dict[str, bool] = {
            key: model_cls.is_available() for key, model_cls in MODEL_REGISTRY.items()
        }
        unavailable = [k for k, ok in self._model_availability.items() if not ok]
        if unavailable:
            details = ", ".join(
                f"{_MODEL_DISPLAY_NAMES.get(k, k)} ({MODEL_REGISTRY[k].unavailability_reason()})" for k in unavailable
            )
            logger.warning(
                f"The following model(s) are unavailable in this environment "
                f"and will be skipped wherever routed: {details}."
            )

        # Same probe as above, but for the separate plugin-model family
        # (Enformer/Borzoi/SpliceFormer/SpliceBERT/SPiP -- pipeline/models/*,
        # managed through self.model_manager rather than MODEL_REGISTRY/
        # ModelCache). Kept in its own dict rather than merged into
        # `_model_availability` above: that dict's every "unavailable"
        # entry is looked up directly in `MODEL_REGISTRY` (line above),
        # which the plugin family is deliberately not part of (see
        # `MODEL_REGISTRY`'s own module docstring on why MMSplice needed
        # a separate extended dict for exactly this kind of collision).
        self._plugin_availability: Dict[str, bool] = {
            key: self.model_registry.get(key).is_available() for key in self.model_registry.keys()
        }
        unavailable_plugins = [k for k, ok in self._plugin_availability.items() if not ok]
        if unavailable_plugins:
            details = ", ".join(
                f"{_MODEL_DISPLAY_NAMES.get(k, k)} ({self.model_registry.get(k).unavailability_reason()})"
                for k in unavailable_plugins
            )
            logger.info(
                f"The following optional AI plugin(s) are unavailable/disabled "
                f"in this environment and will be skipped wherever used: {details}."
            )

        # Why each unavailable model is unavailable, by the model class's own `unavailability_reason()` (no CUDA GPU,
        # GPU below the kernel floor, CPU inference not opted in, too little RAM, package missing, disabled by config).
        # Surfaced in the per-variant/run-level `model_checkpoints` status so a DISABLED entry names its real cause.
        self._unavailability_reasons: Dict[str, str] = {}
        for _key, _ok in self._model_availability.items():
            if not _ok:
                self._unavailability_reasons[_key] = MODEL_REGISTRY[_key].unavailability_reason()
        for _key, _ok in self._plugin_availability.items():
            if not _ok:
                self._unavailability_reasons[_key] = self.model_registry.get(_key).unavailability_reason()

        # First load-failure message per model key, kept for the final
        # run summary (issue #7); not every failure mode is caught by
        # `_model_availability` (e.g. a network failure downloading
        # HF weights), so this is populated lazily as failures occur.
        self._model_stage_errors: Dict[str, str] = {}

        # Startup dummy-sequence validation (see _run_startup_validation)
        # runs exactly once per pipeline instance, on the first call to
        # run(). Also tracks which "unavailable" models we've already
        # logged about at the per-variant routing stage, so a model
        # missing from the environment is reported once -- not once per
        # variant that happens to route to it.
        self._startup_validated = False
        self._logged_missing_at_routing: set = set()

        # Data-source version pinning / run provenance (pipeline/provenance.py)
        # -- one collector per pipeline instance (i.e. per run), pre-seeded
        # with every known source as NOT_CONSULTED. Run-level captures
        # (code version, model checkpoints, Ensembl's release, local BLAST+
        # tool versions, bootstrapped-dataset sidecars) happen once, here,
        # rather than per-variant; per-source captures that depend on an
        # actual query response (ClinVar, dbSNP, gnomAD, UniProt, InterPro,
        # AlphaFold, functional evidence) happen in `_process_variant` the
        # first time each stage returns real data -- see
        # `_capture_stage_provenance`.
        self.provenance = RunProvenanceCollector()
        self._gnomad_serving_counts: Dict[str, int] = {}  # EVD-07: gnomAD lookups per serving source this run
        self._capture_startup_provenance()

    def _capture_startup_provenance(self) -> None:
        """
        Run-level provenance captures that don't depend on any specific
        variant: GEPER's own code version, the AI model checkpoint
        identifiers already known to config, Ensembl's current release
        (one lightweight `/info/data` call), local BLAST+ tool versions,
        and whatever's already on disk for the bootstrapped/cached
        datasets (ClinGen gene-validity/dosage, HPO, Orphanet, MANE
        Select, UniProt, AlphaMissense) -- reading their provenance sidecars, never
        triggering a fresh download here. Never raises: every capture is
        independently wrapped so one failing source can't prevent the
        rest (or pipeline startup itself) from proceeding.
        """
        self.geper_code_version = get_geper_code_version()
        self.model_checkpoints = get_model_checkpoint_identifiers()
        # A previous run in this process observed a different set of files.
        # Clearing here, at the same point the collector clears its own stale
        # fallbacks, is what keeps `loaded_artifact` a claim about THIS run.
        reset_loaded_model_artifacts()

        try:
            ensembl = capture_ensembl_release()
            if ensembl.get("version"):
                self.provenance.record(
                    "Ensembl", VersionStatus.VERSION_KNOWN, version=ensembl["version"], endpoint=ensembl["endpoint"]
                )
            else:
                self.provenance.record(
                    "Ensembl",
                    VersionStatus.UNKNOWN,
                    endpoint=ensembl.get("endpoint"),
                    notes=f"Could not reach Ensembl's /info/data endpoint: {ensembl.get('error')}",
                )
        except Exception as exc:  # noqa: BLE001 -- provenance capture must never break pipeline startup
            logger.warning(f"Ensembl release provenance capture failed: {exc}")

        if offline_bundle.offline_enabled():
            # Offline mode: which dated local copy answered each bundle source.
            offline_bundle.capture_offline_provenance(self.provenance)

        try:
            blast = capture_blast_local_tool_versions()
            if blast.get("version"):
                self.provenance.record("BLAST", VersionStatus.VERSION_KNOWN, version=blast["version"])
            elif not self.ai_only:
                self.provenance.record(
                    "BLAST",
                    VersionStatus.UNKNOWN,
                    notes="No local BLAST+ tools found on PATH; remote NCBI BLAST exposes no queryable database version.",
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"BLAST tool-version provenance capture failed: {exc}")

        self._capture_bootstrapped_datasets_provenance()

    def _capture_tool_provenance(self, vcf_header_lines: List[str]) -> None:
        """
        Records the versions of the tools that produced this report (the
        human's ruling, 2026-09-11), each MEASURED where it ran -- see
        `pipeline/provenance.py`'s tool-version block for why tabix is read
        from its binary while the VCF's creating software and bcftools are read from
        the input VCF's own header, and why samtools cannot be recorded here.
        Never a pinned or default value: anything unreadable is recorded as
        UNKNOWN with the reason. Never raises.
        """
        try:
            measured: Dict[str, Dict[str, Optional[str]]] = {}
            uses = [
                ("AlphaMissense lookups", CONFIG.alphamissense.TABIX_BINARY),
                ("gnomAD local lookups", CONFIG.gnomad.TABIX_BINARY),
            ]
            for _, binary in uses:
                if binary not in measured:
                    measured[binary] = capture_tool_version(binary)
            versions = {b: r["version"] for b, r in measured.items() if r["version"]}
            if not versions:
                self.provenance.record(
                    TOOL_SOURCE_TABIX,
                    VersionStatus.UNKNOWN,
                    notes="tabix version could not be read at run time: "
                    + "; ".join(f"`{b}`: {r['error']}" for b, r in measured.items()),
                )
            else:
                if len(set(versions.values())) == 1 and len(versions) == len(measured):
                    version = next(iter(versions.values()))
                else:
                    version = "; ".join(
                        f"{use}: {measured[binary]['version'] or 'could not be read (' + str(measured[binary]['error']) + ')'}"
                        for use, binary in uses
                    )
                self.provenance.record(
                    TOOL_SOURCE_TABIX,
                    VersionStatus.VERSION_KNOWN,
                    version=version,
                    notes="Read from `<binary> --version` at the start of this run, from the binary this run "
                    "invokes -- not copied from the image's package pin.",
                )
        except Exception as exc:  # noqa: BLE001 -- provenance capture must never break a run
            logger.warning(f"tabix tool-version provenance capture failed: {exc}")

        try:
            stamps = parse_vcf_tool_stamps(vcf_header_lines)
            declared = (
                (TOOL_SOURCE_CALLER, "caller", "creating software (no `##source=` line)"),
                (TOOL_SOURCE_BCFTOOLS, "bcftools", "bcftools version (no `##bcftools_*Version=` line)"),
                (TOOL_SOURCE_HTSLIB, "htslib", "htslib version (no `+htslib-` in a `##bcftools_*Version=` line)"),
            )
            for source, key, what in declared:
                if stamps[key]:
                    self.provenance.record(
                        source,
                        VersionStatus.VERSION_KNOWN,
                        version="; ".join(stamps[key]),
                        notes="Read from the input VCF's own header, written by that tool when it produced "
                        "the file. Not measured by this pipeline, which did not run it.",
                    )
                else:
                    self.provenance.record(
                        source,
                        VersionStatus.UNKNOWN,
                        notes=f"The input VCF declares no {what}; what produced this file is not recorded in it.",
                    )
            # samtools and the aligner run upstream on the alignment, which
            # this pipeline never receives; Kim stamps both into its VCF
            # (`##samtoolsVersion=`, `##alignerVersion=`), or writes
            # "NOT READ: <why>" when it could not measure one -- a marker
            # carried through as a marker, never shown as a version.
            upstream = (
                (TOOL_SOURCE_SAMTOOLS, "samtools", "samtools version"),
                (TOOL_SOURCE_ALIGNER, "aligner", "aligner version"),
            )
            for source, key, what in upstream:
                read = [v for v in stamps[key] if not v.startswith(NOT_READ_MARKER)]
                not_read = [v for v in stamps[key] if v.startswith(NOT_READ_MARKER)]
                if read:
                    self.provenance.record(
                        source,
                        VersionStatus.VERSION_KNOWN,
                        version="; ".join(read),
                        notes="Read from the input VCF's own header, stamped at run time by the pipeline that "
                        "ran it." + (f" Also declared: {'; '.join(not_read)}" if not_read else ""),
                    )
                elif not_read:
                    self.provenance.record(
                        source,
                        VersionStatus.UNKNOWN,
                        notes=f"The pipeline that produced the input VCF could not read the {what}: "
                        + "; ".join(not_read),
                    )
                else:
                    self.provenance.record(
                        source,
                        VersionStatus.UNKNOWN,
                        notes=f"Not recorded. It runs upstream on the alignment (BAM), which this pipeline "
                        f"does not receive, and the input VCF declares no {what}.",
                    )
        except Exception as exc:  # noqa: BLE001 -- provenance capture must never break a run
            logger.warning(f"VCF-declared tool-version provenance capture failed: {exc}")

    def _capture_blast_retrieval_provenance(self) -> None:
        """
        Records WHERE this run's BLAST evidence came from -- the network,
        or the on-disk cache a previous run wrote.

        The two are otherwise indistinguishable downstream: a disk-cache
        replay returns the same normalized hits, with the same real
        accessions, in milliseconds (observed: real NCBI hits in 0.015s
        with no NCBI contact). Nothing in the report could tell them
        apart, because `VersionStatus` only ever describes version
        identifiability -- see `pipeline/provenance.py::RetrievalMode`.

        Uses `note_retrieval`, not `record`: this is the retrieval axis
        and must not touch the BLAST tool version already captured at
        startup.
        """
        try:
            counts = self.blast_client.retrieval_counts()
        except Exception as exc:  # noqa: BLE001 -- provenance capture must never break a run
            logger.warning(f"BLAST retrieval-mode provenance capture failed: {exc}")
            return

        live, replayed = counts.get("live", 0), counts.get("cache_replay", 0)
        self.provenance.note_retrieval("BLAST", RetrievalMode.from_counts(live, replayed))
        logger.info(f"BLAST retrieval provenance: {live} live search(es), {replayed} replayed from disk cache.")

    def _capture_bootstrapped_datasets_provenance(self) -> None:
        """
        Reads whatever's currently on disk for every bootstrapped/cached
        dataset (ClinGen gene-validity/dosage, HPO, Orphanet, MANE
        Select, UniProt, Ensembl cache, AlphaMissense). Called at
        pipeline startup AND again after the variant loop completes
        (see `run()`), because these datasets are fetched lazily on
        first actual use (`pipeline/*/bootstrap.py::_ensure`/`ensure_*`),
        not at pipeline construction time -- a startup-only call would
        read a provenance sidecar that doesn't exist yet for any dataset
        whose first download happens while processing the first variant,
        permanently misreporting a genuinely-consulted source as
        "Not consulted this run" (D1, report review round 3). Re-running
        this after variants are processed is safe and cheap: each check
        is just a sidecar-file read, and `RunProvenanceCollector.record`
        only ever upgrades a source's status, never downgrades it.
        """
        self._capture_bootstrapped_dataset_provenance(
            "ClinGen (gene validity)",
            CONFIG.clingen.GENE_VALIDITY_LOCAL_FILE,
            clingen_bootstrap.gene_validity_cache_path(),
        )
        self._capture_bootstrapped_dataset_provenance(
            "ClinGen (dosage sensitivity)",
            CONFIG.clingen.DOSAGE_SENSITIVITY_LOCAL_FILE,
            clingen_bootstrap.dosage_sensitivity_cache_path(),
        )
        self._capture_bootstrapped_dataset_provenance(
            "HPO", CONFIG.hpo.LOCAL_FILE, hpo_bootstrap.genes_to_phenotype_cache_path()
        )
        self._capture_bootstrapped_dataset_provenance("Orphanet", "", orphanet_bootstrap.gene_disorder_cache_path())
        self._capture_bootstrapped_dataset_provenance(
            "MANE Select (NCBI)", CONFIG.mane.LOCAL_FILE, mane_bootstrap.summary_cache_path()
        )
        # UniProt also has a per-variant provenance capture further
        # below (from the live REST API's `X-UniProt-Release` header,
        # when that path is actually used) -- this startup capture and
        # that one can never conflict: `RunProvenanceCollector.record`
        # only ever upgrades a source's recorded status, never
        # downgrades it (see that method's own docstring), so whichever
        # of the two observes the more informative signal wins.
        self._capture_bootstrapped_dataset_provenance(
            "UniProt", CONFIG.uniprot.LOCAL_DATASET_FILE, uniprot_bootstrap.dataset_cache_path()
        )
        self._capture_bootstrapped_dataset_provenance(
            "Ensembl (GTF+CDS gene/transcript cache)", CONFIG.ensembl.LOCAL_FILE, ensembl_bootstrap.dataset_cache_path()
        )

        # AlphaMissense: keyed by build ("hg38"/"hg19", not "GRCh38"/
        # "GRCh37" -- see `models/alphamissense.py::catalogue_cache_path`),
        # and only meaningful if AlphaMissense is actually enabled --
        # otherwise this stays NOT_CONSULTED, correctly, rather than
        # reporting on a catalogue this run will never touch.
        if CONFIG.alphamissense.ENABLED:
            genome_label = alphamissense_resolve_genome_label(self.sequence_context_gen.assembly)
            configured_local = (
                CONFIG.alphamissense.LOCAL_HG38_PATH if genome_label == "hg38" else CONFIG.alphamissense.LOCAL_HG19_PATH
            )
            self._capture_bootstrapped_dataset_provenance(
                "AlphaMissense catalogue", configured_local, alphamissense_catalogue_cache_path(genome_label)
            )

    def _capture_bootstrapped_dataset_provenance(
        self, source: str, configured_local_file: str, auto_fetch_path: str
    ) -> None:
        """
        Records whichever file this source will actually query from for
        this run: an explicitly deployer-configured local file (hashed
        directly -- no GEPER-tracked download to read a sidecar for), or
        the auto-fetch cache path's own provenance sidecar (written by
        the corresponding `pipeline/*/bootstrap.py` at download time,
        possibly in a previous run -- reproducibility needs "what's
        actually being used now", not "what did we just download").
        Records NOT_CONSULTED-preserving UNKNOWN (never raises, never
        silently skips this source) when neither exists yet -- e.g. the
        auto-fetch hasn't happened on first use yet.
        """
        if configured_local_file:
            self.provenance.record(
                **self._provenance_kwargs_from_dataclass(local_file_provenance(source, configured_local_file))
            )
            return
        sidecar = read_dataset_provenance_sidecar(auto_fetch_path)
        if sidecar is None:
            return  # stays NOT_CONSULTED -- no local file configured and nothing fetched yet
        if sidecar.get("release_date") or sidecar.get("version"):
            status = VersionStatus.VERSION_KNOWN
        elif sidecar.get("content_hash"):
            status = VersionStatus.HASH_ONLY
        else:
            status = VersionStatus.TIMESTAMP_ONLY
        self.provenance.record(
            source,
            status,
            version=sidecar.get("version"),
            release_date=sidecar.get("release_date"),
            content_hash=sidecar.get("content_hash"),
            hash_algorithm=sidecar.get("hash_algorithm"),
            query_timestamp=sidecar.get("downloaded_at"),
            endpoint=sidecar.get("url"),
            notes=None
            if status == VersionStatus.VERSION_KNOWN
            else "No release version published/parseable for this download; content hash and download timestamp recorded instead.",
        )

    @staticmethod
    def _provenance_kwargs_from_dataclass(record) -> Dict[str, Any]:
        return {
            "source": record.source,
            "status": record.status,
            "version": record.version,
            "release_date": record.release_date,
            "content_hash": record.content_hash,
            "hash_algorithm": record.hash_algorithm,
            "query_timestamp": record.query_timestamp,
            "endpoint": record.endpoint,
            "notes": record.notes,
        }

    def _timer(self, stage: str):
        """
        Returns the profiler's timing context manager for `stage`, or a
        no-op context manager when profiling is disabled -- callers
        never need an `if self.enable_profiling:` branch of their own.
        """
        if self.enable_profiling:
            return self.profiler.timer(stage)
        return nullcontext()

    def run(
        self,
        vcf_path: str,
        max_variants: Optional[int] = None,
        resume: bool = True,
    ) -> Dict[str, Any]:
        """
        Run the full pipeline on a VCF file and return the JSON document.

        Args:
            vcf_path: Path to the input VCF/VCF.gz.
            max_variants: If set, stop after this many variant records
                (issue #6 -- test-mode debugging against huge VCFs).
                Uses the streaming parser so the file isn't even read
                past that point.
            resume: If True (default) and a previous run already wrote
                geper_results.json to `output_dir`, variants already
                present there are skipped and the run continues from
                where it left off (issue #8 -- Colab-disconnect resume).
        """
        logger.info(f"Starting {SHORT_NAME} pipeline run for '{vcf_path}'.")
        if self.enable_profiling:
            self.profiler.mark_run_start()
        if max_variants is not None and max_variants <= 0:
            raise PipelineError("--max-variants must be a positive integer.")

        json_path = os.path.join(self.output_dir, "geper_results.json")
        report_path = os.path.join(self.output_dir, "geper_report.md")

        # QA-OBS-007: the VCF is STREAMED, never held. Pass 1 (below) reads it once keeping only what the run-level decisions need -- the record
        # count and the set of chromosome names -- and leaves the parser holding the header, the sample columns and the skipped-record counts.
        # The per-variant work then re-reads the file in bounded chunks (`_iter_variant_chunks`), so at most `VCF_CHUNK_SIZE` Variant records
        # exist at once whatever the size of the input. (The result document still accumulates one result per analysed variant: that is the
        # output, not the input.)
        parser = VCFParser(vcf_path)
        if max_variants is not None:
            logger.info(f"Test mode: will stop after {max_variants} variant(s).")
        try:
            variant_count, scanned_chroms = self._scan_vcf(parser, max_variants)
        except VCFParsingError as exc:
            raise PipelineError(f"Fatal error parsing input VCF: {exc}") from exc

        # Tool versions that produced this report -- needs the parsed header.
        self._capture_tool_provenance(parser.header_lines)

        if not variant_count:
            if not self.negative_result_report:
                raise PipelineError(f"'{vcf_path}' contained no usable variant records.")
            return self._write_negative_result(vcf_path, parser, json_path, report_path)

        # --- Assembly preflight (issue #5) ---------------------------------
        # Runs before any variant is processed / any reference sequence
        # is fetched, using the header lines the parser already
        # collected while scanning the records (pass 1).
        # The record chromosomes are passed for the all-mitochondrial exception
        # (card #15): the header alone cannot prove a run is ALL mito.
        record_chroms = sorted(scanned_chroms)  # only the SET of chromosomes matters to both checks
        try:
            resolved_assembly = validate_assembly(parser.header_lines, self._cli_assembly, record_chroms=record_chroms)
        except AssemblyMismatchError as exc:
            raise PipelineError(str(exc)) from exc
        if resolved_assembly:
            # Always the canonical spelling: before this, an explicit `--assembly 37` / `GRCh37.p13` stayed raw here
            # and downstream lookups fell back to GRCh38 (EVD-06).
            self.sequence_context_gen.assembly = resolved_assembly
        # Set ONLY when the exception actually fired -- `validate_assembly`
        # returns None on the no-build path for no other reason now -- so the
        # report can say the build check was skipped, and why.
        assembly_note = (
            mito_only_exemption_reason(parser.header_lines, record_chroms)
            if resolved_assembly is None and not self._cli_assembly
            else None
        )

        # --- Ensembl batch prefetch (Phase 2 performance pass) -------------
        # Best-effort: warms the sequence-context generator's region
        # cache with one batched POST per ~50 variants instead of one
        # GET per variant. Never fatal -- any variant this doesn't
        # manage to prefetch is fetched individually exactly as before
        # when _process_variant reaches it (see
        # SequenceContextGenerator.prefetch_regions docstring).
        try:
            with self._timer("ensembl_prefetch"):
                for chunk in self._iter_variant_chunks(vcf_path, max_variants):
                    self.sequence_context_gen.prefetch_regions(chunk, self.router.recommended_flank_size)
        except Exception as exc:  # noqa: BLE001 - optimization only, must never block a run
            logger.warning(
                f"Ensembl batch prefetch failed unexpectedly ({exc}); continuing with normal per-variant fetching."
            )

        # --- BLAST batch prefetch (Phase 3 performance pass) ---------------
        # Mirrors the Ensembl prefetch immediately above: best-effort,
        # never fatal, and strictly a cache-warming step. Builds every
        # variant's sequence context up front (cheap now that Ensembl
        # regions are already cached -- no extra network calls beyond
        # what the per-variant path would do anyway) purely to collect
        # the *distinct* alt_sequence values that will need BLASTing,
        # then submits them concurrently via BLASTClient.search_many()
        # instead of one at a time, later, serially, inside the main
        # per-variant loop. Every value it populates lands in the exact
        # same BLASTClient cache (in-memory + disk) that
        # `_run_blast_stage` already checks, so a prefetched variant's
        # BLAST stage is a pure cache hit and produces an identical
        # result to the non-prefetched per-variant path. Skipped
        # entirely in AI-only mode, where BLAST never runs at all.
        if not self.ai_only and self.blast_enable_prefetch:
            try:
                with self._timer("blast_prefetch"):
                    for chunk in self._iter_variant_chunks(vcf_path, max_variants):
                        self._prefetch_blast_results(chunk)
            except Exception as exc:  # noqa: BLE001 - optimization only, must never block a run
                logger.warning(
                    f"BLAST batch prefetch failed unexpectedly ({exc}); continuing with normal per-variant BLAST calls."
                )

        # --- MMSplice batch prefetch (execution-speed pass) -----------------
        # Mirrors the BLAST prefetch immediately above: best-effort,
        # never fatal, strictly a cache-warming step that reuses
        # `MMSpliceService.predict_batch()` -- infrastructure that
        # already existed (see loader.py/predictor.py/service.py) but
        # was never called from here before. Skipped when MMSplice
        # itself is unavailable in this environment, exactly like every
        # other MMSplice short-circuit in this file.
        if self.mmsplice_enable_prefetch and self._model_availability.get("mmsplice", True):
            try:
                with self._timer("mmsplice_prefetch"):
                    for chunk in self._iter_variant_chunks(vcf_path, max_variants):
                        self._prefetch_mmsplice_results(chunk)
            except Exception as exc:  # noqa: BLE001 - optimization only, must never block a run
                logger.warning(
                    f"MMSplice batch prefetch failed unexpectedly ({exc}); "
                    "continuing with normal per-variant MMSplice calls."
                )

        # --- Startup model validation ---------------------------------------
        # Runs once per pipeline instance, before any variant is processed.
        if not self._startup_validated:
            self._run_startup_validation()
            self._startup_validated = True

        # DPDP Act 2023 consent metadata (minimal, capture-only -- see
        # report/summary.py::_parse_consent's docstring). Parsed from
        # the same --patient-meta file/dict the PDF renderers already
        # use (`self.patient_meta_path`) -- no new input path. `None`
        # when no --patient-meta was given, or it carried no usable
        # "consent" object; `JSONResultBuilder` renders that as an
        # explicit `null` in geper_results.json, never a fabricated
        # True/False.
        patient_consent = _parse_patient_meta(self.patient_meta_path).get("consent")

        # --- Resume-from-checkpoint (issue #8) ------------------------------
        # PIPE-01/02/03: what an existing checkpoint may be reused for is decided by pipeline/resume_guard.py. The input's
        # identity (VCF bytes, build, sample columns) is stamped on every document this run writes.
        run_fingerprint = resume_guard.build_fingerprint(vcf_path, self.sequence_context_gen.assembly, parser.samples)
        unanalysed = parser.unanalysed_summary()
        if unanalysed is not None and max_variants is not None:
            unanalysed["partial"] = True  # counted only over the records read before --max-variants stopped the parse
        not_assessed = parser.not_assessed_summary()
        if not_assessed is not None and max_variants is not None:
            not_assessed["partial"] = True
        result_builder = JSONResultBuilder(
            vcf_records_not_analysed=unanalysed,
            vcf_calls_not_assessed=not_assessed,
            run_fingerprint=run_fingerprint,
            input_vcf_path=vcf_path,
            assembly=self.sequence_context_gen.assembly,
            assembly_note=assembly_note,
            vcf_samples=parser.samples,
            provenance_collector=self.provenance,
            code_version=self.geper_code_version,
            model_checkpoints=self.model_checkpoints,
            patient_consent=patient_consent,
            # Live reference, snapshotted inside build() -- see
            # JSONResultBuilder.service_health_registry. Without this the
            # run document cannot say that a source failed and recovered,
            # because a handled failure never reaches any variant's
            # `errors` list.
            service_health_registry=HEALTH,
            # Parsed once here and stored on the document, so a later
            # re-render (review/signoff.py's approve()/override()) sees
            # the same QC this run observed instead of falling back to
            # the "no upstream step was observed" branch -- see
            # JSONResultBuilder.qc_metrics' own comment.
            qc_metrics=_parse_qc_metrics(self.qc_metrics_path) if self.qc_metrics_path else None,
        )
        completed_keys = set()
        stats = {"processed": 0, "success": 0, "skipped": 0, "out_of_scope": 0, "failed": 0}

        if os.path.exists(json_path):
            prior_document, unreadable = resume_guard.load_prior(json_path)
            if unreadable is not None:
                verdict, reason = "supersede", f"the existing file could not be read ({unreadable})"
            elif not resume:
                # --no-resume asks for a fresh run, not for the old document to be destroyed.
                verdict, reason = (
                    resume_guard.checkpoint_verdict(prior_document, run_fingerprint)[0],
                    "resume was not requested",
                )
                if verdict == "reuse":
                    verdict = "supersede"
            else:
                verdict, reason = resume_guard.checkpoint_verdict(prior_document, run_fingerprint)
            if verdict == "refuse_reviewed":
                raise PipelineError(
                    f"'{json_path}' already holds a document that has been reviewed ({reason}). The pipeline will not replace a "
                    "reviewed record. Run into a different --output-dir, or move the reviewed document away deliberately."
                )
            if verdict == "reuse":
                reused, left_behind = resume_guard.reusable_results(
                    prior_document, self._selected_variant_keys(vcf_path, max_variants)
                )
                for prior_result in reused:
                    result_builder.add_variant_result(prior_result)
                    completed_keys.add(resume_guard.original_key_of_result(prior_result))
                    stats["processed"] += 1
                    stats[self._classify_variant_result(prior_result)] += 1
                if left_behind:
                    logger.warning(
                        f"Resume: {left_behind} prior result(s) in '{json_path}' are not in this run's VCF selection and were "
                        "NOT carried into the new document."
                    )
                if completed_keys:
                    self._carry_forward_prior_provenance(result_builder, prior_document, completed_keys)
                    logger.info(
                        f"Resuming previous run: {len(completed_keys)} variant(s) already completed in '{json_path}'."
                    )
            else:
                moved = resume_guard.supersede(json_path)
                logger.warning(
                    f"Not resuming from '{json_path}': {reason}. The file was moved to '{moved}' (nothing was deleted) and "
                    "this run starts fresh."
                )

        total = variant_count
        i = 0
        for chunk in self._iter_variant_chunks(vcf_path, max_variants):
            for variant in chunk:
                i += 1
                if self._variant_key(variant) in completed_keys:
                    continue

                logger.info(f"Processing variant {i}/{total}: {variant.chrom}:{variant.pos}")
                variant_result = self._process_variant(variant)
                result_builder.add_variant_result(variant_result)

                stats["processed"] += 1
                stats[self._classify_variant_result(variant_result)] += 1

                if i % CONFIG.CHECKPOINT_INTERVAL == 0:
                    result_builder.write(json_path)
            del chunk  # the chunk's Variant records are released before the next one is read

        # Re-check bootstrapped-dataset provenance now that every variant
        # has been processed: ClinGen/HPO/Orphanet/AlphaMissense download
        # lazily on first use, so the startup-time check in __init__ can
        # run before any of them have actually fetched/cached anything
        # (D1, report review round 3). This re-sweep is what lets a
        # source consulted via the cache path show up as consulted.
        self._capture_bootstrapped_datasets_provenance()

        # Same timing reason: whether BLAST answered from the network or
        # from its on-disk cache is only known once every variant has
        # been searched.
        self._capture_blast_retrieval_provenance()

        # Same timing fix, applied to the "AI model checkpoints"
        # provenance list (F1a, report review round 4): whether
        # SpliceBERT/Evo2/etc actually ran, failed to load, or were
        # simply never applicable to any variant this run is only known
        # after `_process_variant` has run for everything -- computing
        # it at startup (like the old `self.model_checkpoints` snapshot
        # did) can only ever reflect config flags, not what actually
        # happened. Mutates `self.model_checkpoints` in place (the same
        # dict object `result_builder` was constructed with), so
        # `result_builder.build()` below picks up the enriched version.
        run_model_status = rollup_run_status([vr.get("ai_model_status") for vr in result_builder.variant_results])
        # Opt-in and measured (~3.9s per 2.6GB model): every run records the
        # hash the cache DECLARES for what it served; only a run that asks
        # streams the bytes to find out whether that hash is true. Before the
        # finalisation below, so a MISMATCH reaches the record rather than
        # being discovered after it was written.
        if CONFIG.VERIFY_MODEL_ARTIFACT_HASHES:
            verify_loaded_model_artifacts()
        self.model_checkpoints.update(finalize_model_checkpoint_provenance(self.model_checkpoints, run_model_status))

        # Round 17: only true here, after the enrichment immediately
        # above -- every earlier `result_builder.write(json_path)` call
        # (the periodic in-loop checkpoint a few lines up) left this
        # `False`, its honest default, since `model_checkpoints` at that
        # point was still bare config identifiers with no real run
        # status attached. See `report/json_builder.py::
        # JSONResultBuilder.__init__`'s `self.run_complete` comment.
        result_builder.run_complete = True

        # QC gate assessment against explicitly configured thresholds only (never the placeholders): a reviewer-visible
        # "QC unresolved" flag in the document. Informational for the variant pathway; the clinical preflight does the blocking.
        result_builder.qc_assessment = negative_result.evaluate_qc(
            _parse_qc_metrics(self.qc_metrics_path) if self.qc_metrics_path else None
        )

        # PIPE-13: complete or degraded, decided from what actually happened (failed variants, required sources offline),
        # recorded in the document and turned into the process exit code by main(). The report artefacts are added below.
        result_builder.run_status = assess_run_status(stats=stats, offline_services=HEALTH.offline_services())

        json_document = result_builder.build()

        # D3: P/LP, VUS, unclassified and benign kept distinct, and a VUS never read as a negative. Always computed (not only
        # on the opt-in negative pathway): the classification is what the report discloses.
        result_builder.findings_classification = findings_classification.classify_findings(
            json_document.get("variants", []),
            qc_assessment=result_builder.qc_assessment,
            run_status=result_builder.run_status,
            calls_not_assessed=json_document.get("vcf_calls_not_assessed"),
        )
        json_document["findings_classification"] = result_builder.findings_classification

        if (
            self.negative_result_report
            and max_variants is None
            and negative_result.reportable_variant_count(json_document.get("variants", [])) == 0
        ):
            # Records were analysed but none is reportable: attach the distinct negative-result block (additive key).
            neg_doc = self._negative_document(vcf_path, parser, json_document.get("variants", []), variant_count)
            json_document["negative_result"] = neg_doc["negative_result"]
            result_builder.negative_result = neg_doc["negative_result"]

        # Phase 4: batch-relative priority ranking. `priority_score` is
        # per-variant (computed in `_process_variant` via
        # `InterpretationEngine.interpret`), but `priority_rank` is only
        # meaningful relative to the other variants in this run, so it
        # is assigned once here rather than per-variant. Purely additive
        # -- mutates only the `priority_rank` key already reserved for
        # this on each variant's `interpretation.interpretation_result`;
        # every other key is untouched, and a variant whose prioritization
        # engine failed (priority_score is None) simply gets rank=None
        # rather than a fabricated position.
        try:
            self._apply_priority_ranks(json_document.get("variants", []))
        except Exception:
            logger.exception("Batch priority ranking failed; priority_rank left unset for this run.")

        # Case-level, HPO-phenotype-driven ranking (pipeline/case_prioritization.py)
        # -- a SEPARATE, additive signal from Phase 4's priority_rank
        # above; never touches ACMG classification, PP4, confidence,
        # or priority_score (see that module's own docstring). Only
        # runs at all when the patient actually supplied observed HPO
        # terms this run (`--hpo-terms`/`--phenotype-file` ->
        # `self.phenotype_result`) -- with none supplied, this feature
        # simply does not run (no forced/fabricated ranking), exactly
        # as `ACMGRuleEngine._pp4` already stays "not_evaluated" for
        # the same reason.
        if self.phenotype_result and self.phenotype_result.get("hpo_term_ids"):
            try:
                self._apply_case_phenotype_ranking(json_document.get("variants", []))
            except Exception:
                logger.exception("Case-level phenotype ranking failed; case_prioritization left unset for this run.")

        result_builder.write(json_path)
        self.report_generator.write(json_document, report_path)

        # Clinical PDF report (report/summary.py) -- additive output,
        # same as the Markdown report above. Wrapped separately: a
        # rendering bug here must never invalidate an otherwise-
        # successful run that already wrote valid JSON/Markdown.
        # `generate_pdf` itself already swallows a bad --patient-meta
        # file gracefully (see its docstring); this catches genuine
        # ReportLab/layout failures instead.
        pdf_filename = "geper_report_full.pdf"
        pdf_path = os.path.join(self.output_dir, pdf_filename)
        try:
            # No qc_metrics argument: this run already recorded its QC on
            # `json_document` above, and generate_pdf reads it from there.
            generate_pdf(json_document, pdf_path, patient_meta=self.patient_meta_path)
        except Exception as exc:  # noqa: BLE001 - additive output, must never fail an otherwise-successful run
            logger.error(f"Clinical PDF report generation failed ({exc}); JSON/Markdown outputs are unaffected.")
            pdf_path = None

        # Short-form companion PDF (report/summary_short.py) -- a
        # second rendering of this same `json_document`, no new
        # evidence gathering, always written alongside the full report
        # (no CLI flag: both are cheap pure-ReportLab renders of data
        # already in memory, and a lab filing one usually wants both).
        # Wrapped independently of the full report above so neither
        # PDF's failure can suppress the other.
        short_pdf_path = os.path.join(self.output_dir, "geper_report_short.pdf")
        try:
            generate_short_pdf(
                json_document,
                short_pdf_path,
                patient_meta=self.patient_meta_path,
                companion_filename=pdf_filename,
            )
        except Exception as exc:  # noqa: BLE001 - additive output, must never fail an otherwise-successful run
            logger.error(f"Short-form PDF report generation failed ({exc}); other outputs are unaffected.")
            short_pdf_path = None

        logger.info(
            f"{SHORT_NAME} run complete. {len(json_document['variants'])} variant(s) "
            f"total in output. JSON: '{json_path}', Report: '{report_path}'"
            + (f", PDF: '{pdf_path}'" if pdf_path else " (full PDF generation failed -- see error above)")
            + (
                f", Short PDF: '{short_pdf_path}'."
                if short_pdf_path
                else " (short PDF generation failed -- see error above)."
            )
        )
        self._log_run_summary(stats)

        # PIPE-13: a report artefact that could not be rendered makes the run degraded. The JSON was written before the PDFs
        # (so a rendering fault can never invalidate it); it is written once more only when something failed.
        report_failures = []
        if pdf_path is None:
            report_failures.append("report_pdf_failed")
        if short_pdf_path is None:
            report_failures.append("report_short_pdf_failed")
        if report_failures:
            final_status = assess_run_status(
                stats=stats, offline_services=HEALTH.offline_services(), report_failures=report_failures
            )
            result_builder.run_status = final_status
            json_document["run_status"] = final_status
            try:
                record_run_status_on_disk(json_path, final_status)
            except Exception:  # noqa: BLE001 - the run_status in memory still reaches main() through the document
                logger.exception("Could not rewrite the results JSON with the degraded run_status.")
        if json_document.get("run_status", {}).get("status") == "degraded":
            logger.error(
                f"{SHORT_NAME} run is DEGRADED (exit code {EXIT_DEGRADED}): {', '.join(json_document['run_status']['reasons'])}."
            )

        if self.enable_profiling:
            self.profiler.mark_run_end()
            self.profiler.log_summary(logger)
            self._write_benchmark_report()

        return json_document

    def _negative_document(self, vcf_path: str, parser: Any, variants: List[Dict[str, Any]], record_count: int):
        return negative_result.build_negative_result_document(
            input_vcf=vcf_path,
            assembly=self.sequence_context_gen.assembly,
            assembly_note=None,
            vcf_samples=parser.samples,
            vcf_record_count=record_count,
            qc_metrics=_parse_qc_metrics(self.qc_metrics_path) if self.qc_metrics_path else None,
            variant_caller_completed=self.variant_caller_completed,
            caller_attestation=self.caller_attestation,
            pipeline_version=self.geper_code_version,
            run_status=None,
            records_not_analysed=parser.unanalysed_summary(),
            calls_not_assessed=parser.not_assessed_summary(),
            variants=variants,
            provenance=self.provenance.to_list() if self.provenance is not None else [],
        )

    def _write_negative_result(self, vcf_path: str, parser: Any, json_path: str, report_path: str) -> Dict[str, Any]:
        document = self._negative_document(vcf_path, parser, [], 0)
        with open(json_path, "w", encoding="utf-8") as fh:
            json.dump(document, fh, indent=2, default=str)
        with open(report_path, "w", encoding="utf-8") as fh:
            fh.write(negative_result.render_markdown(document))
        logger.warning(
            f"{SHORT_NAME}: no variant records in '{vcf_path}'; negative-result report "
            f"({document['negative_result']['outcome']}) written to '{json_path}'."
        )
        return document

    # ------------------------------------------------------------------
    # Performance profiling / benchmark report
    # ------------------------------------------------------------------
    def _write_benchmark_report(self) -> None:
        """
        Persists the per-stage timing profile collected by
        `self.profiler` for this run to `geper_benchmark.json` and
        `geper_benchmark.md` in the output directory, so a before/after
        comparison across two runs (e.g. remote BLAST vs local, or with
        vs without BLAST prefetch/caching) doesn't depend on scraping
        log output. Never fatal -- a failure to write the report is
        logged and otherwise ignored, since it must not take down an
        otherwise-successful run.
        """
        try:
            json_path = os.path.join(self.output_dir, "geper_benchmark.json")
            md_path = os.path.join(self.output_dir, "geper_benchmark.md")
            with open(json_path, "w", encoding="utf-8") as fh:
                fh.write(self.profiler.to_json())
            with open(md_path, "w", encoding="utf-8") as fh:
                fh.write(self.profiler.to_markdown())
            logger.info(f"Wrote performance profile: '{json_path}', '{md_path}'.")
        except OSError as exc:  # noqa: BLE001 - profiling output must never fail a run
            logger.warning(f"Could not write benchmark report ({exc}).")

    # ------------------------------------------------------------------
    # Startup validation
    # ------------------------------------------------------------------
    def _run_startup_validation(self) -> None:
        """
        Load and smoke-test every *available* model exactly once, with a
        short valid dummy sequence, before any real variant is
        processed. This turns "the pipeline is 40 minutes into a run
        and HyenaDNA just crashed on variant #8,412" into "the startup
        report says HyenaDNA failed, right now, before anything else
        happened."

        Design decision, stated explicitly rather than left implicit:
        a model that FAILS this validation is not allowed to take the
        whole pipeline down with it (that would break the graceful-
        degradation architecture the rest of GEPER is built on, and
        would make one broken model a hard stop for every other model
        and every other variant). Instead, a failing model is demoted
        to unavailable for the rest of *this* run -- the same
        mechanism already used for a genuinely-missing package like
        HyenaDNA's `standalone_hyenadna` -- and the routed-model
        fallback in `_filter_available_models` takes over from there.
        This is "fail fast" at the level of an individual model
        (immediately, before wasting any variant-processing time on
        it) while keeping the pipeline itself resilient, which is what
        "production-ready" requires for a multi-model system: a single
        model's failure must never be a reason to produce zero results
        for the rest of an overnight run.

        Models instantiated here are cached into `self._model_instances`
        (the same dict `_run_dna_model` / `_run_rna_stage` /
        `_run_protein_stage` use), so a model validated at startup is
        reused, not reloaded, the first time a variant actually routes
        to it -- satisfying "load each model only once" end to end.
        """
        rows: List[Dict[str, str]] = []

        for key, model_cls in MODEL_REGISTRY.items():
            display = _MODEL_DISPLAY_NAMES.get(key, key)

            if not self._model_availability.get(key, True):
                reason = model_cls.unavailability_reason()
                rows.append(
                    {
                        "name": display,
                        "device": "n/a",
                        "precision": "n/a",
                        "max_length": "n/a",
                        "status": f"SKIP ({reason})",
                    }
                )
                continue

            dummy_sequence = _DUMMY_SEQUENCE_BY_MODEL.get(key)
            try:
                instance = self._model_instances.get(key) or model_cls()
                instance.predict(dummy_sequence)
                self._model_instances[key] = instance
                max_len = instance.reported_max_length()
                rows.append(
                    {
                        "name": display,
                        "device": str(instance.device),
                        "precision": instance._report_precision(),
                        "max_length": str(max_len) if max_len is not None else "n/a",
                        "status": "PASS",
                    }
                )
            except (ModelLoadError, ModelInferenceError) as exc:
                message = str(exc)[:600]
                logger.error(
                    f"Startup validation FAILED for '{key}' ({display}): "
                    f"{message}. Demoting this model to unavailable for "
                    "the remainder of this run; variants that would have "
                    "routed to it will fall back per the router's rules."
                )
                self._model_availability[key] = False
                self._model_stage_errors.setdefault(key, message)
                rows.append(
                    {
                        "name": display,
                        "device": "n/a",
                        "precision": "n/a",
                        "max_length": "n/a",
                        "status": f"FAIL ({message[:120]})",
                    }
                )

        self._probe_standalone_plugins_at_startup()

        self._log_startup_report(rows)

    # Standalone splice-prediction plugins run directly through
    # `self.model_manager` (see `_run_standalone_splice_plugin_stage`'s
    # own docstring for why these two are separate from the Enformer/
    # Borzoi ensemble): eagerly probed here, once, for the same reason
    # `_run_startup_validation`'s main loop above eagerly probes
    # HyenaDNA/Evo2/RNA-FM/ESM-2/MMSplice -- so a checkpoint that can't
    # load (F1b, report review round 4: SpliceBERT's HuggingFace
    # checkpoint failed to instantiate in the last two verified runs)
    # is discovered before the first variant, not implicitly on it.
    _STANDALONE_PLUGIN_KEYS = ("spliceformer", "splicebert")

    def _probe_standalone_plugins_at_startup(self) -> None:
        """
        Forces `ModelManager.get()` once for each standalone splice
        plugin that's cheaply "available" (config-enabled, dependency
        installed) but hasn't actually been load-tested yet. This does
        not change runtime behavior: `ModelManager.get()` already caches
        a load failure permanently in `self._failed` (see that class's
        docstring) and `_run_standalone_splice_plugin_stage` already
        never re-attempts the expensive load once failed -- but without
        this eager probe, that first (potentially slow, up to
        `CONFIG.splicing.SPLICEBERT_LOAD_TIMEOUT_SECS`) load attempt,
        and its failure, only happen implicitly on variant #1, and the
        cached failure message is then re-logged once per subsequent
        variant by `ModelManager.predict()`'s own `logger.info(str(exc))`
        (cheap, but noisy, and easy to misread as a retry). Resolving it
        here means: one clear log line, before any variant, and
        `self._plugin_availability[key]` flips to False on failure so
        `_run_standalone_splice_plugin_stage`'s per-variant gate skips
        calling into `self.model_manager` at all for the rest of this
        run -- eliminating the repeat log lines too, not just the cost.
        """
        for key in self._STANDALONE_PLUGIN_KEYS:
            if not self._plugin_availability.get(key, False):
                continue  # already known unavailable (disabled/missing dependency); nothing to load-test
            display = _MODEL_DISPLAY_NAMES.get(key, key)
            try:
                self.model_manager.get(key)
                logger.info(f"Startup validation PASSED for '{key}' ({display}).")
            except PluginUnavailableError as exc:
                message = str(exc)[:600]
                logger.error(
                    f"Startup validation FAILED for '{key}' ({display}): {message}. Demoting this "
                    "plugin to unavailable for the remainder of this run; every variant will report "
                    "it as unavailable rather than re-attempting the load."
                )
                self._plugin_availability[key] = False
                self._model_stage_errors.setdefault(key, message)

    @staticmethod
    def _log_startup_report(rows: List[Dict[str, str]]) -> None:
        """
        Render the startup model-validation table.

        Column widths are computed dynamically from the actual content
        of every row (with a floor matching the original nominal
        widths), rather than hardcoded fixed widths. A hardcoded
        `Precision` width of 16, for example, silently breaks the
        moment any model reports a precision string longer than that
        -- Python's `f"{s:<16}"` does NOT truncate an already-longer
        string, it just emits it unpadded, so the very next column's
        content gets glued directly onto the end of it with zero
        separating whitespace. This is exactly what happened for
        AlphaMissense's `_report_precision()` -- `"n/a (lookup table,
        no weights)"` is 31 characters, so its row rendered as
        `...n/a (lookup table, no weights)n/a         PASS` with no
        gap before the Max Length column's own "n/a". Computing each
        column's width as `max(nominal_floor, longest value in that
        column) + gap` guarantees at least one gap's worth of
        whitespace between every column for every row, independent of
        how long any individual field happens to be -- covering not
        just this specific string but any future model name / status
        message / precision string that doesn't fit the original
        assumptions either.
        """
        gap = 2
        columns = [
            ("name", "Model", 24),
            ("device", "Device", 10),
            ("precision", "Precision", 16),
            ("max_length", "Max Length", 12),
            ("status", "Status", 0),  # last column: no padding needed
        ]

        widths = {}
        for key, label, floor in columns:
            longest_value = max((len(str(row.get(key, ""))) for row in rows), default=0)
            widths[key] = max(floor, len(label), longest_value) + gap

        def _render_row(values: Dict[str, str]) -> str:
            parts = []
            for i, (key, _label, _floor) in enumerate(columns):
                text = str(values.get(key, ""))
                if i == len(columns) - 1:
                    parts.append(text)  # last column: no trailing padding
                else:
                    parts.append(f"{text:<{widths[key]}}")
            return "".join(parts)

        header = _render_row({key: label for key, label, _floor in columns})
        lines = ["", f"===== {SHORT_NAME} Startup Model Validation =====", "", header, "-" * len(header)]
        for row in rows:
            lines.append(_render_row(row))
        lines.append("=" * len(header))
        logger.info("\n".join(lines))

    # ------------------------------------------------------------------
    # Run-summary / bookkeeping helpers (issue #7, #8)
    # ------------------------------------------------------------------
    # ── QA-OBS-007: streaming access to the input VCF ──────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _scan_vcf(parser: VCFParser, max_variants: Optional[int]) -> Tuple[int, set]:
        """Pass 1: stream the records once, keeping only their COUNT and the set of chromosome names (what the assembly preflight and the
        progress counter need). Leaves `parser` holding the header, sample columns and skipped-record counts, exactly as a full parse did."""
        count = 0
        chroms: set = set()
        iterator = parser.iter_variants()
        if max_variants is not None:
            iterator = itertools.islice(iterator, max_variants)
        try:
            for variant in iterator:
                count += 1
                chroms.add(variant.chrom)
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()
        return count, chroms

    @staticmethod
    def _iter_variant_chunks(vcf_path: str, max_variants: Optional[int]) -> Iterator[List[Variant]]:
        """Re-read the VCF and yield its records in lists of at most `CONFIG.VCF_CHUNK_SIZE`, in file order, honouring `max_variants`.
        Nothing but the current chunk is referenced here, so memory for the INPUT is bounded by the chunk size, not by the file."""
        size = _vcf_chunk_size()
        iterator = VCFParser(vcf_path).iter_variants()
        if max_variants is not None:
            iterator = itertools.islice(iterator, max_variants)
        try:
            while True:
                chunk = list(itertools.islice(iterator, size))
                if not chunk:
                    return
                yield chunk
        except VCFParsingError as exc:
            raise PipelineError(f"Fatal error parsing input VCF: {exc}") from exc
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()

    def _selected_variant_keys(self, vcf_path: str, max_variants: Optional[int]) -> set:
        """The (chrom, pos, ref, alt) key of every selected record, streamed (only needed when a checkpoint is being reused)."""
        keys = set()
        for chunk in self._iter_variant_chunks(vcf_path, max_variants):
            keys.update(self._variant_key(v) for v in chunk)
        return keys

    @staticmethod
    def _variant_key(variant: Variant) -> Tuple[str, int, str, str]:
        return (variant.chrom, variant.pos, variant.ref, variant.alt)

    @staticmethod
    def _carry_forward_prior_provenance(result_builder, prior_document, completed_keys) -> None:
        """
        Keep the prior run's provenance alongside the variants this run
        is reusing from it.

        Every run-level field on `result_builder` is THIS run's, so
        without this the carried-forward variants are stamped with a
        model set, code version, service-health snapshot and timestamp
        under which they were never processed -- and the merged
        document is indistinguishable from a clean run, which makes it
        a false claim rather than a gap.

        `prior_document` is already fully loaded by the resume path,
        which reads only its `variants` key: this stops discarding what
        that object already holds rather than collecting anything new.
        The count is the number of DISTINCT variants carried, the same
        value the resume log line reports, so the two cannot disagree.

        DO NOT INLINE THIS BACK INTO `run()`. It is a one-line body and
        it will look like pointless indirection to a future tidy-up
        sweep -- that is exactly why this paragraph exists. It was
        extracted so the resume WIRING is drivable by a test:
        `tests/test_model_version_provenance.py::ResumeWiringTests`
        calls it directly, because nothing in the suite constructs a
        `GeperPipeline` (verified 2026-09-02: zero test files do) and
        building the first orchestrator harness was out of scope for
        the change this fix shipped in. Production behaviour is
        IDENTICAL to the inline call it replaced -- the seam buys
        testability and nothing else.

        Inlining it would silently un-test the wiring on the precise
        defect this method exists to fix, which is the failure mode
        that reached the human as a false claim in the first place.

        See `report/json_builder.py::note_carried_forward_provenance`
        for the three states a resumed run actually has.
        """
        result_builder.note_carried_forward_provenance(prior_document, len(completed_keys))

    @staticmethod
    def _variant_key_from_dict(variant_dict: Dict[str, Any]) -> Tuple[str, int, str, str]:
        return (
            variant_dict.get("chrom"),
            variant_dict.get("pos"),
            variant_dict.get("ref"),
            variant_dict.get("alt"),
        )

    @staticmethod
    def _apply_priority_ranks(variant_results: List[Dict[str, Any]]) -> None:
        """
        Phase 4: assigns each variant's batch-relative `priority_rank`
        (1 = highest priority in this run) via
        `prioritization_engine.rank_batch`, mutating each variant's
        `interpretation_result` in place.

        Note: `variant_result["interpretation_result"]` and
        `variant_result["interpretation"]["interpretation_result"]` are
        the same dict object (see `build_variant_result`'s passthrough
        logic), so mutating one key here updates both places a caller
        might look for it -- no double-write needed.

        Variants where prioritization failed (`priority_score` is
        `None`, or `interpretation_result` is missing/errored) get
        `priority_rank = None` rather than a fabricated position.
        """
        scores: List[Any] = []
        targets: List[Any] = []
        for vr in variant_results:
            ir = vr.get("interpretation_result")
            if isinstance(ir, dict) and "error" not in ir:
                scores.append(ir.get("priority_score"))
                targets.append(ir)
            else:
                scores.append(None)
                targets.append(None)

        ranks = rank_batch(scores)
        for target, rank in zip(targets, ranks):
            if target is not None:
                target["priority_rank"] = rank

    def _apply_case_phenotype_ranking(self, variant_results: List[Dict[str, Any]]) -> None:
        """
        Case-level, HPO-phenotype-driven ranking (see
        `pipeline/case_prioritization.py` for the full design
        rationale and why this is NOT the same thing as
        `_apply_priority_ranks` above). Only called from `run()` when
        `self.phenotype_result` actually carries patient-observed HPO
        terms this run.

        Writes each variant's result under a NEW, separate
        `case_prioritization` top-level key -- deliberately not nested
        inside `interpretation_result` (which `_apply_priority_ranks`
        mutates) -- so it is visually and structurally obvious in the
        JSON output that this signal never touched ACMG/PP4/confidence/
        priority, matching the strict separation this feature's spec
        requires.

        Per-variant `hpo` results and `priority_score` are read
        straight off each already-built `variant_results` entry
        (`vr["hpo"]`, `vr["interpretation_result"]["priority_score"]`)
        -- nothing here re-queries HPO or recomputes priority.
        """
        ontology = get_shared_ontology()
        patient_term_ids = list(self.phenotype_result.get("hpo_term_ids") or [])

        hpo_results: List[Optional[Dict[str, Any]]] = []
        priority_scores: List[Optional[float]] = []
        for vr in variant_results:
            hpo_results.append(vr.get("hpo"))
            ir = vr.get("interpretation_result")
            priority_scores.append(ir.get("priority_score") if isinstance(ir, dict) and "error" not in ir else None)

        results = rank_case(hpo_results, priority_scores, patient_term_ids, ontology)
        for vr, result in zip(variant_results, results):
            vr["case_prioritization"] = result.to_dict()

    @staticmethod
    def _classify_variant_result(variant_result: Dict[str, Any]) -> str:
        """
        Buckets one variant's result into success/skipped/out_of_scope/
        failed for the run summary. A variant this run deliberately
        never evaluated at all (`out_of_scope` -- no current producer as
        of round 14, B2, which replaced the mitochondrial compartment's
        whole-variant rejection with per-criterion gating instead; this
        bucket remains legitimate infrastructure for a future genuinely-
        unassessable variant class) is checked FIRST and returned as its
        own bucket, distinct from "skipped": "skipped"
        means GEPER tried to build sequence context and couldn't
        (a real gap), while "out_of_scope" means GEPER never attempted
        anything for this variant by design -- collapsing the two would
        repeat the exact missing-vs-empty bug class this project keeps
        fixing, just at the run-summary level instead of a single
        field's. A variant with no sequence context could never have
        been analyzed by any model, so it's "skipped". A variant is
        "failed" only when it has no usable ACMG interpretation to show
        for it (`interpretation_result` missing or itself an
        `{"error": ...}` record -- the same check `_apply_priority_ranks`
        already uses) -- NOT merely because `errors` is non-empty.
        `errors` accumulates every independently-caught, non-fatal
        per-stage failure (a single BLAST/ClinVar/gnomAD/etc. lookup
        hiccup, one AI model failing to load, ...), any one of which
        used to flip an otherwise fully-interpreted variant to "failed"
        in the summary even though a complete, valid ACMG report was
        produced. Best-effort partial evidence is still a "success"
        here; per-stage detail remains visible in `errors` on the
        variant itself for anyone who wants it.
        """
        if variant_result.get("out_of_scope"):
            return "out_of_scope"
        context = variant_result.get("sequence_context", {})
        if context.get("error") is not None:
            return "skipped"
        interpretation_result = variant_result.get("interpretation_result")
        if not isinstance(interpretation_result, dict) or "error" in interpretation_result:
            return "failed"
        return "success"

    def _log_run_summary(self, stats: Dict[str, int]) -> None:
        """Print the clear, glanceable end-of-run summary requested in issue #7."""
        lines = ["", "===== GEPER Run Summary =====", "", "Loaded:"]
        for key in MODEL_REGISTRY:
            display = _MODEL_DISPLAY_NAMES.get(key, key)
            if not self._model_availability.get(key, True):
                reason = MODEL_REGISTRY[key].unavailability_reason()
                lines.append(f"  \u2717 {display} ({reason})")
            elif ModelCache.is_cached(key):
                lines.append(f"  \u2713 {display}")
            elif key in self._model_stage_errors:
                lines.append(f"  \u2717 {display} (failed: {self._model_stage_errors[key]})")
            else:
                lines.append(f"  \u2013 {display} (not invoked -- no variant routed to it)")
        lines.append("")
        lines.append(f"Processed variants: {stats['processed']}")
        lines.append(f"Successful predictions: {stats['success']}")
        lines.append(f"Skipped: {stats['skipped']}")
        # Round 14, B2: no code path currently produces an `out_of_scope`
        # result (see `_classify_variant_result`'s docstring) -- printing
        # this line unconditionally, forever, at 0 would be exactly the
        # permanent-looks-like-a-real-metric line round 7's coverage-
        # breadth finding already flagged as bad practice (a reader learns
        # to skim past a line that never changes). Shown only when the
        # bucket is actually non-empty; the label is generic, not
        # "(mitochondrial)", since the bucket itself never was chrM-
        # specific in code, only in its one prior caller.
        if stats["out_of_scope"]:
            lines.append(f"Out of scope: {stats['out_of_scope']}")
        lines.append(f"Failed: {stats['failed']}")
        lines.append("==============================")
        logger.info("\n".join(lines))

    # ------------------------------------------------------------------
    # Per-variant pipeline
    # ------------------------------------------------------------------
    def _process_variant(self, variant: Variant) -> Dict[str, Any]:
        # Round 8 (option (a)) rejected every chrM variant here outright,
        # before any evidence stage or the ACMG engine ever ran. Round 14
        # (B2) replaces that whole-variant rejection with per-criterion,
        # per-evidence-source compartment gating instead: a chrM variant
        # now runs the real pipeline below, but the evidence sources with
        # no mtDNA validity are never queried (see the `is_mtdna_variant`
        # gate further down, where gnomAD/AlphaMissense/MMSplice/Enformer/
        # Borzoi/SpliceFormer/SpliceBERT are skipped with an honest
        # reason instead of called), and `pipeline/acmg_rules.py::
        # ACMGRuleEngine.evaluate`'s own compartment gate pre-marks the 7
        # criteria those sources fed (plus, for non-protein-coding
        # mitochondrial genes, 6 more) `not_evaluated` with their own
        # reason before their real logic would otherwise run.
        errors: List[str] = []

        # --- Variant normalization: early gate (see pipeline/variant_normalization.py) ---
        # Runs BEFORE sequence-context fetching or any provider/ACMG-rule
        # stage below -- every one of them keys off variant.pos/ref/alt,
        # so `variant` is replaced here (not just annotated) with its
        # normalized form. Multi-allelic splitting already happened in
        # `pipeline/vcf_parser.py`; this only does parsimony trimming +
        # (when enabled) reference-guided left-alignment of indels.
        normalization_result = self._run_normalization_stage(variant, errors)
        if normalization_result.get("normalized"):
            n = normalization_result["normalized"]
            variant = dataclasses.replace(variant, pos=n["pos"], ref=n["ref"], alt=n["alt"])

        sequence_context = None
        try:
            flank_size = self.router.recommended_flank_size(variant)
            with self._timer("sequence_context"):
                sequence_context = self.sequence_context_gen.build_context(variant, flank_size)
            self._note_sequence_context_reference_check(sequence_context, variant, errors)
        except (SequenceGenerationError, ExternalAPIError) as exc:
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"Sequence context generation failed: {detail}")
            logger.error(errors[-1])

        dna_model_results: Dict[str, Any] = {}
        dna_models_used: List[str] = []
        if sequence_context is not None:
            try:
                model_keys = self.router.route(variant, sequence_context)
            except Exception as exc:  # noqa: BLE001
                detail = str(exc) or type(exc).__name__
                errors.append(f"Routing failed: {detail}")
                model_keys = []

            model_keys = self._filter_available_models(model_keys, variant, errors)

            for model_key in model_keys:
                try:
                    result = self._run_dna_model(model_key, sequence_context.alt_sequence)
                    dna_model_results[model_key] = result
                    dna_models_used.append(model_key)
                except (ModelLoadError, ModelInferenceError) as exc:
                    # INVESTIGATED AND FOUND CURRENTLY UNREACHABLE (2026-08-31):
                    # every `raise ModelLoadError(...)`/`raise
                    # ModelInferenceError(...)` in this codebase (models/
                    # hyenadna.py, models/evo2.py, models/base_model.py,
                    # pipeline/models/base.py) passes an explicit,
                    # non-empty message -- none is ever raised bare, so
                    # `str(exc)` cannot actually be empty here today.
                    # Fixed anyway for uniformity with the other eleven
                    # str(exc) sites in this sweep and as future-proofing:
                    # the immunity is a fact about today's call sites
                    # across several independently-changeable files, not
                    # a property the type system enforces -- a future
                    # bare `raise ModelLoadError()` would otherwise
                    # reopen this exact defect at this site silently.
                    detail = str(exc) or type(exc).__name__
                    errors.append(f"Model '{model_key}' failed: {detail}")
                    logger.error(errors[-1])
                    self._model_stage_errors.setdefault(model_key, detail[:120])

        # ClinGen + transcript-structure resolution: moved ahead of the
        # protein/AlphaMissense stages below (they used to run first,
        # before any transcript data existed) because
        # `_run_alphamissense_stage` now needs `transcript_result` to
        # classify missense eligibility via the same transcript-CDS-frame
        # `protein_effect_flags` machinery BP7/BP1 use, rather than the
        # legacy protein-translator window (see
        # `pipeline/router.py::SequenceRouter.is_missense_eligible`'s
        # docstring). Neither stage depends on anything computed below
        # it here -- `_run_clingen_stage` only needs `variant`, and
        # `_run_transcript_stage` only needs `variant` + `clingen_result`
        # -- so this reorder changes no other stage's inputs.
        clingen_result = self._run_clingen_stage(variant, errors)
        transcript_result = self._run_transcript_stage(variant, clingen_result, errors)
        self._attach_hgvs_c(normalization_result, transcript_result)

        rna_result = self._run_rna_stage(variant, sequence_context, errors)
        protein_result = self._run_protein_stage(variant, sequence_context, errors, transcript_result)
        # mtDNA compartment gate (round 14, B2): AlphaMissense (no
        # mitochondrial catalogue rows), MMSplice/Enformer/Borzoi/
        # SpliceFormer/SpliceBERT (all nuclear-trained splice/regulatory
        # models, meaningless for a genome with no spliceosome), and
        # gnomAD's nuclear-only dataset (see `_run_gnomad_stage` below)
        # are never even QUERIED for a chrM variant -- not merely ignored
        # by the ACMG engine (`pipeline/acmg_rules.py`'s own compartment
        # gate) once results come back. This is what `test_mtdna_*`
        # asserts at the provenance/call level, not just the output: no
        # real cost is spent on a resource that is structurally wrong for
        # this compartment, and every skip is honestly recorded, never
        # silently absent. See `pipeline/acmg_rules.py`'s
        # `_MTDNA_STRUCTURALLY_INAPPLICABLE_REASONS` for the full
        # per-criterion rationale this mirrors.
        is_mtdna_variant = is_mitochondrial_chrom(variant.chrom)
        mtdna_result: Optional[Dict[str, Any]] = None
        if is_mtdna_variant:
            mtdna_result = self._run_mtdna_stage(variant)
            # `pipeline/acmg_rules.py`'s `mtdna_*_skip_result` functions
            # are small and standalone specifically so they (and their
            # exact reason text) can be unit-tested without importing
            # this module -- see their own docstrings.
            alphamissense_result = mtdna_alphamissense_skip_result()
            mmsplice_result = mtdna_mmsplice_skip_result()
            ensemble_result = mtdna_ensemble_skip_result()
            spliceformer_result = mtdna_splice_plugin_skip_result()
            splicebert_result = mtdna_splice_plugin_skip_result()
        else:
            alphamissense_result = self._run_alphamissense_stage(variant, transcript_result, errors)
            mmsplice_result = self._run_mmsplice_stage(variant, errors)
            ensemble_result = self._run_ensemble_stage(variant, sequence_context, errors)
            # Standalone splice-prediction plugins for BP7 (see
            # pipeline/acmg_rules.py::ACMGRuleEngine._bp7) -- distinct from
            # the Enformer/Borzoi ensemble above (see
            # _run_standalone_splice_plugin_stage's own docstring for why).
            spliceformer_result = self._run_standalone_splice_plugin_stage("spliceformer", sequence_context, errors)
            splicebert_result = self._run_standalone_splice_plugin_stage("splicebert", sequence_context, errors)

        blast_result = self._run_blast_stage(sequence_context, errors)
        dbsnp_result = self._run_dbsnp_stage(variant, errors)
        clinvar_result = self._run_clinvar_stage(variant, dbsnp_result, errors)
        gnomad_result = mtdna_gnomad_skip_result() if is_mtdna_variant else self._run_gnomad_stage(variant, errors)
        indigenomes_result = self._indigenomes_retired_result()
        thousand_genomes_sas_result = self._run_thousand_genomes_sas_stage(variant, dbsnp_result, errors)
        conservation_result = self._run_conservation_stage(variant, errors)
        hpo_result = self._run_hpo_stage(clingen_result, errors)
        orphanet_result = self._run_orphanet_stage(clingen_result, errors)
        clinvar_codon_result = self._run_clinvar_codon_stage(variant, transcript_result, errors)
        functional_evidence_result = self._run_functional_evidence_stage(
            variant, clingen_result, transcript_result, errors
        )

        # Biological evidence layer: UniProt -> InterPro/Pfam -> AlphaFold
        # DB, in that order -- InterPro and AlphaFold are both keyed by
        # the UniProt accession the first stage resolves, and both take
        # the same transcript-verified canonical protein position (see
        # `canonical_protein_position`'s docstring in pipeline/pvs1/utils.py
        # for exactly what it guarantees and when it is honestly `None`
        # instead of a guess).
        protein_position = canonical_protein_position(transcript_result, variant.pos)
        # Round 16: a gene whose Ensembl biotype confirms it has no
        # protein-coding transcript at all (tRNA/rRNA/lncRNA/...) has no
        # protein product, full stop -- there is no UniProt entry,
        # InterPro/Pfam domain, or AlphaFold DB structure to ever find
        # for it. Querying anyway and reporting the inevitable "not
        # found" indistinguishably from a real failed lookup misreports
        # gene biology as a data gap (this was previously masked for
        # mitochondrial tRNA/rRNA genes specifically -- see
        # `pipeline/acmg_rules.py::non_protein_coding_gene_reason`'s own
        # docstring for why this is deliberately NOT mtDNA-specific: a
        # nuclear ncRNA gene has the exact same property). Skipped
        # honestly, the same shape as `mtdna_gnomad_skip_result` etc.
        # above, rather than spending a real query on a resource that is
        # structurally never going to have an answer.
        skip_reason = non_protein_coding_gene_reason(transcript_result)
        if skip_reason:
            uniprot_result = {"found": False, "skipped": True, "reason": skip_reason}
            interpro_result = {"found": False, "skipped": True, "reason": skip_reason}
            alphafold_result = {"found": False, "skipped": True, "reason": skip_reason}
        else:
            uniprot_result = self._run_uniprot_stage(variant, clingen_result, errors)
            interpro_result = self._run_interpro_stage(uniprot_result, protein_position, errors)
            alphafold_result = self._run_alphafold_stage(uniprot_result, protein_position, errors)

        interpretation = self.interpretation_engine.interpret(
            variant_dict=variant.to_dict(),
            dna_models_used=dna_models_used,
            clinvar_result=clinvar_result,
            dbsnp_result=dbsnp_result,
            protein_result=protein_result,
            blast_result=blast_result,
            alphamissense_result=alphamissense_result,
            mmsplice_result=mmsplice_result,
            gnomad_result=gnomad_result,
            conservation_result=conservation_result,
            clingen_result=clingen_result,
            uniprot_result=uniprot_result,
            interpro_result=interpro_result,
            alphafold_result=alphafold_result,
            rna_result=rna_result,
            ensemble_result=ensemble_result,
            transcript_result=transcript_result,
            clinvar_codon_result=clinvar_codon_result,
            hpo_result=hpo_result,
            phenotype_result=self.phenotype_result,
            functional_evidence_result=functional_evidence_result,
            spliceformer_result=spliceformer_result,
            splicebert_result=splicebert_result,
            mtdna_population_result=(mtdna_result or {}).get("population"),
            case_evidence=(
                self.case_evidence.for_variant(variant.chrom, variant.pos, variant.ref, variant.alt)
                if self.case_evidence is not None
                else None
            ),
        )

        context_dict = (
            {
                "chrom": sequence_context.chrom,
                "window_start": sequence_context.window_start,
                "window_end": sequence_context.window_end,
                "flank_size": sequence_context.flank_size,
                "length": sequence_context.length,
            }
            if sequence_context is not None
            else {"error": "sequence context unavailable"}
        )

        ai_model_status = self._build_ai_model_status(
            dna_models_used=dna_models_used,
            dna_model_results=dna_model_results,
            rna_result=rna_result,
            protein_result=protein_result,
            alphamissense_result=alphamissense_result,
            mmsplice_result=mmsplice_result,
            ensemble_result=ensemble_result,
            spliceformer_result=spliceformer_result,
            splicebert_result=splicebert_result,
        )

        self._capture_stage_provenance(
            clinvar_result=clinvar_result,
            dbsnp_result=dbsnp_result,
            gnomad_result=gnomad_result,
            uniprot_result=uniprot_result,
            interpro_result=interpro_result,
            alphafold_result=alphafold_result,
            functional_evidence_result=functional_evidence_result,
            conservation_result=conservation_result,
        )

        return build_variant_result(
            variant_dict=variant.to_dict(),
            sequence_context=context_dict,
            dna_model_results=dna_model_results,
            rna_result=rna_result,
            protein_result=protein_result,
            alphamissense_result=alphamissense_result,
            mmsplice_result=mmsplice_result,
            blast_result=blast_result,
            clinvar_result=clinvar_result,
            dbsnp_result=dbsnp_result,
            gnomad_result=gnomad_result,
            indigenomes_result=indigenomes_result,
            thousand_genomes_sas_result=thousand_genomes_sas_result,
            conservation_result=conservation_result,
            clingen_result=clingen_result,
            uniprot_result=uniprot_result,
            interpro_result=interpro_result,
            alphafold_result=alphafold_result,
            transcript_result=transcript_result,
            clinvar_codon_result=clinvar_codon_result,
            hpo_result=hpo_result,
            orphanet_result=orphanet_result,
            functional_evidence_result=functional_evidence_result,
            normalization_result=normalization_result,
            spliceformer_result=spliceformer_result,
            splicebert_result=splicebert_result,
            interpretation=interpretation,
            errors=errors,
            ai_splicing_ensemble_result=ensemble_result,
            ai_model_status=ai_model_status,
            mtdna_result=mtdna_result,
        )

    def _run_mtdna_stage(self, variant: Variant) -> Dict[str, Any]:
        """Mitochondrial evidence stage; logic lives in `pipeline/mtdna/population.py::run_mtdna_stage` (kept apart from the nuclear gnomAD stage)."""
        from pipeline.mtdna.population import run_mtdna_stage

        return run_mtdna_stage(variant, timer=self._timer)

    def _capture_gnomad_provenance(self, gnomad_result: Dict[str, Any]) -> None:
        """
        EVD-07: gnomAD provenance describes what actually served the lookup, not what the build's GraphQL
        dataset id says. Before, every non-skipped result recorded `VERSION_KNOWN` with the static GraphQL
        `datasetId` -- including a result that was an error, one served by a locally-provisioned VCF (whose release
        GEPER cannot know), and one replayed from the cache. Now:

          * an error is `UNKNOWN` and never a version;
          * a GraphQL answer is `VERSION_KNOWN` with the dataset id, as before;
          * a local-VCF answer is `TIMESTAMP_ONLY` with the file's identity stamp (path, size, modification times of
            the VCF and its index) -- no release and no content hash is claimed, because none was computed;
          * a cache replay is `TIMESTAMP_ONLY`; the release it was stored under is not recorded.

        The per-run counts by serving source are carried in the notes, so a run that mixed sources says so even
        though the collector keeps one record per source (the most informative status wins).
        """
        build = gnomad_normalize_build(self.sequence_context_gen.assembly)
        error = gnomad_result.get("error")
        source = gnomad_result.get("source")
        outcome = "error" if error is not None else str(source or "unknown")
        serving = self.__dict__.setdefault("_gnomad_serving_counts", {})
        serving[outcome] = serving.get(outcome, 0) + 1
        counts = ", ".join(f"{name}={count}" for name, count in sorted(serving.items()))
        mix = f" Lookups by serving source this run so far: {counts}."

        if error is not None:
            self.provenance.record("gnomAD", VersionStatus.UNKNOWN, notes=f"Most recent query failed: {error}.{mix}")
        elif source == "graphql":
            dataset_id = gnomad_dataset_id_for_build(build)
            if dataset_id:
                self.provenance.record("gnomAD", VersionStatus.VERSION_KNOWN, version=dataset_id, notes=mix.strip())
            else:
                self.provenance.record(
                    "gnomAD",
                    VersionStatus.UNKNOWN,
                    notes=f"Served by the gnomAD GraphQL API, but no dataset id is known for build {build}.{mix}",
                )
        elif source == "local_index":
            path = (CONFIG.gnomad.GRCH37_LOCAL_VCF if build == "GRCh37" else CONFIG.gnomad.GRCH38_LOCAL_VCF) or None
            self.provenance.record(
                "gnomAD",
                VersionStatus.TIMESTAMP_ONLY,
                endpoint=path,
                notes=f"Served from a locally-provisioned gnomAD VCF; {local_file_stamp(path)}. "
                f"No release version or content hash is known to GEPER.{mix}",
            )
        else:
            self.provenance.record(
                "gnomAD",
                VersionStatus.TIMESTAMP_ONLY,
                notes=f"Served from the gnomAD result cache (source: {source or 'unspecified'}); the release the cached "
                f"answer was fetched from is not recorded.{mix}",
            )

    def _capture_stage_provenance(
        self,
        *,
        clinvar_result: Dict[str, Any],
        dbsnp_result: Dict[str, Any],
        gnomad_result: Optional[Dict[str, Any]],
        uniprot_result: Optional[Dict[str, Any]],
        interpro_result: Optional[Dict[str, Any]],
        alphafold_result: Optional[Dict[str, Any]],
        functional_evidence_result: Optional[Dict[str, Any]],
        conservation_result: Optional[Dict[str, Any]] = None,
    ) -> None:
        """
        Per-variant provenance capture for the sources whose version
        signal only appears in an actual query response (unlike the
        run-level captures in `_capture_startup_provenance`). Called
        once per variant; cheap and idempotent -- `RunProvenanceCollector
        .record`'s own priority ordering means calling this every
        variant, not just the first, is harmless (a later call with the
        same or better info just re-confirms/upgrades the existing
        record, never downgrades it). Never raises: each source's
        capture is independent, so one malformed result can't prevent
        the others from being recorded.
        """
        try:
            if clinvar_result:
                if clinvar_result.get("error") is not None:
                    self.provenance.record(
                        "ClinVar", VersionStatus.UNKNOWN, notes=f"Most recent query failed: {clinvar_result['error']}"
                    )
                else:
                    self.provenance.record(
                        "ClinVar",
                        VersionStatus.TIMESTAMP_ONLY,
                        notes="ClinVar E-utilities exposes no database-wide release version; each matched record's own 'last_evaluated' date is captured in that record already.",
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"ClinVar provenance capture failed: {exc}")

        try:
            if dbsnp_result:
                build = (dbsnp_result.get("detail") or {}).get("dbsnp_build")
                if build:
                    self.provenance.record("dbSNP", VersionStatus.VERSION_KNOWN, version=f"dbSNP build {build}")
                elif dbsnp_result.get("error") is not None:
                    self.provenance.record(
                        "dbSNP", VersionStatus.UNKNOWN, notes=f"Most recent query failed: {dbsnp_result['error']}"
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"dbSNP provenance capture failed: {exc}")

        try:
            if gnomad_result and not gnomad_result.get("skipped"):
                # Called through the class so a duck-typed `self` (as the provenance unit tests use) works too.
                GeperPipeline._capture_gnomad_provenance(self, gnomad_result)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"gnomAD provenance capture failed: {exc}")

        try:
            if uniprot_result and not uniprot_result.get("skipped"):
                if uniprot_result.get("release"):
                    self.provenance.record(
                        "UniProt",
                        VersionStatus.VERSION_KNOWN,
                        version=f"UniProt {uniprot_result['release']}",
                        release_date=uniprot_result.get("release_date"),
                    )
                elif uniprot_result.get("error") is not None:
                    self.provenance.record(
                        "UniProt", VersionStatus.UNKNOWN, notes=f"Most recent query failed: {uniprot_result['error']}"
                    )
                elif uniprot_result.get("source") == "local_dataset":
                    self.provenance.record(
                        "UniProt",
                        VersionStatus.TIMESTAMP_ONLY,
                        notes="Served from a locally-configured dataset this run, not the live REST API; no release header available.",
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"UniProt provenance capture failed: {exc}")

        try:
            if interpro_result and not interpro_result.get("skipped"):
                if interpro_result.get("api_version"):
                    self.provenance.record(
                        "InterPro", VersionStatus.VERSION_KNOWN, version=f"InterPro {interpro_result['api_version']}"
                    )
                elif interpro_result.get("error") is not None:
                    self.provenance.record(
                        "InterPro", VersionStatus.UNKNOWN, notes=f"Most recent query failed: {interpro_result['error']}"
                    )
                elif interpro_result.get("source") == "local_dataset":
                    self.provenance.record(
                        "InterPro",
                        VersionStatus.TIMESTAMP_ONLY,
                        notes="Served from a locally-configured dataset this run, not the live REST API; no version header available.",
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"InterPro provenance capture failed: {exc}")

        try:
            if alphafold_result and not alphafold_result.get("skipped"):
                if alphafold_result.get("model_version"):
                    self.provenance.record(
                        "AlphaFold DB",
                        VersionStatus.VERSION_KNOWN,
                        version=f"AlphaFold DB v{alphafold_result['model_version']}",
                    )
                elif alphafold_result.get("error") is not None:
                    self.provenance.record(
                        "AlphaFold DB",
                        VersionStatus.UNKNOWN,
                        notes=f"Most recent query failed: {alphafold_result['error']}",
                    )
                else:
                    # The query SUCCEEDED but carried no version. Without
                    # this branch nothing was recorded, and because the
                    # collector pre-seeds every known source at
                    # NOT_CONSULTED, the table did not merely omit
                    # AlphaFold -- it asserted "never queried this run"
                    # about a source that answered and contributed data.
                    # UNKNOWN is defined for exactly this: queried, but
                    # nothing beyond a timestamp obtainable.
                    self.provenance.record(
                        "AlphaFold DB",
                        VersionStatus.UNKNOWN,
                        notes=(
                            "Queried successfully; the response carried no model version."
                            if alphafold_result.get("found")
                            else "Queried successfully; no predicted structure available for this accession."
                        ),
                    )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"AlphaFold DB provenance capture failed: {exc}")

        try:
            if functional_evidence_result:
                # `consulted_sources` (see
                # `pipeline/functional_evidence/models.py::
                # FunctionalEvidenceResult`) names every source whose
                # gene index was actually fetched while resolving this
                # variant, regardless of whether it ended up having a
                # record for this exact HGVS. Recording TIMESTAMP_ONLY
                # from this list (rather than branching on `source`/
                # `found` alone, as before) is what makes a genuinely-
                # queried-but-empty MaveDB or ClinGen ERepo distinct
                # from a never-consulted one in the provenance table --
                # report review round 6, "MaveDB provenance masking".
                for consulted in functional_evidence_result.get("consulted_sources") or []:
                    provenance_name = _FUNCTIONAL_EVIDENCE_PROVENANCE_NAME.get(consulted)
                    if provenance_name:
                        self.provenance.record(
                            provenance_name,
                            VersionStatus.TIMESTAMP_ONLY,
                            notes=_FUNCTIONAL_EVIDENCE_PROVENANCE_NOTE.get(consulted, ""),
                        )
                if functional_evidence_result.get("error") is not None:
                    # The composite provider doesn't disclose which of
                    # ERepo/MaveDB the failure was in -- honestly
                    # recorded against both rather than guessing one.
                    # `RunProvenanceCollector.record`'s own priority
                    # ordering (UNKNOWN < TIMESTAMP_ONLY) means this can
                    # never downgrade a source the loop above already
                    # recorded as genuinely consulted, this variant or
                    # an earlier one.
                    note = f"A functional-evidence query failed this run: {functional_evidence_result['error']}"
                    self.provenance.record("Functional evidence (ClinGen ERepo)", VersionStatus.UNKNOWN, notes=note)
                    self.provenance.record("Functional evidence (MaveDB)", VersionStatus.UNKNOWN, notes=note)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Functional-evidence provenance capture failed: {exc}")

        try:
            if conservation_result and not conservation_result.get("skipped"):
                source = conservation_result.get("source") or ""
                error = conservation_result.get("error")
                # `source` names the provider(s) that actually answered
                # this query (see pipeline/conservation/provider.py --
                # "local_bigwig"/"ucsc_api" feed PhyloP/PhastCons,
                # "myvariant_gerp" feeds GERP++; a "+"-joined string when
                # more than one contributed), joined from a cache hit
                # ("cache") equally counts as consulted this run -- the
                # scores came from a real prior query, not a guess.
                if "local_bigwig" in source or "ucsc_api" in source or source == "cache":
                    self.provenance.record(
                        "Conservation (PhyloP/PhastCons, UCSC)",
                        VersionStatus.TIMESTAMP_ONLY,
                        notes="No source-wide release version captured for this pass (UCSC's per-track "
                        "'dataTime' is not yet wired through -- see pipeline/provenance.py's module "
                        "docstring); only the query timestamp is recorded.",
                    )
                if "myvariant_gerp" in source or source == "cache":
                    self.provenance.record(
                        "Conservation (GERP++, MyVariant.info)",
                        VersionStatus.TIMESTAMP_ONLY,
                        notes="MyVariant.info exposes only its own internal document-revision counter, "
                        "not a GERP/dbNSFP data release, so no version is recorded; only the query "
                        "timestamp is.",
                    )
                if error is not None and not conservation_result.get("found"):
                    note = f"Most recent query failed: {error}"
                    self.provenance.record("Conservation (PhyloP/PhastCons, UCSC)", VersionStatus.UNKNOWN, notes=note)
                    self.provenance.record("Conservation (GERP++, MyVariant.info)", VersionStatus.UNKNOWN, notes=note)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Conservation provenance capture failed: {exc}")

    # ------------------------------------------------------------------
    # Individual stage helpers
    # ------------------------------------------------------------------
    def _filter_available_models(self, model_keys: List[str], variant: Variant, errors: List[str]) -> List[str]:
        """
        Drop any routed model that isn't available in this environment
        (issue #2: HyenaDNA missing must never crash the pipeline --
        it should be skipped, logged, and the run should continue). If
        every routed model turns out to be unavailable, fall back to
        HyenaDNA (GEPER's universal default DNA model; itself
        defensively length-capped) so the variant still gets *some*
        DNA-level analysis rather than none. HyenaDNA previously
        filled this same "last resort" role for the sub-case DNABERT-2
        used to cover -- DNABERT-2 itself has been removed from GEPER
        entirely (see LICENSE_AUDIT.md).

        Note: a graceful "model X isn't installed, skipping" is logged
        but deliberately *not* added to the variant's `errors` list
        when a fallback still produces a result -- this is expected,
        handled degradation, not a failure, and shouldn't count as one
        in the run summary (issue #7).

        Logging policy: a model's unavailability is a fixed, run-wide
        fact established once at startup (constructor-time package
        detection, then confirmed/refined by `_run_startup_validation`)
        -- it does not change from variant to variant, so re-logging a
        full warning for every single variant that happens to route to
        it is pure noise on a multi-million-variant VCF (this was
        reported as issue #2: the same "not installed; skipping"
        message repeating for every variant). Each missing model is
        therefore logged in detail exactly once per run, the first
        time routing actually needs it; every subsequent occurrence is
        a silent, free (Set membership check) skip.
        """
        available = [k for k in model_keys if self._model_availability.get(k, True)]
        missing = [k for k in model_keys if not self._model_availability.get(k, True)]

        for model_key in missing:
            if model_key in self._logged_missing_at_routing:
                continue
            self._logged_missing_at_routing.add(model_key)
            display = _MODEL_DISPLAY_NAMES.get(model_key, model_key)
            logger.warning(
                f"Model '{model_key}' ({display}) is not available "
                f"(unavailable/not installed) and will be skipped for "
                f"every variant routed to it this run -- first "
                f"encountered at {variant.chrom}:{variant.pos}. This "
                "message will not repeat for subsequent variants."
            )

        if not available and model_keys:
            if self._model_availability.get(HYENADNA, True):
                logger.warning(
                    f"{variant.chrom}:{variant.pos}: all routed models were unavailable; falling back to HyenaDNA."
                )
                available = [HYENADNA]
            else:
                errors.append("No DNA foundation model available for this variant.")

        return available

    def _run_dna_model(self, model_key: str, sequence: str) -> Dict[str, Any]:
        if model_key not in self._model_instances:
            model_class = MODEL_REGISTRY[model_key]
            self._model_instances[model_key] = model_class()
        model = self._model_instances[model_key]
        with self._timer(f"model:{model_key}"):
            return model.predict(sequence)

    def _run_rna_stage(self, variant: Variant, sequence_context, errors: List[str]) -> Dict[str, Any]:
        if sequence_context is None:
            return {"skipped": True, "reason": "no sequence context available"}
        if not self.router.requires_rna_analysis(variant):
            return {"skipped": True, "reason": "variant not flagged as transcript-relevant"}

        try:
            rna_context = self.rna_generator.generate(sequence_context)
            if "rna_fm" not in self._model_instances:
                self._model_instances["rna_fm"] = MODEL_REGISTRY["rna_fm"]()
            with self._timer("model:rna_fm"):
                rna_fm_result = self._model_instances["rna_fm"].predict(rna_context.alt_rna)
            rna_fm_result["ref_rna_preview"] = rna_context.ref_rna[:60]
            rna_fm_result["alt_rna_preview"] = rna_context.alt_rna[:60]
            return rna_fm_result
        except (SequenceGenerationError, ModelLoadError, ModelInferenceError) as exc:
            # INVESTIGATED AND FOUND CURRENTLY UNREACHABLE (2026-08-31):
            # every raise of these three types in this codebase passes an
            # explicit, non-empty message -- none is ever raised bare, so
            # `str(exc)` cannot actually be empty here today. Fixed
            # anyway for uniformity with the other sites in this sweep
            # and as future-proofing: the immunity is a fact about
            # today's call sites across several independently-changeable
            # files, not something the type system enforces.
            detail = str(exc) or type(exc).__name__
            errors.append(f"RNA-FM stage failed: {detail}")
            logger.error(errors[-1])
            self._model_stage_errors.setdefault("rna_fm", detail[:120])
            # `skipped: True` is kept (not flipped to False) so every
            # existing downstream reader that gates on it -- e.g.
            # `pipeline/interpretation_result.py`'s
            # `ai_context_models` check -- keeps treating a crashed
            # stage exactly like a legitimately-skipped one for
            # control-flow purposes (there is no usable RNA-FM output
            # either way). `error` is new: it's what lets
            # `pipeline/stage_schemas.py::StageEvidence.from_raw`
            # resolve this to `ERROR` instead of `NOT_RUN` -- see that
            # module's docstring for why the two were indistinguishable
            # before this key existed.
            return {"skipped": True, "reason": detail, "error": detail}

    def _build_esm2_input(
        self, variant: Variant, transcript_result
    ) -> "tuple[Optional[VariantPeptides], Dict[str, Any]]":
        """
        The variant-specific peptide ESM-2 is allowed to see, plus the `esm2_input`
        provenance block. Built from the transcript's verified CDS
        (`pipeline/variant_peptides.py`), never from the flat genomic window that
        `ProteinTranslator` reads. Returns `(peptides_or_None, block)`; `peptides`
        is None whenever ESM-2 must not run, and the block then carries a
        structured `skip_code`/`skip_reason`.
        """
        try:
            transcript = transcript_from_result(transcript_result)
            outcome = build_variant_peptides(
                transcript,
                variant.pos,
                variant.ref,
                variant.alt,
                max_residues=int(CONFIG.models.ESM2_MAX_SAFE_TOKENS) - ESM2_SPECIAL_TOKENS,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed: never embed an unverified peptide
            detail = str(exc) or type(exc).__name__
            logger.error(f"ESM-2 variant-peptide construction failed: {detail}")
            outcome = PeptideSkip(SKIP_CONSTRUCTION_ERROR, f"Peptide construction raised: {detail}")

        if isinstance(outcome, PeptideSkip):
            return None, {
                "basis": "transcript_cds",
                "status": "skipped",
                "skip_code": outcome.code,
                "skip_reason": outcome.message,
            }

        block: Dict[str, Any] = {"basis": "transcript_cds", **outcome.to_dict()}
        if not outcome.protein_changed:
            # Synonymous: the peptides are recorded, but the protein is unchanged, so an
            # ESM-2 embedding of it carries no variant-specific signal. Not counted as used.
            block.update(
                status="skipped",
                skip_code=SKIP_PROTEIN_UNCHANGED,
                skip_reason="Synonymous change: the reference and alternate proteins are identical.",
            )
            return None, block
        block["status"] = "used"
        return outcome, block

    def _run_protein_stage(
        self, variant: Variant, sequence_context, errors: List[str], transcript_result=None
    ) -> Dict[str, Any]:
        if sequence_context is None:
            return {"skipped": True, "reason": "no sequence context available"}
        if not self.router.requires_protein_analysis(variant):
            return {"skipped": True, "reason": "variant flagged as non-coding"}

        try:
            rna_context = self.rna_generator.generate(sequence_context)
            protein_context = self.protein_translator.translate_context(rna_context)

            # The old flat-window translation is kept, unchanged, in `translation`: the PVS1
            # fallback (`pipeline/pvs1/utils.py::_protein_null_flags`) still reads it. It is NOT
            # an ESM-2 input any more, because it is frame-/strand-/splice-unaware and need not
            # even contain the variant.
            translation = {
                "ref_protein": protein_context.ref_protein,
                "alt_protein": protein_context.alt_protein,
            }

            peptides, esm2_input = self._build_esm2_input(variant, transcript_result)
            esm2_result = None
            if peptides is not None:
                if "esm2" not in self._model_instances:
                    self._model_instances["esm2"] = MODEL_REGISTRY["esm2"]()
                with self._timer("model:esm2"):
                    esm2_result = self._model_instances["esm2"].predict(peptides.alt_peptide)

            result: Dict[str, Any] = {
                # Top-level `skipped` keeps its historical meaning (no usable legacy window ORF) so
                # PVS1's fallback behaves exactly as before; it is False when ESM-2 ran. ESM-2's own
                # outcome is carried by the absent `esm2` key, `reason` and `esm2_input`.
                "skipped": (not protein_context.alt_orf_found) and esm2_result is None,
                "translation": translation,
                "legacy_window_orf_found": bool(protein_context.alt_orf_found),
                "esm2_input": esm2_input,
            }
            if esm2_result is not None:
                result["esm2"] = esm2_result
            else:
                result["reason"] = esm2_input.get("skip_reason", "ESM-2 was not run")
                result["esm2_skip_code"] = esm2_input.get("skip_code")
            return result
        except (SequenceGenerationError, ModelLoadError, ModelInferenceError) as exc:
            # INVESTIGATED AND FOUND CURRENTLY UNREACHABLE (2026-08-31):
            # every raise of these three types in this codebase passes an
            # explicit, non-empty message -- none is ever raised bare, so
            # `str(exc)` cannot actually be empty here today. Fixed
            # anyway for uniformity with the other sites in this sweep
            # and as future-proofing: the immunity is a fact about
            # today's call sites across several independently-changeable
            # files, not something the type system enforces.
            detail = str(exc) or type(exc).__name__
            errors.append(f"Protein/ESM-2 stage failed: {detail}")
            logger.error(errors[-1])
            self._model_stage_errors.setdefault("esm2", detail[:120])
            # `skipped: True` stays True (see `_run_rna_stage`'s
            # matching comment for why -- ESM-2's own downstream
            # consumers still gate on this). Note `_run_alphamissense_stage`
            # no longer reads this result at all: its eligibility gate
            # is decided from `transcript_result`, not from whether
            # this ESM-2 translation succeeded (see that method's
            # docstring). `error` is new -- see `_run_rna_stage`'s comment.
            return {"skipped": True, "reason": detail, "error": detail}

    def _run_alphamissense_stage(
        self, variant: Variant, transcript_result: Dict[str, Any], errors: List[str]
    ) -> Dict[str, Any]:
        """
        Routes to AlphaMissense only for variants the router classifies
        as an eligible missense substitution (see
        SequenceRouter.is_missense_eligible) -- never for synonymous,
        intronic, splice, frameshift, or structural variants. Eligibility
        is decided from `transcript_result` (the transcript-CDS-frame
        `protein_effect_flags` machinery BP7/BP1 also use), not from the
        protein stage's ESM-2 translation -- AlphaMissense's own lookup
        below is keyed on genomic chrom:pos:ref:alt, never on the
        translated ref/alt protein string, so it has no dependency on
        that stage having found an ORF in its local window. Runs after
        `_run_transcript_stage` (earlier in `_process_variant`) rather
        than after the protein stage for that reason.

        Follows the exact same graceful-degradation shape as every
        other stage: a missing/failed AlphaMissense never aborts the
        variant, only records `errors` and returns a `skipped` result.
        """
        if not self.router.is_missense_eligible(variant, transcript_result):
            return {
                "skipped": True,
                "reason": "variant is not an eligible missense substitution "
                "(synonymous, nonsense, frameshift, structural, non-coding, "
                "or undeterminable-consequence variants are never routed to "
                "AlphaMissense)",
            }

        if not self._model_availability.get("alphamissense", True):
            if "alphamissense" not in self._logged_missing_at_routing:
                self._logged_missing_at_routing.add("alphamissense")
                logger.warning(
                    f"AlphaMissense is not available in this environment "
                    f"and will be skipped for every missense variant this "
                    f"run -- first encountered at {variant.chrom}:{variant.pos}. "
                    "This message will not repeat for subsequent variants."
                )
            return {"skipped": True, "reason": "AlphaMissense not available in this environment"}

        lookup_key = f"{variant.chrom}:{variant.pos}:{variant.ref}:{variant.alt}"
        assembly = self.sequence_context_gen.assembly
        try:
            if "alphamissense" not in self._model_instances:
                self._model_instances["alphamissense"] = MODEL_REGISTRY["alphamissense"]()
            with self._timer("model:alphamissense"):
                result = self._model_instances["alphamissense"].predict(lookup_key, assembly=assembly)
            result["skipped"] = False
            return result
        except (ModelLoadError, ModelInferenceError) as exc:
            # INVESTIGATED AND FOUND CURRENTLY UNREACHABLE (2026-08-31):
            # every raise of these two types in this codebase passes an
            # explicit, non-empty message -- none is ever raised bare, so
            # `str(exc)` cannot actually be empty here today. Fixed
            # anyway for uniformity with the other sites in this sweep
            # and as future-proofing: the immunity is a fact about
            # today's call sites across several independently-changeable
            # files, not something the type system enforces.
            detail = str(exc) or type(exc).__name__
            errors.append(f"AlphaMissense stage failed: {detail}")
            logger.error(errors[-1])
            self._model_stage_errors.setdefault("alphamissense", detail[:120])
            # `skipped: True` stays True (see `_run_rna_stage`'s
            # matching comment); `error` is new -- and, unlike
            # RNA-FM/protein, this one also flows into
            # `pipeline/stage_schemas.py::RawEvidenceBundle` directly
            # (`alphamissense` is one of its 11 required fields), so
            # this fix is what lets that boundary resolve a genuine
            # AlphaMissense crash to `ERROR` instead of `NOT_RUN`.
            return {"skipped": True, "reason": detail, "error": detail}

    def _run_mmsplice_stage(self, variant: Variant, errors: List[str]) -> Dict[str, Any]:
        """
        Runs MMSplice for every variant (unlike AlphaMissense, eligibility
        here is a splice-window distance check MMSpliceService itself
        performs -- there's no upstream translation step to gate on
        first). Never raises: `MMSpliceService.predict` already
        implements requirement #13's "never crash the pipeline"
        contract internally, returning a well-formed
        `supported=False/predicted=False` result with a recorded reason
        for anything from "wrong variant type" to "Ensembl unreachable"
        to an unexpected internal error -- this wrapper's own try/except
        is a second, defense-in-depth layer plus the same
        model-availability short-circuit every other stage uses.
        """
        if not self._model_availability.get("mmsplice", True):
            if "mmsplice" not in self._logged_missing_at_routing:
                self._logged_missing_at_routing.add("mmsplice")
                logger.warning(
                    f"MMSplice is not available in this environment and will "
                    f"be skipped for every variant this run -- first "
                    f"encountered at {variant.chrom}:{variant.pos}. This "
                    "message will not repeat for subsequent variants."
                )
            return {
                "supported": False,
                "predicted": False,
                "skip_reason": "MMSplice not available in this environment",
                "interpretation": "MMSplice not available in this environment",
            }

        try:
            service = self._get_mmsplice_service()
            with self._timer("model:mmsplice"):
                # `predict()` checks `MMSplicePredictionCache` first
                # (see `MMSpliceService._prepare`), so any variant
                # already scored by `_prefetch_mmsplice_results`'s
                # batched pass below is a pure cache hit here -- same
                # result dict, no repeat Keras call.
                return service.predict(variant)
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth; MMSpliceService.predict should already catch everything
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds the log line, the
            # stage-error truncation, and all three returned fields so
            # none of them can diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"MMSplice stage failed: {detail}")
            logger.error(errors[-1])
            self._model_stage_errors.setdefault("mmsplice", detail[:120])
            # `supported`/`predicted` stay False (this stage has no
            # "skipped" key at all, so keeping both False is what
            # already-existing downstream readers of this shape
            # expect for "no usable MMSplice result"). `error` is new
            # -- MMSplice is one of `RawEvidenceBundle`'s 11 required
            # fields (see `pipeline/stage_schemas.py`), and without
            # this key a genuine crash here previously resolved to
            # `NOT_FOUND` ("checked, no splice effect"), not just
            # `NOT_RUN` -- an even more misleading label for a crash,
            # since it implied the lookup succeeded.
            return {
                "supported": False,
                "predicted": False,
                "skip_reason": detail[:300],
                "interpretation": detail[:300],
                "error": detail[:300],
            }

    def _get_mmsplice_service(self) -> MMSpliceService:
        """
        Idempotently construct (or reuse) the single `MMSpliceService`
        for this run, wrapped around the *same* `MMSpliceModel`
        instance startup validation / `_model_instances` uses -- never
        a second, independently-loaded copy of the 5 Keras submodels.
        Shared by `_run_mmsplice_stage` (per-variant) and
        `_prefetch_mmsplice_results` (batched) so both go through
        identical construction and therefore share one
        `MMSplicePredictionCache`.
        """
        if "mmsplice" not in self._model_instances:
            self._model_instances["mmsplice"] = MODEL_REGISTRY["mmsplice"]()
        if self._mmsplice_service is None or self._mmsplice_service.model is not self._model_instances["mmsplice"]:
            self._mmsplice_service = MMSpliceService(
                model=self._model_instances["mmsplice"],
                sequence_context_generator=self.sequence_context_gen,
                species=self.sequence_context_gen.species,
                assembly=self.sequence_context_gen.assembly,
            )
        return self._mmsplice_service

    def _prefetch_blast_results(self, variants: List[Variant]) -> None:
        """
        Best-effort batch warm-up of the BLAST client's cache for an
        entire variant list. Builds each variant's sequence context
        (reusing the already-prefetched Ensembl region cache, so this
        adds no network calls of its own beyond what per-variant
        processing would do anyway), collects the distinct
        `alt_sequence` values, and submits them to
        `BLASTClient.search_many()` -- which runs them concurrently
        (remote) or in parallel local subprocesses (local) instead of
        one blocking call per variant later in the main loop.

        A variant whose sequence context can't be built here (e.g. a
        transient Ensembl error not covered by the prefetch cache) is
        simply skipped -- `_process_variant` will build it again the
        normal way when it reaches that variant, and `_run_blast_stage`
        will BLAST it individually at that point exactly as it always
        has. Nothing here is a precondition for correctness, only for
        speed.
        """
        sequences: List[str] = []
        seen = set()
        for variant in variants:
            try:
                flank_size = self.router.recommended_flank_size(variant)
                context = self.sequence_context_gen.build_context(variant, flank_size)
            except (SequenceGenerationError, ExternalAPIError) as exc:
                logger.warning(
                    f"BLAST prefetch: could not build sequence context for "
                    f"{variant.chrom}:{variant.pos} ({exc}); this variant will "
                    "get its own individual BLAST call during normal processing."
                )
                continue
            if context.alt_sequence not in seen:
                seen.add(context.alt_sequence)
                sequences.append(context.alt_sequence)

        if not sequences:
            return

        logger.info(
            f"BLAST prefetch: submitting {len(sequences)} distinct sequence(s) "
            f"(from {len(variants)} variant(s)) via '{self.blast_client.mode}' mode."
        )
        self.blast_client.search_many(sequences)

    def _prefetch_mmsplice_results(self, variants: List[Variant]) -> None:
        """
        Best-effort batch warm-up of the MMSplice prediction cache for
        an entire variant list -- same shape as
        `_prefetch_blast_results` immediately above.

        This is execution-path only: `MMSpliceService.predict_batch()`
        and the `MMSpliceModel.score_modular_batch()` /
        `MMSplicePredictor.predict_batch()` machinery it calls already
        existed (see loader.py/predictor.py/service.py) but nothing in
        the orchestrator ever invoked them -- `_run_mmsplice_stage`
        called `predict()` once per variant, so the five Keras
        submodels ran one forward pass per variant per allele instead
        of one batched forward pass per module across the whole run,
        which is the dominant per-variant AI-inference cost the
        performance audit identified. Calling the existing batch
        method here, up front, is the only change: every eligible
        variant's result is computed identically (same models, same
        `_finalize()` derivation, see
        `tests/test_mmsplice_predictor.py::test_predict_batch_matches_predict_per_item`)
        and is stored in the same `MMSplicePredictionCache`
        `_run_mmsplice_stage` -> `MMSpliceService.predict()` already
        checks first -- so when the main per-variant loop reaches each
        variant, it gets the identical result as a cache hit instead
        of recomputing it.

        Never fatal: if this fails outright, `_run_mmsplice_stage`
        falls back to its original one-call-per-variant behavior
        exactly as before this optimization existed.
        """
        service = self._get_mmsplice_service()
        logger.info(
            f"MMSplice prefetch: batch-scoring up to {len(variants)} variant(s) via MMSpliceService.predict_batch()."
        )
        service.predict_batch(variants)

    def _run_ensemble_stage(self, variant: Variant, sequence_context, errors: List[str]) -> Dict[str, Any]:
        """
        Runs the Enformer + Borzoi splicing/regulatory AI ensemble
        (Objectives 3/4/7) via `self.ensemble_manager`, which in turn
        goes through `self.model_manager` -- so a missing/disabled
        plugin, a failed weight download, or an inference error is
        already handled by `ModelManager.predict()`'s own
        never-raise contract (see pipeline/models/manager.py) and by
        `EnsembleManager.evaluate()`'s own "0/1/2 models" handling
        (see pipeline/models/ensemble.py). This wrapper's own
        try/except is defense-in-depth, matching every other stage's
        shape in this file.

        Returns the same dict `EnsembleManager.evaluate()` always
        returns (never None), so downstream callers (ACMG PP3/BP4,
        the report builders, `_build_ai_model_status`) can inspect
        `models_used` uniformly instead of null-checking a second way.
        """
        if sequence_context is None:
            return {
                "models_used": [],
                "individual_scores": {},
                "consensus_score": None,
                "confidence": None,
                "agreement_percentage": None,
                "classification": None,
                "basis": "no_sequence_context",
                "reasoning": "No sequence context was available for this variant.",
            }
        try:
            with self._timer("model:ai_splicing_ensemble"):
                return self.ensemble_manager.evaluate(sequence_context.ref_sequence, sequence_context.alt_sequence)
        except Exception as exc:  # noqa: BLE001 - never let ensemble evaluation crash a variant
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds the log line, the
            # stage-error truncation, and the returned `reasoning` field
            # so none of them can diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"AI splicing ensemble (Enformer/Borzoi) failed: {detail}")
            logger.error(errors[-1])
            self._model_stage_errors.setdefault("ai_splicing_ensemble", detail[:120])
            return {
                "models_used": [],
                "individual_scores": {},
                "consensus_score": None,
                "confidence": None,
                "agreement_percentage": None,
                "classification": None,
                "basis": "error",
                "reasoning": f"AI splicing ensemble raised an unexpected error: {detail}",
            }

    def _run_standalone_splice_plugin_stage(self, key: str, sequence_context, errors: List[str]) -> Dict[str, Any]:
        """
        Runs one standalone splice-prediction plugin -- SpliceFormer or
        SpliceBERT -- directly through `self.model_manager`, for the
        ACMG/AMP BP7 rule (`pipeline/acmg_rules.py::ACMGRuleEngine._bp7`,
        `spliceformer_result`/`splicebert_result` parameters). This is
        NOT the Enformer/Borzoi ensemble `_run_ensemble_stage` runs --
        see `pipeline/models/ensemble.py::EnsembleManager
        ._ENSEMBLE_MODEL_KEYS`, which deliberately excludes both of
        these -- so it calls `self.model_manager.predict(key, ...)`
        directly for a single plugin's own result, the same object
        `ModelManager.predict()` already returns for every other plugin
        key (`{"score", "classification", "confidence", "details", ...}`,
        see `pipeline/models/spliceformer_plugin.py`/`splicebert_plugin.py`
        `_infer_impl`).

        Availability is gated by `self._plugin_availability` (populated
        once at `__init__` from each plugin's own `is_available()`,
        which already reads `CONFIG.splicing.ENABLE_SPLICEFORMER`/
        `ENABLE_SPLICEBERT`) -- the same gate `_run_ensemble_stage`
        implicitly gets via `ModelManager`/`EnsembleManager`, made
        explicit here since this method calls a single plugin directly.
        A disabled/uninstalled model reports its own
        `unavailability_reason()` in `skip_reason` rather than silently
        producing an empty result (Objective 6: every AI model must
        report an explicit status -- see `pipeline/models/status.py`).
        `ModelManager.predict()` itself never raises (see its
        docstring); this method's own try/except is the same
        defense-in-depth every other stage helper in this file has.
        """
        if sequence_context is None:
            return {
                "available": False,
                "classification": None,
                "skip_reason": "No sequence context was available for this variant.",
            }

        if not self._plugin_availability.get(key, False):
            # Prefer the real captured load-failure message
            # (`_probe_standalone_plugins_at_startup`, F1b) over the
            # plugin's own `unavailability_reason()` -- the latter only
            # knows about config/dependency gating (e.g. "requires
            # ENABLE_SPLICEBERT"), which is the wrong, misleadingly
            # generic explanation once `_plugin_availability[key]` was
            # flipped to False by an actual checkpoint-load failure
            # rather than by that cheap check.
            reason = self._model_stage_errors.get(key) or self.model_registry.get(key).unavailability_reason()
            if key not in self._logged_missing_at_routing:
                self._logged_missing_at_routing.add(key)
                logger.warning(
                    f"{_MODEL_DISPLAY_NAMES.get(key, key)} is not available in this "
                    f"environment and will be skipped for every variant this run "
                    f"({reason}). This message will not repeat for subsequent variants."
                )
            return {"available": False, "classification": None, "skip_reason": reason}

        try:
            with self._timer(f"model:{key}"):
                result = self.model_manager.predict(key, sequence_context.ref_sequence, sequence_context.alt_sequence)
            if result is None:
                # Plugin is available but this specific call produced no
                # result (e.g. a this-variant-only inference failure --
                # already recorded in ModelManager.last_inference_errors()).
                return {
                    "available": True,
                    "classification": None,
                    "skip_reason": (
                        "The model is available but returned no prediction for this variant and recorded no "
                        "error (see the run log)."
                    ),
                }
            return result
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth; ModelManager.predict should already catch everything
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds the log line, the
            # stage-error truncation, and both returned fields so none
            # of them can diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"{_MODEL_DISPLAY_NAMES.get(key, key)} stage failed: {detail}")
            logger.error(errors[-1])
            self._model_stage_errors.setdefault(key, detail[:120])
            # `available: True` already distinguished "ran (but failed)"
            # from "never eligible to run" (the `available: False`
            # branches above) -- `error` is an additional, explicit
            # signal for consistency with every other stage fixed
            # alongside this one (see `_run_rna_stage`'s comment); not
            # currently read by any consumer of spliceformer/splicebert
            # results (there is no raw_evidence/clinical-report
            # rendering path for these two plugins -- see BP7 in
            # `pipeline/acmg_rules.py`), added for the same schema-
            # correctness reason regardless.
            return {"available": True, "classification": None, "skip_reason": detail[:300], "error": detail[:300]}

    def _build_ai_model_status(
        self,
        dna_models_used: List[str],
        dna_model_results: Dict[str, Any],
        rna_result: Dict[str, Any],
        protein_result: Dict[str, Any],
        alphamissense_result: Dict[str, Any],
        mmsplice_result: Dict[str, Any],
        ensemble_result: Dict[str, Any],
        spliceformer_result: Dict[str, Any] = None,
        splicebert_result: Dict[str, Any] = None,
    ) -> Dict[str, Dict[str, str]]:
        """
        Objective 6: every AI model GEPER knows about must explicitly
        report one of Used / Skipped / Disabled / Failed for every
        variant -- never silently absent from the report. Delegates the
        actual bucketing to `pipeline.models.status.build_ai_model_status`
        (a pure function, independently unit-tested) so this method is
        just wiring this variant's own already-computed results into it.
        """
        return build_ai_model_status(
            dna_models_used=dna_models_used,
            dna_model_results=dna_model_results,
            rna_result=rna_result,
            protein_result=protein_result,
            alphamissense_result=alphamissense_result,
            mmsplice_result=mmsplice_result,
            ensemble_result=ensemble_result,
            spliceformer_result=spliceformer_result,
            splicebert_result=splicebert_result,
            model_availability=self._model_availability,
            plugin_availability=self._plugin_availability,
            model_stage_errors=self._model_stage_errors,
            unavailability_reasons=getattr(self, "_unavailability_reasons", None),
            plugin_failures={
                **self.model_manager.failed_keys(),
                **self.model_manager.last_inference_errors(),
            },
        )

    def _run_blast_stage(self, sequence_context, errors: List[str]) -> Dict[str, Any]:
        if sequence_context is None:
            return {"hits": [], "hit_count": 0, "skipped": True}
        try:
            with self._timer("blast"):
                return self.blast_client.search(sequence_context.alt_sequence)
        except ExternalAPIError as exc:
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"BLAST stage failed: {detail}")
            logger.error(errors[-1])
            # `skipped: True` stays True (no downstream reader gates on
            # it, but this keeps the shape consistent with the
            # "no sequence context" skip above); `error` is new -- see
            # `_run_rna_stage`'s comment for why. BLAST is one of
            # `RawEvidenceBundle`'s 11 required fields, and unlike
            # protein/alphamissense/mmsplice/RNA-FM it has no separate
            # "AI Model Status" table tracking it (BLAST is a database
            # lookup, not an AI model) -- this was the one stage with
            # NO existing mechanism anywhere in the report to tell a
            # clinician "BLAST failed" apart from "BLAST found nothing"
            # before this fix; see report/clinical_report_builder.py
            # and report/report_generator.py for where this now surfaces.
            return {"hits": [], "hit_count": 0, "skipped": True, "reason": detail, "error": detail}

    def _run_dbsnp_stage(self, variant: Variant, errors: List[str]) -> Dict[str, Any]:
        # `sequence_context_gen.assembly` holds the build resolved by the
        # run()-time preflight (CLI-supplied or auto-detected from the
        # VCF header) -- the same build already used for Ensembl
        # reference-sequence lookups. dbSNP's positional search is
        # build-specific, so the stage must pass it through rather than
        # letting the client silently assume GRCh38 (see database/
        # dbsnp_client.py for why an unqualified query mismatches
        # GRCh37 coordinates almost every time).
        assembly = self.sequence_context_gen.assembly
        try:
            with self._timer("dbsnp"):
                return self.dbsnp_client.lookup_variant(variant, assembly=assembly)
        except ExternalAPIError as exc:
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee, which fixed the identical mechanism for
            # gnomAD) -- fall back to the exception's type name rather
            # than reporting a failure with nothing said about it.
            detail = str(exc) or type(exc).__name__
            errors.append(f"dbSNP stage failed: {detail}")
            logger.error(errors[-1])
            return {"rsid": None, "found": False, "error": detail}

    def _run_clinvar_stage(self, variant: Variant, dbsnp_result: Dict[str, Any], errors: List[str]) -> Dict[str, Any]:
        rsid = dbsnp_result.get("rsid") if dbsnp_result else None
        assembly = self.sequence_context_gen.assembly
        try:
            with self._timer("clinvar"):
                result = self.clinvar_client.query_variant(variant, rsid=rsid, assembly=assembly)
            # A ClinVar record with a missing/unknown record type is context only and never fails the run;
            # it is surfaced with this variant's stage warnings, naming the accession and the type.
            for warning in result.get("record_type_warnings") or []:
                errors.append(record_type_warning_message(warning))
            return result
        except ExternalAPIError as exc:
            # See `_run_dbsnp_stage`'s matching comment / d1128ee.
            detail = str(exc) or type(exc).__name__
            errors.append(f"ClinVar stage failed: {detail}")
            logger.error(errors[-1])
            return {"query": None, "found": False, "error": detail}

    def _run_gnomad_stage(self, variant: Variant, errors: List[str]) -> Dict[str, Any]:
        """
        gnomAD population-frequency evidence (Phase 2). `GnomadLookup`
        already never raises (see its docstring) -- it reports any
        provider failure inside the returned dict's `error` field
        instead -- so this wrapper only needs to guard against a
        genuinely unexpected bug in the gnomAD module itself, exactly
        like every other stage helper's defense-in-depth `except
        Exception` (e.g. `_run_mmsplice_stage`), never against
        `GnomadLookup.query_variant` throwing under normal operation.
        """
        assembly = self.sequence_context_gen.assembly
        try:
            with self._timer("gnomad"):
                result = self.gnomad_client.query_variant(variant, assembly=assembly)
            if result.get("error") is not None:
                errors.append(f"gnomAD stage: {result['error']}")
            return result
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (RuntimeError(), MemoryError(), TimeoutError()). That empty
            # string is printed verbatim into the report's Stage Warnings
            # section, so fall back to the exception's type name rather
            # than reporting a failure with nothing said about it.
            detail = str(exc) or type(exc).__name__
            errors.append(f"gnomAD stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail}

    def _indigenomes_retired_result(self) -> Dict[str, Any]:
        """
        Fixed result for the retired IndiGenomes stage -- see
        `config.py::IndiGenomesConfig`'s docstring and
        `DATA_SOURCE_LICENSE_AUDIT.md`: IndiGenomes' own terms state it
        "is intended for purely research purposes" and that "Commercial
        use of the resource would require licensing," which GEPER has
        not obtained. As of 2026-08-08, `process_variant` calls this
        instead of `_run_indigenomes_stage` (still defined below, kept
        for reinstatement, not deleted), so `annotation/indigenomes.py`'s
        query function is never reached at all -- not merely gated
        internally the way `IndiGenomesLookup.query_variant` already
        gates on `CONFIG.indigenomes.ENABLED` on its own. Shaped exactly
        like that method's own disabled-state return value, so every
        downstream consumer of `indigenomes_result` (raw-evidence
        capture, the report layer) sees the same shape it always has.
        """
        return {
            "skipped": True,
            "reason": "IndiGenomes retired from Bij AI's active query path (commercial-use licensing "
            "restriction) -- see DATA_SOURCE_LICENSE_AUDIT.md.",
            "found": False,
        }

    def _run_indigenomes_stage(self, variant: Variant, errors: List[str]) -> Dict[str, Any]:
        """
        IndiGenomes population-frequency evidence (India-deployment
        feature -- see `annotation/indigenomes.py`'s module docstring).
        `IndiGenomesLookup` already never raises (it reports a
        genuinely unavailable/GRCh37-run/disabled state, or a query
        failure, inside the returned dict's `skipped`/`error` fields
        instead) -- this wrapper only guards against a genuinely
        unexpected bug in the module itself, exactly like every other
        stage helper's defense-in-depth `except Exception` (e.g.
        `_run_gnomad_stage`).

        NOT CALLED from `process_variant` as of 2026-08-08 -- see
        `_indigenomes_retired_result` above, which is used instead.
        Kept, not deleted, so this can be reinstated by swapping that
        call back to this method if a commercial license is obtained.
        """
        assembly = self.sequence_context_gen.assembly
        try:
            with self._timer("indigenomes"):
                result = self.indigenomes_client.query_variant(variant, assembly=assembly)
            if result.get("error") is not None:
                errors.append(f"IndiGenomes stage: {result['error']}")
            return result
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            errors.append(f"IndiGenomes stage failed: {exc}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": str(exc)}

    def _run_thousand_genomes_sas_stage(
        self, variant: Variant, dbsnp_result: Dict[str, Any], errors: List[str]
    ) -> Dict[str, Any]:
        """
        1000 Genomes SAS sub-population frequency -- the SOLE source
        for the Indian Population Frequency report section as of
        2026-08-08 (see `annotation/thousand_genomes_sas.py`'s module
        docstring and `config.py::ThousandGenomesSASConfig`'s
        docstring). Originally an honest FALLBACK run only when
        IndiGenomes was confirmed offline; now runs unconditionally,
        every variant, every run, since IndiGenomes is no longer
        queried at all (see `_indigenomes_retired_result` above).

        `dbsnp_result`: this run's already-computed dbSNP stage output
        (runs earlier in `process_variant`) -- its `rsid`, when found,
        is handed to `ThousandGenomesSASLookup` as a resolution shortcut
        so this stage doesn't pay for a second, redundant rsID lookup
        (see that module's docstring for why).
        """
        assembly = self.sequence_context_gen.assembly
        rsid_hint = dbsnp_result.get("rsid") if dbsnp_result.get("found") else None
        try:
            with self._timer("thousand_genomes_sas"):
                result = self.thousand_genomes_sas_client.query_variant(variant, assembly=assembly, rsid_hint=rsid_hint)
            if result.get("error") is not None:
                errors.append(f"1000 Genomes SAS stage: {result['error']}")
            return result
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"1000 Genomes SAS stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail}

    def _run_conservation_stage(self, variant: Variant, errors: List[str]) -> Dict[str, Any]:
        """
        Evolutionary-conservation evidence (PhyloP now; PhastCons/GERP++
        follow the same pattern -- see pipeline/conservation/).
        `ConservationLookup` already never raises (see its docstring) --
        it reports any provider failure inside the returned dict's
        `error` field instead -- so this wrapper only needs to guard
        against a genuinely unexpected bug in the module itself, exactly
        like every other stage helper's defense-in-depth `except
        Exception` (e.g. `_run_gnomad_stage`).
        """
        assembly = self.sequence_context_gen.assembly
        try:
            with self._timer("conservation"):
                result = self.conservation_client.query_variant(variant, assembly=assembly)
            if result.get("error") is not None:
                errors.append(f"Conservation stage: {result['error']}")
            return result
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"Conservation stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail}

    def _run_clingen_stage(self, variant: Variant, errors: List[str]) -> Dict[str, Any]:
        """
        ClinGen gene-disease validity / dosage sensitivity / actionability
        evidence. `ClinGenLookup` already never raises (see its
        docstring) -- it reports any provider failure inside the
        returned dict's `error` field instead -- so this wrapper only
        needs to guard against a genuinely unexpected bug in the
        ClinGen module itself, exactly like every other stage helper's
        defense-in-depth `except Exception` (e.g. `_run_gnomad_stage`).
        """
        assembly = self.sequence_context_gen.assembly
        try:
            with self._timer("clingen"):
                result = self.clingen_client.query_variant(variant, assembly=assembly)
            if result.get("error") is not None:
                errors.append(f"ClinGen stage: {result['error']}")
            return result
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"ClinGen stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail}

    def _run_hpo_stage(self, clingen_result: Dict[str, Any], errors: List[str]) -> Dict[str, Any]:
        """
        HPO (Human Phenotype Ontology) gene-phenotype annotation for
        this variant's gene -- annotation/report context, and PP4's
        gene-side input (see `pipeline/acmg_rules.py::ACMGRuleEngine._pp4`).
        Reuses the gene symbol the ClinGen stage already resolved
        (`clingen_result['gene_symbol']`) rather than a second Ensembl
        overlap lookup, the same reuse `_run_uniprot_stage`/
        `_run_transcript_stage` already do. `HPOLookup` never raises
        (see its docstring) -- this wrapper only guards against a
        genuinely unexpected bug in the module itself, matching every
        other stage helper's defense-in-depth `except Exception`.
        """
        gene_symbol = (clingen_result or {}).get("gene_symbol")
        try:
            with self._timer("hpo"):
                result = self.hpo_client.query_variant(gene_symbol)
            if result.get("error") is not None:
                errors.append(f"HPO stage: {result['error']}")
            return self._with_gene_resolution_context(result, clingen_result)
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"HPO stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail}

    @staticmethod
    def _with_gene_resolution_context(result: Dict[str, Any], clingen_result: Dict[str, Any]) -> Dict[str, Any]:
        """
        HPO/Orphanet/UniProt all reuse the gene symbol ClinGen's stage
        already resolved rather than re-resolving it themselves (see
        each stage helper's own docstring). When that resolution
        genuinely came back `AMBIGUOUS` (see
        `pipeline/clingen/utils.py::GeneResolutionStatus` -- multiple
        protein-coding genes overlap and could not be disambiguated,
        as opposed to no gene existing here at all), this replaces the
        downstream stage's generic "no gene resolved" reason with the
        specific ambiguous-candidates explanation, so a reviewer reading
        the HPO/Orphanet/UniProt section of the report sees *why*
        gene-level evidence is missing rather than a bare negative.
        Never touches `result` when a gene symbol was actually
        resolved.
        """
        if result.get("gene_symbol"):
            return result
        status = (clingen_result or {}).get("gene_resolution_status")
        if status != "ambiguous":
            return result
        result = dict(result)
        result["reason"] = (
            "gene resolution ambiguous -- ClinGen's own gene-overlap resolution could not "
            f"disambiguate this position: {(clingen_result or {}).get('reason', '')}"
        )
        result["gene_resolution_status"] = status
        result["gene_resolution_candidates"] = (clingen_result or {}).get("gene_resolution_candidates", [])
        return result

    def _run_normalization_stage(self, variant: Variant, errors: List[str]) -> Dict[str, Any]:
        """
        Variant normalization + HGVS.g generation (see
        `pipeline/variant_normalization.py`, `pipeline/hgvs_utils.py`).
        Runs first in `_process_variant`, before this variant's
        coordinates are used anywhere else. Never raises: a normalization
        bug must degrade to "use the variant as parsed" rather than
        abort the run, same policy as every other stage helper.
        """
        if not CONFIG.normalization.ENABLED:
            return {
                "skipped": True,
                "reason": "Variant normalization disabled via GEPER_ENABLE_VARIANT_NORMALIZATION=false",
            }

        # The reference source is the same generator (and therefore the same
        # genome assembly) every other stage uses; with left-alignment
        # disabled no reference is read, so the REF allele is not checked.
        fetch_sequence = None
        if CONFIG.normalization.LEFT_ALIGN_ENABLED:

            def fetch_sequence(chrom: str, start: int, end: int) -> str:  # noqa: F811 - intentional shadow, this is the callback
                return self.sequence_context_gen.fetch_reference_sequence(chrom, start, end)

        try:
            with self._timer("normalization"):
                normalized = normalize_variant(
                    variant.chrom,
                    variant.pos,
                    variant.ref,
                    variant.alt,
                    max_shift_bp=CONFIG.normalization.LEFT_ALIGN_MAX_SHIFT_BP,
                    fetch_sequence=fetch_sequence,
                )
            self._note_reference_check(normalized, variant, errors)
            hgvs_g = to_hgvs_g(
                normalized.chrom,
                normalized.pos,
                normalized.ref,
                normalized.alt,
                assembly=self.sequence_context_gen.assembly or "GRCh38",
                # QA-F04: with the reference, indels are described at the HGVS 3' position and repeat insertions as dup.
                fetch_sequence=fetch_sequence,
                max_shift_bp=CONFIG.normalization.LEFT_ALIGN_MAX_SHIFT_BP,
            )
            return {"skipped": False, "normalized": normalized.to_dict(), "hgvs_g": hgvs_g, "hgvs_c": None}
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"Variant normalization stage failed: {detail}")
            logger.error(errors[-1])
            return {"skipped": False, "normalized": None, "hgvs_g": None, "hgvs_c": None, "error": detail}

    def _note_sequence_context_reference_check(
        self, sequence_context: Any, variant: Variant, errors: List[str]
    ) -> None:
        """
        PIPE-14. The sequence-context stage always compares the VCF's REF with the genome, but only LOGGED a mismatch; the result
        document got it only if the optional normalization stage also ran. A wrong genome build or a wrong REF now always shows
        in the variant's errors (once: not repeated if normalization already reported it). The variant is still analysed as given.
        """
        mismatch = getattr(sequence_context, "reference_mismatch", None)
        if mismatch and not any("Reference allele mismatch" in e for e in errors):
            errors.append(
                f"Reference allele mismatch at {variant.chrom}:{variant.pos}: {mismatch}. The variant was analysed exactly as "
                f"given; check that the VCF's genome build matches the assembly used "
                f"({self.sequence_context_gen.assembly or 'the default (GRCh38) assembly'})."
            )

    def _note_reference_check(self, normalized: Any, variant: Variant, errors: List[str]) -> None:
        """
        Make the normalization stage's reference-allele check visible in the
        run's warnings (C1, ClinVar audit): a mismatch is never silent, and
        neither is a reference that could not be read.
        """
        assembly = self.sequence_context_gen.assembly or "the default (GRCh38) assembly"
        if normalized.reference_check == "mismatch":
            errors.append(
                f"Reference allele mismatch at {variant.chrom}:{variant.pos}: {normalized.reference_check_detail}. "
                f"The variant was analysed exactly as given and was NOT normalised; check that the VCF's genome "
                f"build matches the assembly used ({assembly})."
            )
        elif normalized.reference_check_detail:
            consequence = (
                "the REF allele was not checked"
                if normalized.reference_check == "not_checked"
                else "the REF allele matched, but left-alignment could not be completed"
            )
            errors.append(
                f"Variant normalization at {variant.chrom}:{variant.pos}: {normalized.reference_check_detail}; "
                f"{consequence} and the variant was trimmed but not left-aligned."
            )

    def _attach_hgvs_c(self, normalization_result: Dict[str, Any], transcript_result: Dict[str, Any]) -> None:
        """
        Fills in `normalization_result["hgvs_c"]` once the transcript
        stage has resolved (`_run_transcript_stage`, later in
        `_process_variant` than normalization itself needs to run --
        HGVS.c generation needs real exon/CDS structure that isn't
        available yet at normalization time). Mutates `normalization_result`
        in place; a no-op if normalization was skipped/errored or no
        transcript structure resolved for this variant.
        """
        if not normalization_result.get("normalized"):
            return
        transcript_context = transcript_from_result(transcript_result)
        if transcript_context is None:
            return
        n = normalization_result["normalized"]
        try:
            normalization_result["hgvs_c"] = to_hgvs_c(transcript_context, n["pos"], n["ref"], n["alt"])
        except Exception as exc:  # noqa: BLE001 - additive annotation, must never break the run
            logger.warning(f"HGVS.c generation failed for {n['chrom']}:{n['pos']}: {exc}")

    def _run_orphanet_stage(self, clingen_result: Dict[str, Any], errors: List[str]) -> Dict[str, Any]:
        """
        Orphanet rare-disease gene-disorder annotation for this
        variant's gene -- annotation/report context alongside (not in
        place of) ClinGen's gene-disease clinical validity
        classification (see `pipeline/acmg_rules.py::ACMGRuleEngine._pp1`/
        `_bs4`'s docstrings for why Orphanet's own coarse
        "Assessed"/"Not yet assessed" association status cannot
        substitute for ClinGen's graded validity scale as those
        criteria's prerequisite check). Reuses the gene symbol the
        ClinGen stage already resolved, same reuse `_run_hpo_stage`
        does. `OrphanetLookup` never raises -- this wrapper only
        guards against a genuinely unexpected bug in the module
        itself, matching every other stage helper's defense-in-depth
        `except Exception`.
        """
        gene_symbol = (clingen_result or {}).get("gene_symbol")
        try:
            with self._timer("orphanet"):
                result = self.orphanet_client.query_variant(gene_symbol)
            if result.get("error") is not None:
                errors.append(f"Orphanet stage: {result['error']}")
            return self._with_gene_resolution_context(result, clingen_result)
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"Orphanet stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail}

    def _run_transcript_stage(
        self, variant: Variant, clingen_result: Dict[str, Any], errors: List[str]
    ) -> Dict[str, Any]:
        """
        Canonical transcript structure (exon coordinates, CDS bounds) for
        this variant's gene, used by the ACMG/AMP PVS1 rule to answer its
        location caveats: which exon the variant is in, whether it is in
        the last exon or the last 50 bp of the penultimate one, how much
        of the protein it removes, and whether skipping the affected exon
        preserves the reading frame.

        Reuses the gene symbol the ClinGen stage already resolved rather
        than issuing a second Ensembl gene-overlap call. `TranscriptLookup`
        already never raises (see its docstring) -- it reports provider
        failures inside the returned dict -- so this wrapper only guards
        against an unexpected bug in the module itself, like every other
        stage helper here.
        """
        assembly = self.sequence_context_gen.assembly
        gene_symbol = (clingen_result or {}).get("gene_symbol")
        try:
            with self._timer("transcript_structure"):
                result = self.transcript_client.query_variant(variant, assembly=assembly, gene_symbol=gene_symbol)
            if result.get("error") is not None:
                errors.append(f"Transcript-structure stage: {result['error']}")
            return self._with_gene_resolution_context(result, clingen_result)
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"Transcript-structure stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail, "transcript": None}

    def _run_clinvar_codon_stage(
        self, variant: Variant, transcript_result: Dict[str, Any], errors: List[str]
    ) -> Dict[str, Any]:
        """
        Every ClinVar record with a missense protein change at this
        variant's own codon -- the shared evidence source for the
        ACMG/AMP PS1 (same amino acid change as an established
        pathogenic variant) and PM5 (different amino acid change at an
        established pathogenic codon) rules.

        Reuses the transcript structure `_run_transcript_stage` already
        fetched to compute the codon number and its genomic span, so
        this stage costs only the ClinVar E-utilities round trip(s),
        never a second transcript lookup. `ClinVarCodonLookup` already
        never raises -- it reports provider failures inside the
        returned dict -- so this wrapper only guards against an
        unexpected bug in the module itself, like every other stage
        helper here.
        """
        assembly = self.sequence_context_gen.assembly
        transcript = transcript_from_result(transcript_result)
        if transcript is None:
            return {
                "skipped": False,
                "found": False,
                "matches": [],
                "reason": "no transcript structure was available to determine this variant's codon.",
            }
        codon_number = transcript.codon_at(variant.pos)
        if codon_number is None:
            return {
                "skipped": False,
                "found": False,
                "matches": [],
                "reason": "variant position does not fall within a coding codon of this transcript.",
            }
        try:
            with self._timer("clinvar_codon"):
                result = self.clinvar_codon_client.query_codon(transcript, codon_number, assembly=assembly)
            if result.get("error") is not None:
                errors.append(f"PS1/PM5 ClinVar codon stage: {result['error']}")
            return result
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"PS1/PM5 ClinVar codon stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail, "matches": []}

    def _run_functional_evidence_stage(
        self,
        variant: Variant,
        clingen_result: Dict[str, Any],
        transcript_result: Dict[str, Any],
        errors: List[str],
    ) -> Dict[str, Any]:
        """
        PS3/BS3 functional-assay evidence for this exact variant (see
        `pipeline/functional_evidence/`) -- ClinGen Evidence Repository
        primary, MaveDB secondary. Unlike the gene-level stages above,
        this is variant-level: it needs this variant's own genomic
        (g.) HGVS string, to match against ClinGen ERepo's curated
        variants, and coding (c.) HGVS string, to match against
        MaveDB's transcript-relative variant scores -- both generated
        here via `pipeline/hgvs_utils.py`, reusing the gene symbol the
        ClinGen stage already resolved and the transcript structure
        the transcript stage already fetched, rather than re-deriving
        either. `FunctionalEvidenceLookup` already never raises (see
        its docstring) -- this wrapper only guards against a genuinely
        unexpected bug in the module itself, matching every other
        stage helper here.
        """
        gene_symbol = (clingen_result or {}).get("gene_symbol")
        assembly = self.sequence_context_gen.assembly or "GRCh38"
        hgvs_g = to_hgvs_g(variant.chrom, variant.pos, variant.ref, variant.alt, assembly=assembly)
        transcript_context = transcript_from_result(transcript_result)
        hgvs_c = (
            to_hgvs_c(transcript_context, variant.pos, variant.ref, variant.alt)
            if transcript_context is not None
            else None
        )
        try:
            with self._timer("functional_evidence"):
                result = self.functional_evidence_client.query_variant(
                    gene_symbol=gene_symbol,
                    hgvs_g=hgvs_g,
                    hgvs_c=hgvs_c,
                )
            if result.get("error") is not None:
                errors.append(f"Functional-evidence (PS3/BS3) stage: {result['error']}")
            return result
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"Functional-evidence (PS3/BS3) stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail, "records": []}

    # ------------------------------------------------------------------
    # Biological evidence layer: UniProt -> InterPro/Pfam -> AlphaFold DB
    # ------------------------------------------------------------------
    def _run_uniprot_stage(self, variant: Variant, clingen_result: Dict[str, Any], errors: List[str]) -> Dict[str, Any]:
        """
        UniProt reviewed-protein annotation (function, disease
        relevance, sequence features) for this variant's gene. Runs
        first in the biological-evidence layer since InterPro/AlphaFold
        below are both keyed by the UniProt accession this stage
        resolves. Reuses the gene symbol ClinGen's stage already
        resolved for this variant (`clingen_result['gene_symbol']`)
        rather than repeating the Ensembl overlap lookup a second time.
        `UniProtLookup` never raises (see its docstring) -- this
        wrapper only guards against a genuinely unexpected bug in the
        module itself, matching every other stage helper's
        defense-in-depth `except Exception`.
        """
        assembly = self.sequence_context_gen.assembly
        gene_hint = (clingen_result or {}).get("gene_symbol")
        try:
            with self._timer("uniprot"):
                result = self.uniprot_client.query_variant(variant, assembly=assembly, gene_symbol_hint=gene_hint)
            if result.get("error") is not None:
                errors.append(f"UniProt stage: {result['error']}")
            return self._with_gene_resolution_context(result, clingen_result)
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"UniProt stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail}

    def _run_interpro_stage(
        self, uniprot_result: Dict[str, Any], protein_position: Optional[int], errors: List[str]
    ) -> Dict[str, Any]:
        """
        InterPro/Pfam conserved-domain/family/motif annotation for the
        protein UniProt resolved above, plus (when a protein position
        estimate is available) which of those domains it overlaps.
        `InterProLookup` never raises -- this wrapper only guards
        against a genuinely unexpected bug in the module itself.
        """
        try:
            with self._timer("interpro"):
                result = self.interpro_client.query_variant(uniprot_result, protein_position=protein_position)
            if result.get("error") is not None:
                errors.append(f"InterPro stage: {result['error']}")
            return result
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"InterPro stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail}

    def _run_alphafold_stage(
        self, uniprot_result: Dict[str, Any], protein_position: Optional[int], errors: List[str]
    ) -> Dict[str, Any]:
        """
        AlphaFold DB structural reference (model URL/version, mean
        pLDDT, and -- when a protein position estimate is available --
        confidence at that specific residue) for the protein UniProt
        resolved above. `AlphaFoldLookup` never raises -- this wrapper
        only guards against a genuinely unexpected bug in the module
        itself.
        """
        try:
            with self._timer("alphafold"):
                result = self.alphafold_client.query_variant(uniprot_result, protein_position=protein_position)
            if result.get("error") is not None:
                errors.append(f"AlphaFold stage: {result['error']}")
            return result
        except Exception as exc:  # noqa: BLE001 - final defense-in-depth
            # `str(exc)` is "" for any exception raised without a message
            # (see d1128ee) -- one variable feeds both the log line and
            # the returned field so they cannot diverge.
            detail = str(exc) or type(exc).__name__
            errors.append(f"AlphaFold stage failed: {detail}")
            logger.error(errors[-1])
            return {"found": False, "skipped": False, "error": detail}
