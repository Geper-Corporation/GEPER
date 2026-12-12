"""geper/engines/small_variant against documents built by the REAL existing modules (no hand-written shapes).

* ``report/json_builder.py`` (JSONResultBuilder, build_variant_result) with ``pipeline/acmg_rules.py`` ACMGRuleEngine output;
* ``report/findings_classification.py`` and ``report/negative_result.py`` producing the category and negative outcome;
* the negative-result document the orchestrator writes for a VCF with no records;
* the legacy geper_results-shaped documents already in geper/tests/fixtures (regression: older documents fail closed).

Also pins the adapter's copied vocabularies to the modules they mirror. All data SYNTHETIC.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from engines.small_variant import adapter as sva
from pipeline.acmg_rules import ACMGRuleEngine
from pipeline.provenance import RunProvenanceCollector, VersionStatus
from pipeline.vcf_parser import VCFParser
from report import findings_classification as fc
from report import negative_result as nr
from report.json_builder import JSONResultBuilder, build_variant_result
from shared import caller_manifest as cm
from shared import genomic_result as gr

FIXTURES = Path(__file__).parent / "fixtures"
THRESHOLDS = {  # TEST-ONLY thresholds (not approved clinical values), exactly as test_negative_result_reports.py uses them
    "GEPER_QC_MEAN_COVERAGE_DEPTH_PASS_MIN": "30",
    "GEPER_QC_BASES_AT_20X_PASS_MIN": "90",
    "GEPER_QC_Q30_SCORE_PASS_MIN": "85",
}
GOOD_QC = {"mean_coverage_depth": 42.0, "bases_at_20x": 96.0, "q30_score": 91.0}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k, v in THRESHOLDS.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv(cm.ENV_HMAC_KEY, raising=False)
    monkeypatch.delenv(cm.ENV_REQUIRE_SIGNATURE, raising=False)


def _qc(values):
    return {k: {"status": "found", "value": v, "reason": None} for k, v in values.items()}


def _variant_dict(chrom, pos, ref, alt, filt="PASS"):
    return {
        "chrom": chrom,
        "pos": pos,
        "id": ".",
        "ref": ref,
        "alt": alt,
        "qual": "50",
        "filter": filt,
        "variant_type": "SNV",
        "info": {},
        "variant_allele_fractions": {
            "SYNTH_S1": {
                "status": "found",
                "value": 0.5,
                "reason": None,
                "source": "format_ad",
                "alt_depth": 20,
                "depth": 40,
                "dp": 40,
            }
        },
    }


def _real_document(variant_dicts, gnomad_results):
    pc = RunProvenanceCollector()
    pc.record("gnomAD", VersionStatus.VERSION_KNOWN, version="gnomad_r4")
    builder = JSONResultBuilder(
        input_vcf_path="synthetic.vcf",
        assembly="GRCh38",
        vcf_samples=["SYNTH_S1"],
        provenance_collector=pc,
        code_version="t",
    )
    for vd, gnomad in zip(variant_dicts, gnomad_results):
        acmg = ACMGRuleEngine().evaluate(variant_dict=vd, gnomad_result=gnomad)
        builder.add_variant_result(
            build_variant_result(
                variant_dict=vd,
                sequence_context={},
                dna_model_results={},
                rna_result={},
                protein_result={},
                blast_result={},
                clinvar_result={},
                dbsnp_result={},
                interpretation={"summary": "synthetic", "acmg_evaluation": acmg},
                errors=[],
            )
        )
    builder.run_complete = True
    builder.run_status = {"status": "complete", "reasons": [], "exit_code": 0}
    builder.qc_assessment = nr.evaluate_qc(_qc(GOOD_QC))
    doc = builder.build()
    doc["findings_classification"] = fc.classify_findings(
        doc["variants"], qc_assessment=builder.qc_assessment, run_status=builder.run_status
    )
    return json.loads(json.dumps(doc, default=str))  # exactly what JSONResultBuilder.write would serialise


def test_real_engine_output_is_adapted_without_reclassification():
    doc = _real_document(
        [_variant_dict("17", 43094298, "A", "C"), _variant_dict("13", 32338100, "C", "T")],
        [{"found": True, "af": 0.0}, None],
    )
    out = sva.adapt_results(doc)
    assert gr.validate_document(out) == []
    for variant, finding in zip(doc["variants"], out["findings"]):
        engine_class = variant["interpretation"]["acmg_evaluation"]["classification"]
        assert finding["interpretation"]["classification"] == engine_class == fc.variant_class(variant)
        assert finding["interpretation"]["category"] == sva.category_for_class(engine_class)
        met = [c["code"] for c in variant["interpretation"]["acmg_evaluation"]["triggered_criteria"]]
        assert finding["interpretation"]["criteria_met"] == met
    agreement = next(m for m in out["qc"]["metrics"] if m["name"] == sva.AGREEMENT_METRIC)
    assert agreement["existing_pathway"]["findings_category"] == doc["findings_classification"]["category"]
    assert not any(d.startswith("findings_classification_counts_differ") for d in agreement["disagreements"])
    # no caller manifest: completion is not attested, so whatever the existing pathway says, the section is unavailable
    assert out["section_state"] == gr.STATE_UNAVAILABLE


def test_real_negative_result_document_with_validated_attestation_is_negative(tmp_path):
    vcf = tmp_path / "empty.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSYNTH_S1\n")
    neg = nr.build_negative_result_document(
        input_vcf=str(vcf),
        assembly="GRCh38",
        assembly_note=None,
        vcf_samples=["SYNTH_S1"],
        vcf_record_count=0,
        qc_metrics=_qc(GOOD_QC),
        variant_caller_completed=True,
        caller_attestation={"valid": True, "reasons": [], "summary": {"sample_id": "SYNTH_S1"}},
        pipeline_version="t",
    )
    assert neg["negative_result"]["outcome"] == nr.NO_VARIANTS_IN_VALIDATED_SCOPE
    neg = json.loads(json.dumps(neg))
    out = sva.adapt_results(neg, run_id="SYNTH_RUN_NEG")
    assert gr.validate_document(out) == []
    assert out["section_state"] == gr.STATE_NEGATIVE
    assert out["section_state_reasons"] == ["no_reportable_findings_in_analysed_scope"]
    assert nr.NOT_A_CLEARANCE in out["limitations"]
    assert out["completion"]["status"] == "completed"
    assert "negative_result.analysis.caller_attestation" in out["completion"]["attested_by"]


def test_real_negative_document_with_failed_qc_is_unavailable_on_both_pathways():
    neg = nr.build_negative_result_document(
        input_vcf="empty.vcf",
        assembly="GRCh38",
        assembly_note=None,
        vcf_samples=["SYNTH_S1"],
        vcf_record_count=0,
        qc_metrics=_qc({**GOOD_QC, "mean_coverage_depth": 5.0}),
        variant_caller_completed=True,
        caller_attestation={"valid": True},
        pipeline_version="t",
    )
    out = sva.adapt_results(json.loads(json.dumps(neg)), run_id="SYNTH_RUN_QC")
    assert gr.validate_document(out) == []
    assert out["section_state"] == gr.STATE_UNAVAILABLE
    assert "qc_metric_failed:mean_coverage_depth" in out["section_state_reasons"]
    agreement = next(m for m in out["qc"]["metrics"] if m["name"] == sva.AGREEMENT_METRIC)
    assert agreement["verdict"] == "pass"


def test_real_negative_document_without_attestation_is_unavailable():
    neg = nr.build_negative_result_document(
        input_vcf="empty.vcf",
        assembly="GRCh38",
        assembly_note=None,
        vcf_samples=["SYNTH_S1"],
        vcf_record_count=0,
        qc_metrics=_qc(GOOD_QC),
        variant_caller_completed=None,
        pipeline_version="t",
    )
    out = sva.adapt_results(json.loads(json.dumps(neg)), run_id="SYNTH_RUN_NA")
    assert gr.validate_document(out) == []
    assert out["section_state"] == gr.STATE_UNAVAILABLE


@pytest.mark.parametrize("name", ["c2_content_hash_legacy_documents.json"])
def test_regression_existing_repository_results_fixtures_fail_closed(name):
    """The only geper_results-shaped documents already in the repository are legacy content-hash fixtures (no run_complete,
    no findings_classification, interpretation stored under interpretation_result). They must adapt to a VALID document whose
    section is unavailable, with every variant unclassified (never benign)."""
    documents = json.loads((FIXTURES / name).read_text())["documents"]
    assert documents
    for key, doc in documents.items():
        out = sva.adapt_results(doc, sample_id="LEGACY", run_id=f"legacy-{key}")
        assert gr.validate_document(out) == []
        assert out["section_state"] == gr.STATE_UNAVAILABLE
        assert len(out["findings"]) == len(doc["variants"])
        assert all(f["interpretation"]["category"] == "unclassified" for f in out["findings"])


def test_the_copied_vocabularies_match_the_modules_they_mirror():
    assert sva.PLP_CLASSES == fc.PLP and sva.VUS_CLASSES == fc.VUS and sva.BENIGN_CLASSES == fc.BENIGN
    assert sva.RUN_QC_METRICS == nr.QC_METRICS


def test_invalid_skip_reasons_are_real_parser_reasons(tmp_path):
    import inspect

    import pipeline.vcf_parser as vp

    source = inspect.getsource(vp)
    for reason in sva.INVALID_SKIP_REASONS:
        assert f'_note_skip("{reason}"' in source, reason
    vcf = tmp_path / "skips.vcf"
    vcf.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"
        "1\t11\t.\tA\tZ\t50\tPASS\t.\n"
        "1\t12\t.\tA\t<DEL>\t50\tPASS\t.\n"
        "1\t13\t.\tA\t*\t50\tPASS\t.\n"
        "1\t14\t.\tA\tC\t50\tPASS\t.\n"
    )
    parser = VCFParser(str(vcf))
    assert len(parser.parse()) == 1
    summary = parser.unanalysed_summary()
    assert summary["by_reason"] == {
        "invalid_allele_sequence": 1,
        "spanning_deletion_star": 1,
        "symbolic_structural_allele": 1,
    }
    unsupported, invalid, problems = sva._record_counts(summary)
    assert (unsupported, invalid, problems) == (2, 1, [])


def test_no_existing_module_imports_the_engine():
    repo = Path(__file__).resolve().parents[2]
    offenders = []
    for tree in ("geper", "clinical", "kim_pipeline", "bridge"):
        for path in (repo / tree).rglob("*.py"):
            rel = path.relative_to(repo).as_posix()
            if rel.startswith("geper/engines/") or "/tests/" in rel or rel.startswith("geper/tests"):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "engines.small_variant" in text or "engines.genome_wide" in text:
                offenders.append(rel)
    assert offenders == []
