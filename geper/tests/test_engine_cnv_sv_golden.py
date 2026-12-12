"""Golden datasets for the CNV/SV engine, and the end-to-end path parse -> interpret -> shared document -> validate.

* golden_cnv_synthetic.vcf + .expected.json: 29 SYNTHETIC CNVs, one per designed scenario (positive and negative cases for
  every computable criterion), with the expected Riggs class derived by hand.
* sv_synthetic.vcf: SYNTHETIC SVs of every type (DEL, DUP, INV, INS, BND pair, TRA) for annotation behaviour.
* clinical/tests/golden/structural_vcf_v1/: the EXISTING parser goldens (mixed valid / unsupported / invalid records).
"""

from __future__ import annotations

import json

import pytest

from clinical.genome_analysis.structural_vcf import parse_structural_vcf
from engines.cnv_sv import adapter
from shared.genomic_result import validate_document
from tests.test_engine_cnv_sv_support import (
    CLINICAL_GOLDEN,
    GRCH38,
    REFERENCE_GENOME,
    SCOPE,
    full_bundle,
    passing_qc,
    read,
)

EXPECTED = json.loads(read("golden_cnv_synthetic.expected.json"))["cases"]


def _doc(vcf: bytes, record_class: str, ref=None, **kw):
    args = dict(
        vcf_bytes=vcf,
        assembly=GRCH38,
        record_class=record_class,
        reference=ref if ref is not None else full_bundle(),
        sample_id="SYN-SAMPLE",
        run_id="SYN-RUN",
        vcf_name="synthetic.vcf",
        reference_genome=REFERENCE_GENOME,
        qc_metrics=passing_qc(),
        analysed_scope=SCOPE,
        completion_attested_by="synthetic caller manifest (test)",
    )
    args.update(kw)
    return adapter.analyse_vcf(**args)


@pytest.fixture(scope="module")
def golden_doc():
    return _doc(read("golden_cnv_synthetic.vcf").encode(), "cnv")


def test_golden_document_validates(golden_doc) -> None:
    assert validate_document(golden_doc) == []
    assert golden_doc["analysis_type"] == "copy_number_variant"
    assert golden_doc["validation_status"]["registry_schema"] == "geper-analysis-registry/1"
    assert golden_doc["record_counts"] == {"detected": 28, "uncertain": 1, "unsupported": 0, "invalid": 0}


@pytest.mark.parametrize("case_id", sorted(EXPECTED))
def test_golden_classification(golden_doc, case_id: str) -> None:
    finding = next(f for f in golden_doc["findings"] if f["source_id"] == case_id)
    exp = EXPECTED[case_id]
    interp = finding["interpretation"]
    assert interp["classification"] == exp["classification"]
    assert interp["category"] == exp["category"]
    assert interp.get("total_points") == exp["total_points"]
    assert [c["code"] for c in interp.get("criteria", []) if c["status"] == "met"] == exp["met"]


def test_golden_has_positive_and_negative_cases() -> None:
    cats = [c["category"] for c in EXPECTED.values()]
    assert cats.count("positive") >= 8 and cats.count("benign") >= 4 and cats.count("uncertain") >= 10


def test_golden_section_state_positive_with_findings(golden_doc) -> None:
    assert golden_doc["section_state"] == "positive"
    assert (
        golden_doc["inputs"][0]["sha256"]
        == __import__("hashlib").sha256(read("golden_cnv_synthetic.vcf").encode()).hexdigest()
    )
    assert all(f["raw_record"] and f["raw_record"].split("\t")[2] == f["source_id"] for f in golden_doc["findings"])


def test_benign_only_call_set_is_negative_only_with_everything_established() -> None:
    lines = read("golden_cnv_synthetic.vcf").splitlines()
    benign_ids = {k for k, v in EXPECTED.items() if v["category"] == "benign"}
    vcf = (
        "\n".join(
            [ln for ln in lines if ln.startswith("#")]
            + [ln for ln in lines if ln.split("\t")[2:3] and ln.split("\t")[2] in benign_ids]
        )
        + "\n"
    )
    doc = _doc(vcf.encode(), "cnv")
    assert doc["section_state"] == "negative" and validate_document(doc) == []
    # the same calls without the benign-region data: never negative
    doc2 = _doc(vcf.encode(), "cnv", ref=full_bundle(benign_regions=None))
    assert doc2["section_state"] == "uncertain"
    # without dosage data: the benign classes are not robust -> uncertain, never negative
    doc3 = _doc(vcf.encode(), "cnv", ref=full_bundle(dosage=None))
    assert doc3["section_state"] == "uncertain"
    assert all(f["interpretation"]["category"] == "uncertain" for f in doc3["findings"])


def test_empty_call_set_negative_only_when_all_facts_established() -> None:
    header = "\n".join(ln for ln in read("golden_cnv_synthetic.vcf").splitlines() if ln.startswith("#")) + "\n"
    assert _doc(header.encode(), "cnv")["section_state"] == "negative"
    assert _doc(header.encode(), "cnv", qc_metrics=None)["section_state"] == "unavailable"
    assert _doc(header.encode(), "cnv", analysed_scope=None)["section_state"] == "unavailable"
    assert _doc(header.encode(), "cnv", completion_attested_by=None)["section_state"] == "unavailable"


# ── SV ───────────────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def sv_doc():
    return _doc(read("sv_synthetic.vcf").encode(), "sv")


def _f(doc, sid):
    return next(f for f in doc["findings"] if f["source_id"] == sid)


def test_sv_document_validates_and_is_positive(sv_doc) -> None:
    assert validate_document(sv_doc) == []
    assert sv_doc["analysis_type"] == "structural_variant"
    assert sv_doc["section_state"] == "positive"  # the DEL over an established HI gene is classified


def test_sv_del_dup_classified_others_unclassified(sv_doc) -> None:
    assert _f(sv_doc, "sv_del_hi_complete")["interpretation"]["classification"] == "Pathogenic"
    for sid in ("sv_inv_cuts_two_genes", "sv_ins_in_gene", "bnd_x", "bnd_y", "tra_called"):
        interp = _f(sv_doc, sid)["interpretation"]
        assert interp["category"] == "unclassified"
        assert interp["scheme"] == "not interpreted: no validated SV standard implemented"


def test_breakend_pair_never_labelled_translocation(sv_doc) -> None:
    for sid in ("bnd_x", "bnd_y"):
        label = _f(sv_doc, sid)["annotation"]["event_label"]
        assert "not labelled a translocation" in label and not label.startswith("translocation")
    assert _f(sv_doc, "tra_called")["annotation"]["event_label"] == "translocation (as called by the source)"


def test_sv_gene_annotation(sv_doc) -> None:
    inv = _f(sv_doc, "sv_inv_cuts_two_genes")["annotation"]
    assert inv["genes_with_breakpoint_inside"] == ["HIGENE1", "HIGENE2"]
    assert "HIGENE3" not in inv["genes_overlapped"]
    assert _f(sv_doc, "sv_ins_in_gene")["annotation"]["genes_with_breakpoint_inside"] == ["HIGENE3"]
    bx = _f(sv_doc, "bnd_x")["annotation"]
    assert [bp["genes"] for bp in bx["breakpoints"]] == [["TSGENE1"], ["SYNPC01"]]
    assert bx["is_interchromosomal"] is True
    tra = _f(sv_doc, "tra_called")["annotation"]
    assert [bp["genes"] for bp in tra["breakpoints"]] == [["HIGENE3"], ["SYNPC02"]]


def test_imprecise_breakpoints_reported_and_propagated(sv_doc) -> None:
    ci = _f(sv_doc, "sv_del_ci_sensitive")
    assert ci["annotation"]["any_breakpoint_imprecise"] is True
    sens = ci["interpretation"]["breakpoint_sensitivity"]
    assert sens["called"]["classification"] == "Likely pathogenic"
    assert sens["outer"]["classification"] == "Pathogenic"
    assert "classification_sensitive_to_breakpoint_uncertainty" in ci["interpretation"]["notes"]
    unq = _f(sv_doc, "sv_dup_benign_unquantified")
    assert unq["annotation"]["any_breakpoint_unquantified"] is True
    assert unq["interpretation"]["classification"] == "Benign"
    assert unq["interpretation"]["category"] == "uncertain"  # a benign class needs a quantified breakpoint
    assert _f(sv_doc, "sv_del_hi_complete")["annotation"]["any_breakpoint_imprecise"] is False


# ── the existing parser goldens, end to end ──────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("name,record_class", [("cnv_all_kinds", "cnv"), ("sv_all_kinds", "sv")])
def test_existing_structural_goldens_end_to_end(name: str, record_class: str) -> None:
    vcf = (CLINICAL_GOLDEN / f"{name}.vcf").read_bytes()
    expected = json.loads((CLINICAL_GOLDEN / f"{name}.expected.json").read_text(encoding="utf-8"))
    callset = parse_structural_vcf(vcf.decode(), assembly=GRCH38, record_class=record_class)
    assert callset.to_document() == expected  # the engine reads exactly the golden call-set document
    doc = adapter.analyse_call_set(
        vcf_bytes=vcf,
        callset_document=expected,
        reference=full_bundle(),
        sample_id="SYN-SAMPLE",
        run_id="SYN-RUN",
        vcf_name=f"{name}.vcf",
        reference_genome=REFERENCE_GENOME,
        qc_metrics=passing_qc(),
        analysed_scope=SCOPE,
        completion_attested_by="test",
    )
    assert validate_document(doc) == []
    counts = expected["counts"]
    assert doc["record_counts"] == {k: counts[k] for k in ("detected", "uncertain", "unsupported", "invalid")}
    assert len(doc["findings"]) == counts["detected"] + counts["uncertain"]
    assert len(doc["unanalysed_scope"]) == counts["unsupported"] + counts["invalid"]
    # the shared fail-closed rule: unsupported / invalid records make the section unavailable
    assert doc["section_state"] == "unavailable"
    assert "records_not_analysed:invalid" in doc["section_state_reasons"]
    if record_class == "cnv":
        neither = next(f for f in doc["findings"] if f["source_id"] == "cnv_neither")
        assert neither["interpretation"]["category"] == "unclassified"
    else:
        for f in doc["findings"]:
            assert not f["annotation"]["event_label"].startswith("translocation")
