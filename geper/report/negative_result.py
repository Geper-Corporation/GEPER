"""Negative-result reporting: what a run that produced no reportable finding may and may not say.

A run with no findings is not one thing. Four situations look identical in a naive "0 variants" output, and only one of them is a
negative result:

* ``no_variants_in_validated_scope`` -- the VCF was read to its end, contains no variant records, the upstream variant caller is
  attested as having completed, and every run-level QC metric was measured and met its threshold.
* ``qc_failed`` -- at least one measured QC metric is below its threshold. With insufficient coverage/quality, absence of a
  variant is not informative, so no negative statement is made.
* ``analysis_incomplete`` -- the run cannot support a negative statement for another reason: QC not measured or errored, the
  upstream caller's completion not attested, the engine degraded, or records the parser could not analyse.
* ``no_reportable_variants`` -- variant records were analysed, none reached a class this report treats as reportable.

Malformed input (no ``#CHROM`` header, truncated gzip, bad records) never reaches this module: the VCF parser raises and the run
stays fail-closed.

Whatever the outcome, the report never states that the person has no genetic condition: a negative result is bounded by the
assay, the callable regions, the reference build, the variant classes the pipeline evaluates, and the evidence available at the
time. Classification of an outcome is deterministic and recorded with its reason codes; nothing is inferred when a fact is
missing -- a missing fact moves the outcome towards ``analysis_incomplete``, never towards a clean negative.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional

from report import findings_classification

REPORT_TYPE = "negative_result"
SCHEMA_VERSION = "geper-negative-result/1"

NO_VARIANTS_IN_VALIDATED_SCOPE = "no_variants_in_validated_scope"
NO_REPORTABLE_VARIANTS = "no_reportable_variants"
QC_FAILED = "qc_failed"
ANALYSIS_INCOMPLETE = "analysis_incomplete"

OUTCOMES = (NO_VARIANTS_IN_VALIDATED_SCOPE, NO_REPORTABLE_VARIANTS, QC_FAILED, ANALYSIS_INCOMPLETE)

# ACMG classes this report treats as reportable. A product/clinical-owner decision (documented in
# docs/NEGATIVE_RESULT_REPORTS.md); conservative default: everything that is not Benign / Likely Benign.
REPORTABLE_CLASSES = frozenset({"Pathogenic", "Likely Pathogenic", "Uncertain Significance"})
# QA-OBS-009: the ONLY classes that may be left out of a "no reportable variant" count. Counting by membership of REPORTABLE_CLASSES alone
# treated any string outside the vocabulary ("pathogenic", "VUS", "garbage") as NOT reportable, so a spelling drift upstream could have
# produced a negative report over a real finding. Unknown is now fail-safe: it is counted as reportable.
NON_REPORTABLE_CLASSES = frozenset({"Benign", "Likely Benign"})

QC_METRICS = ("mean_coverage_depth", "bases_at_20x", "q30_score")

HEADLINES = {
    NO_VARIANTS_IN_VALIDATED_SCOPE: "No variants were detected within the analysed scope",
    NO_REPORTABLE_VARIANTS: "Variants were analysed; none met the criteria for reporting",
    QC_FAILED: "Sequencing quality control did not pass -- no negative statement can be made",
    ANALYSIS_INCOMPLETE: "The analysis is incomplete -- no negative statement can be made",
}

# Said on every negative-result report, whatever the outcome.
NOT_A_CLEARANCE = (
    "This is not evidence that the person has no genetic condition. A negative finding is limited to the assay, the regions "
    "adequately covered, the reference build, the variant types this pipeline evaluates and the knowledge available at the "
    "time of analysis. Variants outside that scope (structural variants, repeat expansions, deep-intronic or regulatory "
    "variants, low-level mosaicism, regions with insufficient coverage) are not excluded. Clinical correlation and review by "
    "a qualified professional are required."
)

_OUTCOME_LIMITATIONS = {
    NO_VARIANTS_IN_VALIDATED_SCOPE: [
        "Absence of a variant call is only informative where coverage and quality supported a call; per-region callability was not assessed by this report.",
    ],
    NO_REPORTABLE_VARIANTS: [
        "The reporting threshold is a configurable policy; variants below it exist in the machine-readable results and were not reported.",
    ],
    QC_FAILED: [
        "A QC failure means the data may be too sparse or too low-quality to detect variants; the absence of calls is not interpretable.",
    ],
    ANALYSIS_INCOMPLETE: [
        "The reasons listed above prevent any statement about the presence or absence of variants.",
    ],
}


def _threshold(metric: str) -> Optional[float]:
    """The EXPLICITLY configured pass minimum for `metric`, or None. Never a placeholder default (see
    `QCReportConfig.explicit_threshold`)."""
    from config import CONFIG

    return CONFIG.qc_report.explicit_threshold(metric)


def _placeholder_default(metric: str) -> float:
    from config import CONFIG

    return {
        "mean_coverage_depth": CONFIG.qc_report.MEAN_COVERAGE_DEPTH_PASS_MIN,
        "bases_at_20x": CONFIG.qc_report.BASES_AT_20X_PASS_MIN,
        "q30_score": CONFIG.qc_report.Q30_SCORE_PASS_MIN,
    }[metric]


def evaluate_qc(qc_metrics: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Judge run-level QC. `qc_metrics` is the normalised ``{metric: {status, value, reason}}`` document (None = not supplied).

    A metric is judged only against an EXPLICITLY configured threshold (``GEPER_QC_*_PASS_MIN`` set). Per metric ``verdict``:
    ``pass`` (found, configured, >= threshold), ``fail`` (found, configured, below), ``not_assessed`` (anything else:
    absent, not_run, error, non-numeric, OR threshold not configured -- recorded in ``reason``/``threshold_configured``).

    ``overall``: ``"pass"`` (all three pass), ``"fail"`` (any metric found and below its configured threshold),
    ``"not_assessed"`` (otherwise). A failing metric outranks an unresolved one. ``threshold`` is None when not configured
    (``placeholder_default`` shows what the unapproved default would have been, for the reviewer only).
    """
    per_metric: Dict[str, Dict[str, Any]] = {}
    failed: List[str] = []
    unassessed: List[str] = []
    for key in QC_METRICS:
        entry = (qc_metrics or {}).get(key) if isinstance(qc_metrics, Mapping) else None
        threshold = _threshold(key)
        configured = threshold is not None
        base = {
            "threshold": threshold,
            "threshold_configured": configured,
            "placeholder_default": _placeholder_default(key),
        }
        if not isinstance(entry, Mapping):
            per_metric[key] = {"status": "not_supplied", "value": None, "verdict": "not_assessed", **base}
            unassessed.append(key)
            continue
        status = entry.get("status")
        value = entry.get("value")
        usable = (
            status == "found"
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value == value  # not NaN
            and value not in (float("inf"), float("-inf"))
        )
        if not usable:
            per_metric[key] = {
                "status": status if isinstance(status, str) else "invalid",
                "value": None,
                "verdict": "not_assessed",
                "reason": entry.get("reason"),
                **base,
            }
            unassessed.append(key)
            continue
        if not configured:
            per_metric[key] = {
                "status": "found",
                "value": float(value),
                "verdict": "not_assessed",
                "reason": "threshold_not_explicitly_configured",
                **base,
            }
            unassessed.append(key)
            continue
        verdict = "pass" if value >= threshold else "fail"
        per_metric[key] = {"status": "found", "value": float(value), "verdict": verdict, **base}
        if verdict == "fail":
            failed.append(key)
    overall = "fail" if failed else ("not_assessed" if unassessed else "pass")
    return {"overall": overall, "failed": failed, "not_assessed": unassessed, "metrics": per_metric}


def qc_gate(qc_metrics: Optional[Mapping[str, Any]], *, lims_status_passed: bool = True) -> Dict[str, Any]:
    """The conservative QC gate shared by the clinical preflight and the negative pathway.

    A submitted LIMS ``passed`` is never trusted on its own; it is checked against the available measurements:

    * ``blocked``   -- a found measurement violates an explicitly configured threshold. If LIMS says ``passed`` this is a
      CONTRADICTION: the measurement wins, because a number that says "too low" is evidence, and a status flag is not.
      Blocks BOTH pathways.
    * ``resolved``  -- all three metrics found, thresholds explicitly configured, all met, and LIMS passed. Only this permits
      a negative result.
    * ``unresolved``-- anything else (missing/not_run/error/unverified measurement, threshold not configured, or LIMS not
      passed). Blocks the negative pathway; the variant pathway proceeds with an explicit "QC unresolved" reviewer flag.
    """
    assessment = evaluate_qc(qc_metrics)
    if assessment["overall"] == "fail":
        state = "blocked"
        reasons = [f"qc_metric_below_threshold:{m}" for m in assessment["failed"]]
        if lims_status_passed:
            reasons.insert(0, "lims_passed_contradicted_by_measurement")
    elif assessment["overall"] == "pass" and lims_status_passed:
        state = "resolved"
        reasons = []
    else:
        state = "unresolved"
        reasons = []
        for m in assessment["not_assessed"]:
            info = assessment["metrics"][m]
            if not info["threshold_configured"]:
                reasons.append(f"qc_threshold_not_configured:{m}")
            else:
                reasons.append(f"qc_not_assessed:{m}")
        if not lims_status_passed:
            reasons.append("lims_qc_not_passed")
    return {"state": state, "reasons": reasons, "assessment": assessment}


def classify_outcome(
    *,
    vcf_record_count: int,
    qc: Mapping[str, Any],
    variant_caller_completed: Optional[bool],
    run_status: Optional[Mapping[str, Any]] = None,
    records_not_analysed: Optional[Mapping[str, Any]] = None,
    reportable_count: int = 0,
    calls_not_assessed: Optional[Mapping[str, Any]] = None,
    caller_attestation: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Deterministic outcome and its reason codes. Any unknown fact pushes towards ``analysis_incomplete``/``qc_failed``."""
    reasons: List[str] = []
    if qc.get("overall") == "fail":
        reasons.extend(f"qc_metric_below_threshold:{m}" for m in qc.get("failed", []))
    incomplete: List[str] = []
    if qc.get("overall") == "not_assessed":
        incomplete.extend(f"qc_not_assessed:{m}" for m in qc.get("not_assessed", []))
    if variant_caller_completed is not True:
        incomplete.append("variant_caller_completion_not_attested")
        # The manifest was supplied but did not validate: say exactly why (never a bare "not attested").
        if isinstance(caller_attestation, Mapping) and caller_attestation.get("valid") is False:
            incomplete.extend(f"caller_manifest_invalid:{r}" for r in (caller_attestation.get("reasons") or []))
    if isinstance(run_status, Mapping) and run_status.get("status") == "degraded":
        incomplete.extend(f"run_degraded:{r}" for r in (run_status.get("reasons") or ["unspecified"]))
    if isinstance(records_not_analysed, Mapping) and records_not_analysed:
        incomplete.append("vcf_records_not_analysed")
    # RULE: a call the sequencer could not make (no-call GT, FILTER not PASS) is "not assessed", never a negative.
    if isinstance(calls_not_assessed, Mapping) and calls_not_assessed.get("total"):
        incomplete.append("vcf_calls_not_assessed")
    if vcf_record_count < 0 or not isinstance(vcf_record_count, int):
        incomplete.append("record_count_invalid")

    if qc.get("overall") == "fail":
        outcome = QC_FAILED
        reasons.extend(incomplete)
    elif incomplete:
        outcome = ANALYSIS_INCOMPLETE
        reasons = incomplete
    elif vcf_record_count == 0:
        outcome = NO_VARIANTS_IN_VALIDATED_SCOPE
    elif reportable_count == 0:
        outcome = NO_REPORTABLE_VARIANTS
    else:
        raise ValueError("classify_outcome called for a run that has reportable variants; no negative report applies.")
    return {"outcome": outcome, "reasons": reasons}


def reportable_variant_count(variants: Iterable[Mapping[str, Any]]) -> int:
    """Variants not positively known to be Benign / Likely Benign. A variant with no usable class, or with a class outside the closed
    vocabulary, counts as reportable (fail-safe, QA-OBS-009): only an exact "Benign" or "Likely Benign" is left out."""
    count = 0
    for variant in variants:
        interp = variant.get("interpretation") if isinstance(variant, Mapping) else None
        acmg = interp.get("acmg_evaluation") if isinstance(interp, Mapping) else None
        cls = acmg.get("classification") if isinstance(acmg, Mapping) else None
        if not (isinstance(cls, str) and cls in NON_REPORTABLE_CLASSES):
            count += 1
    return count


def build_negative_result_document(
    *,
    input_vcf: str,
    assembly: Optional[str],
    assembly_note: Optional[str],
    vcf_samples: List[str],
    vcf_record_count: int,
    qc_metrics: Optional[Mapping[str, Any]],
    variant_caller_completed: Optional[bool],
    pipeline_version: Optional[str],
    analysis_scope: Optional[str] = None,
    run_status: Optional[Mapping[str, Any]] = None,
    records_not_analysed: Optional[Mapping[str, Any]] = None,
    variants: Optional[List[Mapping[str, Any]]] = None,
    calls_not_assessed: Optional[Mapping[str, Any]] = None,
    provenance: Optional[List[Any]] = None,
    run_fingerprint: Optional[Mapping[str, Any]] = None,
    caller_attestation: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """The JSON document for a run with no reportable finding. Never claims more than the facts passed in support."""
    variants = list(variants or [])
    qc = evaluate_qc(qc_metrics)
    verdict = classify_outcome(
        vcf_record_count=vcf_record_count,
        qc=qc,
        variant_caller_completed=variant_caller_completed,
        run_status=run_status,
        records_not_analysed=records_not_analysed,
        reportable_count=reportable_variant_count(variants),
        calls_not_assessed=calls_not_assessed,
        caller_attestation=caller_attestation,
    )
    outcome = verdict["outcome"]
    limitations = [NOT_A_CLEARANCE] + _OUTCOME_LIMITATIONS[outcome]
    return {
        "report_type": REPORT_TYPE,
        "schema_version": SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "input_vcf": input_vcf,
        "input_vcf_absolute_path": os.path.abspath(input_vcf) if isinstance(input_vcf, str) and input_vcf else None,
        "vcf_samples": list(vcf_samples or []),
        "assembly": assembly,
        "assembly_note": assembly_note,
        "variant_count": len(variants),
        "variants": variants,
        # The platform accepts an engine document only if `run_complete` is exactly true. For a negative document that is true
        # ONLY when the outcome is an established one; qc_failed / analysis_incomplete documents are written as an audit
        # trail but are never `run_complete`, so no consumer can mistake them for a finished, recordable result.
        "run_complete": outcome in (NO_VARIANTS_IN_VALIDATED_SCOPE, NO_REPORTABLE_VARIANTS),
        "findings_classification": findings_classification.classify_findings(
            variants, qc_assessment=qc, run_status=run_status, negative_outcome=outcome
        ),
        "qc_metrics": dict(qc_metrics) if isinstance(qc_metrics, Mapping) else None,
        "negative_result": {
            "outcome": outcome,
            "headline": HEADLINES[outcome],
            "reasons": verdict["reasons"],
            "clearance_statement": NOT_A_CLEARANCE,
            "limitations": limitations,
            "analysis": {
                "scope": analysis_scope
                or "Variant records present in the supplied VCF; regions without coverage are not distinguished from regions without variants.",
                "vcf_records_read": vcf_record_count,
                "variant_caller_completion_attested": variant_caller_completed is True,
                # What the attestation rests on: the validated manifest's identity (not the manifest itself), or None when no
                # manifest was supplied. A bare completion flag is no longer accepted anywhere (docs/CALLER_MANIFEST.md).
                "caller_attestation": dict(caller_attestation) if isinstance(caller_attestation, Mapping) else None,
                "reference_build": assembly or assembly_note or "not specified",
                "pipeline_version": pipeline_version,
            },
            "qc": qc,
        },
        "run_status": dict(run_status) if isinstance(run_status, Mapping) else None,
        "vcf_records_not_analysed": dict(records_not_analysed) if isinstance(records_not_analysed, Mapping) else None,
        "vcf_calls_not_assessed": dict(calls_not_assessed) if isinstance(calls_not_assessed, Mapping) else None,
        "provenance": list(provenance or []),
        "run_fingerprint": dict(run_fingerprint) if isinstance(run_fingerprint, Mapping) else None,
        "review_status": "draft",
        "reviewed_by": None,
        "reviewed_at": None,
    }


def render_markdown(document: Mapping[str, Any]) -> str:
    """Human-readable report for a negative-result document. Always carries the not-a-clearance statement."""
    if document.get("report_type") != REPORT_TYPE or not isinstance(document.get("negative_result"), Mapping):
        raise ValueError("not a negative-result document")
    neg = document["negative_result"]
    analysis = neg["analysis"]
    lines = [
        "# Genomic Analysis Report -- Negative Result",
        "",
        "> DRAFT -- requires qualified human review and sign-off. Not for clinical use until reviewed.",
        "",
        f"## {neg['headline']}",
        "",
        f"**Outcome code:** `{neg['outcome']}`",
        f"**Input VCF:** `{document.get('input_vcf')}`",
        f"**Samples:** {', '.join(document.get('vcf_samples') or []) or 'not stated'}",
        f"**Reference build:** {analysis['reference_build']}",
        f"**Pipeline version:** {analysis['pipeline_version'] or 'not recorded'}",
        f"**VCF records read:** {analysis['vcf_records_read']}",
        f"**Variant caller completion attested:** {'yes' if analysis['variant_caller_completion_attested'] else 'NO'}",
        f"**Analysis scope:** {analysis['scope']}",
        "",
    ]
    if neg["reasons"]:
        lines += ["### Reasons", ""] + [f"- `{r}`" for r in neg["reasons"]] + [""]
    lines += ["### Quality control", "", f"Overall: **{neg['qc']['overall']}**", ""]
    lines += ["| Metric | Status | Value | Threshold | Verdict |", "|---|---|---|---|---|"]
    for key, m in neg["qc"]["metrics"].items():
        value = "n/a" if m["value"] is None else m["value"]
        threshold = "not configured" if m["threshold"] is None else m["threshold"]
        lines.append(f"| {key} | {m['status']} | {value} | {threshold} | {m['verdict']} |")
    lines += ["", "### Limitations", ""] + [f"- {item}" for item in neg["limitations"]] + [""]
    from report.clinical_report_builder import not_assessed_markdown_lines

    lines += not_assessed_markdown_lines(dict(document))
    prov = document.get("provenance") or []
    lines += ["### Provenance", "", f"{len(prov)} data-source record(s) captured in the JSON document.", ""]
    # chr(10), not a newline literal: the PDF renderers import this module and the glyph-coverage test scans their literals
    return chr(10).join(lines)


def negative_result_lines(document: Mapping[str, Any]) -> List[tuple]:
    """Plain-text lines (``(kind, text)``, kind in ``heading|body|flag``) every renderer of a signed/draft report prints when the
    document carries a ``negative_result`` block: the headline, the outcome code, reasons, the not-a-clearance statement and the
    limitations. Empty list when the document has no such block. One source, so the PDFs and Markdown cannot drift apart."""
    neg = document.get("negative_result") if isinstance(document, Mapping) else None
    if not isinstance(neg, Mapping) or not neg.get("headline"):
        return []
    lines: List[tuple] = [("heading", str(neg["headline"])), ("body", f"Outcome code: {neg.get('outcome')}")]
    analysis = neg.get("analysis") if isinstance(neg.get("analysis"), Mapping) else {}
    if analysis:
        lines.append(
            (
                "body",
                f"VCF records read: {analysis.get('vcf_records_read')}; variant caller completion attested: "
                f"{'yes' if analysis.get('variant_caller_completion_attested') else 'NO'}; "
                f"reference build: {analysis.get('reference_build')}.",
            )
        )
        lines.append(("body", f"Analysis scope: {analysis.get('scope')}"))
    for reason in neg.get("reasons") or []:
        lines.append(("flag", f"Reason: {reason}"))
    lines.append(("flag", str(neg.get("clearance_statement") or NOT_A_CLEARANCE)))
    for item in neg.get("limitations") or []:
        lines.append(("body", f"Limitation: {item}"))
    return lines


def qc_unresolved_caveat_text(document: Mapping[str, Any]) -> Optional[str]:
    """Reviewer-visible flag for a VARIANT-pathway run whose QC is unresolved (the engine recorded ``qc_assessment`` on the
    document). None when QC was resolved (all three metrics measured against explicitly configured thresholds and met), or the
    document carries no assessment. Never blocks anything: it tells the reviewer the QC column is not an approved verdict."""
    assessment = document.get("qc_assessment") if isinstance(document, Mapping) else None
    if not isinstance(assessment, Mapping) or assessment.get("overall") == "pass":
        return None
    overall = assessment.get("overall")
    if overall == "fail":
        detail = "a measured QC metric is below its configured threshold: " + ", ".join(assessment.get("failed") or [])
    else:
        detail = "QC is UNRESOLVED -- not assessed: " + (
            ", ".join(assessment.get("not_assessed") or []) or "all metrics"
        )
    return (
        f"QC unresolved: {detail}. QC thresholds are only explicit when the laboratory/clinical owner has configured them "
        "(GEPER_QC_*_PASS_MIN); the PASS/WARNING column uses unapproved placeholder values. Confirm sequencing quality "
        "independently before sign-off."
    )
