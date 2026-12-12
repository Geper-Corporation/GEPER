"""geper/engines/small_variant: adapter unit, refusal and golden tests on SYNTHETIC fixtures (no patient data).

Every document the adapter produces is checked with ``shared.genomic_result.validate_document(doc) == []``.
Regenerate the golden file with ``GEPER_UPDATE_ENGINE_GOLDEN=1`` (and review the diff): the test never skips.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from engines.small_variant import adapter as sva
from shared import analysis_registry as ar
from shared import caller_manifest as cm
from shared import genomic_result as gr

FIXTURES = Path(__file__).parent / "fixtures" / "engine_small_variant"
GOLDEN = FIXTURES / "golden_adapter_no_manifest.json"


@pytest.fixture(autouse=True)
def _no_manifest_signing(monkeypatch):
    monkeypatch.delenv(cm.ENV_HMAC_KEY, raising=False)
    monkeypatch.delenv(cm.ENV_REQUIRE_SIGNATURE, raising=False)


def _lf_copy(name: str, tmp_path: Path) -> Path:
    """Fixture bytes with LF line endings (a Windows checkout may convert them), so checksums are platform-independent."""
    data = (FIXTURES / name).read_bytes().replace(b"\r\n", b"\n")
    out = tmp_path / name
    out.write_bytes(data)
    return out


@pytest.fixture
def files(tmp_path):
    vcf = _lf_copy("synthetic_calls.vcf", tmp_path)
    results = json.loads(_lf_copy("synthetic_geper_results.json", tmp_path).read_text())
    results["run_fingerprint"]["vcf_sha256"] = cm.sha256_file(str(vcf))
    results_path = tmp_path / "geper_results.json"
    results_path.write_text(json.dumps(results, indent=2, sort_keys=True) + "\n")
    return {"vcf": vcf, "results": results_path, "qc": _lf_copy("synthetic_qc_metrics.json", tmp_path), "tmp": tmp_path}


def _manifest(tmp_path: Path, vcf: Path, *, sample="SYNTH_S1", run_id="SYNTH_RUN_1", assembly="GRCh38", exit_code=0):
    ref = tmp_path / "synthetic_reference.fa"
    ref.write_text(">17\nACGT\n")
    aln = tmp_path / "synthetic.bam"
    aln.write_bytes(b"SYNTHETIC-NOT-A-BAM")
    m = cm.build_manifest(
        run_id=run_id,
        sample_id=sample,
        caller_name="freebayes",
        caller_version="1.3.6-synthetic",
        caller_binary_path=None,
        reference_fasta=str(ref),
        alignment_path=str(aln),
        alignment_header_sha256="0" * 64,
        command=["freebayes", "-f", "ref.fa"],
        started_at="2026-12-08T00:00:00Z",
        finished_at="2026-12-08T00:01:00Z",
        exit_code=exit_code,
        vcf_path=str(vcf),
        assembly=assembly,
    )
    path = tmp_path / "caller_manifest.json"
    path.write_text(json.dumps(m))
    return path


def _ok(doc):
    assert gr.validate_document(doc) == []
    assert doc["analysis_type"] == gr.SMALL_VARIANT
    assert doc["validation_status"] == ar.validation_status(gr.SMALL_VARIANT)
    return doc


def _agreement(doc):
    return next(m for m in doc["qc"]["metrics"] if m["name"] == sva.AGREEMENT_METRIC)


def _results(files):
    return json.loads(files["results"].read_text())


# ── category mapping: copied, never reinterpreted ───────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "cls,category",
    [
        ("Pathogenic", "positive"),
        ("Likely Pathogenic", "positive"),
        ("Uncertain Significance", "uncertain"),
        ("Benign", "benign"),
        ("Likely Benign", "benign"),
        (None, "unclassified"),
        ("", "unclassified"),
        ("pathogenic", "unclassified"),  # an unknown spelling is never guessed
        ("Conflicting", "unclassified"),
    ],
)
def test_category_for_class(cls, category):
    assert sva.category_for_class(cls) == category


# ── the positive path ───────────────────────────────────────────────────────────────────────────────────────────────────


def test_attested_run_with_plp_is_positive_and_agrees_with_the_existing_pathway(files):
    manifest = _manifest(files["tmp"], files["vcf"])
    doc = _ok(
        sva.adapt_files(
            str(files["results"]),
            caller_manifest_path=str(manifest),
            qc_metrics_path=str(files["qc"]),
            vcf_path=str(files["vcf"]),
        )
    )
    assert doc["section_state"] == gr.STATE_POSITIVE
    assert doc["completion"]["status"] == "completed"
    assert "validated against the VCF" in doc["completion"]["attested_by"]
    assert _agreement(doc)["verdict"] == "pass"
    assert doc["sample_id"] == "SYNTH_S1" and doc["run_id"] == "SYNTH_RUN_1"
    assert doc["reference"]["fasta_sha256"] == json.loads(manifest.read_text())["reference"]["fasta_sha256"]
    cats = {f["finding_id"]: f["interpretation"]["category"] for f in doc["findings"]}
    assert cats == {"7:117559590:G>A": "positive", "13:32338100:C>T": "uncertain", "17:43094298:A>C": "benign"}
    assert doc["record_counts"] == {"detected": 3, "uncertain": 0, "unsupported": 0, "invalid": 0}
    roles = [i["role"] for i in doc["inputs"]]
    assert roles == ["variant_calls_vcf", "interpretation_results", "caller_manifest", "qc_metrics"]
    vcf_input = doc["inputs"][0]
    assert vcf_input["sha256"] == cm.sha256_file(str(files["vcf"]))
    assert vcf_input["sha256_agreeing_sources"] == ["caller_manifest", "computed_from_vcf", "run_fingerprint"]


def test_criteria_and_sources_are_carried_as_evidence(files):
    doc = _ok(sva.adapt_files(str(files["results"])))
    plp = next(f for f in doc["findings"] if f["finding_id"] == "7:117559590:G>A")
    interp = plp["interpretation"]
    assert interp["criteria_met"] == ["PVS1", "PM2"]
    assert interp["criteria_not_met"] == ["BA1"]
    assert {c["code"] for c in interp["criteria_not_evaluated"]} == {"PS2", "PM3"}
    assert interp["net_points"] == 10
    by_source = {e["source"]: e for e in plp["evidence"]}
    assert by_source["gnomAD"]["status"] == "version_known" and by_source["gnomAD"]["version"] == "gnomad_r4"
    assert by_source["gnomAD"]["criteria_met"] == ["PM2"] and by_source["gnomAD"]["criteria_not_met"] == ["BA1"]
    # a cited source with no provenance record is UNKNOWN, with a note, never invented
    assert by_source["transcript_cds"]["status"] == "unknown" and by_source["transcript_cds"]["notes"]


def test_run_provenance_is_mapped_to_the_shared_subset(files):
    doc = _ok(sva.adapt_files(str(files["results"])))
    prov = {p["source"]: p for p in doc["provenance"]}
    assert prov["gnomAD"]["status"] == "version_known"
    assert prov["ClinVar"]["status"] == "timestamp_only" and prov["ClinVar"]["notes"] == "SYNTHETIC: served from cache"


def test_an_unknown_provenance_status_becomes_unknown_with_a_note(files):
    results = _results(files)
    results["provenance"].append({"source": "Mystery", "status": "sort_of_known"})
    doc = _ok(sva.adapt_results(results))
    mystery = next(p for p in doc["provenance"] if p["source"] == "Mystery")
    assert mystery["status"] == "unknown" and "sort_of_known" in mystery["notes"]


# ── fail-closed: the shared derivation and the existing pathway must agree ───────────────────────────────────────────────


def test_without_caller_attestation_the_existing_positive_is_not_shown(files):
    doc = _ok(sva.adapt_files(str(files["results"]), vcf_path=str(files["vcf"])))
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert "completion_not_attested" in doc["section_state_reasons"]
    agreement = _agreement(doc)
    assert agreement["existing_pathway"]["section_state"] == "positive"
    assert agreement["shared_derivation"]["section_state"] == "unavailable"
    assert any("Fail-closed" in x for x in doc["limitations"])


def test_disagreement_where_shared_derivation_is_more_permissive_is_forced_unavailable(files):
    """All-benign run, everything established, but no negative-result pathway ran: the shared rules alone would derive
    NEGATIVE, the existing pathway says the negative was never established. The adapter must fail closed."""
    manifest = _manifest(files["tmp"], files["vcf"])
    results = _results(files)
    for v in results["variants"]:
        v["interpretation"]["acmg_evaluation"]["classification"] = "Likely Benign"
    results["findings_classification"]["category"] = "no_reportable_findings"
    results["findings_classification"]["counts"] = {
        "pathogenic_or_likely_pathogenic": 0,
        "uncertain_significance": 0,
        "benign_or_likely_benign": 3,
        "unclassified": 0,
    }
    doc = _ok(sva.adapt_results(results, caller_manifest=json.loads(manifest.read_text()), vcf_path=str(files["vcf"])))
    agreement = _agreement(doc)
    assert agreement["shared_derivation"]["section_state"] == gr.STATE_NEGATIVE
    assert agreement["existing_pathway"]["section_state"] == gr.STATE_UNAVAILABLE
    assert agreement["verdict"] == "fail"
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert "qc_metric_failed:existing_pathway_agreement" in doc["section_state_reasons"]
    assert "section_state_differs:shared_derivation=negative:existing_pathway=unavailable" in agreement["disagreements"]


def test_the_same_run_with_an_established_negative_outcome_is_negative(files):
    manifest = _manifest(files["tmp"], files["vcf"])
    results = _results(files)
    for v in results["variants"]:
        v["interpretation"]["acmg_evaluation"]["classification"] = "Benign"
    results["findings_classification"]["category"] = "no_reportable_findings"
    results["findings_classification"]["counts"] = {
        "pathogenic_or_likely_pathogenic": 0,
        "uncertain_significance": 0,
        "benign_or_likely_benign": 3,
        "unclassified": 0,
    }
    results["negative_result"] = {"outcome": "no_reportable_variants", "limitations": ["SYNTHETIC limitation"]}
    doc = _ok(sva.adapt_results(results, caller_manifest=json.loads(manifest.read_text()), vcf_path=str(files["vcf"])))
    assert doc["section_state"] == gr.STATE_NEGATIVE
    assert "SYNTHETIC limitation" in doc["limitations"]


def test_recorded_counts_that_differ_from_the_findings_fail_closed(files):
    manifest = _manifest(files["tmp"], files["vcf"])
    results = _results(files)
    results["findings_classification"]["counts"]["unclassified"] = 1
    doc = _ok(sva.adapt_results(results, caller_manifest=json.loads(manifest.read_text()), vcf_path=str(files["vcf"])))
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert "findings_classification_counts_differ:unclassified" in _agreement(doc)["disagreements"]


def test_a_non_pass_plp_call_is_uncertain_and_the_existing_positive_is_not_shown(files):
    manifest = _manifest(files["tmp"], files["vcf"])
    results = _results(files)
    results["variants"][0]["variant"]["filter"] = "LowQual"
    doc = _ok(sva.adapt_results(results, caller_manifest=json.loads(manifest.read_text()), vcf_path=str(files["vcf"])))
    plp = doc["findings"][0]
    assert plp["call_status"] == "uncertain" and plp["interpretation"]["category"] == "positive"
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert doc["record_counts"]["uncertain"] == 1


def test_missing_findings_classification_fails_closed(files):
    manifest = _manifest(files["tmp"], files["vcf"])
    results = _results(files)
    del results["findings_classification"]
    doc = _ok(sva.adapt_results(results, caller_manifest=json.loads(manifest.read_text()), vcf_path=str(files["vcf"])))
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert _agreement(doc)["existing_pathway"]["reasons"] == ["unknown_findings_category:None"]


def test_conflicting_negative_outcomes_fail_closed(files):
    results = _results(files)
    results["negative_result"] = {"outcome": "no_reportable_variants"}
    separate = {"report_type": "negative_result", "assembly": "GRCh38", "negative_result": {"outcome": "qc_failed"}}
    doc = _ok(sva.adapt_results(results, negative_result=separate))
    assert any(d.startswith("negative_outcome_conflict:") for d in _agreement(doc)["disagreements"])
    assert doc["section_state"] == gr.STATE_UNAVAILABLE


# ── QC ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_qc_failure_recorded_by_the_run_makes_the_section_unavailable(files):
    manifest = _manifest(files["tmp"], files["vcf"])
    results = _results(files)
    m = results["qc_assessment"]["metrics"]["mean_coverage_depth"]
    m["value"], m["verdict"] = 12.0, "fail"
    results["qc_assessment"]["overall"] = "fail"
    results["findings_classification"]["category"] = "qc_failed"
    doc = _ok(sva.adapt_results(results, caller_manifest=json.loads(manifest.read_text()), vcf_path=str(files["vcf"])))
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert "qc_metric_failed:mean_coverage_depth" in doc["section_state_reasons"]
    assert _agreement(doc)["verdict"] == "pass"  # both pathways say unavailable


def test_a_pass_verdict_without_an_explicit_threshold_is_not_assessed(files):
    results = _results(files)
    results["qc_assessment"]["metrics"]["q30_score"]["threshold_configured"] = False
    doc = _ok(sva.adapt_results(results))
    q30 = next(m for m in doc["qc"]["metrics"] if m["name"] == "q30_score")
    assert q30["verdict"] == "not_assessed" and q30["threshold"] is None and q30["threshold_source"] is None
    assert "qc_threshold_not_configured:q30_score" in doc["section_state_reasons"]


def test_no_recorded_qc_assessment_is_not_assessed(files):
    results = _results(files)
    del results["qc_assessment"]
    doc = _ok(sva.adapt_results(results))
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert {f"qc_metric_not_assessed:{m}" for m in sva.RUN_QC_METRICS} <= set(doc["section_state_reasons"])


def test_a_qc_metrics_file_that_contradicts_the_document_fails(files):
    qc = json.loads(files["qc"].read_text())
    qc["mean_coverage_depth"]["value"] = 99.0
    doc = _ok(sva.adapt_results(_results(files), qc_metrics=qc))
    check = next(m for m in doc["qc"]["metrics"] if m["name"] == sva.QC_FILE_METRIC)
    assert check["verdict"] == "fail" and check["mismatched_metrics"] == ["mean_coverage_depth"]
    assert doc["section_state"] == gr.STATE_UNAVAILABLE


# ── unanalysed records ──────────────────────────────────────────────────────────────────────────────────────────────────


def test_unanalysed_vcf_records_become_unsupported_and_invalid_counts(files):
    results = _results(files)
    results["vcf_records_not_analysed"] = {
        "total": 6,
        "by_reason": {"symbolic_structural_allele": 3, "spanning_deletion_star": 1, "invalid_allele_sequence": 2},
        "examples": [],
        "examples_truncated": False,
    }
    doc = _ok(sva.adapt_results(results))
    assert doc["record_counts"]["unsupported"] == 4 and doc["record_counts"]["invalid"] == 2
    assert "records_not_analysed:unsupported" in doc["section_state_reasons"]
    assert any(s["id"] == "vcf_records_not_analysed" for s in doc["unanalysed_scope"])


def test_unanalysed_summary_without_reasons_counts_as_unsupported(files):
    results = _results(files)
    results["vcf_records_not_analysed"] = {"total": 2}
    doc = _ok(sva.adapt_results(results))
    assert doc["record_counts"]["unsupported"] == 2


# ── reference genome and identity: refuse contradictions ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("assembly", ["GRCh37", "GRCh38"])
def test_both_supported_assemblies_are_declared_consistently(files, assembly):
    results = _results(files)
    results["assembly"] = assembly
    del results["run_fingerprint"]
    doc = _ok(sva.adapt_results(results))
    assert doc["assembly"] == assembly and doc["reference"]["assembly"] == assembly
    assert all(f["locus"]["assembly"] == assembly for f in doc["findings"])


@pytest.mark.parametrize("assembly", [None, "hg19", "T2T-CHM13", "GRCh39"])
def test_an_undeclared_or_unsupported_assembly_is_refused(files, assembly):
    results = _results(files)
    results["assembly"] = assembly
    with pytest.raises(sva.AdapterRefusal) as exc:
        sva.adapt_results(results)
    assert exc.value.reasons[0].startswith("assembly_not_declared_or_unsupported")


def test_assembly_contradicted_by_the_caller_manifest_is_refused(files):
    manifest = _manifest(files["tmp"], files["vcf"], assembly="GRCh37")
    with pytest.raises(sva.AdapterRefusal) as exc:
        sva.adapt_files(str(files["results"]), caller_manifest_path=str(manifest), vcf_path=str(files["vcf"]))
    assert "assembly_conflict:results=GRCh38:caller_manifest=GRCh37" in exc.value.reasons


def test_assembly_contradicted_by_a_separate_negative_document_is_refused(files):
    with pytest.raises(sva.AdapterRefusal) as exc:
        sva.adapt_results(_results(files), negative_result={"report_type": "negative_result", "assembly": "GRCh37"})
    assert any(r.startswith("assembly_conflict") for r in exc.value.reasons)


def test_vcf_checksum_conflict_is_refused(files):
    results = _results(files)
    results["run_fingerprint"]["vcf_sha256"] = "f" * 64
    with pytest.raises(sva.AdapterRefusal) as exc:
        sva.adapt_results(results, vcf_path=str(files["vcf"]))
    assert exc.value.reasons[0].startswith("vcf_checksum_conflict")


def test_sample_identity_conflicts_are_refused(files):
    manifest = json.loads(_manifest(files["tmp"], files["vcf"], sample="OTHER").read_text())
    with pytest.raises(sva.AdapterRefusal) as exc:
        sva.adapt_results(_results(files), caller_manifest=manifest, sample_id="SYNTH_S1")
    assert "sample_id_conflict:caller_manifest" in exc.value.reasons
    with pytest.raises(sva.AdapterRefusal) as exc:
        sva.adapt_results(_results(files), sample_id="NOT_IN_HEADER")
    assert "sample_id_not_in_vcf_header" in exc.value.reasons
    results = _results(files)
    results["vcf_samples"] = ["A", "B"]
    with pytest.raises(sva.AdapterRefusal) as exc:
        sva.adapt_results(results)
    assert "multi_sample_vcf_requires_explicit_sample_id" in exc.value.reasons


def test_an_invalid_caller_manifest_is_recorded_not_trusted(files):
    manifest = json.loads(_manifest(files["tmp"], files["vcf"]).read_text())
    manifest["output"]["record_count"] = 999  # breaks the digest too
    doc = _ok(sva.adapt_results(_results(files), caller_manifest=manifest, vcf_path=str(files["vcf"])))
    assert doc["completion"]["status"] == "not_attested"
    assert any(r.startswith("caller_manifest_invalid:") for r in doc["completion"]["reasons"])


def test_degraded_or_interim_runs_are_not_attested(files):
    manifest = json.loads(_manifest(files["tmp"], files["vcf"]).read_text())
    results = _results(files)
    results["run_status"] = {"status": "degraded", "reasons": ["variants_failed"]}
    results["run_complete"] = False
    doc = _ok(sva.adapt_results(results, caller_manifest=manifest, vcf_path=str(files["vcf"])))
    assert doc["completion"]["status"] == "not_attested"
    assert {"run_complete_not_true", "run_status:degraded", "run_degraded:variants_failed"} <= set(
        doc["completion"]["reasons"]
    )


@pytest.mark.parametrize("bad", [{"variant": {"chrom": "1"}}, "not-a-dict", {"no_variant": True}])
def test_a_malformed_variant_result_is_refused(files, bad):
    results = _results(files)
    results["variants"].append(bad)
    with pytest.raises(sva.AdapterRefusal) as exc:
        sva.adapt_results(results)
    assert exc.value.reasons == ["variant_result_malformed:3"]


def test_not_a_results_document_is_refused():
    with pytest.raises(sva.AdapterRefusal):
        sva.adapt_results({"assembly": "GRCh38"})
    with pytest.raises(sva.AdapterRefusal):
        sva.adapt_results([])  # type: ignore[arg-type]


def test_unparseable_results_file_is_refused(tmp_path):
    p = tmp_path / "geper_results.json"
    p.write_text("{not json")
    with pytest.raises(sva.AdapterRefusal) as exc:
        sva.adapt_files(str(p))
    assert exc.value.reasons[0].startswith("interpretation_results_not_json")


def test_duplicate_loci_get_distinct_finding_ids(files):
    results = _results(files)
    results["variants"].append(copy.deepcopy(results["variants"][1]))
    doc = _ok(sva.adapt_results(results))
    assert [f["finding_id"] for f in doc["findings"]][-1] == "13:32338100:C>T#2"


def test_the_adapter_does_not_mutate_its_input(files):
    results = _results(files)
    before = copy.deepcopy(results)
    sva.adapt_results(results)
    assert results == before


def test_the_registry_gate_still_decides_presentation(files):
    manifest = _manifest(files["tmp"], files["vcf"])
    doc = sva.adapt_files(str(files["results"]), caller_manifest_path=str(manifest), vcf_path=str(files["vcf"]))
    state, reasons = ar.presented_section_state(doc, ar.AUDIENCE_CLINICIAN)
    assert state == gr.STATE_POSITIVE and "reporting_basis:existing_intended_use_pending_validation" in reasons


# ── supplementary sections ──────────────────────────────────────────────────────────────────────────────────────────────


def test_supplementary_sections_do_not_change_findings_or_state(files):
    doc = sva.adapt_files(str(files["results"]))
    section = {
        "analysis": "mosaicism_flag",
        "registry_status": "no_registry_layer",
        "findings": [],
        "limitations": ["x"],
    }
    out = sva.attach_supplementary_sections(doc, [section])
    assert gr.validate_document(out) == []
    assert out["findings"] == doc["findings"] and out["section_state"] == doc["section_state"]
    assert out[sva.SUPPLEMENTARY_KEY] == [section]
    with pytest.raises(ValueError):
        sva.attach_supplementary_sections(doc, [{"analysis": "x", "findings": [], "limitations": []}])
    broken = dict(doc, section_state="negative")
    with pytest.raises(ValueError):
        sva.attach_supplementary_sections(broken, [section])


# ── golden ──────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_golden_document_without_caller_manifest(files):
    doc = _ok(sva.adapt_files(str(files["results"]), qc_metrics_path=str(files["qc"]), vcf_path=str(files["vcf"])))
    if os.environ.get("GEPER_UPDATE_ENGINE_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n")
    golden = json.loads(GOLDEN.read_text())
    assert gr.validate_document(golden) == []
    assert doc == golden
