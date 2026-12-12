"""Shared genomic result format (schema ``geper-genomic-result/1``): one document per analysis layer per sample.

Why this exists
  GEPER's layers (small variants, CNV, SV, mitochondrial, and later repeat expansion, RNA and methylation) each report in their
  own shape. A unified report needs one shape to read, and above all one rule for when a layer may say "negative". This module
  is that shape and that rule. It is ADDITIVE: no existing engine, report or schema is changed. Only new code imports it
  (geper/engines/*, geper/report/bij_explainer.py, geper/report/unified_report.py; enforced by
  shared/tests/test_analysis_registry.py); see docs/GENOMIC_CAPABILITY_MATRIX.md for what is integrated.

What it reuses rather than re-invents (each pairing is checked by shared/tests/test_genomic_result_alignment.py)
  * call statuses        = clinical/genome_analysis/structural.py OUTCOME_STATUSES (detected / uncertain / unsupported / invalid)
  * provenance statuses  = geper/pipeline/provenance.py VersionStatus values; provenance fields mirror DataSourceProvenance
  * the negative rule    = geper/report/negative_result.py: a missing fact never yields a negative. Here: QC must pass against
                           explicitly configured thresholds, completion must be attested, the analysed scope must be stated,
                           and no input record may be left unanalysed (unsupported / invalid).
  * small-variant states = derived from the categories geper/report/findings_classification.py and the outcomes
                           negative_result.py ALREADY produce (`small_variant_section_state`); the ACMG logic is not touched.
  * integrity digest     = the canonical-JSON + sha256 convention of shared/caller_manifest.py.

The five section states, most restrictive first (the first that applies wins)
  not_tested   the layer's assay was not performed for this sample (``performed`` is false).
  unavailable  performed or attempted, but nothing may be concluded: QC failed or was not assessed, a QC threshold was not
               explicitly configured, completion was not attested, no inputs or no analysed scope recorded, input records left
               unanalysed, or a finding carries no interpretation category.
  positive     at least one DETECTED finding whose interpretation category is ``positive``.
  uncertain    findings exist that are not benign but none is a detected positive (VUS, non-PASS calls, unclassified).
  negative     everything established, and every finding (if any) is ``benign``.

What this does NOT do
  * It does not classify anything. A finding's interpretation is copied from the engine that produced it; this module only maps
    an interpretation category to a section state.
  * It does not decide whether a layer may appear in a clinical report. That is shared/analysis_registry.py, which says which
    layers are validated (today: none).
  * It does not carry patient identity. ``sample_id`` / ``run_id`` are the pipeline's opaque identifiers.

Pure stdlib; no I/O; no network. Every refusal is a reason code; nothing is repaired or defaulted.
"""

from __future__ import annotations

import copy
import hashlib
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from shared.caller_manifest import _canonical

SCHEMA_VERSION = "geper-genomic-result/1"

# ── analysis layers ─────────────────────────────────────────────────────────────────────────────────────────────────────────
SMALL_VARIANT = "small_variant"
COPY_NUMBER_VARIANT = "copy_number_variant"
STRUCTURAL_VARIANT = "structural_variant"
MITOCHONDRIAL = "mitochondrial"
REPEAT_EXPANSION = "repeat_expansion"
RNA = "rna"
METHYLATION = "methylation"
ROH = "roh"
ANEUPLOIDY = "aneuploidy"
ANALYSIS_TYPES: Tuple[str, ...] = (
    SMALL_VARIANT,
    COPY_NUMBER_VARIANT,
    STRUCTURAL_VARIANT,
    MITOCHONDRIAL,
    REPEAT_EXPANSION,
    RNA,
    METHYLATION,
    ROH,
    ANEUPLOIDY,
)

# ── section states ──────────────────────────────────────────────────────────────────────────────────────────────────────────
STATE_POSITIVE = "positive"
STATE_NEGATIVE = "negative"
STATE_UNCERTAIN = "uncertain"
STATE_UNAVAILABLE = "unavailable"
STATE_NOT_TESTED = "not_tested"
SECTION_STATES: Tuple[str, ...] = (STATE_POSITIVE, STATE_NEGATIVE, STATE_UNCERTAIN, STATE_UNAVAILABLE, STATE_NOT_TESTED)

# ── per-record call status (same words as clinical/genome_analysis/structural.py) ───────────────────────────────────────────
CALL_DETECTED = "detected"
CALL_UNCERTAIN = "uncertain"
CALL_UNSUPPORTED = "unsupported"
CALL_INVALID = "invalid"
RECORD_OUTCOMES: Tuple[str, ...] = (CALL_DETECTED, CALL_UNCERTAIN, CALL_UNSUPPORTED, CALL_INVALID)
FINDING_CALL_STATUSES: Tuple[str, ...] = (CALL_DETECTED, CALL_UNCERTAIN)  # only these become findings
UNANALYSED_OUTCOMES: Tuple[str, ...] = (CALL_UNSUPPORTED, CALL_INVALID)

# ── interpretation category of one finding (normalised from the engine's own class) ─────────────────────────────────────────
CATEGORY_POSITIVE = "positive"  # e.g. ACMG Pathogenic / Likely Pathogenic
CATEGORY_UNCERTAIN = "uncertain"  # e.g. ACMG Uncertain Significance; intermediate repeat allele
CATEGORY_BENIGN = "benign"  # e.g. ACMG Benign / Likely Benign
CATEGORY_UNCLASSIFIED = "unclassified"  # no usable class: never treated as benign
INTERPRETATION_CATEGORIES: Tuple[str, ...] = (
    CATEGORY_POSITIVE,
    CATEGORY_UNCERTAIN,
    CATEGORY_BENIGN,
    CATEGORY_UNCLASSIFIED,
)

# ── QC ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
QC_PASS = "pass"
QC_FAIL = "fail"
QC_NOT_ASSESSED = "not_assessed"
QC_VERDICTS: Tuple[str, ...] = (QC_PASS, QC_FAIL, QC_NOT_ASSESSED)
QC_COMPARISONS: Tuple[str, ...] = (">=", "<=")

# ── completion attestation ──────────────────────────────────────────────────────────────────────────────────────────────────
COMPLETION_COMPLETED = "completed"
COMPLETION_FAILED = "failed"
COMPLETION_NOT_ATTESTED = "not_attested"
COMPLETION_STATUSES: Tuple[str, ...] = (COMPLETION_COMPLETED, COMPLETION_FAILED, COMPLETION_NOT_ATTESTED)

# ── provenance (same values as geper/pipeline/provenance.py VersionStatus) ──────────────────────────────────────────────────
PROVENANCE_STATUSES: Tuple[str, ...] = ("not_consulted", "unknown", "timestamp_only", "hash_only", "version_known")

# ── implementation / validation status (the registry's two axes; stamped into every document) ───────────────────────────
IMPLEMENTED = "implemented"
PARTIALLY_IMPLEMENTED = "partially_implemented"
MISSING = "missing"
IMPLEMENTATION_STATES: Tuple[str, ...] = (IMPLEMENTED, PARTIALLY_IMPLEMENTED, MISSING)
NOT_VALIDATED = "not_validated"
TECHNICALLY_TESTED = (
    "technically_tested"  # engineering tests exist and run in CI; says nothing about correctness for patients
)
ANALYTICALLY_VALIDATED = "analytically_validated"
CLINICALLY_VALIDATED = "clinically_validated"
VALIDATION_STATES: Tuple[str, ...] = (NOT_VALIDATED, TECHNICALLY_TESTED, ANALYTICALLY_VALIDATED, CLINICALLY_VALIDATED)

SCOPE_KINDS: Tuple[str, ...] = ("genome", "chromosome", "region", "gene", "locus", "transcript")
ASSEMBLIES: Tuple[str, ...] = ("GRCh37", "GRCh38")

_SHA256_HEX = frozenset("0123456789abcdef")


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _SHA256_HEX


def _nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and value.strip() != "" and value == value.strip()


# ════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# Section state
# ════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def derive_section_state(document: Mapping[str, Any]) -> Tuple[str, List[str]]:
    """The section state the document's own facts support, and the reasons. Never reads the document's ``section_state``.

    Reasons are machine codes. For ``unavailable`` they say what was missing; for the other states they say what was found.
    Malformed parts are read as missing facts (fail closed): a document that is not well-formed can never derive ``negative``.
    """
    if document.get("performed") is not True:
        return STATE_NOT_TESTED, ["not_performed"]

    missing: List[str] = []
    qc = _mapping(document.get("qc"))
    verdict = qc.get("verdict")
    if verdict == QC_FAIL:
        missing.append("qc_failed")
    elif verdict != QC_PASS:
        missing.append("qc_not_assessed")
    metrics = qc.get("metrics")
    if not isinstance(metrics, Sequence) or isinstance(metrics, (str, bytes)) or len(metrics) == 0:
        missing.append("qc_metrics_absent")
    else:
        for m in metrics:
            if not isinstance(m, Mapping):
                missing.append("qc_metric_malformed")
                continue
            if not _nonempty_str(m.get("threshold_source")) or m.get("threshold") is None:
                missing.append(f"qc_threshold_not_configured:{m.get('name')}")
            if m.get("verdict") == QC_FAIL:
                missing.append(f"qc_metric_failed:{m.get('name')}")
            elif m.get("verdict") != QC_PASS:
                missing.append(f"qc_metric_not_assessed:{m.get('name')}")

    completion = _mapping(document.get("completion"))
    if completion.get("status") != COMPLETION_COMPLETED:
        missing.append("completion_not_attested")
    if not document.get("inputs"):
        missing.append("no_inputs_recorded")
    if not document.get("analysed_scope"):
        missing.append("analysed_scope_not_stated")

    counts = _mapping(document.get("record_counts"))
    for outcome in UNANALYSED_OUTCOMES:
        n = counts.get(outcome, 0)
        if not isinstance(n, int) or isinstance(n, bool) or n != 0:
            missing.append(f"records_not_analysed:{outcome}")

    findings = document.get("findings")
    if not isinstance(findings, Sequence) or isinstance(findings, (str, bytes)):
        missing.append("findings_malformed")
        findings = []
    categories: List[Tuple[Any, Any]] = []
    for f in findings:
        if not isinstance(f, Mapping):
            missing.append("finding_malformed")
            continue
        interp = f.get("interpretation")
        category = interp.get("category") if isinstance(interp, Mapping) else None
        if category not in INTERPRETATION_CATEGORIES:
            missing.append(f"finding_without_interpretation:{f.get('finding_id')}")
        categories.append((f.get("call_status"), category))

    if missing:
        return STATE_UNAVAILABLE, missing

    if any(status == CALL_DETECTED and cat == CATEGORY_POSITIVE for status, cat in categories):
        return STATE_POSITIVE, ["detected_positive_finding"]
    not_benign = [c for c in categories if c[1] != CATEGORY_BENIGN]
    if not_benign:
        reasons = sorted({f"finding:{status}:{cat}" for status, cat in not_benign})
        return STATE_UNCERTAIN, reasons
    return STATE_NEGATIVE, ["no_reportable_findings_in_analysed_scope"]


def small_variant_section_state(
    findings_category: Optional[str], negative_result_outcome: Optional[str]
) -> Tuple[str, List[str]]:
    """Section state for the EXISTING small-variant pipeline, read from what it already produces.

    ``findings_category`` is ``geper/report/findings_classification.py``'s document category; ``negative_result_outcome`` is
    ``geper/report/negative_result.py``'s outcome, or None when no negative-result document was produced. Nothing is recomputed:
    the ACMG classes, the categories and the negative pathway are those modules' own. A negative is reported ONLY when the
    negative-result pathway itself established one (``no_variants_in_validated_scope`` / ``no_reportable_variants``); any
    unknown value fails closed to ``unavailable``.
    """
    if findings_category in ("qc_failed", "analysis_incomplete"):
        return STATE_UNAVAILABLE, [f"findings_category:{findings_category}"]
    if findings_category in ("pathogenic_or_likely_pathogenic", "mixed_pathogenic_and_vus"):
        return STATE_POSITIVE, [f"findings_category:{findings_category}"]
    if findings_category in ("vus_only", "insufficient_evidence"):
        return STATE_UNCERTAIN, [f"findings_category:{findings_category}"]
    if findings_category in ("no_reportable_findings", "no_findings"):
        if negative_result_outcome in ("no_variants_in_validated_scope", "no_reportable_variants"):
            return STATE_NEGATIVE, [
                f"findings_category:{findings_category}",
                f"negative_result:{negative_result_outcome}",
            ]
        return STATE_UNAVAILABLE, [
            f"findings_category:{findings_category}",
            f"negative_not_established:{negative_result_outcome}",
        ]
    return STATE_UNAVAILABLE, [f"unknown_findings_category:{findings_category}"]


# ════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# Building and validating documents
# ════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def not_tested_document(
    analysis_type: str, *, sample_id: str, run_id: str, reason: str, validation_status: Mapping[str, Any]
) -> Dict[str, Any]:
    """The document for a layer whose assay was not performed: says so, and carries nothing else."""
    return build_document(
        analysis_type=analysis_type,
        performed=False,
        not_tested_reason=reason,
        sample_id=sample_id,
        run_id=run_id,
        validation_status=validation_status,
    )


def build_document(
    *,
    analysis_type: str,
    performed: bool,
    sample_id: str,
    run_id: str,
    validation_status: Mapping[str, Any],
    analysis_id: Optional[str] = None,
    engine: Optional[Mapping[str, Any]] = None,
    assembly: Optional[str] = None,
    reference: Optional[Mapping[str, Any]] = None,
    inputs: Sequence[Mapping[str, Any]] = (),
    completion: Optional[Mapping[str, Any]] = None,
    qc: Optional[Mapping[str, Any]] = None,
    analysed_scope: Sequence[Mapping[str, Any]] = (),
    unanalysed_scope: Sequence[Mapping[str, Any]] = (),
    record_counts: Optional[Mapping[str, int]] = None,
    findings: Sequence[Mapping[str, Any]] = (),
    provenance: Sequence[Mapping[str, Any]] = (),
    limitations: Sequence[str] = (),
    not_tested_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Assemble a document, derive its section state, attach the digest, and validate it. Raises ValueError with every reason
    code when the result would not validate. Inputs are deep-copied; nothing passed in is mutated."""
    counts = {k: 0 for k in RECORD_OUTCOMES}
    if record_counts:
        counts.update(dict(record_counts))
    doc: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "analysis_type": analysis_type,
        "performed": performed,
        "not_tested_reason": not_tested_reason,
        "analysis_id": analysis_id if analysis_id is not None else f"{run_id}:{analysis_type}",
        "sample_id": sample_id,
        "run_id": run_id,
        "validation_status": copy.deepcopy(dict(validation_status)),
        "engine": copy.deepcopy(dict(engine)) if engine is not None else None,
        "assembly": assembly,
        "reference": copy.deepcopy(dict(reference)) if reference is not None else None,
        "inputs": copy.deepcopy([dict(i) for i in inputs]),
        "completion": copy.deepcopy(dict(completion))
        if completion is not None
        else {"status": COMPLETION_NOT_ATTESTED},
        "qc": copy.deepcopy(dict(qc)) if qc is not None else {"verdict": QC_NOT_ASSESSED, "metrics": []},
        "analysed_scope": copy.deepcopy([dict(s) for s in analysed_scope]),
        "unanalysed_scope": copy.deepcopy([dict(s) for s in unanalysed_scope]),
        "record_counts": counts,
        "findings": copy.deepcopy([dict(f) for f in findings]),
        "provenance": copy.deepcopy([dict(p) for p in provenance]),
        "limitations": list(limitations),
    }
    state, reasons = derive_section_state(doc)
    doc["section_state"] = state
    doc["section_state_reasons"] = reasons
    doc["digest_sha256"] = document_digest(doc)
    problems = validate_document(doc)
    if problems:
        raise ValueError("invalid genomic result document: " + ", ".join(problems))
    return doc


def document_digest(document: Mapping[str, Any]) -> str:
    """sha256 over the canonical JSON of the document without its ``digest_sha256`` (caller_manifest's convention).
    Detects accidental damage and naive edits; it is not a signature."""
    body = {k: v for k, v in document.items() if k != "digest_sha256"}
    return hashlib.sha256(_canonical(body)).hexdigest()


def _validate_provenance(entries: Any, where: str) -> List[str]:
    out: List[str] = []
    if not isinstance(entries, list):
        return [f"{where}:not_a_list"]
    for i, p in enumerate(entries):
        if not isinstance(p, Mapping) or not _nonempty_str(p.get("source")):
            out.append(f"{where}[{i}]:source_missing")
            continue
        if p.get("status") not in PROVENANCE_STATUSES:
            out.append(f"{where}[{i}]:status_invalid")
        if p.get("status") in ("unknown", "timestamp_only") and not _nonempty_str(p.get("notes")):
            out.append(f"{where}[{i}]:notes_required_for_status")  # DataSourceProvenance's own rule
        if p.get("content_hash") is not None and not _nonempty_str(p.get("hash_algorithm")):
            out.append(f"{where}[{i}]:hash_algorithm_missing")
    return out


def validate_document(document: Any) -> List[str]:
    """Every reason the document is not a valid ``geper-genomic-result/1`` document; empty when it is.

    Beyond shape, it enforces that ``section_state`` equals what the document's facts derive (a producer cannot declare a
    negative its facts do not support) and that ``digest_sha256``, when present, matches.
    """
    if not isinstance(document, Mapping):
        return ["document_not_a_mapping"]
    d = document
    out: List[str] = []
    if d.get("schema_version") != SCHEMA_VERSION:
        out.append("schema_version_unsupported")
    if d.get("analysis_type") not in ANALYSIS_TYPES:
        out.append("analysis_type_unknown")
    if not isinstance(d.get("performed"), bool):
        out.append("performed_not_boolean")
    for key in ("analysis_id", "sample_id", "run_id"):
        if not _nonempty_str(d.get(key)):
            out.append(f"{key}_missing")
    vs = d.get("validation_status")
    if (
        not isinstance(vs, Mapping)
        or vs.get("implementation_state") not in IMPLEMENTATION_STATES
        or vs.get("validation_state") not in VALIDATION_STATES
    ):
        out.append("validation_status_invalid")
    for key in ("inputs", "analysed_scope", "unanalysed_scope", "findings", "provenance", "limitations"):
        if not isinstance(d.get(key), list):
            out.append(f"{key}_not_a_list")

    if d.get("performed") is False:
        if not _nonempty_str(d.get("not_tested_reason")):
            out.append("not_tested_reason_missing")
        for key in ("inputs", "findings", "analysed_scope"):
            if d.get(key):
                out.append(f"not_tested_but_{key}_present")
    elif d.get("performed") is True:
        if d.get("not_tested_reason") is not None:
            out.append("not_tested_reason_on_performed_analysis")
        engine = d.get("engine")
        if not isinstance(engine, Mapping) or not all(_nonempty_str(engine.get(k)) for k in ("name", "version")):
            out.append("engine_identity_missing")
        if d.get("assembly") not in ASSEMBLIES:
            out.append("assembly_unsupported")
        ref = d.get("reference")
        if not isinstance(ref, Mapping) or not _nonempty_str(ref.get("name")) or not _nonempty_str(ref.get("version")):
            out.append("reference_genome_missing")
        else:
            if ref.get("assembly") is not None and ref.get("assembly") != d.get("assembly"):
                out.append("reference_assembly_contradicts_assembly")
            if ref.get("fasta_sha256") is not None and not _is_sha256(ref.get("fasta_sha256")):
                out.append("reference_fasta_sha256_invalid")

    for i, inp in enumerate(d.get("inputs") or []):
        if not isinstance(inp, Mapping) or not _nonempty_str(inp.get("role")) or not _nonempty_str(inp.get("name")):
            out.append(f"inputs[{i}]:role_or_name_missing")
            continue
        if not _is_sha256(inp.get("sha256")):
            out.append(f"inputs[{i}]:sha256_invalid")

    completion = d.get("completion")
    if not isinstance(completion, Mapping) or completion.get("status") not in COMPLETION_STATUSES:
        out.append("completion_status_invalid")
    elif completion.get("status") == COMPLETION_COMPLETED and not _nonempty_str(completion.get("attested_by")):
        out.append("completion_attestation_source_missing")

    qc = d.get("qc")
    if not isinstance(qc, Mapping) or qc.get("verdict") not in QC_VERDICTS or not isinstance(qc.get("metrics"), list):
        out.append("qc_malformed")
    else:
        for i, m in enumerate(qc["metrics"]):
            if not isinstance(m, Mapping) or not _nonempty_str(m.get("name")):
                out.append(f"qc.metrics[{i}]:name_missing")
                continue
            if m.get("verdict") not in QC_VERDICTS:
                out.append(f"qc.metrics[{i}]:verdict_invalid")
            if m.get("comparison") is not None and m.get("comparison") not in QC_COMPARISONS:
                out.append(f"qc.metrics[{i}]:comparison_invalid")
        if qc.get("verdict") == QC_PASS and any(
            isinstance(m, Mapping) and m.get("verdict") != QC_PASS for m in qc["metrics"]
        ):
            out.append("qc_pass_contradicted_by_metric")

    for key in ("analysed_scope", "unanalysed_scope"):
        for i, s in enumerate(d.get(key) or []):
            if not isinstance(s, Mapping) or s.get("kind") not in SCOPE_KINDS or not _nonempty_str(s.get("id")):
                out.append(f"{key}[{i}]:kind_or_id_invalid")
            elif key == "unanalysed_scope" and not _nonempty_str(s.get("reason")):
                out.append(f"{key}[{i}]:reason_missing")

    counts = d.get("record_counts")
    if not isinstance(counts, Mapping) or set(counts) != set(RECORD_OUTCOMES):
        out.append("record_counts_keys_invalid")
    elif any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in counts.values()):
        out.append("record_counts_values_invalid")

    seen_ids = set()
    for i, f in enumerate(d.get("findings") or []):
        if not isinstance(f, Mapping) or not _nonempty_str(f.get("finding_id")):
            out.append(f"findings[{i}]:finding_id_missing")
            continue
        if f["finding_id"] in seen_ids:
            out.append(f"findings[{i}]:finding_id_duplicate")
        seen_ids.add(f["finding_id"])
        if f.get("call_status") not in FINDING_CALL_STATUSES:
            out.append(f"findings[{i}]:call_status_invalid")
        interp = f.get("interpretation")
        if interp is not None:
            if not isinstance(interp, Mapping) or interp.get("category") not in INTERPRETATION_CATEGORIES:
                out.append(f"findings[{i}]:interpretation_category_invalid")
            elif not _nonempty_str(interp.get("scheme")):
                out.append(f"findings[{i}]:interpretation_scheme_missing")
        out.extend(_validate_provenance(f.get("evidence", []), f"findings[{i}].evidence"))

    out.extend(_validate_provenance(d.get("provenance"), "provenance"))
    if any(not _nonempty_str(x) for x in d.get("limitations") or []):
        out.append("limitations_entry_invalid")

    if not out:
        state, reasons = derive_section_state(d)
        if d.get("section_state") != state:
            out.append(f"section_state_contradicts_facts:declared={d.get('section_state')}:derived={state}")
        elif d.get("section_state_reasons") != reasons:
            out.append("section_state_reasons_contradict_facts")
        digest = d.get("digest_sha256")
        if digest is not None and digest != document_digest(d):
            out.append("digest_mismatch")
    return out
