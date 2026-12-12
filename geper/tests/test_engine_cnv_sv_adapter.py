"""Adapter to geper-genomic-result/1: QC, completion, scope, integrity, not-tested, and fail-closed section states."""

from __future__ import annotations

import copy

import pytest

from clinical.genome_analysis.structural_vcf import CallSetRejected, parse_structural_vcf
from engines.cnv_sv import adapter
from shared.analysis_registry import validation_status
from shared.genomic_result import validate_document
from tests.test_engine_cnv_sv_support import GRCH38, REFERENCE_GENOME, SCOPE, full_bundle, passing_qc, read

HEADER = "\n".join(ln for ln in read("golden_cnv_synthetic.vcf").splitlines() if ln.startswith("#"))
P_LINE = "1\t998999\tp_del\tN\t<DEL>\t60\tPASS\tSVTYPE=DEL;END=1101000;CN=1\tGT:CN\t0/1:1"


def _doc(vcf: str, **kw):
    args = dict(
        vcf_bytes=vcf.encode(),
        assembly=GRCH38,
        record_class="cnv",
        reference=full_bundle(),
        sample_id="SYN-SAMPLE",
        run_id="SYN-RUN",
        vcf_name="synthetic.vcf",
        reference_genome=REFERENCE_GENOME,
        qc_metrics=passing_qc(),
        analysed_scope=SCOPE,
        completion_attested_by="test",
    )
    args.update(kw)
    doc = adapter.analyse_vcf(**args)
    assert validate_document(doc) == []
    return doc


# ── QC ───────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_qc_pass_and_comparisons() -> None:
    qc = adapter.evaluate_qc(passing_qc())
    assert qc["verdict"] == "pass" and [m["verdict"] for m in qc["metrics"]] == ["pass", "pass"]


def test_qc_metric_boundary_is_inclusive() -> None:
    m = dict(passing_qc()[0], value=40.0)
    assert adapter.evaluate_qc([m])["verdict"] == "pass"
    assert adapter.evaluate_qc([dict(m, value=39.99)])["verdict"] == "fail"


@pytest.mark.parametrize(
    "change",
    [
        {"threshold": None},
        {"threshold_source": ""},
        {"threshold_source": None},
        {"comparison": ">"},
        {"value": None},
        {"value": True},
        {"value": float("nan")},
    ],
)
def test_qc_metric_without_configured_threshold_is_not_assessed(change: dict) -> None:
    m = dict(passing_qc()[0], **change)
    assert adapter.evaluate_qc([m])["verdict"] == "not_assessed"


def test_no_qc_metrics_is_not_assessed_and_section_unavailable() -> None:
    assert adapter.evaluate_qc(None) == {"verdict": "not_assessed", "metrics": []}
    doc = _doc(HEADER + "\n" + P_LINE + "\n", qc_metrics=None)
    assert doc["section_state"] == "unavailable"
    assert "qc_not_assessed" in doc["section_state_reasons"]


def test_qc_failure_makes_section_unavailable_even_with_pathogenic_finding() -> None:
    failing = [dict(passing_qc()[0], value=12.0)]
    doc = _doc(HEADER + "\n" + P_LINE + "\n", qc_metrics=failing)
    assert doc["findings"][0]["interpretation"]["classification"] == "Pathogenic"
    assert doc["section_state"] == "unavailable"
    assert "qc_failed" in doc["section_state_reasons"]
    assert "qc_metric_failed:caller_reported_mapq_mean" in doc["section_state_reasons"]


def test_one_failing_metric_among_passing_fails() -> None:
    qc = passing_qc()
    qc[1]["value"] = 0.9
    assert adapter.evaluate_qc(qc)["verdict"] == "fail"


# ── states ───────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_positive_section_with_everything_established() -> None:
    doc = _doc(HEADER + "\n" + P_LINE + "\n")
    assert doc["section_state"] == "positive"
    assert doc["engine"] == {"name": "geper-cnv-sv-engine", "version": "0.1.0", "ruleset_version": "riggs2020_cnv/1"}
    assert doc["validation_status"] == validation_status("copy_number_variant")
    assert doc["completion"] == {"status": "completed", "attested_by": "test"}


def test_non_pass_pathogenic_call_is_uncertain_not_positive() -> None:
    doc = _doc(HEADER + "\n" + P_LINE.replace("PASS", "LowQual") + "\n")
    assert doc["findings"][0]["call_status"] == "uncertain"
    assert doc["findings"][0]["interpretation"]["category"] == "positive"
    assert doc["section_state"] == "uncertain"


def test_unsupported_record_makes_section_unavailable() -> None:
    bad = "1\t5000\tsv_in_cnv_set\tN\t<INV>\t60\tPASS\tSVTYPE=INV;END=6000\tGT\t0/1"
    doc = _doc(HEADER + "\n" + P_LINE + "\n" + bad + "\n")
    assert doc["record_counts"]["unsupported"] == 1
    assert doc["unanalysed_scope"][0]["kind"] == "locus" and doc["unanalysed_scope"][0]["reason"].startswith(
        "unsupported"
    )
    assert doc["section_state"] == "unavailable"


def test_missing_reference_data_is_recorded_as_limitation() -> None:
    doc = _doc(HEADER + "\n" + P_LINE + "\n", reference=full_bundle(dosage=None, exon_structures=None))
    joined = " ".join(doc["limitations"])
    assert "ClinGen dosage-sensitivity data not supplied" in joined and "Exon structures not supplied" in joined
    assert doc["findings"][0]["interpretation"]["classification"] != "Pathogenic"  # 2A could not be evaluated
    assert doc["section_state"] != "negative"


def test_provenance_carries_reference_hashes() -> None:
    doc = _doc(HEADER + "\n")
    assert {p["source"] for p in doc["provenance"]} >= {"ClinGen dosage sensitivity", "synthetic genes"}
    assert all(len(p["content_hash"]) == 64 and p["hash_algorithm"] == "sha256" for p in doc["provenance"])


# ── integrity and refusals ───────────────────────────────────────────────────────────────────────────────────────────


def test_tampered_call_set_document_is_refused() -> None:
    vcf = (HEADER + "\n" + P_LINE + "\n").encode()
    document = parse_structural_vcf(vcf.decode(), assembly=GRCH38, record_class="cnv").to_document()
    tampered = copy.deepcopy(document)
    tampered["records"][0]["record"]["cnv_type"] = "duplication"
    with pytest.raises(adapter.CallSetMismatch):
        adapter.analyse_call_set(
            vcf_bytes=vcf,
            callset_document=tampered,
            reference=full_bundle(),
            sample_id="S",
            run_id="R",
            vcf_name="x.vcf",
            reference_genome=REFERENCE_GENOME,
        )


def test_document_from_other_bytes_is_refused() -> None:
    vcf = (HEADER + "\n" + P_LINE + "\n").encode()
    document = parse_structural_vcf(vcf.decode(), assembly=GRCH38, record_class="cnv").to_document()
    with pytest.raises(adapter.CallSetMismatch):
        adapter.analyse_call_set(
            vcf_bytes=vcf + b"1\t5000\tx\tN\t<DEL>\t60\tPASS\tSVTYPE=DEL;END=6000\tGT\t0/1\n",
            callset_document=document,
            reference=full_bundle(),
            sample_id="S",
            run_id="R",
            vcf_name="x.vcf",
            reference_genome=REFERENCE_GENOME,
        )


def test_header_contradicting_assembly_rejected_by_parser() -> None:
    with pytest.raises(CallSetRejected):
        _doc(HEADER.replace("248956422", "249250621") + "\n" + P_LINE + "\n")


def test_not_tested_document() -> None:
    doc = adapter.not_tested("structural_variant", sample_id="S", run_id="R", reason="no SV assay ordered")
    assert doc["section_state"] == "not_tested" and validate_document(doc) == []
    with pytest.raises(ValueError):
        adapter.not_tested("rna", sample_id="S", run_id="R", reason="x")


def test_missing_reference_genome_identity_fails_validation() -> None:
    with pytest.raises(ValueError, match="reference_genome_missing"):
        _doc(HEADER + "\n", reference_genome={"name": "GRCh38"})
