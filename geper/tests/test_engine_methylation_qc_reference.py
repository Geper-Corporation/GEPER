"""Methylation engine: QC failures and missing facts fail closed (unavailable, never negative); assembly and reference
declarations are required and checked. All data SYNTHETIC."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import pytest

from engines.methylation import MethylationInputError
from shared.genomic_result import validate_document
from tests.test_engine_methylation_golden import FIX, run


def _qc(doc: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {m["name"]: m for m in doc["qc"]["metrics"]}


def _unavailable(doc: Dict[str, Any], reason: str) -> None:
    assert validate_document(doc) == []
    assert doc["section_state"] == "unavailable"
    assert reason in doc["section_state_reasons"], doc["section_state_reasons"]


# ── QC ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_low_conversion_rate_makes_result_unavailable() -> None:
    doc = run(conversion_report_path=str(FIX / "synthetic_splitting_report_low_conversion.txt"))
    m = _qc(doc)["conversion_rate"]
    assert m["value"] == pytest.approx(0.97) and m["verdict"] == "fail"
    _unavailable(doc, "qc_failed")
    assert "qc_metric_failed:conversion_rate" in doc["section_state_reasons"]


def test_missing_conversion_rate_is_not_assessed() -> None:
    doc = run(conversion_report_path=None)
    m = _qc(doc)["conversion_rate"]
    assert m["value"] is None and m["verdict"] == "not_assessed" and m["note"] == "conversion rate not supplied"
    _unavailable(doc, "qc_metric_not_assessed:conversion_rate")


def test_explicit_conversion_rate_needs_source_and_excludes_report() -> None:
    with pytest.raises(MethylationInputError, match="conversion_rate_source_missing"):
        run(conversion_report_path=None, conversion_rate=0.995)
    with pytest.raises(MethylationInputError, match="conversion_rate_ambiguous"):
        run(conversion_rate=0.995, conversion_rate_source="x")
    with pytest.raises(MethylationInputError, match="out_of_range"):
        run(conversion_report_path=None, conversion_rate=1.5, conversion_rate_source="x")
    doc = run(conversion_report_path=None, conversion_rate=0.999, conversion_rate_source="SYN lambda spike-in")
    assert _qc(doc)["conversion_rate"]["verdict"] == "pass"


def test_no_qc_config_means_nothing_is_analysed() -> None:
    doc = run(qc_config_path=None)
    assert doc["analysed_scope"] == [] and doc["findings"] == []
    assert all(u["reason"].startswith("analysis_parameters_not_configured") for u in doc["unanalysed_scope"])
    assert all(m["threshold"] is None and m["verdict"] == "not_assessed" for m in doc["qc"]["metrics"])
    _unavailable(doc, "analysed_scope_not_stated")
    assert "qc_threshold_not_configured:conversion_rate" in doc["section_state_reasons"]


def test_partial_qc_config_leaves_unconfigured_metric_not_assessed() -> None:
    cfg = json.loads((FIX / "synthetic_qc_config.json").read_text(encoding="utf-8"))
    del cfg["min_mean_cpg_depth"]
    doc = run(qc_config_path=None, qc_config=cfg)
    assert _qc(doc)["mean_target_cpg_depth"]["verdict"] == "not_assessed"
    _unavailable(doc, "qc_threshold_not_configured:mean_target_cpg_depth")


def test_low_depth_fails_depth_and_coverage_metrics() -> None:
    cfg = json.loads((FIX / "synthetic_qc_config.json").read_text(encoding="utf-8"))
    cfg["min_mean_cpg_depth"] = 30
    cfg["min_target_cpg_fraction_covered"] = 0.95
    doc = run(qc_config_path=None, qc_config=cfg)
    assert _qc(doc)["mean_target_cpg_depth"]["verdict"] == "fail"
    assert _qc(doc)["target_cpg_fraction_covered"]["verdict"] == "fail"
    _unavailable(doc, "qc_failed")


def test_missing_expected_cpgs_leaves_coverage_not_assessed(tmp_path: Path) -> None:
    lines = (FIX / "synthetic_regions_grch38.bed").read_text(encoding="utf-8").splitlines()
    bed = tmp_path / "r.bed"
    bed.write_text("\n".join(x if x.startswith("#") else "\t".join(x.split("\t")[:4]) for x in lines) + "\n")
    doc = run(regions_path=str(bed))
    m = _qc(doc)["target_cpg_fraction_covered"]
    assert m["verdict"] == "not_assessed" and "expected_cpgs not supplied" in m["note"]
    _unavailable(doc, "qc_metric_not_assessed:target_cpg_fraction_covered")


def test_malformed_input_lines_make_result_unavailable(tmp_path: Path) -> None:
    calls = tmp_path / "calls.cov"
    calls.write_text((FIX / "synthetic_sample.bismark.cov").read_text() + "chr22\t5\t5\tNaN\t1\n", encoding="utf-8")
    doc = run(calls_path=str(calls))
    assert doc["record_counts"]["invalid"] == 1
    assert doc["inputs"][0]["parse"]["invalid_examples"] == ["line 53: expected 6 tab-separated columns, found 5"]
    _unavailable(doc, "records_not_analysed:invalid")


def test_qc_config_both_path_and_mapping_refused() -> None:
    with pytest.raises(MethylationInputError, match="qc_config_ambiguous"):
        run(qc_config={"min_cpg_depth": 1})


# ── assembly and reference ─────────────────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("assembly", [None, "", "hg38", "GRCh39", "grch38"])
def test_assembly_declaration_required(assembly: Any) -> None:
    with pytest.raises(MethylationInputError, match="assembly_not_declared_or_unsupported"):
        run(assembly=assembly)


def test_reference_declaration_required() -> None:
    with pytest.raises(MethylationInputError, match="reference_genome_not_declared"):
        run(reference=None)
    with pytest.raises(MethylationInputError, match="reference_genome_not_declared"):
        run(reference={"name": "GRCh38"})
    with pytest.raises(MethylationInputError, match="assembly_mismatch:reference"):
        run(reference={"name": "x", "version": "y", "assembly": "GRCh37"})


def test_grch37_region_file_refused_for_grch38_run() -> None:
    with pytest.raises(
        MethylationInputError, match="assembly_mismatch:region_set declares GRCh37, run declares GRCh38"
    ):
        run(regions_path=str(FIX / "synthetic_regions_grch37.bed"))


def test_grch38_range_file_refused_for_grch37_run() -> None:
    with pytest.raises(MethylationInputError, match="assembly_mismatch:reference_ranges declares GRCh38"):
        run(assembly="GRCh37", regions_path=str(FIX / "synthetic_regions_grch37.bed"))


def test_array_manifest_assembly_checked(tmp_path: Path) -> None:
    text = (FIX / "synthetic_array_manifest_grch38.tsv").read_text(encoding="utf-8")
    m37 = tmp_path / "m37.tsv"
    m37.write_text(text.replace("#assembly=GRCh38", "#assembly=GRCh37"), encoding="utf-8")
    with pytest.raises(MethylationInputError, match="assembly_mismatch:array_manifest"):
        run("array_beta", array_manifest_path=str(m37))
    mnone = tmp_path / "mnone.tsv"
    mnone.write_text(text.replace("#assembly=GRCh38\n", ""), encoding="utf-8")
    with pytest.raises(MethylationInputError, match="array_manifest_assembly_not_declared"):
        run("array_beta", array_manifest_path=str(mnone))


def test_call_positions_beyond_declared_chromosome_length_refused(tmp_path: Path) -> None:
    # chr21 is 48,129,895 bp in GRCh37 but 46,709,983 bp in GRCh38: a GRCh37 call file declared as GRCh38
    calls = tmp_path / "c.cov"
    calls.write_text((FIX / "synthetic_sample.bismark.cov").read_text() + "chr21\t48000000\t48000000\t50\t1\t1\n")
    with pytest.raises(MethylationInputError, match="assembly_mismatch:methylation_calls:chr21:48000000"):
        run(calls_path=str(calls))


def test_reference_index_lengths_checked(tmp_path: Path) -> None:
    fai38 = tmp_path / "ref38.fa.fai"
    fai38.write_text("chr21\t46709983\t7\t60\t61\nchr22\t50818468\t1\t60\t61\nchrUn_x\t1000\t1\t60\t61\n")
    doc = run(reference_fai_path=str(fai38))
    assert [i["role"] for i in doc["inputs"]].count("reference_index") == 1
    fai37 = tmp_path / "ref37.fa.fai"
    fai37.write_text("21\t48129895\t7\t60\t61\n")
    with pytest.raises(MethylationInputError, match="assembly_mismatch:reference_index:contig 21"):
        run(reference_fai_path=str(fai37))
    other = tmp_path / "lambda.fa.fai"
    other.write_text("lambda\t48502\t7\t60\t61\n")
    with pytest.raises(MethylationInputError, match="no_primary_chromosomes"):
        run(reference_fai_path=str(other))


@pytest.mark.parametrize(
    "kw,match",
    [
        ({"calls_format": "bedgraph"}, "unknown_format"),
        ({"assay": "wgbs"}, "unknown_assay"),
        ({"assay": "long_read_native"}, "format_assay_mismatch"),
    ],
)
def test_format_and_assay_checked(kw: Dict[str, Any], match: str) -> None:
    with pytest.raises(MethylationInputError, match=match):
        run(**kw)


def test_ranges_for_regions_not_in_region_set_refused(tmp_path: Path) -> None:
    bed = tmp_path / "one.bed"
    bed.write_text("#assembly=GRCh38\nchr22\t1000000\t1000200\tSYNTH_NORMAL\t10\n")
    with pytest.raises(MethylationInputError, match="reference_ranges_for_unknown_regions"):
        run(regions_path=str(bed))
