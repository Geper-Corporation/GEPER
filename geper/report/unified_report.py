"""Unified genomic report (``geper-unified-report/1``): one doctor report and one patient report from the SAME verified
``geper-genomic-result/1`` documents.

Rules (each enforced by geper/tests/test_unified_report.py)
  * Every layer appears once, in a fixed order, in one of five states: positive, negative, uncertain, unavailable or
    not_tested. A layer with no document is ``not_tested``. Detail (findings, evidence, references) is shown only for
    positive / uncertain / negative; unavailable and not_tested are one line with the reason.
  * What each audience may see comes from ``shared.analysis_registry.presented_section_state``. The clinician report shows
    layers that are not clinically validated only under a RESEARCH USE ONLY banner. The patient report never shows them.
  * The patient report exists only for a report the clinician has RELEASED (review states as in the clinical service:
    draft, under_review, approved, released, returned). Before that it is withheld, so an unreviewed interpretation can
    never reach a patient as a result. Follow-up advice appears only as text the clinician approved.
  * Both reports carry the digests of the documents they were built from, and both are built in one call from one list:
    they cannot disagree about the underlying findings.
  * All documents must belong to one sample; an invalid document is shown as ``unavailable``, never silently dropped.

This module renders. It does not classify, does not change any document, and does not modify the existing small-variant
report (geper/report/clinical_report_builder.py and friends are untouched).
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

from report import bij_explainer as bij
from shared import analysis_registry as ar
from shared import genomic_result as gr

SCHEMA_VERSION = "geper-unified-report/1"
REVIEW_STATES = ("draft", "under_review", "approved", "released", "returned")

PATIENT_WITHHELD_NOTICE = "Your results are not available yet. They will be shared with you after your clinician has reviewed and released them."
PATIENT_GENERAL_NOTICE = (
    "Genetic testing looks only at certain parts of your DNA, with methods that have limits. A result that says nothing was "
    "found is not proof that there is no genetic condition. Please discuss these results with your clinician."
)


class UnifiedReportError(ValueError):
    """The inputs cannot produce a report (mixed samples, duplicate layers, unknown review state)."""


def _review(review: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    review = dict(review or {"status": "draft"})
    if review.get("status") not in REVIEW_STATES:
        raise UnifiedReportError(f"unknown review status {review.get('status')!r}")
    followup = review.get("approved_followup") or []
    if not isinstance(followup, list) or not all(isinstance(x, str) and x.strip() for x in followup):
        raise UnifiedReportError("approved_followup must be a list of non-empty strings")
    return review


def _index_documents(documents: Sequence[Mapping[str, Any]]) -> Dict[str, Mapping[str, Any]]:
    by_layer: Dict[str, Mapping[str, Any]] = {}
    samples = set()
    for doc in documents:
        layer = doc.get("analysis_type")
        if layer not in gr.ANALYSIS_TYPES:
            raise UnifiedReportError(f"unknown analysis_type {layer!r}")
        if layer in by_layer:
            raise UnifiedReportError(f"two documents for layer {layer}")
        by_layer[str(layer)] = doc
        samples.add(doc.get("sample_id"))
    if len(samples) > 1:
        raise UnifiedReportError("documents belong to more than one sample")
    return by_layer


def _sub(obj: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    """A nested mapping, or an empty one when the key is missing or not a mapping."""
    value = obj.get(key)
    return value if isinstance(value, Mapping) else {}


def _qc_rows(doc: Mapping[str, Any]) -> List[Dict[str, Any]]:
    qc = _sub(doc, "qc")
    rows = []
    for m in qc.get("metrics") or []:
        if isinstance(m, Mapping):
            rows.append(
                {k: m.get(k) for k in ("name", "value", "comparison", "threshold", "threshold_source", "verdict")}
            )
    return rows


def _sample_qc_gate(sample_qc: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if sample_qc is None:
        return {"verdict": "not_supplied", "reasons": [], "blocks": False}
    verdict = sample_qc.get("verdict")
    reasons = [str(r) for r in (sample_qc.get("blocking_reasons") or [])]
    if verdict not in ("pass", "fail", "not_assessed"):
        # An unreadable gate is treated as failed, never as passed.
        return {"verdict": "fail", "reasons": reasons + ["sample_qc_verdict_invalid"], "blocks": True}
    return {"verdict": verdict, "reasons": reasons, "blocks": verdict == "fail"}


def _blocked_by_sample_qc(
    clinician: Dict[str, Any], patient: Dict[str, Any], reasons: Sequence[str]
) -> "tuple[Dict[str, Any], Dict[str, Any]]":
    why = "; ".join(reasons) or "no reason recorded"
    clinician = dict(clinician)
    clinician.update(
        {
            "presented_state": gr.STATE_UNAVAILABLE,
            "blocked_by_sample_qc": True,
            "summary": [
                {
                    "text": "Sample-level QC failed (" + why + "). No result from this sample can be used until the "
                    "failure is investigated; the layer's own result is withheld.",
                    "sources": ["sample_qc"],
                }
            ],
            "findings": [],
            "references": [],
        }
    )
    patient = dict(patient)
    patient.update(
        {"presented_state": gr.STATE_UNAVAILABLE, "summary": [bij.patient_state_sentence(gr.STATE_UNAVAILABLE)]}
    )
    return clinician, patient


def build_unified_report(
    documents: Sequence[Mapping[str, Any]],
    *,
    sample_id: str,
    review: Optional[Mapping[str, Any]] = None,
    sample_qc: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Both audiences' reports from one list of documents. ``review`` is the clinical review record:
    ``{status, reviewer?, signed_at?, approved_followup?: [str]}``; default draft.

    ``sample_qc`` is the sample-level QC gate (``{verdict: pass | fail | not_assessed, blocking_reasons: [...]}``). A failed
    sample QC (identity, sex or contamination) means no result of this sample can be trusted: every performed layer is
    presented as unavailable to both audiences, whatever its own document says. ``not_assessed`` is shown to the clinician."""
    rev = _review(review)
    qc_gate = _sample_qc_gate(sample_qc)
    by_layer = _index_documents(documents)
    if by_layer and next(iter(by_layer.values())).get("sample_id") != sample_id:
        raise UnifiedReportError("documents do not belong to the requested sample")

    clinician_sections: List[Dict[str, Any]] = []
    patient_sections: List[Dict[str, Any]] = []
    sources: List[Dict[str, Any]] = []
    for layer in gr.ANALYSIS_TYPES:
        doc = by_layer.get(layer)
        if doc is None:
            doc = ar.not_tested_result(
                layer, sample_id=sample_id, run_id="none", reason="no result supplied for this layer"
            )
            supplied = False
        else:
            supplied = True
            sources.append(
                {
                    "analysis_type": layer,
                    "analysis_id": doc.get("analysis_id"),
                    "digest_sha256": doc.get("digest_sha256"),
                    "valid": gr.validate_document(doc) == [],
                }
            )
        clinician = bij.explain_for_clinician(doc)
        clinician.update(
            {
                "result_supplied": supplied,
                "validation_status": doc.get("validation_status"),
                "registry_status_now": ar.validation_status(layer),
                "qc": _qc_rows(doc) if supplied else [],
                "engine": doc.get("engine"),
                "reference": doc.get("reference"),
                "analysed_scope": doc.get("analysed_scope") or [],
            }
        )
        patient_section = bij.explain_for_patient(doc)
        if qc_gate["blocks"] and doc.get("performed"):
            clinician, patient_section = _blocked_by_sample_qc(clinician, patient_section, qc_gate["reasons"])
        clinician_sections.append(clinician)
        patient_sections.append(patient_section)

    released = rev["status"] == "released"
    patient: Dict[str, Any] = {"audience": ar.AUDIENCE_PATIENT, "released": released}
    if released:
        patient.update(
            {
                "general_notice": PATIENT_GENERAL_NOTICE,
                "sections": patient_sections,
                "clinician_followup": list(rev.get("approved_followup") or []),
            }
        )
    else:
        patient.update({"withheld_notice": PATIENT_WITHHELD_NOTICE, "sections": [], "clinician_followup": []})

    return {
        "schema_version": SCHEMA_VERSION,
        "sample_id": sample_id,
        "review": {k: rev.get(k) for k in ("status", "reviewer", "signed_at")},
        "sample_qc": {"verdict": qc_gate["verdict"], "blocking_reasons": qc_gate["reasons"]},
        "source_documents": sources,
        "clinician_report": {
            "audience": ar.AUDIENCE_CLINICIAN,
            "sign_off_required": rev["status"] != "released",
            "sections": clinician_sections,
        },
        "patient_report": patient,
    }


# ── Markdown rendering ──────────────────────────────────────────────────────────────────────────────────────────────────────

_STATE_LABEL = {
    gr.STATE_POSITIVE: "POSITIVE",
    gr.STATE_UNCERTAIN: "UNCERTAIN",
    gr.STATE_NEGATIVE: "NEGATIVE (within analysed scope)",
    gr.STATE_UNAVAILABLE: "UNAVAILABLE (no conclusion)",
    gr.STATE_NOT_TESTED: "NOT TESTED",
}
_PATIENT_STATE_LABEL = {
    gr.STATE_POSITIVE: "A relevant change was found",
    gr.STATE_UNCERTAIN: "Uncertain result",
    gr.STATE_NEGATIVE: "Nothing reportable found in what was examined",
    gr.STATE_UNAVAILABLE: "No result can be given",
    gr.STATE_NOT_TESTED: "Not tested",
}


def render_clinician_markdown(report: Mapping[str, Any]) -> str:
    rev = report["review"]
    lines = [
        "# Unified genomic report (clinician)",
        "",
        f"Sample: {report['sample_id']}  ",
        f"Review status: **{rev['status']}**"
        + (f" (signed by {rev['reviewer']} at {rev['signed_at']})" if rev.get("reviewer") else ""),
        "",
    ]
    if report["clinician_report"]["sign_off_required"]:
        lines += ["> DRAFT: not released. Requires review and sign-off by a qualified professional.", ""]
    qc = report.get("sample_qc") or {}
    if qc.get("verdict") == "fail":
        lines += [
            "> SAMPLE QC FAILED: "
            + ("; ".join(qc.get("blocking_reasons") or []) or "no reason recorded")
            + ". Every result of this sample is withheld.",
            "",
        ]
    elif qc.get("verdict") in ("not_assessed", "not_supplied"):
        lines += ["> Sample identity, sex and contamination checks were not assessed for this run.", ""]
    for s in report["clinician_report"]["sections"]:
        lines += [f"## {s['title']}: {_STATE_LABEL[s['presented_state']]}", ""]
        for b in s["summary"]:
            lines.append(f"- {b['text']}")
        vs = s.get("registry_status_now") or {}
        lines.append(f"- Implementation: {vs.get('implementation_state')}; validation: {vs.get('validation_state')}")
        if s.get("reference"):
            ref = s["reference"]
            lines.append(f"- Reference genome: {ref.get('name')} {ref.get('version')}")
        if s["findings"]:
            lines += ["", "### Findings"] + [f"- {b['text']}" for b in s["findings"]]
        if s["qc"]:
            lines += [
                "",
                "### Quality control",
                "",
                "| Metric | Value | Threshold | Source | Verdict |",
                "|---|---|---|---|---|",
            ]
            for q in s["qc"]:
                lines.append(
                    f"| {q['name']} | {q['value']} | {q.get('comparison') or ''} {q['threshold']} | {q['threshold_source']} | {q['verdict']} |"
                )
        if s["missing_evidence"]:
            lines += ["", "### Not analysed / missing evidence"] + [f"- {b['text']}" for b in s["missing_evidence"]]
        if s["limitations"]:
            lines += ["", "### Limitations"] + [f"- {b['text']}" for b in s["limitations"]]
        if s["references"]:
            lines += ["", "### References"] + [f"- {r['citation']}" for r in s["references"]]
        lines.append("")
    return "\n".join(lines)


def render_patient_markdown(report: Mapping[str, Any]) -> str:
    p = report["patient_report"]
    lines = ["# Your genetic test results", ""]
    if not p["released"]:
        return "\n".join(lines + [p["withheld_notice"], ""])
    lines += [p["general_notice"], ""]
    for s in p["sections"]:
        lines += [f"## {s['title']}", "", f"**{_PATIENT_STATE_LABEL[s['presented_state']]}**", ""]
        lines += [b["text"] for b in s["summary"]] + [""]
    if p["clinician_followup"]:
        lines += ["## What your clinician recommends", ""] + [f"- {t}" for t in p["clinician_followup"]] + [""]
    return "\n".join(lines)
