"""ROH and aneuploidy as registry layers (research only): documents built through the registry, state derived and fail closed.

Synthetic data only. The layers are technically tested, not validated: the clinician report shows them under the research banner
and the patient report never shows them as a result.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict


from engines import workflow as wf
from engines.genome_wide import adapter, aneuploidy as an, roh
from report import unified_report as ur
from shared import analysis_registry as ar
from shared import genomic_result as gr
from tests.test_engine_genome_wide_aneuploidy import synth_idxstats
from tests.test_engine_genome_wide_roh import synth_genome

SAMPLE, RUN = "S1", "R1"
REF = {"name": "GRCh38", "version": "GRCh38"}
LAB_SOURCE = "SYNTHETIC laboratory SOP (test)"


def _roh_doc(tmp_path: Path, *, source: str, planted=()) -> Dict[str, Any]:
    vcf = tmp_path / "g.vcf"
    lines = ["##fileformat=VCFv4.2", "##contig=<ID=1,length=248956422>"]
    lines.append("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1")
    for chrom, pos, ref, alt, filt, gt in synth_genome(planted=planted, spacing=3_000):
        lines.append(f"{chrom}\t{pos}\t.\t{ref}\t{alt}\t50\t{filt}\t.\tGT\t{gt}")
    vcf.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cfg = roh.RohConfig(qc_and_flag_parameters_source=source)
    result = roh.detect_roh_vcf(str(vcf), assembly="GRCh38", assay_type="wgs", config=cfg)
    return adapter.roh_document(
        result,
        sample_id=SAMPLE,
        run_id=RUN,
        reference=REF,
        inputs=[adapter.file_input(str(vcf), "genotype_vcf", "vcf")],
        threshold_source=cfg.qc_and_flag_parameters_source,
        min_autosomal_snvs=cfg.min_autosomal_snvs,
        max_missing_fraction=cfg.max_missing_fraction,
        completion_attested_by="test harness",
    )


def _aneuploidy_doc(tmp_path: Path, *, copies=None, source: str = LAB_SOURCE) -> Dict[str, Any]:
    idx = tmp_path / "s.idxstats"
    idx.write_text(synth_idxstats(copies=copies), encoding="utf-8")
    cfg = an.AneuploidyConfig(
        deviation_threshold=0.15, min_autosomal_mapped_reads=1_000_000, max_deviating_chromosomes=3, threshold_source=source
    )
    result = an.screen(idx.read_text(), assembly="GRCh38", assay_type="wgs", config=cfg)
    return adapter.aneuploidy_document(
        result,
        sample_id=SAMPLE,
        run_id=RUN,
        reference=REF,
        inputs=[adapter.file_input(str(idx), "idxstats", "samtools_idxstats")],
        threshold_source=cfg.threshold_source,
        min_autosomal_mapped_reads=cfg.min_autosomal_mapped_reads,
        completion_attested_by="test harness",
    )


def test_the_two_layers_are_registry_layers_and_research_only():
    for layer in (gr.ROH, gr.ANEUPLOIDY):
        assert layer in gr.ANALYSIS_TYPES and layer in ar.REGISTRY
        assert ar.validated_for_clinical_reporting(layer)[0] is False
        assert ar.research_display_permitted(layer)[0] is True


def test_roh_with_engineering_default_thresholds_is_unavailable_never_negative(tmp_path):
    doc = _roh_doc(tmp_path, source=roh.ENGINEERING_SOURCE)
    assert gr.validate_document(doc) == []
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert any(r.startswith("qc_threshold_not_configured") for r in doc["section_state_reasons"])


def test_roh_with_laboratory_thresholds_is_never_a_clear_negative_when_a_segment_is_observed(tmp_path):
    doc = _roh_doc(tmp_path, source=LAB_SOURCE, planted=[("1", 20_000_000, 90_000_000)])
    assert gr.validate_document(doc) == []
    assert doc["findings"], "the planted run is an observation"
    assert doc["section_state"] in (gr.STATE_UNCERTAIN, gr.STATE_UNAVAILABLE)  # observations are never positive or benign
    assert all(f["call_status"] == "uncertain" for f in doc["findings"])


def test_aneuploidy_flag_is_uncertain_with_a_confirmatory_test(tmp_path):
    doc = _aneuploidy_doc(tmp_path, copies={"21": 3})
    assert gr.validate_document(doc) == []
    assert doc["section_state"] == gr.STATE_UNCERTAIN
    assert "karyotype" in doc["findings"][0]["interpretation"]["confirm_with"]


def test_a_euploid_sample_with_lab_thresholds_is_negative_only_within_the_analysed_scope(tmp_path):
    doc = _aneuploidy_doc(tmp_path)
    assert gr.validate_document(doc) == []
    assert doc["section_state"] in (gr.STATE_NEGATIVE, gr.STATE_UNAVAILABLE)
    assert {u["id"].replace("chr", "") for u in doc["unanalysed_scope"]} >= {"X", "Y"}  # sex chromosomes are never read as clear


def test_engineering_default_source_blocks_a_negative(tmp_path):
    doc = _aneuploidy_doc(tmp_path, source="engineering default (test)")
    assert doc["section_state"] == gr.STATE_UNAVAILABLE


def test_the_unified_report_shows_the_layers_under_the_research_banner_and_withholds_them_from_the_patient(tmp_path):
    docs = [_aneuploidy_doc(tmp_path, copies={"21": 3}), _roh_doc(tmp_path, source=roh.ENGINEERING_SOURCE)]
    report = ur.build_unified_report(docs, sample_id=SAMPLE, review={"status": "released"})
    by = {s["analysis_type"]: s for s in report["clinician_report"]["sections"]}
    assert by["aneuploidy"]["research_use_only"] is True and by["roh"]["research_use_only"] is True
    patient = {s["analysis_type"]: s for s in report["patient_report"]["sections"]}
    assert patient["aneuploidy"]["presented_state"] != gr.STATE_POSITIVE
    assert "RESEARCH USE ONLY" not in ur.render_patient_markdown(report)


def test_the_workflow_runs_both_layers_when_ordered_and_marks_them_not_tested_otherwise(tmp_path):
    idx = tmp_path / "s.idxstats"
    idx.write_text(synth_idxstats(copies={"21": 3}), encoding="utf-8")
    cfg = tmp_path / "an.json"
    cfg.write_text(
        json.dumps(
            {
                "deviation_threshold": 0.15,
                "min_autosomal_mapped_reads": 1_000_000,
                "max_deviating_chromosomes": 3,
                "threshold_source": LAB_SOURCE,
            }
        ),
        encoding="utf-8",
    )
    res = tmp_path / "results.json"
    res.write_text(json.dumps({"run_complete": True, "variants": [], "vcf_samples": [SAMPLE]}), encoding="utf-8")
    base: Dict[str, Any] = {
        "schema_version": "geper-analysis-manifest/1",
        "sample_id": SAMPLE,
        "run_id": RUN,
        "assembly": "GRCh38",
        "reference": REF,
        "layers": {"small_variant": {"results": "results.json"}},
    }
    layers = dict(base["layers"], aneuploidy={"idxstats": "s.idxstats", "assay_type": "wgs", "config": "an.json", "completion_attested_by": "test"})
    ordered = dict(base, ordered_layers=["small_variant", "aneuploidy"], layers=layers)
    (tmp_path / "m.json").write_text(json.dumps(ordered), encoding="utf-8")
    docs = wf.run_workflow(wf.load_manifest(tmp_path / "m.json"))["documents"]
    assert docs["aneuploidy"]["section_state"] == gr.STATE_UNCERTAIN
    assert docs["roh"]["section_state"] == gr.STATE_NOT_TESTED  # not ordered

    unordered = dict(base, ordered_layers=["small_variant"], layers=layers)
    (tmp_path / "m2.json").write_text(json.dumps(unordered), encoding="utf-8")
    assert wf.run_workflow(wf.load_manifest(tmp_path / "m2.json"))["documents"]["aneuploidy"]["section_state"] == gr.STATE_NOT_TESTED

    no_inputs = dict(base, ordered_layers=["small_variant", "roh"])
    (tmp_path / "m3.json").write_text(json.dumps(no_inputs), encoding="utf-8")
    assert wf.run_workflow(wf.load_manifest(tmp_path / "m3.json"))["documents"]["roh"]["section_state"] == gr.STATE_UNAVAILABLE
