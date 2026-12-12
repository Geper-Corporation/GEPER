"""report/unified_report.py: one doctor report and one patient report from the same verified documents.

Synthetic documents only (no patient data).
"""

from __future__ import annotations

import copy
from typing import Any, Dict

import pytest

from report import bij_explainer as bij
from report import unified_report as ur
from shared import analysis_registry as ar
from shared import genomic_result as gr
from tests.test_bij_explainer import DOCS, _doc, _finding

RELEASED = {"status": "released", "reviewer": "Dr Reviewer", "signed_at": "2026-12-08T10:00:00Z"}


def _layers(report: Dict[str, Any], audience: str) -> Dict[str, str]:
    sections = (
        report["clinician_report"]["sections"] if audience == "clinician" else report["patient_report"]["sections"]
    )
    return {s["analysis_type"]: s["presented_state"] for s in sections}


def test_every_layer_once_in_fixed_order_missing_is_not_tested() -> None:
    rep = ur.build_unified_report([DOCS["sv_positive"]], sample_id="SYN-1", review=RELEASED)
    assert [s["analysis_type"] for s in rep["clinician_report"]["sections"]] == list(gr.ANALYSIS_TYPES)
    states = _layers(rep, "clinician")
    assert states[gr.SMALL_VARIANT] == gr.STATE_POSITIVE
    assert all(states[t] == gr.STATE_NOT_TESTED for t in gr.ANALYSIS_TYPES if t != gr.SMALL_VARIANT)


def test_patient_report_withheld_until_released() -> None:
    for status in ("draft", "under_review", "approved", "returned"):
        rep = ur.build_unified_report([DOCS["sv_positive"]], sample_id="SYN-1", review={"status": status})
        p = rep["patient_report"]
        assert p["released"] is False and p["sections"] == [] and p["clinician_followup"] == []
        assert "not available yet" in ur.render_patient_markdown(rep)
        assert rep["clinician_report"]["sign_off_required"] is True
        assert "DRAFT" in ur.render_clinician_markdown(rep)


def test_released_patient_report_uses_the_same_documents() -> None:
    docs = [DOCS["sv_positive"], DOCS["mt_positive_unvalidated"]]
    rep = ur.build_unified_report(docs, sample_id="SYN-1", review=RELEASED)
    assert _layers(rep, "patient")[gr.SMALL_VARIANT] == gr.STATE_POSITIVE
    # unvalidated layer: research-only for the clinician, never a result for the patient
    assert _layers(rep, "patient")[gr.MITOCHONDRIAL] == gr.STATE_UNAVAILABLE
    mt = next(s for s in rep["clinician_report"]["sections"] if s["analysis_type"] == gr.MITOCHONDRIAL)
    assert mt["presented_state"] == gr.STATE_POSITIVE and mt["research_use_only"] is True
    assert [d["digest_sha256"] for d in rep["source_documents"]] == [d["digest_sha256"] for d in docs]
    assert all(d["valid"] for d in rep["source_documents"])


def test_followup_only_from_the_clinician() -> None:
    review = dict(RELEASED, approved_followup=["Referral to clinical genetics as discussed."])
    rep = ur.build_unified_report([DOCS["sv_vus"]], sample_id="SYN-1", review=review)
    assert rep["patient_report"]["clinician_followup"] == ["Referral to clinical genetics as discussed."]
    assert "What your clinician recommends" in ur.render_patient_markdown(rep)
    rep2 = ur.build_unified_report([DOCS["sv_vus"]], sample_id="SYN-1", review=RELEASED)
    assert "What your clinician recommends" not in ur.render_patient_markdown(rep2)


def test_invalid_document_is_unavailable_not_dropped() -> None:
    broken = copy.deepcopy(DOCS["sv_positive"])
    broken["limitations"] = ["edited after the digest"]
    rep = ur.build_unified_report([broken], sample_id="SYN-1", review=RELEASED)
    assert _layers(rep, "clinician")[gr.SMALL_VARIANT] == gr.STATE_UNAVAILABLE
    assert _layers(rep, "patient")[gr.SMALL_VARIANT] == gr.STATE_UNAVAILABLE
    assert rep["source_documents"][0]["valid"] is False


@pytest.mark.parametrize(
    "docs, review, match",
    [
        ([DOCS["sv_positive"], DOCS["sv_vus"]], RELEASED, "two documents"),
        ([DOCS["sv_positive"]], {"status": "published"}, "unknown review status"),
        ([DOCS["sv_positive"]], {"status": "released", "approved_followup": [""]}, "approved_followup"),
    ],
)
def test_refusals(docs: Any, review: Any, match: str) -> None:
    with pytest.raises(ur.UnifiedReportError, match=match):
        ur.build_unified_report(docs, sample_id="SYN-1", review=review)


def test_mixed_samples_refused() -> None:
    other = _doc(gr.MITOCHONDRIAL, [], sample_id="SYN-2")
    with pytest.raises(ur.UnifiedReportError, match="more than one sample"):
        ur.build_unified_report([DOCS["sv_positive"], other], sample_id="SYN-1", review=RELEASED)
    with pytest.raises(ur.UnifiedReportError, match="requested sample"):
        ur.build_unified_report([other], sample_id="SYN-1", review=RELEASED)


def test_doctor_report_content() -> None:
    rep = ur.build_unified_report([DOCS["sv_positive"]], sample_id="SYN-1", review=RELEASED)
    md = ur.render_clinician_markdown(rep)
    for expected in (
        "Small variants (SNV/indel): POSITIVE",
        "Criteria met: PVS1, PM2",
        "| depth | 40 | >= 20 | lab | pass |",
        "Not analysed: chr1:1-100 (low coverage).",
        "Richards S, et al.",
        "Reference genome: GRCh38 synthetic",
        "signed by Dr Reviewer",
        "Repeat expansions: NOT TESTED",
    ):
        assert expected in md, expected


def test_patient_markdown_is_plain_and_safe() -> None:
    docs = [DOCS["sv_vus"], DOCS["mt_positive_unvalidated"]]
    rep = ur.build_unified_report(docs, sample_id="SYN-1", review=RELEASED)
    md = ur.render_patient_markdown(rep)
    assert bij.forbidden_phrases_in(md) == []
    for word in ("ACMG", "PVS1", "research", "Pathogenic", "chr7", "v2", "m1"):
        assert word not in md, word
    assert "Uncertain result" in md and "not a positive result and not a negative result" in md


def test_both_reports_built_from_identical_inputs_are_identical() -> None:
    a = ur.build_unified_report([DOCS["sv_positive"]], sample_id="SYN-1", review=RELEASED)
    b = ur.build_unified_report([DOCS["sv_positive"]], sample_id="SYN-1", review=RELEASED)
    assert a == b


def test_stale_stamp_cannot_widen_what_is_shown() -> None:
    """A document stamped clinically_validated by a producer is still gated by the registry as it is NOW."""
    doc = _doc(gr.MITOCHONDRIAL, [_finding("m9", "positive", "Pathogenic", scheme="McCormick 2020")])
    doc["validation_status"] = dict(doc["validation_status"], validation_state=ar.CLINICALLY_VALIDATED)
    doc["digest_sha256"] = gr.document_digest(doc)
    rep = ur.build_unified_report([doc], sample_id="SYN-1", review=RELEASED)
    assert _layers(rep, "patient")[gr.MITOCHONDRIAL] == gr.STATE_UNAVAILABLE
