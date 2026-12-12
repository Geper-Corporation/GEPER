"""Methylation engine end to end: SYNTHETIC files -> geper-genomic-result/1 document.

Golden documents (tests/fixtures/engine_methylation/expected_*.json) pin the whole output; the hand-computed assertions
below check the region values independently of the golden files. Every document must satisfy
``shared.genomic_result.validate_document(doc) == []``.

Regenerate goldens: GEPER_REGENERATE_METHYLATION_GOLDEN=1 python -m pytest -q tests/test_engine_methylation_golden.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict

import pytest

from engines.methylation import run_methylation_analysis
from shared import analysis_registry
from shared.genomic_result import derive_section_state, validate_document

FIX = Path(__file__).parent / "fixtures" / "engine_methylation"
REFERENCE = {"name": "GRCh38 (synthetic test declaration)", "version": "GRCh38.p14"}

CALLS = {
    "bismark_cov": ("synthetic_sample.bismark.cov", "bisulfite_seq"),
    "bismark_cov_gz": ("synthetic_sample.bismark.cov.gz", "bisulfite_seq"),
    "bismark_cpg_report": ("synthetic_sample.CpG_report.txt", "em_seq"),
    "modkit_bedmethyl": ("synthetic_sample.modkit.bed", "long_read_native"),
    "array_beta": ("synthetic_array_beta.tsv", "methylation_array"),
}


def run(
    fmt_key: str = "bismark_cov", ranges: str | None = "synthetic_ranges_unvalidated.tsv", **kw: Any
) -> Dict[str, Any]:
    name, assay = CALLS[fmt_key]
    fmt = "bismark_cov" if fmt_key == "bismark_cov_gz" else fmt_key
    args: Dict[str, Any] = dict(
        sample_id="SYNTHETIC-SAMPLE-1",
        run_id="SYNTHETIC-RUN-1",
        assembly="GRCh38",
        reference=REFERENCE,
        calls_path=str(FIX / name),
        calls_format=fmt,
        assay=assay,
        regions_path=str(FIX / "synthetic_regions_grch38.bed"),
        ranges_path=str(FIX / ranges) if ranges else None,
        qc_config_path=str(
            FIX / ("synthetic_qc_config_array.json" if fmt == "array_beta" else "synthetic_qc_config.json")
        ),
    )
    if fmt == "array_beta":
        args["array_manifest_path"] = str(FIX / "synthetic_array_manifest_grch38.tsv")
        args["conversion_rate"] = 0.995
        args["conversion_rate_source"] = "SYNTHETIC: stated by test"
    elif assay != "long_read_native":
        args["conversion_report_path"] = str(FIX / "synthetic_splitting_report_good.txt")
    args.update(kw)
    return run_methylation_analysis(**args)


def _golden(name: str, doc: Dict[str, Any]) -> None:
    path = FIX / name
    text = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    if os.environ.get("GEPER_REGENERATE_METHYLATION_GOLDEN") == "1":
        path.write_text(text, encoding="utf-8")
    assert json.loads(path.read_text(encoding="utf-8")) == json.loads(text)


def _scope(doc: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {s["id"]: s for s in doc["analysed_scope"]}


def _findings(doc: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {f["locus"]["region_id"]: f for f in doc["findings"]}


# ── goldens ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_golden_unvalidated_ranges() -> None:
    doc = run()
    assert validate_document(doc) == []
    _golden("expected_bismark_cov_unvalidated_ranges.json", doc)


def test_golden_validated_ranges() -> None:
    doc = run(ranges="synthetic_ranges_validated.tsv")
    assert validate_document(doc) == []
    _golden("expected_bismark_cov_validated_ranges.json", doc)


# ── hand-checked region outcomes ───────────────────────────────────────────────────────────────────────────────────────────
def test_region_outcomes_unvalidated_ranges() -> None:
    doc = run()
    scope, findings = _scope(doc), _findings(doc)
    # normal: 10 CpGs x 10/20 -> 100/200 = 0.5, within [0.40, 0.60]
    assert scope["SYNTH_NORMAL"]["methylation_fraction"] == "0.500000" and scope["SYNTH_NORMAL"]["cpgs_covered"] == 10
    assert scope["SYNTH_NORMAL"]["comparison"] == "within_range"
    n = findings["SYNTH_NORMAL"]
    assert (n["call_status"], n["interpretation"]["category"]) == ("uncertain", "unclassified")
    # hypo: 20/200 = 0.1 < 0.40
    h = findings["SYNTH_HYPO"]
    assert h["raw_record"]["reads_methylated"] == 20 and h["raw_record"]["reads_total"] == 200
    assert h["raw_record"]["methylation_fraction_exact"] == "1/10"
    assert (h["call_status"], h["interpretation"]["category"]) == ("detected", "uncertain")
    assert "hypomethylation" in h["interpretation"]["classification"]
    # hyper: 180/200 = 0.9 > 0.60
    hy = findings["SYNTH_HYPER"]
    assert (
        hy["raw_record"]["comparison"] == "above_range" and "hypermethylation" in hy["interpretation"]["classification"]
    )
    assert hy["interpretation"]["category"] == "uncertain"
    # low coverage: depth 3 < min 10 -> 0 covered CpGs < 5
    assert "SYNTH_LOWCOV" not in scope and "SYNTH_LOWCOV" not in findings
    assert doc["unanalysed_scope"] == [
        {
            "kind": "region",
            "id": "SYNTH_LOWCOV",
            "reason": "insufficient_coverage:0_cpgs_at_depth>=10<5",
            "cpgs_covered": 0,
        }
    ]
    # no range: 120/200 = 0.6 observed, unclassified, never benign
    nr = findings["SYNTH_NORANGE"]
    assert nr["raw_record"]["methylation_fraction"] == "0.600000"
    assert (nr["call_status"], nr["interpretation"]["category"]) == ("uncertain", "unclassified")
    # QC: conversion 1 - 0.004; mean depth (40*20 + 10*3) / 50 = 16.6; covered 40/50 = 0.8
    qc = {m["name"]: m for m in doc["qc"]["metrics"]}
    assert qc["conversion_rate"]["value"] == pytest.approx(0.996)
    assert qc["mean_target_cpg_depth"]["value"] == pytest.approx(16.6)
    assert qc["target_cpg_fraction_covered"]["value"] == pytest.approx(0.8)
    assert doc["qc"]["verdict"] == "pass"
    assert doc["section_state"] == "uncertain"
    assert doc["record_counts"] == {"detected": 2, "uncertain": 2, "unsupported": 0, "invalid": 0}


def test_region_outcomes_validated_ranges() -> None:
    doc = run(ranges="synthetic_ranges_validated.tsv")
    findings = _findings(doc)
    assert "SYNTH_NORMAL" not in findings  # within a validated range: no finding
    assert findings["SYNTH_HYPO"]["interpretation"] == {
        "scheme": "laboratory_reference_range",
        "classification": "SYNTHETIC hypomethylation class (test only)",
        "category": "positive",
        "ruleset": "geper-methylation-region-range/1",
    }
    assert findings["SYNTH_HYPER"]["interpretation"]["category"] == "uncertain"
    ev = findings["SYNTH_HYPO"]["evidence"][0]
    assert ev["source"] == "laboratory reference ranges: synthetic_ranges_validated.tsv"
    assert ev["status"] == "version_known" and ev["version"] == "test-1" and len(ev["content_hash"]) == 64
    assert doc["section_state"] == "positive"


def test_negative_only_when_every_region_is_within_a_validated_range(tmp_path: Path) -> None:
    bed = tmp_path / "one.bed"
    bed.write_text("#assembly=GRCh38\nchr22\t1000000\t1000200\tSYNTH_NORMAL\t10\n", encoding="utf-8")
    cols = (FIX / "synthetic_ranges_validated.tsv").read_text(encoding="utf-8").splitlines()
    keep = [
        line for line in cols if line.startswith("#") or line.startswith("region_id") or line.startswith("SYNTH_NORMAL")
    ]
    rng = tmp_path / "one.tsv"
    rng.write_text("\n".join(keep) + "\n", encoding="utf-8")
    doc = run(regions_path=str(bed), ranges_path=str(rng))
    assert doc["findings"] == [] and doc["section_state"] == "negative"
    assert validate_document(doc) == []
    # the same region with an UNVALIDATED range cannot be negative
    rng_u = tmp_path / "one_u.tsv"
    lines = (FIX / "synthetic_ranges_unvalidated.tsv").read_text(encoding="utf-8").splitlines()
    rng_u.write_text(
        "\n".join(x for x in lines if x.startswith(("#", "region_id", "SYNTH_NORMAL"))) + "\n", encoding="utf-8"
    )
    assert run(regions_path=str(bed), ranges_path=str(rng_u))["section_state"] == "uncertain"
    # and with no range at all
    assert run(regions_path=str(bed), ranges=None)["section_state"] == "uncertain"


# ── every input format -> valid document, same region values ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("fmt_key", sorted(CALLS))
def test_every_format_produces_valid_document(fmt_key: str) -> None:
    doc = run(fmt_key)
    assert validate_document(doc) == []
    assert doc["analysis_type"] == "methylation" and doc["performed"] is True
    assert doc["validation_status"] == analysis_registry.validation_status("methylation")
    assert derive_section_state(doc)[0] == doc["section_state"] == "uncertain"
    scope = _scope(doc)
    frac = {k: v["methylation_fraction"] for k, v in scope.items()}
    assert frac == {
        "SYNTH_NORMAL": "0.500000",
        "SYNTH_HYPO": "0.100000",
        "SYNTH_HYPER": "0.900000",
        "SYNTH_NORANGE": "0.600000",
    }
    assert [u["id"] for u in doc["unanalysed_scope"]] == ["SYNTH_LOWCOV"]
    assert doc["inputs"][0]["role"] == "methylation_calls" and len(doc["inputs"][0]["sha256"]) == 64
    assert any("Episignatures are NOT assessed" in x for x in doc["limitations"])
    json.dumps(doc)  # serialisable


def test_modkit_has_no_conversion_metric_and_records_mod_code() -> None:
    doc = run("modkit_bedmethyl")
    assert [m["name"] for m in doc["qc"]["metrics"]] == ["mean_target_cpg_depth", "target_cpg_fraction_covered"]
    assert doc["inputs"][0]["modification_code"] == "m" and doc["inputs"][0]["strands_merged"] is True


def test_unmerged_cpg_report_cannot_claim_target_coverage() -> None:
    """Without strand merging each strand counts as a site: covered sites exceed the expected CpG count, so the coverage
    metric is not assessed rather than reported above 100%."""
    doc = run("bismark_cpg_report", merge_strands=False)
    qc = {m["name"]: m for m in doc["qc"]["metrics"]}
    assert qc["target_cpg_fraction_covered"]["verdict"] == "not_assessed"
    assert doc["section_state"] == "unavailable"


def test_document_is_deterministic() -> None:
    assert run() == run()


def test_registry_gate_still_refuses_methylation_for_reports() -> None:
    """Producing a document does not make the layer reportable: the registry row is unchanged by this engine."""
    ok, _ = analysis_registry.validated_for_clinical_reporting("methylation")
    assert ok is False
    state, _ = analysis_registry.presented_section_state(run(ranges="synthetic_ranges_validated.tsv"))
    assert state == "unavailable"
