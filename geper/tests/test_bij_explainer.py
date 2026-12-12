"""report/bij_explainer.py: explanations are built only from the document, never invent, diagnose or reclassify.

Synthetic documents only (no patient data).
"""

from __future__ import annotations

import copy
import re
from typing import Any, Dict, List

import pytest

from report import bij_explainer as bij
from shared import analysis_registry as ar
from shared import genomic_result as gr

SHA = "c" * 64


def _doc(layer: str, findings: List[Dict[str, Any]], **over: Any) -> Dict[str, Any]:
    kw: Dict[str, Any] = dict(
        analysis_type=layer,
        performed=True,
        sample_id="SYN-1",
        run_id="RUN-1",
        engine={"name": "synthetic", "version": "0"},
        assembly="GRCh38",
        reference={"name": "GRCh38", "version": "synthetic"},
        inputs=[{"role": "calls", "name": "x.vcf", "sha256": SHA}],
        completion={"status": gr.COMPLETION_COMPLETED, "attested_by": "caller_manifest"},
        qc={
            "verdict": gr.QC_PASS,
            "metrics": [
                {
                    "name": "depth",
                    "value": 40,
                    "threshold": 20,
                    "comparison": ">=",
                    "threshold_source": "lab",
                    "verdict": "pass",
                }
            ],
        },
        analysed_scope=[{"kind": "genome", "id": "GRCh38"}],
        unanalysed_scope=[{"kind": "region", "id": "chr1:1-100", "reason": "low coverage"}],
        findings=findings,
        provenance=[{"source": "ClinVar", "status": "version_known", "version": "2026-11"}],
        limitations=["Synthetic limitation text."],
    )
    kw.update(over)
    return ar.build_result(**kw)


def _finding(
    fid: str, category: str, classification: str, scheme: str = "ACMG/AMP 2015", **extra: Any
) -> Dict[str, Any]:
    interp = {"scheme": scheme, "classification": classification, "category": category}
    interp.update(extra)
    return {
        "finding_id": fid,
        "locus": {"chrom": "chr7", "start": 117559590, "end": 117559590},
        "call_status": gr.CALL_DETECTED,
        "interpretation": interp,
        "evidence": [{"source": "ClinVar", "status": "version_known", "pmid": "12345678"}],
    }


DOCS = {
    "sv_positive": _doc(gr.SMALL_VARIANT, [_finding("v1", "positive", "Pathogenic", criteria_met=["PVS1", "PM2"])]),
    "sv_vus": _doc(gr.SMALL_VARIANT, [_finding("v2", "uncertain", "Uncertain Significance", not_evaluated=["PS3"])]),
    "sv_negative": _doc(gr.SMALL_VARIANT, []),
    "mt_positive_unvalidated": _doc(
        gr.MITOCHONDRIAL, [_finding("m1", "positive", "Likely Pathogenic", scheme="McCormick 2020 mtDNA")]
    ),
    "qc_failed": _doc(
        gr.SMALL_VARIANT,
        [],
        qc={
            "verdict": "fail",
            "metrics": [
                {
                    "name": "depth",
                    "value": 5,
                    "threshold": 20,
                    "comparison": ">=",
                    "threshold_source": "lab",
                    "verdict": "fail",
                }
            ],
        },
    ),
    "not_tested": ar.not_tested_result(gr.RNA, sample_id="SYN-1", run_id="RUN-1", reason="not ordered"),
}


@pytest.mark.parametrize("name", sorted(DOCS))
@pytest.mark.parametrize("audience", ["clinician", "patient"])
def test_no_forbidden_language(name: str, audience: str) -> None:
    doc = DOCS[name]
    exp = bij.explain_for_clinician(doc) if audience == "clinician" else bij.explain_for_patient(doc)
    assert bij.forbidden_phrases_in(bij.text_of(exp), allow_from=doc.get("limitations") or []) == []


@pytest.mark.parametrize("name", sorted(DOCS))
def test_never_mentions_a_classification_the_document_does_not_have(name: str) -> None:
    doc = DOCS[name]
    text = bij.text_of(bij.explain_for_clinician(doc))
    mentioned = set(re.findall(r"classification '([^']+)'", text))
    present = {f["interpretation"]["classification"] for f in doc["findings"] if f.get("interpretation")}
    assert mentioned <= present


@pytest.mark.parametrize("name", sorted(DOCS))
def test_document_is_not_modified(name: str) -> None:
    doc = DOCS[name]
    before = copy.deepcopy(doc)
    bij.explain_for_clinician(doc)
    bij.explain_for_patient(doc)
    assert doc == before
    assert gr.validate_document(doc) == []


def test_patient_text_has_no_technical_identifiers() -> None:
    for doc in DOCS.values():
        text = bij.text_of(bij.explain_for_patient(doc))
        for f in doc["findings"]:
            assert f["finding_id"] not in text
            assert f["interpretation"]["classification"] not in text
        assert "chr" not in text.lower().replace("characteris", "")
        assert "ACMG" not in text and "PVS1" not in text


def test_clinician_positive_lists_criteria_and_guideline() -> None:
    exp = bij.explain_for_clinician(DOCS["sv_positive"])
    assert exp["presented_state"] == gr.STATE_POSITIVE
    assert "Criteria met: PVS1, PM2" in bij.text_of(exp)
    cites = [r["citation"] for r in exp["references"]]
    assert any("Richards" in c for c in cites)
    assert "PMID:12345678" in cites
    assert all(r["source"] for r in exp["references"])  # every reference is traceable to a document field


def test_uncertain_explains_insufficiency_and_missing_criteria() -> None:
    exp = bij.explain_for_clinician(DOCS["sv_vus"])
    text = bij.text_of(exp)
    assert "insufficient for a definitive classification" in text
    assert "Criterion PS3 was not evaluated" in text
    assert "Not analysed: chr1:1-100 (low coverage)." in text


def test_unvalidated_layer_is_research_only_for_clinician_and_unavailable_for_patient() -> None:
    doc = DOCS["mt_positive_unvalidated"]
    clin = bij.explain_for_clinician(doc)
    assert clin["research_use_only"] is True
    assert "RESEARCH USE ONLY" in bij.text_of(clin)
    assert any("McCormick" in r["citation"] for r in clin["references"])
    pat = bij.explain_for_patient(doc)
    assert pat["presented_state"] == gr.STATE_UNAVAILABLE
    assert "not a negative result" in bij.text_of(pat)


def test_qc_failure_is_never_explained_as_negative() -> None:
    for exp in (bij.explain_for_clinician(DOCS["qc_failed"]), bij.explain_for_patient(DOCS["qc_failed"])):
        assert exp["presented_state"] == gr.STATE_UNAVAILABLE
        assert "not a negative result" in bij.text_of(exp)
    assert "quality control did not pass" in bij.text_of(bij.explain_for_clinician(DOCS["qc_failed"]))


def test_negative_says_unanalysed_regions_are_not_covered() -> None:
    text = bij.text_of(bij.explain_for_clinician(DOCS["sv_negative"]))
    assert "NOT covered by this negative" in text
    assert "not rule out" in bij.text_of(bij.explain_for_patient(DOCS["sv_negative"]))


def test_not_tested() -> None:
    exp = bij.explain_for_clinician(DOCS["not_tested"])
    assert exp["presented_state"] == gr.STATE_NOT_TESTED and exp["findings"] == [] and exp["missing_evidence"] == []


def test_conflicts_are_explained_only_when_present() -> None:
    doc = _doc(gr.SMALL_VARIANT, [_finding("v3", "uncertain", "Uncertain Significance", conflicts=["PM2 vs BS1"])])
    assert "Conflicting evidence recorded: PM2 vs BS1." in bij.text_of(bij.explain_for_clinician(doc))
    assert "Conflicting" not in bij.text_of(bij.explain_for_clinician(DOCS["sv_vus"]))


def test_forbidden_phrase_detector_works() -> None:
    assert bij.forbidden_phrases_in("This confirms a diagnosis.") == ["diagnos", "confirms"]
    assert bij.forbidden_phrases_in("Quoted: needs treatment.", allow_from=["needs treatment."]) == []
