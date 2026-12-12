"""Call-set document + interpretation -> ``geper-genomic-result/1`` (analysis types copy_number_variant, structural_variant).

Inputs, all explicit:
  * the VCF bytes and the call-set document ``CallSet.to_document()`` produced from them. The document is RE-DERIVED from
    the bytes (``structural_vcf.verify_document``) and refused on any mismatch; the input checksum is sha256(VCF bytes);
  * a ``ReferenceBundle`` on the SAME assembly as the call set (refused otherwise: no liftover, never mixed);
  * the reference genome identity {name, version[, assembly, fasta_sha256]};
  * QC metrics. The call set has no QC metrics of its own, so the caller supplies them (caller-reported metrics with lab
    thresholds and the threshold source). With none, QC is ``not_assessed`` and the section is ``unavailable``;
  * the analysed scope of the assay (the caller's target: genome / chromosomes / regions). With none, the section is
    ``unavailable``;
  * who attested that the external caller completed. Without it, completion is ``not_attested`` (``unavailable``).

Every document is built through ``shared.analysis_registry.build_result``, so the registry's validation status is stamped
into it and the section state is derived by the shared fail-closed rule (unsupported / invalid records make the section
unavailable; this adapter does not work around that).
"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

from clinical.genome_analysis.structural_vcf import (
    CALLSET_PARSER_VERSION,
    RECORD_CLASS_CNV,
    RECORD_CLASS_SV,
    parse_structural_vcf,
    verify_document,
)
from shared.analysis_registry import build_result, not_tested_result

from .annotation import UNQUANTIFIED, alternative_intervals, annotate_record, cnv_breakpoints
from .reference_data import AssemblyMismatch, ReferenceBundle
from .riggs2020 import (
    CATEGORY_BENIGN,
    CATEGORY_UNCERTAIN,
    GAIN,
    LOSS,
    RULESET_STATUS,
    RULESET_VERSION,
    score_cnv,
    worst_case_category,
)

ENGINE_NAME = "geper-cnv-sv-engine"
ENGINE_VERSION = "0.1.0"

ANALYSIS_CNV = "copy_number_variant"
ANALYSIS_SV = "structural_variant"
_ANALYSIS_FOR_CLASS = {RECORD_CLASS_CNV: ANALYSIS_CNV, RECORD_CLASS_SV: ANALYSIS_SV}

SV_NOT_INTERPRETED_SCHEME = "not interpreted: no validated SV standard implemented"
CNV_NO_DIRECTION_SCHEME = "not interpreted: direction of the copy-number change not stated by the source"

FIXED_LIMITATIONS = (
    "Not validated: no analytical or clinical validation study exists for this engine. Engineering tests show the code "
    "behaves as written, not that its results are correct for patients.",
    f"CNV scoring ruleset {RULESET_VERSION} is {RULESET_STATUS}: point values were transcribed from Riggs et al. 2020 "
    "and checked against the paper's text by an engineer; no clinical scientist has reviewed it.",
    "Riggs et al. 2020 sections 4 and 5 (case reports, literature, population frequency, de novo status, segregation, "
    "family history) are never evaluated; loss 2E / gain 2I PVS1 strength and gain 2J/2K are not evaluated.",
    "Calls come from an external caller; this engine detects nothing. A region without a call is not normal.",
    "Only copy-number losses and gains (CNV-class records, and SV-class DEL/DUP) are classified. Inversions, insertions, "
    "breakends and translocations are annotated for gene overlap only and left unclassified.",
    "Breakpoint imprecision is propagated by re-scoring at the confidence-interval limits; complex rearrangements are not "
    "resolved; no phasing; karyotype is never inferred; a breakend pair is never called a translocation unless the "
    "source called TRA.",
    "Symbolic records are read with the VCF anchor-base convention: the affected interval is POS+1..END.",
)


class CallSetMismatch(ValueError):
    """The call-set document does not re-derive from the supplied VCF bytes."""


# ── QC ───────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def evaluate_qc(metrics: Optional[Sequence[Mapping[str, Any]]]) -> Dict[str, Any]:
    """Caller-supplied QC metrics {name, value, threshold, comparison '>=' | '<=', threshold_source} -> shared qc block.

    A metric with no value, no threshold, no threshold source or an unknown comparison is ``not_assessed`` (never pass).
    Overall: no metrics -> not_assessed; any fail -> fail; any not_assessed -> not_assessed; else pass.
    """
    out: List[Dict[str, Any]] = []
    for m in metrics or ():
        value, threshold = _number(m.get("value")), _number(m.get("threshold"))
        comparison = m.get("comparison")
        source = m.get("threshold_source")
        if (
            value is None
            or threshold is None
            or comparison not in (">=", "<=")
            or not isinstance(source, str)
            or not source.strip()
        ):
            verdict = "not_assessed"
        elif comparison == ">=":
            verdict = "pass" if value >= threshold else "fail"
        else:
            verdict = "pass" if value <= threshold else "fail"
        out.append(
            {
                "name": str(m.get("name")),
                "value": m.get("value"),
                "threshold": m.get("threshold"),
                "comparison": comparison if comparison in (">=", "<=") else None,
                "threshold_source": source if isinstance(source, str) and source.strip() else None,
                "verdict": verdict,
            }
        )
    verdicts = {m["verdict"] for m in out}
    if not out:
        overall = "not_assessed"
    elif "fail" in verdicts:
        overall = "fail"
    elif "not_assessed" in verdicts:
        overall = "not_assessed"
    else:
        overall = "pass"
    return {"verdict": overall, "metrics": out}


# ── interpretation of one record ─────────────────────────────────────────────────────────────────────────────────────


def _direction(record: Mapping[str, Any]) -> Optional[str]:
    if record.get("kind") == "cnv":
        return {"deletion": LOSS, "duplication": GAIN}.get(str(record.get("cnv_type")))
    return {"DEL": LOSS, "DUP": GAIN}.get(str(record.get("sv_type")))


def interpret_record(record: Mapping[str, Any], ref: ReferenceBundle) -> Dict[str, Any]:
    """Interpretation block for one record: Riggs 2020 scoring for losses and gains, ``unclassified`` otherwise."""
    direction = _direction(record)
    if direction is None:
        scheme = CNV_NO_DIRECTION_SCHEME if record.get("kind") == "cnv" else SV_NOT_INTERPRETED_SCHEME
        return {"scheme": scheme, "classification": "not_classified", "category": "unclassified", "ruleset": None}
    start_bp, end_bp = cnv_breakpoints(record)
    chrom = str(start_bp["chrom"])
    intervals = alternative_intervals(start_bp, end_bp)
    scored = {name: score_cnv(direction, chrom, s, e, ref) for name, (s, e) in intervals.items()}
    primary = scored["called"]
    order = [primary] + [v for k, v in scored.items() if k != "called"]
    category = worst_case_category(order)
    detail = primary.to_dict()
    notes = list(detail["notes"])
    if category != primary.category:
        notes.append("benign classification not robust to breakpoint uncertainty; reported as uncertain")
    if len(scored) > 1 and len({v.classification for v in scored.values()}) > 1:
        notes.append("classification_sensitive_to_breakpoint_uncertainty")
    unquantified = UNQUANTIFIED in (start_bp.get("precision"), end_bp.get("precision"))
    if unquantified and category == CATEGORY_BENIGN:
        category = CATEGORY_UNCERTAIN
        notes.append("breakpoint imprecise without a stated interval: a benign class cannot be confirmed; uncertain")
    detail.update(
        category=category,
        notes=notes,
        breakpoint_sensitivity={
            name: {
                "interval": {"chrom": chrom, "start": v.interval[1], "end": v.interval[2]},
                "total_points": v.total / 100,
                "classification": v.classification,
            }
            for name, v in scored.items()
        },
    )
    return detail


# ── documents ────────────────────────────────────────────────────────────────────────────────────────────────────────


def _locus(record: Mapping[str, Any], assembly: str) -> Dict[str, Any]:
    if record.get("kind") == "cnv":
        return {"assembly": assembly, "chrom": record["chrom"], "start": record["start"], "end": record["end"]}
    bps = record.get("breakpoints") or []
    return {
        "assembly": assembly,
        "chrom": bps[0].get("chrom") if bps else None,
        "start": bps[0].get("pos") if bps else None,
        "end": bps[1].get("pos") if len(bps) > 1 and bps[1].get("chrom") == bps[0].get("chrom") else None,
        "breakpoints": [{"chrom": b.get("chrom"), "chrom_raw": b.get("chrom_raw"), "pos": b.get("pos")} for b in bps],
    }


def _missing_data_limitations(ref: ReferenceBundle) -> List[str]:
    out = []
    if ref.genes is None:
        out.append("Gene annotation not supplied: Riggs sections 1 and 3 and gene annotation not evaluated.")
    if ref.dosage is None:
        out.append("ClinGen dosage-sensitivity data not supplied: HI/TS criteria (section 2) not evaluated.")
    if ref.benign_regions is None:
        out.append("Established benign CNV regions not supplied: loss 2F/2G and gain 2C-2G not evaluated.")
    if ref.exon_structures is None:
        out.append("Exon structures not supplied: partial overlaps of HI genes (loss 2C-2E) not evaluated.")
    if ref.hi_predictor_counts is None:
        out.append("Haploinsufficiency predictor scores not supplied: loss 2H not evaluated.")
    return out


def analyse_call_set(
    *,
    vcf_bytes: bytes,
    callset_document: Mapping[str, Any],
    reference: ReferenceBundle,
    sample_id: str,
    run_id: str,
    vcf_name: str,
    reference_genome: Mapping[str, Any],
    qc_metrics: Optional[Sequence[Mapping[str, Any]]] = None,
    analysed_scope: Optional[Sequence[Mapping[str, Any]]] = None,
    completion_attested_by: Optional[str] = None,
) -> Dict[str, Any]:
    """Interpret a verified call set and return its ``geper-genomic-result/1`` document."""
    assembly = callset_document.get("assembly")
    record_class = callset_document.get("record_class")
    if record_class not in _ANALYSIS_FOR_CLASS:
        raise ValueError(f"record_class {record_class!r} is not 'cnv' or 'sv'")
    if assembly != reference.assembly:
        raise AssemblyMismatch(
            f"call set is on {assembly}, reference data on {reference.assembly}; builds are never mixed"
        )
    ref_asm = reference_genome.get("assembly")
    if ref_asm is not None and ref_asm != assembly:
        raise AssemblyMismatch(f"reference genome {ref_asm} does not match call-set assembly {assembly}")
    if not verify_document(vcf_bytes, dict(callset_document)):
        raise CallSetMismatch("the call-set document does not re-derive from the supplied VCF bytes")

    analysis_type = _ANALYSIS_FOR_CLASS[str(record_class)]
    lines = vcf_bytes.decode("utf-8").splitlines()
    provenance = [p.to_dict() for p in reference.provenance]
    findings: List[Dict[str, Any]] = []
    unanalysed: List[Dict[str, Any]] = []
    for entry in callset_document["records"]:
        line_no = int(entry["line_no"])
        raw = lines[line_no - 1] if 0 < line_no <= len(lines) else None
        record = entry.get("record")
        if record is None:
            unanalysed.append(
                {"kind": "locus", "id": f"vcf_line:{line_no}", "reason": f"{entry['status']}: {entry.get('reason')}"}
            )
            continue
        findings.append(
            {
                "finding_id": f"{analysis_type}:line{line_no}",
                "locus": _locus(record, str(assembly)),
                "call_status": entry["status"],
                "source_id": entry.get("source_id"),
                "call": dict(record),
                "annotation": annotate_record(record, reference),
                "interpretation": interpret_record(record, reference),
                "evidence": provenance,
                "raw_record": raw,
            }
        )
    counts = {k: int(v) for k, v in callset_document["counts"].items() if k != "records"}
    completion = (
        {"status": "completed", "attested_by": completion_attested_by}
        if completion_attested_by
        else {"status": "not_attested", "attested_by": None}
    )
    limitations = list(FIXED_LIMITATIONS) + _missing_data_limitations(reference)
    header = callset_document.get("header_check") or {}
    if header.get("status") != "verified":
        limitations.append(
            f"VCF header assembly check: {header.get('status')} (the declared assembly was not verified)"
        )
    return build_result(
        analysis_type=analysis_type,
        performed=True,
        sample_id=sample_id,
        run_id=run_id,
        engine={"name": ENGINE_NAME, "version": ENGINE_VERSION, "ruleset_version": RULESET_VERSION},
        assembly=assembly,
        reference=dict(reference_genome),
        inputs=[
            {
                "role": f"{record_class}_call_set_vcf",
                "name": vcf_name,
                "sha256": hashlib.sha256(vcf_bytes).hexdigest(),
                "size_bytes": len(vcf_bytes),
                "parser_ruleset": CALLSET_PARSER_VERSION,
                "caller_in_header": callset_document.get("caller_in_header"),
            }
        ],
        completion=completion,
        qc=evaluate_qc(qc_metrics),
        analysed_scope=list(analysed_scope or ()),
        unanalysed_scope=unanalysed,
        record_counts=counts,
        findings=findings,
        provenance=provenance,
        limitations=limitations,
    )


def analyse_vcf(
    *,
    vcf_bytes: bytes,
    assembly: str,
    record_class: str,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Parse with structural_vcf (CallSetRejected propagates), then ``analyse_call_set``."""
    callset = parse_structural_vcf(vcf_bytes.decode("utf-8"), assembly=assembly, record_class=record_class)
    return analyse_call_set(vcf_bytes=vcf_bytes, callset_document=callset.to_document(), **kwargs)


def not_tested(analysis_type: str, *, sample_id: str, run_id: str, reason: str) -> Dict[str, Any]:
    """The document for a sample on which no CNV / SV assay was performed."""
    if analysis_type not in (ANALYSIS_CNV, ANALYSIS_SV):
        raise ValueError(f"not a CNV/SV analysis type: {analysis_type!r}")
    return not_tested_result(analysis_type, sample_id=sample_id, run_id=run_id, reason=reason)
