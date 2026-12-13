"""
Generic, standards-adjacent LIMS/LIMS-adjacent export.

WHY THIS EXISTS, AND WHY IT ISN'T FHIR (yet) -- read before "fixing"
this by bolting on FHIR resources
---------------------------------------------------------------------
This is a genuinely separate export step (not baked into
`report/report_generator.py`/`report/summary.py`) because GEPER has no
real target hospital/LIMS spec to build against yet -- per the task
this module was built for, a pilot customer's actual format is still
unknown. Two options were considered:

  1. HL7 FHIR Genomics Reporting Implementation Guide (Observation/
     DiagnosticReport/MolecularSequence profiles).
  2. A plain, clearly-documented structured export (JSON + flattened
     CSV).

Researched (live, this session -- not assumed from training data) before
choosing:
  - The IG is at STU3 (v3.0.0, published 2024-12-12) -- "Standard for
    Trial Use", NOT Normative. Version 4.0.0 is already an active
    ci-build, meaning the spec itself is still moving.
  - The IG's own home page states plainly: "The Clinical Genomics
    Working Group understands that this guide is not complete, and
    implementers might identify additional concepts and data
    elements." This is not a stable target to build a one-shot mapping
    against.
  - Real-world adoption found: eMERGE and CSER (large US federally-
    funded research consortia), the "Sync for Genes" pilot program,
    and Molit (one small German non-profit, ~2 years in production).
    No evidence found of adoption by commercial/community diagnostic
    labs generally, and NONE found for India specifically -- this
    product's actual target market (see `report/summary.py`'s own
    DPDP Act framing).
  - Implementing it properly means LOINC codes for every genomic
    Observation type, HGVS-validated Coding elements, SNOMED CT terms,
    ClinVar/ClinGen CodeableConcepts, and nested Observation.component
    hierarchies across Variant/Genotype/DiagnosticImplication/
    MolecularConsequence profiles -- real engineering investment spent
    validating against a spec with no real target implementer to
    confirm it against.

Decision: option 2. A plain, exhaustively-documented export (this
module + `LIMS_EXPORT_MAPPING.md`) that is universally ingestable
(every LIMS can parse JSON/CSV; not every LIMS has FHIR tooling) and
uses standards-adjacent values wherever GEPER already produces them
for free (ISO 8601 timestamps, real HGVS nomenclature, verbatim
ACMG/AMP 2015 classification terms, real external accessions) so a
future FHIR crosswalk -- once a real target spec exists -- is a
mapping exercise against `LIMS_EXPORT_MAPPING.md`'s table, not a
rewrite of this module.

WHAT THIS DOES NOT DO
---------------------------------------------------------------------
- Never invents a value for a field GEPER didn't actually determine:
  every field below traces to a real key in `geper_results.json`
  (see `LIMS_EXPORT_MAPPING.md`) or is `None` -- the same honest-gap
  discipline as `pipeline/stage_schemas.py`'s NOT_RUN/ERROR/NOT_FOUND/
  FOUND distinction.
- Never re-runs the pipeline or re-derives evidence: this reads an
  already-written `geper_results.json` (or an equivalent in-memory
  document) and reshapes it. `build_lims_export()` takes the parsed
  JSON document directly, so it can be run standalone against an
  existing output file (see this module's `__main__` CLI) without any
  GEPER pipeline dependency at import time beyond `pydantic` (already
  a GEPER requirement -- see `pipeline/stage_schemas.py`, the same
  validation-at-a-boundary pattern this module follows).
- Does not carry three fields that exist in `geper_results.json` and
  reach every other renderer -- run-level QC metrics, patient consent,
  and per-variant `clinical_report` limitations -- by design, not
  oversight: see `LIMS_EXPORT_MAPPING.md`'s "Documented design
  boundaries" section for the rationale and the per-field nuances
  (consent's regulatory caveat; why per-variant limitations is the
  mildest of the three).
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, SerializerFunctionWrapHandler, model_serializer

from pipeline.stage_schemas import StageStatus as _StageStatus
from pipeline.vcf_parser import VAF_NO_SAMPLE_COLUMNS_REASON
from report.clinical_report_builder import (
    VAF_FIELD_NOT_CAPTURED_REASON,
    _variant_allele_fraction_found,
    _variant_allele_fraction_states,
    candidate_interpretation_of,
)
from report.summary import _derive_run_id, _derive_sample_id
from review.revision_status import ReportRevisionStatus
from review.signoff import effective_classification as _effective_classification
from review.signoff import read_clinical_link as _read_clinical_link
from review.signoff import require_complete_publication as _require_complete_publication
from review.signoff import require_not_recorded_retracted as _require_not_recorded_retracted
from review.signoff import require_reviewed as _require_reviewed_general
from utils.clinvar_records import reviewer_attention_text
from utils.exceptions import LIMSExportBlockedError, SignoffError
from utils.logger import get_logger

logger = get_logger(__name__)

EXPORT_FORMAT_VERSION = "1.0.0"
# 1.1.0 is 1.0.0 plus ONE additive top-level object, `report_status`, present only on an
# export of a run linked to a clinical record. An export of an unlinked run is
# byte-for-byte what 1.0.0 produced, version string included. See LIMS_EXPORT_MAPPING.md,
# "Clinical report status".
EXPORT_FORMAT_VERSION_WITH_REPORT_STATUS = "1.1.0"
# 1.2.0 is set whenever at least one finding carries a clinician override (a signed reviewer
# reclassification). It is a superset of 1.1.0: `report_status` is still present exactly when the run is
# linked. Such a finding's `acmg_classification` is the EFFECTIVE (signed) class, and the finding gains
# `classification_source`, `engine_acmg_classification`, `clinician_override` and `override_history`. An export
# with no override anywhere is byte-for-byte what 1.0.0/1.1.0 produced. See LIMS_EXPORT_MAPPING.md,
# "Clinician overrides".
EXPORT_FORMAT_VERSION_WITH_OVERRIDES = "1.2.0"

# Present on a classification only when a clinician override exists -- see LIMSClassification's serializer.
_OVERRIDE_ONLY_CLASSIFICATION_FIELDS = (
    "classification_source",
    "engine_acmg_classification",
    "clinician_override",
    "override_history",
)

# Same filename `review/signoff.py::AUDIT_LOG_FILENAME` already uses --
# a blocked-export attempt is a governance event exactly like
# approve()/override(), and reusing the filename means both land in one
# combined audit trail whenever the LIMS export directory is the run's
# own --output-dir (the common case: exporting straight from a
# completed run's directory).
_AUDIT_LOG_FILENAME = "geper_signoff_audit.log"


def _append_export_audit_log(directory: str, entry: Dict[str, Any]) -> None:
    """Append one JSON-Lines record to `directory`'s audit log. Mirrors `review/signoff.py::_append_audit_log`'s shape (append-only, never truncates)."""
    log_path = os.path.join(directory or ".", _AUDIT_LOG_FILENAME)
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


def _require_reviewed(document: Dict[str, Any], run_dir: Optional[str] = None) -> None:
    """
    Governance gate (round 30 part 2): refuses to build a LIMS export
    unless `document["review_status"] == "reviewed"` (see
    `report/json_builder.py`/`review/signoff.py`). A LIMS is an
    automated downstream consumer -- nobody opens the PDF a human
    clinician would see the DRAFT/OVERRIDDEN status on before this
    data reaches a hospital's own system, so this must be a hard,
    loud failure here, not a silent pass-through.

    `"overridden"` is deliberately NOT treated as good enough --
    export requires review_status to be EXACTLY `"reviewed"`, so a run
    a clinician has changed since it was last (or ever) approved stays
    blocked until a fresh `review/signoff.py::approve()` call. See
    `override()`'s docstring in that module for why this is the
    correct, intended re-block, not an oversight.

    Delegates to `review/signoff.py::require_reviewed` (2026-08-22) --
    the general form of this exact check, extracted so any future
    automated consumer besides this one has it too. Catches that
    function's `SignoffError` and re-raises `LIMSExportBlockedError`
    with the same message, preserving this module's existing public
    exception contract (`tests/test_export_lims.py` and
    `tests/test_review_status_governance.py` both catch
    `LIMSExportBlockedError` specifically).

    `run_dir`, when given, is the directory the document was read from (the CLI always supplies it): the run's sign-off
    PUBLICATION must then also be complete and consistent -- the manifest exists and the full PDF, the short PDF and
    the results JSON it lists still match (`review/signoff.py::require_complete_publication`, read-only, no audit
    entry of its own). A reviewed results JSON alone is not enough: an interrupted or damaged publication can leave
    `review_status: "reviewed"` behind. With `run_dir=None` (a library call holding only a document) nothing on disk can
    be checked and the earlier document-only behaviour applies -- an intentional compatibility limit.

    Raises `LIMSExportBlockedError` (never returns a value) -- callers
    with a directory to log to should catch this, write an audit entry
    via `_append_export_audit_log`, then re-raise (see
    `export_lims_json`/`export_lims_csv` below), so a blocked attempt
    is never silently swallowed.
    """
    try:
        if run_dir is not None:
            # RPT-13: a recorded retraction (the signed revocation notice) is checked FIRST, before anything else on disk is believed.
            _require_not_recorded_retracted(run_dir, consumer="LIMS export")
        _require_reviewed_general(document, consumer="LIMS export")
        if run_dir is not None:
            _require_complete_publication(document, run_dir, consumer="LIMS export")
    except SignoffError as exc:
        raise LIMSExportBlockedError(str(exc)) from exc


# ---------------------------------------------------------------------------
# Schema (Pydantic, matching pipeline/stage_schemas.py's validation-at-a-
# boundary convention). Every model is frozen -- this is a one-shot
# export snapshot, never mutated after construction.
# ---------------------------------------------------------------------------


class LIMSVariant(BaseModel):
    """Genomic coordinates and nomenclature -- see LIMS_EXPORT_MAPPING.md's "Variant identity" section for exact source keys."""

    model_config = ConfigDict(frozen=True)

    chromosome: Optional[str] = None
    position: Optional[int] = None
    reference_allele: Optional[str] = None
    alternate_allele: Optional[str] = None
    variant_type: Optional[str] = None
    vcf_id: Optional[str] = None
    vcf_filter_status: Optional[str] = None
    genomic_hgvs: Optional[str] = None  # HGVS.g -- always computed when normalization succeeded
    coding_hgvs: Optional[str] = None  # HGVS.c -- only when a transcript resolved for this variant
    protein_hgvs: Optional[str] = None  # HGVS.p -- see docstring on _protein_hgvs() below for the honest gap here
    protein_hgvs_source: Optional[str] = None  # "alphamissense_catalogue" | None -- see _protein_hgvs()
    # Within-sample allele fraction (NABL 112A s.7.8.5(b)(iii)). NOT the
    # gnomAD population allele frequency, which this export already
    # carries separately as `evidence.gnomad_global_af` -- different
    # quantity, same name. See `_variant_allele_fraction()` below.
    #
    # `variant_allele_fraction_status` is REQUIRED and never None: it is
    # the only thing that keeps a null fraction meaning "never measured"
    # apart from a null fraction meaning "measurement failed". A
    # downstream LIMS that reads the number alone and ignores the status
    # cannot tell those apart, and neither could a CSV cell.
    variant_allele_fraction: Optional[float] = None
    variant_allele_fraction_status: str = _StageStatus.NOT_RUN.value  # found|not_run|error|multiple_samples
    variant_allele_fraction_sample: Optional[str] = None  # sample the fraction came from; never a bare number
    variant_allele_fraction_reason: Optional[str] = None
    # Zygosity from the sample's GT (pipeline/vcf_parser.py::zygosity_for_allele): heterozygous | homozygous |
    # not_determined. Never hemizygous: the platform does not know the patient's sex. A document from before this
    # field reads as not_determined, never as a guessed zygosity.
    zygosity: str = "not_determined"
    zygosity_genotype: Optional[str] = None
    zygosity_reason: Optional[str] = None


class LIMSNotAssessedCall(BaseModel):
    """One call the sequencer could not make (no-call GT, FILTER not PASS): listed, never a finding, never negative."""

    model_config = ConfigDict(frozen=True)

    chromosome: Optional[str] = None
    position: Optional[int] = None
    reference_allele: Optional[str] = None
    alternate_allele: Optional[str] = None
    genotype: Optional[str] = None
    vcf_filter_status: Optional[str] = None
    reasons: List[str] = []
    reason_text: str = ""


class LIMSCallsNotAssessed(BaseModel):
    """`geper_results.json`'s `vcf_calls_not_assessed`: the exact count by reason and the listed calls."""

    model_config = ConfigDict(frozen=True)

    total: int
    by_reason: Dict[str, int] = {}
    calls: List[LIMSNotAssessedCall] = []
    calls_truncated: bool = False


class LIMSGene(BaseModel):
    model_config = ConfigDict(frozen=True)

    symbol: Optional[str] = None


class LIMSAcmgCriterion(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: Optional[str] = None
    strength: Optional[str] = None
    direction: Optional[str] = None


class LIMSClinicianOverride(BaseModel):
    """One clinician override record, verbatim as `review.signoff.override` / `report.final_render_cli.apply_upheld_overrides` write it."""

    model_config = ConfigDict(frozen=True)

    variant_id: Optional[str] = None
    original_classification: Optional[str] = None  # the engine class the reviewer replaced
    new_classification: Optional[str] = None  # the class the reviewer signed
    reason: Optional[str] = None
    clinician_id: Optional[str] = None
    timestamp: Optional[str] = None
    # Linked runs only: the clinical-platform claim ids `override()` recorded (org/interpretation/report/claim ids,
    # claim type, variant key, actor user id). Omitted from the record on an unlinked run, so None here.
    clinical: Optional[Dict[str, Any]] = None


class LIMSClassification(BaseModel):
    """ACMG/AMP 2015 classification -- verbatim terms GEPER's own ACMGRuleEngine produces, never remapped to a different vocabulary here.

    `acmg_classification` is the REPORTED class: the engine's, unless a clinician override exists, in which case it is the
    override's signed class (`review.signoff.effective_classification`). An overridden finding also carries the engine
    class and the override provenance as separate fields (export_format_version 1.2.0); a finding without an override
    serialises exactly as it did before those fields existed.
    """

    model_config = ConfigDict(frozen=True)

    acmg_classification: Optional[str] = (
        None  # "Pathogenic" | "Likely Pathogenic" | "Uncertain Significance" | "Likely Benign" | "Benign" | None
    )
    # Overridden findings only (see _OVERRIDE_ONLY_CLASSIFICATION_FIELDS); dropped from the serialised form when
    # clinician_override is None.
    classification_source: Optional[str] = None  # "clinician_override" when present
    engine_acmg_classification: Optional[str] = None  # GEPER's own class, before review
    clinician_override: Optional[LIMSClinicianOverride] = None  # the effective (latest) override
    override_history: List[LIMSClinicianOverride] = []  # every override, oldest first; the last is clinician_override
    triggered_criteria: List[LIMSAcmgCriterion] = []
    not_evaluated_criteria_count: Optional[int] = None
    # Carried verbatim from the clinical report (BA1 remediation, Priority 1):
    # "interpreted" | "insufficient_evidence" | "review_required" | None, and
    # the reasons review_required fired (e.g.
    # "ba1_contradicted_by_strong_pathogenic_evidence"). JSON export only --
    # the CSV header is a fixed contract and is deliberately not changed here.
    interpretation_outcome: Optional[str] = None
    review_required_reasons: List[str] = []

    @model_serializer(mode="wrap")
    def _drop_override_fields_when_not_overridden(self, handler: SerializerFunctionWrapHandler) -> Dict[str, Any]:
        data = handler(self)
        if self.clinician_override is None:
            for key in _OVERRIDE_ONLY_CLASSIFICATION_FIELDS:
                data.pop(key, None)
        return data


class LIMSConfidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    pending: bool = True
    score: Optional[float] = None  # 0-100
    label: Optional[str] = None


class LIMSPriority(BaseModel):
    model_config = ConfigDict(frozen=True)

    pending: bool = True
    score: Optional[float] = None  # 0-100
    category: Optional[str] = None  # "Critical" | "High" | "Moderate" | "Low"
    rank: Optional[int] = None  # 1 = highest priority in this run's batch


class LIMSCasePrioritization(BaseModel):
    """
    Case-level, HPO-phenotype-driven ranking (pipeline/case_prioritization.py)
    -- deliberately a SEPARATE object from LIMSClassification above,
    never merged into it: this is a reviewer-triage signal, not an
    ACMG criterion, and must not be misread as one by a downstream
    LIMS (see that module's own docstring for the full separation
    rationale, which applies identically here).
    """

    model_config = ConfigDict(frozen=True)

    case_rank: Optional[int] = None
    case_rank_score: Optional[float] = None
    phenotype_match_score: Optional[float] = None  # 0-100; None if the gene has no HPO-curated data at all
    tier: Optional[str] = None  # "phenotype_matched" | "no_gene_hpo_data" | "not_scored"
    reason: Optional[str] = None


class LIMSPopulationFrequency(BaseModel):
    model_config = ConfigDict(frozen=True)

    gnomad_queried: bool = False
    gnomad_found: bool = False
    gnomad_global_af: Optional[float] = None
    dbsnp_rsid: Optional[str] = None


# Cap on context records carried into the LIMS JSON (the full list stays in geper_results.json).
LIMS_CONTEXT_RECORD_LIMIT = 10


class LIMSClinVarContextRecord(BaseModel):
    """A ClinVar record that CONTAINS this variant's allele but is not an individual-variant classification
    (haplotype, diplotype, star allele, record with no classification of its own). Context only: never used
    for classification, confidence, priority or any ACMG criterion. JSON export only."""

    model_config = ConfigDict(frozen=True)

    accession: Optional[str] = None
    record_type: Optional[str] = None  # ClinVar's own record type, e.g. "Diplotype"
    record_role: Optional[str] = None
    title: Optional[str] = None
    clinical_significance: Optional[str] = None
    review_status: Optional[str] = None


class LIMSClinVarRecordTypeWarning(BaseModel):
    """A ClinVar record that contains this variant's allele but has a missing/unknown record type: kept as
    context only, never used as evidence. JSON export only."""

    model_config = ConfigDict(frozen=True)

    accession: Optional[str] = None
    uid: Optional[str] = None
    record_type: Optional[str] = None
    component_count: Optional[int] = None
    reason: Optional[str] = None
    treated_as: Optional[str] = None


class LIMSClinicalDatabase(BaseModel):
    model_config = ConfigDict(frozen=True)

    clinvar_significance: Optional[str] = None
    clinvar_review_status: Optional[str] = None
    clingen_gene_validity: Optional[str] = None
    # ClinVar record-type policy (C2) -- JSON only, additive; the CSV header is a fixed contract and is unchanged.
    # `None`/empty for a run produced before the policy existed (it carries no `evidence_policy`).
    clinvar_evidence_policy: Optional[str] = None
    clinvar_individual_record_count: Optional[int] = None
    clinvar_individual_records_conflict: bool = False  # several individual-variant records disagree; none is chosen
    clinvar_context_record_count: Optional[int] = None
    clinvar_context_records: List[LIMSClinVarContextRecord] = []  # capped at LIMS_CONTEXT_RECORD_LIMIT
    # Reviewer attention for conflicting individual-variant records (text; None when there is no conflict) and
    # the non-matching co-located records / unknown-record-type warnings kept for review. JSON only.
    clinvar_reviewer_attention: Optional[str] = None
    clinvar_non_matching_record_count: Optional[int] = None
    clinvar_record_type_warnings: List[LIMSClinVarRecordTypeWarning] = []


class LIMSFinding(BaseModel):
    """One variant's full LIMS-facing record. `finding_number` is the
    1-based position in `geper_results.json`'s own `variants` list --
    stable across export runs against the same file, and matches the
    numbering GEPER's own PDF/Markdown reports already use for the
    same variant (see report/summary.py's "Finding N" sections), so a
    reviewer can cross-reference this export against those reports."""

    model_config = ConfigDict(frozen=True)

    finding_number: int
    variant: LIMSVariant
    gene: LIMSGene
    classification: LIMSClassification
    confidence: LIMSConfidence
    priority: LIMSPriority
    case_prioritization: Optional[LIMSCasePrioritization] = None  # None when the patient supplied no HPO terms this run
    population_frequency: LIMSPopulationFrequency
    clinical_database: LIMSClinicalDatabase
    supporting_evidence: List[str] = []
    conflicting_evidence: List[str] = []
    recommendations: List[str] = []
    evidence_sources: List[str] = []
    context_data_sources: List[str] = []  # data retrieved but context only (not evidence about this variant)
    stage_errors: List[str] = []  # non-fatal per-stage failures recorded for this variant (variant_result["errors"])
    interpretation_available: bool = True  # False if interpretation_result was missing/errored for this variant -- every field above is then honestly empty/None, not fabricated


class LIMSRun(BaseModel):
    model_config = ConfigDict(frozen=True)

    sample_id: str
    run_id: str
    input_vcf: Optional[str] = None
    reference_assembly: Optional[str] = None
    variant_count: Optional[int] = None
    geper_code_version: Optional[str] = None
    generated_at: Optional[str] = None  # ISO 8601, as GEPER's own document already stores it
    # Run-level caveats: statements qualifying the WHOLE run rather than
    # any one finding (`geper_results.json`'s own `caveats` field, see
    # report/json_builder.py). Carried here because a LIMS integration
    # built against this export rather than against the raw results file
    # would otherwise never see them -- and an automated consumer, unlike
    # a clinician reading a PDF, cannot notice a caveat it was never
    # given. Defaults to `[]` for a pre-428a77d document with no such
    # field, never a fabricated placeholder.
    #
    # Deliberately NOT merged with any finding's own caveats: per-variant
    # limitations already ride in `clinical_report` and belong to the
    # finding that produced them. These qualify the run.
    caveats: List[str] = []


class LIMSReplacement(BaseModel):
    """The replacement report a retraction names. `retained` False means retention has REMOVED it:
    the consumer must not go looking for it."""

    model_config = ConfigDict(frozen=True)

    report_id: str
    retained: bool


class LIMSRetraction(BaseModel):
    model_config = ConfigDict(frozen=True)

    issued_at: str
    issued_basis: str  # 'released' or 'approved' -- never described as issued if it was only approved
    retracted_at: str
    retracted_by: str
    reason: str
    replacement: Optional[LIMSReplacement] = None


class LIMSReportStatus(BaseModel):
    """
    The clinical platform's CURRENT status of the report this export reproduces, read and
    validated at export time (review/revision_status.py). Present only on an export of a run
    linked to a clinical record; its absence means "an unlinked run", never "not retracted".
    """

    model_config = ConfigDict(frozen=True)

    source: str = "clinical_platform"
    checked_at: str
    report_id: str
    report_state: str
    is_retracted: bool
    is_amendment: bool
    is_superseded: bool
    is_reanalysis: bool
    has_been_reanalysed: bool
    retraction: Optional[LIMSRetraction] = None
    banners: List[str] = []


class LIMSExport(BaseModel):
    """Top-level export document. `export_format`/`export_format_version` let a downstream LIMS (or a future migration script) detect which mapping revision produced a given file -- see LIMS_EXPORT_MAPPING.md's changelog note."""

    model_config = ConfigDict(frozen=True)

    export_format: str = "geper_lims_export"
    export_format_version: str = EXPORT_FORMAT_VERSION
    run: LIMSRun
    case_phenotype_ranking_active: (
        bool  # True iff at least one finding carries case_prioritization -- mirrors report_generator.py's own gate
    )
    findings: List[LIMSFinding]
    # Linked runs only (export_format_version 1.1.0). Excluded from the serialised export when None, so an
    # unlinked run's export is unchanged.
    report_status: Optional[LIMSReportStatus] = None
    # RULE: calls the sequencer could not make, listed so a LIMS never reads the gap as a negative. Excluded from the
    # serialised export when None (every call was assessed), so such a run's export is unchanged.
    calls_not_assessed: Optional[LIMSCallsNotAssessed] = None


# ---------------------------------------------------------------------------
# Mapping: geper_results.json -> LIMSExport. Every extractor below reads
# only keys build_variant_result()/InterpretationResult.to_dict()/
# build_clinical_report() already produce -- nothing here re-derives
# evidence. See LIMS_EXPORT_MAPPING.md for the field-by-field table this
# code implements.
# ---------------------------------------------------------------------------


def _protein_hgvs(variant_result: Dict[str, Any]) -> tuple:
    """
    HGVS.p (protein-level notation): GEPER's own `pipeline/hgvs_utils.py`
    supports computing this (`to_hgvs_p`/`to_hgvs_p_for_substitution`),
    but no orchestrator stage currently calls it for every variant --
    confirmed by grepping `pipeline/orchestrator.py` for both function
    names (zero call sites). The one place a real, traceable protein
    change DOES already flow into `geper_results.json` is AlphaMissense's
    own precomputed catalogue match (`alphamissense["protein_variant"]`,
    e.g. "p.Val600Glu") -- available only for missense variants
    AlphaMissense actually scored, sourced from AlphaMissense's own data,
    not independently computed by GEPER. Returns `(None, None)` for
    every other variant rather than fabricating a protein change GEPER
    never computed.
    """
    am = variant_result.get("alphamissense") or {}
    if am.get("found") and am.get("protein_variant"):
        return am["protein_variant"], "alphamissense_catalogue"
    return None, None


# A LIMS row is one variant, so a per-sample mapping has to resolve to one
# cell. This token marks the case where it honestly cannot: several samples
# carry real fractions and no single one of them is "the" answer. It is a
# LIMS-surface value only -- `StageStatus` itself is deliberately NOT
# extended, because in the pipeline the mapping keeps every sample's own
# status and nothing needs collapsing there.
LIMS_VAF_MULTIPLE_SAMPLES = "multiple_samples"

_LIMS_VAF_MULTIPLE_SAMPLES_REASON = (
    "More than one sample carries an allele fraction for this variant; a single-valued export cell "
    "cannot represent them. Per-sample values are in geper_results.json under "
    "variants[].variant.variant_allele_fractions."
)


def _variant_allele_fraction(variant_result: Dict[str, Any]) -> tuple:
    """
    Collapses the per-sample VAF mapping into the one (value, status,
    sample, reason) a flat LIMS record can carry, under the SAME
    precedence the report renderers use (`report/clinical_report_builder
    .py::variant_allele_fraction_text`): the tri-state resolves first, the
    sample count second.

    A number is emitted ONLY when exactly one sample carries one, and it
    is always accompanied by the sample name -- an unlabelled fraction on
    a multi-sample run reads as though it applied to the whole record.
    Every other case emits `None` WITH a status that says which "none"
    this is: never measured (`not_run`), measurement failed (`error`), or
    more than one real answer (`multiple_samples`). A bare `None` would
    make the first two indistinguishable, and in the CSV -- where
    `csv.DictWriter` renders `None` as an empty cell -- indistinguishable
    from each other and from a blank column, which is why the status
    column ships alongside the value rather than only in the JSON.
    """
    states = _variant_allele_fraction_states(variant_result)
    if states is None:
        # Document predates the field. `not_run` is still the honest
        # status -- nothing was measured -- but the reason must not claim
        # anything about what the VCF did or didn't carry.
        return None, _StageStatus.NOT_RUN.value, None, VAF_FIELD_NOT_CAPTURED_REASON
    if not states:
        return None, _StageStatus.NOT_RUN.value, None, VAF_NO_SAMPLE_COLUMNS_REASON

    found = _variant_allele_fraction_found(states)
    if len(found) == 1:
        name, state = next(iter(found.items()))
        return float(state["value"]), _StageStatus.FOUND.value, name, state.get("reason")
    if len(found) > 1:
        return None, LIMS_VAF_MULTIPLE_SAMPLES, None, _LIMS_VAF_MULTIPLE_SAMPLES_REASON

    errored = {name: s for name, s in states.items() if s.get("status") == _StageStatus.ERROR.value}
    if errored:
        reasons = sorted({(s.get("reason") or "No reason recorded.") for s in errored.values()})
        return None, _StageStatus.ERROR.value, None, " ".join(reasons)
    reasons = sorted({(s.get("reason") or VAF_NO_SAMPLE_COLUMNS_REASON) for s in states.values()})
    return None, _StageStatus.NOT_RUN.value, None, " ".join(reasons)


def _variant(variant_result: Dict[str, Any]) -> LIMSVariant:
    v = variant_result.get("variant") or {}
    norm = variant_result.get("normalization") or {}
    protein_hgvs, protein_hgvs_source = _protein_hgvs(variant_result)
    vaf, vaf_status, vaf_sample, vaf_reason = _variant_allele_fraction(variant_result)
    zyg = v.get("zygosity") if isinstance(v.get("zygosity"), dict) else {}
    return LIMSVariant(
        chromosome=v.get("chrom"),
        position=v.get("pos"),
        reference_allele=v.get("ref"),
        alternate_allele=v.get("alt"),
        variant_type=v.get("variant_type"),
        vcf_id=v.get("id"),
        vcf_filter_status=v.get("filter"),
        genomic_hgvs=norm.get("hgvs_g"),
        coding_hgvs=norm.get("hgvs_c"),
        protein_hgvs=protein_hgvs,
        protein_hgvs_source=protein_hgvs_source,
        variant_allele_fraction=vaf,
        variant_allele_fraction_status=vaf_status,
        variant_allele_fraction_sample=vaf_sample,
        variant_allele_fraction_reason=vaf_reason,
        zygosity=str(zyg.get("status") or "not_determined"),
        zygosity_genotype=zyg.get("genotype"),
        zygosity_reason=zyg.get("reason"),
    )


def _calls_not_assessed(document: Dict[str, Any]) -> Optional[LIMSCallsNotAssessed]:
    from report.clinical_report_builder import not_assessed_reason_text

    summary = document.get("vcf_calls_not_assessed")
    if not isinstance(summary, dict) or not summary.get("total"):
        return None
    calls = [
        LIMSNotAssessedCall(
            chromosome=c.get("chrom"),
            position=c.get("pos"),
            reference_allele=c.get("ref"),
            alternate_allele=c.get("alt"),
            genotype=c.get("genotype"),
            vcf_filter_status=c.get("filter"),
            reasons=list(c.get("reasons") or []),
            reason_text=not_assessed_reason_text(c),
        )
        for c in summary.get("calls") or []
        if isinstance(c, dict)
    ]
    return LIMSCallsNotAssessed(
        total=int(summary["total"]),
        by_reason=dict(summary.get("by_reason") or {}),
        calls=calls,
        calls_truncated=bool(summary.get("calls_truncated")),
    )


def _override_record(record: Dict[str, Any]) -> LIMSClinicianOverride:
    clinical = record.get("clinical")
    return LIMSClinicianOverride(
        variant_id=record.get("variant_id"),
        original_classification=record.get("original_classification"),
        new_classification=record.get("new_classification"),
        reason=record.get("reason"),
        clinician_id=record.get("clinician_id"),
        timestamp=record.get("timestamp"),
        clinical=dict(clinical) if isinstance(clinical, dict) else None,
    )


def _classification(clinical: Dict[str, Any], variant_result: Optional[Dict[str, Any]] = None) -> LIMSClassification:
    """`clinical` is `candidate_interpretation_of(variant_result)`; `variant_result` supplies the override history (a
    caller passing only the clinical report gets the same effective class, without `override_history`)."""
    if variant_result is None:
        variant_result = {"candidate_interpretation": clinical}
    acmg = clinical.get("acmg_classification") or {}
    override = acmg.get("clinician_override")
    overridden = isinstance(override, dict) and bool(override.get("new_classification"))
    history = [r for r in (variant_result.get("overrides") or []) if isinstance(r, dict)]
    return LIMSClassification(
        # The reported class is the signed one: the override's when there is one. Same function the PDF/summary
        # renderers use, so the LIMS and the signed report cannot disagree.
        acmg_classification=_effective_classification(variant_result),
        classification_source="clinician_override" if overridden else None,
        engine_acmg_classification=acmg.get("classification") if overridden else None,
        clinician_override=_override_record(override) if overridden else None,
        override_history=[_override_record(r) for r in history] if overridden else [],
        triggered_criteria=[
            LIMSAcmgCriterion(code=c.get("code"), strength=c.get("strength"), direction=c.get("direction"))
            for c in (acmg.get("triggered_criteria") or [])
        ],
        not_evaluated_criteria_count=acmg.get("not_evaluated_count"),
        interpretation_outcome=clinical.get("interpretation_outcome"),
        review_required_reasons=list(clinical.get("review_required_reasons") or []),
    )


def _confidence(clinical: Dict[str, Any]) -> LIMSConfidence:
    c = clinical.get("confidence") or {}
    return LIMSConfidence(pending=c.get("pending", True), score=c.get("score"), label=c.get("label"))


def _priority(clinical: Dict[str, Any]) -> LIMSPriority:
    p = clinical.get("priority") or {}
    return LIMSPriority(
        pending=p.get("pending", True), score=p.get("score"), category=p.get("category"), rank=p.get("rank")
    )


def _case_prioritization(variant_result: Dict[str, Any]) -> Optional[LIMSCasePrioritization]:
    cp = variant_result.get("case_prioritization")
    if not isinstance(cp, dict):
        return None
    pm = cp.get("phenotype_match") or {}
    return LIMSCasePrioritization(
        case_rank=cp.get("case_rank"),
        case_rank_score=cp.get("case_rank_score"),
        phenotype_match_score=pm.get("score"),
        tier=cp.get("tier"),
        reason=cp.get("reason"),
    )


def _population_frequency(variant_result: Dict[str, Any]) -> LIMSPopulationFrequency:
    gnomad = variant_result.get("gnomad") or {}
    dbsnp = variant_result.get("dbsnp") or {}
    return LIMSPopulationFrequency(
        gnomad_queried=not (gnomad.get("skipped") or gnomad.get("error") is not None),
        gnomad_found=bool(gnomad.get("found")),
        gnomad_global_af=gnomad.get("global_af"),
        dbsnp_rsid=dbsnp.get("rsid") if dbsnp.get("found") else None,
    )


def _clinical_database(variant_result: Dict[str, Any]) -> LIMSClinicalDatabase:
    clinvar = variant_result.get("clinvar") or {}
    clingen = variant_result.get("clingen") or {}
    primary = clinvar.get("primary_record") or {}
    clinvar_matched = clinvar.get("match_status") == "matched" and bool(primary)
    policy = clinvar.get("evidence_policy")
    context = (clinvar.get("context_records") or []) if policy else []
    return LIMSClinicalDatabase(
        clinvar_significance=primary.get("clinical_significance") if clinvar_matched else None,
        clinvar_review_status=primary.get("review_status") if clinvar_matched else None,
        clingen_gene_validity=clingen.get("clinical_validity_summary") if clingen.get("found") else None,
        clinvar_evidence_policy=policy,
        clinvar_individual_record_count=clinvar.get("matched_record_count") if policy else None,
        clinvar_individual_records_conflict=bool(policy and clinvar.get("individual_records_conflict")),
        clinvar_context_record_count=len(context) if policy else None,
        clinvar_context_records=[
            LIMSClinVarContextRecord(
                accession=r.get("accession"),
                record_type=r.get("record_type"),
                record_role=r.get("record_role"),
                title=r.get("title"),
                clinical_significance=r.get("clinical_significance"),
                review_status=r.get("review_status"),
            )
            for r in context[:LIMS_CONTEXT_RECORD_LIMIT]
        ],
        clinvar_reviewer_attention=reviewer_attention_text(clinvar) if policy else None,
        clinvar_non_matching_record_count=(
            len([r for r in (clinvar.get("records") or []) if r.get("variant_match") is not True]) if policy else None
        ),
        clinvar_record_type_warnings=[
            LIMSClinVarRecordTypeWarning(
                **{k: w.get(k) for k in ("accession", "uid", "record_type", "component_count", "reason", "treated_as")}
            )
            for w in ((clinvar.get("record_type_warnings") or []) if policy else [])
            if isinstance(w, dict)
        ],
    )


def _build_finding(finding_number: int, variant_result: Dict[str, Any]) -> LIMSFinding:
    ir = variant_result.get("interpretation_result")
    clinical = candidate_interpretation_of(variant_result)
    interpretation_available = isinstance(ir, dict) and "error" not in ir and clinical is not None

    if not interpretation_available:
        # Honest empty record, not a fabricated one: this variant's
        # interpretation genuinely failed/is missing, so every
        # evidence-derived field below stays at its None/empty
        # default rather than guessing. `variant`/`gene` identity
        # (from raw stage dicts, independent of interpretation
        # success) are still populated -- a reviewer needs to know
        # WHICH variant failed, not just that one did.
        return LIMSFinding(
            finding_number=finding_number,
            variant=_variant(variant_result),
            gene=LIMSGene(symbol=(ir or {}).get("gene_symbol") if isinstance(ir, dict) else None),
            classification=LIMSClassification(),
            confidence=LIMSConfidence(),
            priority=LIMSPriority(),
            # NOT unconditionally None here: case_prioritization is its
            # own top-level key on variant_result (see
            # pipeline/orchestrator.py::_apply_case_phenotype_ranking),
            # independent of interpretation_result -- a variant whose
            # ACMG interpretation failed can still have a genuine
            # case_prioritization record (typically tier="not_scored",
            # since that engine also reads priority_score off the same
            # failed interpretation_result and honestly declines to
            # rank it -- see rank_case()'s own tier_c). Dropping it here
            # unconditionally would silently hide that honest signal.
            case_prioritization=_case_prioritization(variant_result),
            population_frequency=_population_frequency(variant_result),
            clinical_database=_clinical_database(variant_result),
            stage_errors=list(variant_result.get("errors") or []),
            interpretation_available=False,
        )

    return LIMSFinding(
        finding_number=finding_number,
        variant=_variant(variant_result),
        gene=LIMSGene(symbol=ir.get("gene_symbol")),
        classification=_classification(clinical, variant_result),
        confidence=_confidence(clinical),
        priority=_priority(clinical),
        case_prioritization=_case_prioritization(variant_result),
        population_frequency=_population_frequency(variant_result),
        clinical_database=_clinical_database(variant_result),
        supporting_evidence=list(clinical.get("supporting_evidence") or []),
        conflicting_evidence=list(clinical.get("conflicting_evidence") or []),
        recommendations=list(clinical.get("recommendations") or []),
        evidence_sources=list(clinical.get("evidence_sources") or []),
        context_data_sources=list(clinical.get("context_data_sources") or []),
        stage_errors=list(variant_result.get("errors") or []),
        interpretation_available=True,
    )


def _lims_report_status(status: ReportRevisionStatus) -> LIMSReportStatus:
    """Map a validated `ReportRevisionStatus` onto the export's `report_status` object (no re-derivation)."""
    revision = status.revision
    retraction = None
    block = revision.get("retracted")
    if block:
        replacement = None
        if block.get("replacement_report_id"):
            replacement = LIMSReplacement(
                report_id=str(block["replacement_report_id"]), retained=bool(block["replacement_retained"])
            )
        retraction = LIMSRetraction(
            issued_at=str(block["issued_at"]),
            issued_basis=str(block.get("issued_basis") or "released"),
            retracted_at=str(block["retracted_at"]),
            retracted_by=str(block["retracted_by"]),
            reason=str(block["reason"]),
            replacement=replacement,
        )
    return LIMSReportStatus(
        checked_at=status.checked_at,
        report_id=status.report_id,
        report_state=status.report_state,
        is_retracted=bool(revision.get("is_retracted")),
        is_amendment=bool(revision.get("is_amendment")),
        is_superseded=bool(revision.get("is_superseded")),
        is_reanalysis=bool(revision.get("is_reanalysis")),
        has_been_reanalysed=bool(revision.get("has_been_reanalysed")),
        retraction=retraction,
        banners=list(revision.get("banners") or []),
    )


def _require_status_for_linked_run(run_dir: Optional[str], report_status: Optional[ReportRevisionStatus]) -> None:
    """
    FAIL CLOSED for a run linked to a clinical record. A retraction made after sign-off lives only in the
    clinical database, never in `geper_results.json`, so an export of a linked run without the
    clinical status read at export time could ship a retracted report with nothing to say so.

    `run_dir` None means the caller did not say where the run lives (a library call with only a
    document): nothing can be established and the legacy behaviour applies. The CLI always supplies it.
    """
    if run_dir is None:
        return
    try:
        link = _read_clinical_link(run_dir)
    except SignoffError as exc:
        raise LIMSExportBlockedError(f"LIMS export refused: the run's clinical link cannot be read ({exc})") from exc
    if link is None:
        return
    if report_status is None:
        raise LIMSExportBlockedError(
            "LIMS export refused: this run is linked to a clinical record, and the report's current clinical "
            "status (for example a retraction) is held only there. Export a linked run with its status "
            "read at export time (CLI: --clinical-email and the password in the environment variable named by "
            "--clinical-password-env). Refusing rather than exporting a potentially retracted report without it."
        )
    if str(link.get("report_id")) != report_status.report_id or str(link.get("org_id")) != report_status.org_id:
        raise LIMSExportBlockedError(
            "LIMS export refused: the clinical status supplied belongs to a different report or organisation "
            "than this run's link names."
        )
    if report_status.is_retracted:
        # FOUNDER DECISION (RPT-12): a retracted report is never exported to a LIMS -- fail closed. (It used to be exported with a
        # flag only.) This needs the clinical status read at export time, which a linked run already has to supply.
        raise LIMSExportBlockedError(
            "LIMS export refused: this report has been retracted by the clinical record. A retracted report is not exported."
        )
    if report_status.report_state not in ("approved", "released"):
        # RPT-15: the server's state was read but only copied into the output. A run whose LOCAL document says "reviewed" while the
        # clinical record still says draft / under_review (an interrupted sign-off, an edited local file) must not be exported as
        # a reviewed result.
        raise LIMSExportBlockedError(
            f"LIMS export refused: this run is linked to a clinical record whose report is '{report_status.report_state}', "
            "not approved or released. Complete the sign-off on the clinical record first."
        )
    # D-07 (FAIL CLOSED): a report is not delivered to a LIMS unless the clinical record holds its final signed artefact (the server
    # only records one after the objects were stored and read back), and the signed results file being exported is that artefact's
    # file. A linked run signed before the server generated final artefacts must be finalised first (`geper-signoff finalise`).
    final = report_status.final_report
    if not final or not final.get("results_json_sha256"):
        raise LIMSExportBlockedError(
            "LIMS export refused: the clinical record holds no stored final signed artefact for this report, so it cannot be "
            "delivered. If the report is approved, finalise it first (geper-signoff finalise)."
        )
    signed_results = os.path.join(run_dir, "geper_results.json")
    try:
        with open(signed_results, "rb") as fh:
            local_hash = hashlib.sha256(fh.read()).hexdigest()
    except OSError as exc:
        raise LIMSExportBlockedError(
            f"LIMS export refused: the run's signed results file cannot be read to verify it against the clinical record ({exc})."
        ) from exc
    if local_hash != str(final["results_json_sha256"]).lower():
        raise LIMSExportBlockedError(
            "LIMS export refused: the run's signed results file is not the final signed artefact the clinical record holds "
            "(its SHA-256 differs from the recorded one). Nothing is exported."
        )


def build_lims_export(
    document: Dict[str, Any],
    run_id: Optional[str] = None,
    *,
    report_status: Optional[ReportRevisionStatus] = None,
    run_dir: Optional[str] = None,
) -> LIMSExport:
    """
    Maps a `geper_results.json` document (already-parsed dict -- the
    same shape `report/json_builder.py::JSONResultBuilder.build()`
    produces) into a validated `LIMSExport`. Pure function, no I/O --
    see `export_lims_json`/`export_lims_csv` below for the file-writing
    entry points, and this module's own `__main__` CLI for running
    this against an existing output file without re-running the
    pipeline.

    `run_id`: same optional override `report/summary.py::generate_pdf`
    accepts -- a real LIMS/hospital deployment should supply its own
    authoritative run/accession ID; falls back to the same derivation
    `_derive_run_id` already uses for the PDF report, so the two stay
    consistent when both are generated from the same document.

    Raises `LIMSExportBlockedError` (round 30 part 2) if `document`
    is not `review_status == "reviewed"` -- checked first, before any
    of the mapping below runs, so this function stays a genuine single
    choke point regardless of which of its callers (JSON export, CSV
    export, or a caller using this function directly) reaches it.

    `run_dir` (the directory the document was read from) additionally requires that run's sign-off publication to be
    complete and consistent -- see `_require_reviewed`. `export_lims_json` / `export_lims_csv` have already checked it
    and call this without it; a caller using this function directly should pass it.
    """
    _require_reviewed(document, run_dir)
    variants = document.get("variants") or []
    findings = [_build_finding(i, vr) for i, vr in enumerate(variants, start=1)]

    if any(f.classification.clinician_override is not None for f in findings):
        format_version = EXPORT_FORMAT_VERSION_WITH_OVERRIDES
    elif report_status is not None:
        format_version = EXPORT_FORMAT_VERSION_WITH_REPORT_STATUS
    else:
        format_version = EXPORT_FORMAT_VERSION

    return LIMSExport(
        export_format_version=format_version,
        report_status=_lims_report_status(report_status) if report_status is not None else None,
        run=LIMSRun(
            sample_id=_derive_sample_id(document),
            run_id=_derive_run_id(document, run_id),
            input_vcf=document.get("input_vcf"),
            reference_assembly=document.get("assembly"),
            variant_count=document.get("variant_count"),
            geper_code_version=document.get("code_version"),
            generated_at=document.get("generated_at"),
            caveats=list(document.get("caveats") or []),
        ),
        case_phenotype_ranking_active=any(f.case_prioritization is not None for f in findings),
        findings=findings,
        calls_not_assessed=_calls_not_assessed(document),
    )


# ---------------------------------------------------------------------------
# File output
# ---------------------------------------------------------------------------


def export_lims_json(
    document: Dict[str, Any],
    output_path: str,
    run_id: Optional[str] = None,
    *,
    run_dir: Optional[str] = None,
    report_status: Optional[ReportRevisionStatus] = None,
) -> str:
    """Raises `LIMSExportBlockedError` (see `_require_reviewed`) when `document` is not yet reviewed -- an audit-log entry is written to `output_path`'s directory before the exception propagates, so the blocked attempt is never silently swallowed."""
    try:
        _require_reviewed(document, run_dir)
        _require_status_for_linked_run(run_dir, report_status)
        export = build_lims_export(document, run_id=run_id, report_status=report_status)
    except LIMSExportBlockedError as exc:
        _append_export_audit_log(
            os.path.dirname(output_path),
            {
                "action": "export_blocked",
                "format": "json",
                "output_path": os.path.abspath(output_path),
                "review_status": document.get("review_status"),
                "reason": str(exc),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )
        logger.warning(f"LIMS JSON export to '{output_path}' blocked: {exc}")
        raise
    with open(output_path, "w", encoding="utf-8") as fh:
        excluded = {name for name in ("report_status", "calls_not_assessed") if getattr(export, name) is None}
        fh.write(export.model_dump_json(indent=2, exclude=excluded or None))
    logger.info(f"Wrote LIMS JSON export to '{output_path}' ({len(export.findings)} finding(s)).")
    return output_path


# CSV columns, in export order -- one row per finding. Kept as an
# explicit module-level list (not derived from the Pydantic model
# reflectively) so the column order/names are a deliberate, documented
# contract a LIMS's CSV importer can hard-code against, matching
# LIMS_EXPORT_MAPPING.md's own table exactly.
_CSV_COLUMNS = [
    "sample_id",
    "run_id",
    "finding_number",
    "chromosome",
    "position",
    "reference_allele",
    "alternate_allele",
    "variant_type",
    "genomic_hgvs",
    "coding_hgvs",
    "protein_hgvs",
    "protein_hgvs_source",
    "gene_symbol",
    "acmg_classification",
    "triggered_acmg_criteria",
    "not_evaluated_criteria_count",
    "confidence_score",
    "confidence_label",
    "confidence_pending",
    "priority_score",
    "priority_category",
    "priority_rank",
    "priority_pending",
    "case_rank",
    "case_rank_score",
    "phenotype_match_score",
    "case_prioritization_tier",
    "gnomad_global_af",
    "gnomad_found",
    "dbsnp_rsid",
    "clinvar_significance",
    "clinvar_review_status",
    "clingen_gene_validity",
    "evidence_sources",
    "stage_errors",
    "interpretation_available",
    # Run-level, so identical in every row of a given export -- the same
    # denormalisation `sample_id`/`run_id` above already use. Repeated
    # rather than omitted on purpose: a CSV-only consumer is exactly the
    # integration that cannot go and read `geper_results.json` for the
    # caveats instead, and leaving the column out would recreate, for
    # tabular consumers, the same blind spot adding this field to the
    # export was meant to close. Appended last so existing column
    # positions are unchanged for anything already parsing this file.
    "run_caveats",
    # Within-sample allele fraction and, inseparably, its status --
    # appended last for the same column-stability reason `run_caveats`
    # above was. The two columns ship TOGETHER and neither is useful
    # alone: `csv.DictWriter` writes `None` as an empty cell, so the
    # value column by itself renders "never measured", "measurement
    # failed", and "several samples, no single answer" as the same blank.
    # The status column is what a tabular consumer reads to tell them
    # apart. Note this is within-sample read support, NOT the population
    # frequency in `gnomad_global_af` above.
    "variant_allele_fraction",
    "variant_allele_fraction_status",
    # Run-level genome build (`run.reference_assembly`), repeated in every
    # row exactly as `run_caveats` is. Ruled 2026-09-11: "put the build on
    # every rendered surface" -- and this was the one surface without it,
    # although the LIMS JSON export already carried it. A CSV-only consumer
    # cannot go and read the JSON for it. Appended last, for the same
    # column-stability reason as the two entries above.
    "reference_assembly",
]


# Appended to the columns above ONLY for an export of a linked run (export_format_version 1.1.0), so an
# unlinked run's CSV keeps exactly the columns it always had. Run-level, repeated in every row like run_caveats.
_CSV_STATUS_COLUMNS = [
    "report_status_checked_at",
    "report_is_retracted",
    "report_retracted_at",
    "report_retraction_reason",
    "report_replacement_report_id",
    "report_replacement_retained",
    "report_is_amendment",
    "report_is_superseded",
    "report_is_reanalysis",
    "report_has_been_reanalysed",
    "report_revision_banners",
]


# Appended LAST, and ONLY when at least one finding carries a clinician override (export_format_version 1.2.0), so
# an export without overrides keeps exactly the columns it always had (and a linked run's report_* columns keep their
# positions). Per finding; empty cells on a row whose finding was not overridden.
_CSV_OVERRIDE_COLUMNS = [
    "classification_source",
    "engine_acmg_classification",
    "override_original_classification",
    "override_new_classification",
    "override_reason",
    "override_clinician_id",
    "override_timestamp",
    "override_count",
]


def _csv_override_cells(c: LIMSClassification) -> Dict[str, Any]:
    o = c.clinician_override
    return {
        "classification_source": c.classification_source if o else "engine",
        "engine_acmg_classification": c.engine_acmg_classification if o else c.acmg_classification,
        "override_original_classification": o.original_classification if o else None,
        "override_new_classification": o.new_classification if o else None,
        "override_reason": o.reason if o else None,
        "override_clinician_id": o.clinician_id if o else None,
        "override_timestamp": o.timestamp if o else None,
        "override_count": len(c.override_history) if o else 0,
    }


def _csv_status_cells(status: LIMSReportStatus) -> Dict[str, Any]:
    r = status.retraction
    rep_ = r.replacement if r else None
    return {
        "report_status_checked_at": status.checked_at,
        "report_is_retracted": status.is_retracted,
        "report_retracted_at": r.retracted_at if r else None,
        "report_retraction_reason": r.reason if r else None,
        "report_replacement_report_id": rep_.report_id if rep_ else None,
        "report_replacement_retained": rep_.retained if rep_ else None,
        "report_is_amendment": status.is_amendment,
        "report_is_superseded": status.is_superseded,
        "report_is_reanalysis": status.is_reanalysis,
        "report_has_been_reanalysed": status.has_been_reanalysed,
        "report_revision_banners": " | ".join(status.banners),
    }


_CSV_FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")


def _csv_safe(value: Any) -> Any:
    """
    RPT-17. A spreadsheet treats a TEXT cell that starts with `= + - @` (or a tab / CR) as a formula, and the sample id comes
    from the VCF header, i.e. from whoever produced the file. Text cells that start with one of those are prefixed with an
    apostrophe so they display as text. Only `str` values: numbers (a negative AF is a number, not a formula), bools and None
    are untouched. The JSON export is not affected.
    """
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_TRIGGERS):
        return "'" + value
    return value


def _csv_row(run: LIMSRun, finding: LIMSFinding) -> Dict[str, Any]:
    return {key: _csv_safe(value) for key, value in _csv_row_raw(run, finding).items()}


def _csv_row_raw(run: LIMSRun, finding: LIMSFinding) -> Dict[str, Any]:
    v, c, conf, p = finding.variant, finding.classification, finding.confidence, finding.priority
    cp = finding.case_prioritization
    pop, cdb = finding.population_frequency, finding.clinical_database
    return {
        "sample_id": run.sample_id,
        "run_id": run.run_id,
        "finding_number": finding.finding_number,
        "chromosome": v.chromosome,
        "position": v.position,
        "reference_allele": v.reference_allele,
        "alternate_allele": v.alternate_allele,
        "variant_type": v.variant_type,
        "genomic_hgvs": v.genomic_hgvs,
        "coding_hgvs": v.coding_hgvs,
        "protein_hgvs": v.protein_hgvs,
        "protein_hgvs_source": v.protein_hgvs_source,
        "gene_symbol": finding.gene.symbol,
        "acmg_classification": c.acmg_classification,
        "triggered_acmg_criteria": ";".join(crit.code for crit in c.triggered_criteria if crit.code),
        "not_evaluated_criteria_count": c.not_evaluated_criteria_count,
        "confidence_score": conf.score,
        "confidence_label": conf.label,
        "confidence_pending": conf.pending,
        "priority_score": p.score,
        "priority_category": p.category,
        "priority_rank": p.rank,
        "priority_pending": p.pending,
        "case_rank": cp.case_rank if cp else None,
        "case_rank_score": cp.case_rank_score if cp else None,
        "phenotype_match_score": cp.phenotype_match_score if cp else None,
        "case_prioritization_tier": cp.tier if cp else None,
        "gnomad_global_af": pop.gnomad_global_af,
        "gnomad_found": pop.gnomad_found,
        "dbsnp_rsid": pop.dbsnp_rsid,
        "clinvar_significance": cdb.clinvar_significance,
        "clinvar_review_status": cdb.clinvar_review_status,
        "clingen_gene_validity": cdb.clingen_gene_validity,
        "evidence_sources": ";".join(finding.evidence_sources),
        "stage_errors": ";".join(finding.stage_errors),
        "interpretation_available": finding.interpretation_available,
        # Named `run_caveats`, not `caveats`, because the flat CSV loses
        # the nesting that makes the scope obvious in the JSON export
        # (`run.caveats`) -- without the prefix a reader scanning a
        # per-finding row would reasonably take it for per-finding data.
        "run_caveats": ";".join(run.caveats),
        # Last two, mirroring `_CSV_COLUMNS`' order. Emitted as a pair,
        # never one without the other -- see that list's comment.
        "variant_allele_fraction": v.variant_allele_fraction,
        "variant_allele_fraction_status": v.variant_allele_fraction_status,
        "reference_assembly": run.reference_assembly,
    }


def export_lims_csv(
    document: Dict[str, Any],
    output_path: str,
    run_id: Optional[str] = None,
    *,
    run_dir: Optional[str] = None,
    report_status: Optional[ReportRevisionStatus] = None,
) -> str:
    """
    Flattened, one-row-per-variant CSV -- for LIMS/lab-management
    systems that ingest tabular/spreadsheet data rather than nested
    JSON (common for smaller diagnostic labs without an HL7/FHIR
    interface). List-valued fields (evidence sources, ACMG criteria
    codes, stage errors, run caveats) are semicolon-joined single cells
    rather than exploded into repeated rows, so this stays exactly one
    row per finding -- matching `LIMS_EXPORT_MAPPING.md`'s documented
    contract.

    `run_caveats` is run-level and therefore identical in every row, the
    same denormalisation `sample_id`/`run_id` already use -- see
    `_CSV_COLUMNS` for why it is repeated rather than omitted.

    Raises `LIMSExportBlockedError` (see `_require_reviewed`) when
    `document` is not yet reviewed -- same audit-log-then-raise
    behavior as `export_lims_json`, so a blocked CSV attempt is
    recorded and never a silent empty file.
    """
    try:
        _require_reviewed(document, run_dir)
        _require_status_for_linked_run(run_dir, report_status)
        export = build_lims_export(document, run_id=run_id, report_status=report_status)
    except LIMSExportBlockedError as exc:
        _append_export_audit_log(
            os.path.dirname(output_path),
            {
                "action": "export_blocked",
                "format": "csv",
                "output_path": os.path.abspath(output_path),
                "review_status": document.get("review_status"),
                "reason": str(exc),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )
        logger.warning(f"LIMS CSV export to '{output_path}' blocked: {exc}")
        raise
    with open(output_path, "w", encoding="utf-8", newline="") as fh:
        has_overrides = any(f.classification.clinician_override is not None for f in export.findings)
        columns = (
            _CSV_COLUMNS
            + (_CSV_STATUS_COLUMNS if export.report_status else [])
            + (_CSV_OVERRIDE_COLUMNS if has_overrides else [])
        )
        writer = csv.DictWriter(fh, fieldnames=columns)
        writer.writeheader()
        for finding in export.findings:
            row = _csv_row(export.run, finding)
            if export.report_status:
                row.update(_csv_status_cells(export.report_status))
            if has_overrides:
                row.update({k: _csv_safe(v) for k, v in _csv_override_cells(finding.classification).items()})
            writer.writerow(row)
    logger.info(f"Wrote LIMS CSV export to '{output_path}' ({len(export.findings)} finding(s)).")
    return output_path


# ---------------------------------------------------------------------------
# Standalone CLI -- runs against an existing geper_results.json, no
# pipeline dependency (see module docstring, point 3: "genuinely
# separate export step").
# ---------------------------------------------------------------------------


def _status_for_cli_export(run_dir: str, args: Any, credentials_of: Any, document: Dict[str, Any]):
    """
    The validated clinical status for a linked run, or None for an unlinked one. ANY failure to obtain
    it -- no credentials, a failed login, an unreadable or inconsistent revision -- is an audited,
    blocking error: a linked report is never exported without its status.
    """
    from review.signoff import fetch_linked_revision_status

    try:
        link = _read_clinical_link(run_dir)
        if link is None:
            return None
        status, _actor = fetch_linked_revision_status(
            link, credentials_of(args), clinical_url=getattr(args, "clinical_url", None)
        )
        if status.is_retracted:
            # RPT-13 (Option A): the refresh is AUTOMATIC. A credentialed export that learns of a retraction persists it next to the
            # run (signed revocation notice) so every later local gate refuses without needing the server; the export itself is
            # refused below (RPT-12). A failure to write the notice does not stop the refusal.
            from review.signoff import record_revocation_from_status

            try:
                record_revocation_from_status(run_dir, status, str(_actor) if _actor else None)
            except SignoffError:
                pass
        return status
    except Exception as exc:
        _append_export_audit_log(
            run_dir,
            {
                "action": "export_blocked",
                "format": "linked-status",
                "review_status": document.get("review_status"),
                "reason": f"clinical status unavailable: {type(exc).__name__}: {str(exc)[:300]}",
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
        )
        raise LIMSExportBlockedError(
            f"LIMS export refused: the report's clinical status could not be read and validated ({exc}). "
            "A linked report is never exported without its status."
        ) from exc


def _main() -> None:
    import argparse

    parser = argparse.ArgumentParser(
        description="Export an existing GEPER geper_results.json to a generic LIMS-facing format (JSON and/or CSV). "
        "See LIMS_EXPORT_MAPPING.md for the full field-by-field mapping this implements.",
    )
    parser.add_argument("results_json", help="Path to an existing geper_results.json (from a prior GEPER run).")
    parser.add_argument("--json", dest="json_out", default=None, help="Output path for the LIMS JSON export.")
    parser.add_argument("--csv", dest="csv_out", default=None, help="Output path for the flattened LIMS CSV export.")
    parser.add_argument(
        "--run-id", dest="run_id", default=None, help="Override the derived run/accession ID (see LIMSRun.run_id)."
    )
    # A run linked to a clinical record (clinical_link.json beside geper_results.json) is exported with
    # its report's CURRENT clinical status, read and validated at export time; the clinical login is the
    # same one the sign-off tooling uses. Unused for an unlinked run.
    from review.cli import _add_clinical_arguments, _add_clinical_url_argument, _clinical_credentials

    _add_clinical_arguments(parser)
    _add_clinical_url_argument(parser)
    args = parser.parse_args()

    if not args.json_out and not args.csv_out:
        parser.error("at least one of --json or --csv must be given")

    with open(args.results_json, "r", encoding="utf-8") as fh:
        document = json.load(fh)

    run_dir = os.path.dirname(os.path.abspath(args.results_json))
    report_status = _status_for_cli_export(run_dir, args, _clinical_credentials, document)

    if args.json_out:
        export_lims_json(document, args.json_out, run_id=args.run_id, run_dir=run_dir, report_status=report_status)
    if args.csv_out:
        export_lims_csv(document, args.csv_out, run_id=args.run_id, run_dir=run_dir, report_status=report_status)


if __name__ == "__main__":
    _main()
