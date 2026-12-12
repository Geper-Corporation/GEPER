"""engines/workflow.py: one manifest drives every layer; ordered-but-failed layers are unavailable, never absent or negative.

All inputs are the engines' own SYNTHETIC fixtures; nothing here is validation.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from engines import workflow as wf
from engines.mitochondrial import synthetic as mt_synth
from engines.mitochondrial.reference import reference_from_fasta
from shared import genomic_result as gr
from tests.test_engine_cnv_sv_support import SCOPE, passing_qc

HERE = Path(__file__).resolve().parent
FIX = HERE / "fixtures"
RCRS_FASTA = HERE.parents[1] / "test_data" / "rcrs_raw.fasta"
SAMPLE = "SYNTH_S1"  # the sample in engine_small_variant/synthetic_geper_results.json


def _write(path: Path, obj: Any) -> str:
    path.write_text(json.dumps(obj), encoding="utf-8")
    return path.name


@pytest.fixture()
def run_dir(tmp_path: Path) -> Path:
    """A run directory with a manifest ordering six layers (methylation is ordered but given no inputs)."""
    seq = reference_from_fasta(RCRS_FASTA).sequence
    assert seq is not None
    mt_synth.write_pileup(
        str(tmp_path / "chrM.mpileup"), seq, depth=1000, sites={3243: mt_synth.het_site(seq[3242], "G", 1000, 250)}
    )
    for src, name in (
        (FIX / "engine_small_variant" / "synthetic_geper_results.json", "results.json"),
        (FIX / "engine_small_variant" / "synthetic_qc_metrics.json", "qc_metrics.json"),
        (FIX / "engine_small_variant" / "synthetic_calls.vcf", "calls.vcf"),
        (FIX / "engine_repeat_expansion" / "synthetic_normal.vcf", "eh.vcf"),
        (FIX / "engine_cnv_sv" / "golden_cnv_synthetic.vcf", "cnv.vcf"),
        (FIX / "engine_cnv_sv" / "genes_grch38.tsv", "genes.tsv"),
        (FIX / "engine_cnv_sv" / "benign_regions_grch38.tsv", "benign.tsv"),
    ):
        (tmp_path / name).write_bytes(src.read_bytes())
    manifest: Dict[str, Any] = {
        "schema_version": wf.MANIFEST_SCHEMA,
        "sample_id": SAMPLE,
        "run_id": "SYNTH-WF-RUN",
        "assembly": "GRCh38",
        "reference": {"name": "GRCh38 (synthetic declaration)", "version": "test"},
        "ordered_layers": [
            "small_variant",
            "mitochondrial",
            "repeat_expansion",
            "copy_number_variant",
            "rna",
            "methylation",
        ],
        "layers": {
            "small_variant": {"results": "results.json", "qc_metrics": "qc_metrics.json", "vcf": "calls.vcf"},
            "mitochondrial": {
                "input": "chrM.mpileup",
                "input_format": "mpileup",
                "caller_config": _write(
                    tmp_path / "mt_caller.json",
                    {
                        "min_depth": 100,
                        "min_alt_reads": 10,
                        "min_heteroplasmy": 0.03,
                        "min_strand_alt_reads": 3,
                        "source": "SYNTHETIC engineering-test configuration",
                    },
                ),
                "qc_config": _write(
                    tmp_path / "mt_qc.json",
                    {"min_mean_depth": 500, "min_fraction_at_min_depth": 0.95, "source": "SYNTHETIC test QC"},
                ),
                "rcrs_fasta": str(RCRS_FASTA),
            },
            "repeat_expansion": {
                "vcf": "eh.vcf",
                "config": _write(
                    tmp_path / "repeat.json",
                    {
                        "read_length_bp": 150,
                        "read_length_source": "SYNTHETIC 2x150",
                        "min_locus_coverage": 20.0,
                        "min_locus_coverage_source": "SYNTHETIC placeholder",
                        "completion_attested_by": "test harness",
                    },
                ),
            },
            "copy_number_variant": {
                "vcf": "cnv.vcf",
                "genes_tsv": "genes.tsv",
                "benign_regions_tsv": "benign.tsv",
                "qc_metrics": _write(tmp_path / "cnv_qc.json", passing_qc()),
                "analysed_scope": _write(tmp_path / "cnv_scope.json", SCOPE),
                "completion_attested_by": "synthetic caller manifest (test)",
            },
            # rna: ordered, but its config file does not exist -> unavailable
            "rna": {"config": "missing_rna_config.json", "tissue": "fibroblast"},
        },
    }
    (tmp_path / "analysis_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def _run(run_dir: Path, **overrides: Any) -> Dict[str, Any]:
    raw = json.loads((run_dir / "analysis_manifest.json").read_text())
    raw.update(overrides)
    (run_dir / "analysis_manifest.json").write_text(json.dumps(raw))
    return wf.run_workflow(wf.load_manifest(run_dir / "analysis_manifest.json"))


def test_every_layer_has_a_valid_document_with_the_expected_state(run_dir: Path) -> None:
    result = _run(run_dir)
    docs = result["documents"]
    assert set(docs) == set(gr.ANALYSIS_TYPES)
    for t, doc in docs.items():
        assert gr.validate_document(doc) == [], t
        assert doc["sample_id"] == SAMPLE and doc["analysis_type"] == t
    states = {t: d["section_state"] for t, d in docs.items()}
    # engines ran on their synthetic inputs
    assert docs["small_variant"]["engine"]["name"] != wf.WORKFLOW_ENGINE["name"]
    assert docs["mitochondrial"]["engine"]["name"] != wf.WORKFLOW_ENGINE["name"]
    assert docs["repeat_expansion"]["engine"]["name"] != wf.WORKFLOW_ENGINE["name"]
    assert docs["copy_number_variant"]["engine"]["name"] != wf.WORKFLOW_ENGINE["name"]
    assert any(f["locus"]["pos"] == 3243 for f in docs["mitochondrial"]["findings"] if isinstance(f.get("locus"), dict))
    # not ordered -> not_tested
    assert states["structural_variant"] == gr.STATE_NOT_TESTED
    # ordered without inputs, or with a missing input -> unavailable, never negative
    assert states["methylation"] == gr.STATE_UNAVAILABLE
    assert states["rna"] == gr.STATE_UNAVAILABLE
    assert "ordered_but_no_inputs_supplied" in docs["methylation"]["unanalysed_scope"][0]["reason"]
    assert "input_missing:missing_rna_config.json" in docs["rna"]["unanalysed_scope"][0]["reason"]
    assert "not a negative result" in docs["rna"]["limitations"][0]


def test_engine_refusal_becomes_unavailable_with_the_reason(run_dir: Path) -> None:
    raw = json.loads((run_dir / "analysis_manifest.json").read_text())
    raw["layers"]["repeat_expansion"]["config"] = _write(run_dir / "bad_repeat.json", {"read_length_bp": 150})
    doc = _run(run_dir, layers=raw["layers"])["documents"]["repeat_expansion"]
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert doc["unanalysed_scope"][0]["reason"].startswith("engine_refused:TypeError")


def test_sample_identity_mismatch_is_refused_not_merged(run_dir: Path) -> None:
    doc = _run(run_dir, sample_id="ANOTHER_SAMPLE")["documents"]["small_variant"]
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert doc["sample_id"] == "ANOTHER_SAMPLE"


def test_mitochondrial_layer_refuses_grch37(run_dir: Path) -> None:
    doc = _run(run_dir, assembly="GRCh37")["documents"]["mitochondrial"]
    assert doc["section_state"] == gr.STATE_UNAVAILABLE
    assert "grch38_only" in doc["unanalysed_scope"][0]["reason"]


def test_failed_sample_qc_withholds_every_performed_layer(run_dir: Path) -> None:
    qc = _write(
        run_dir / "sample_qc.json",
        {"sample_id": SAMPLE, "verdict": "fail", "blocking_reasons": ["declared_sex_mismatch"]},
    )
    report = _run(run_dir, sample_qc={"document": qc})["unified_report"]
    assert report["sample_qc"] == {"verdict": "fail", "blocking_reasons": ["declared_sex_mismatch"]}
    for s in report["clinician_report"]["sections"]:
        if s["analysis_type"] in ("structural_variant", "roh", "aneuploidy"):
            assert s["presented_state"] == gr.STATE_NOT_TESTED
        else:
            assert s["presented_state"] == gr.STATE_UNAVAILABLE and s["findings"] == []
    for s in _run(run_dir, sample_qc={"document": qc}, review={"status": "released"})["unified_report"][
        "patient_report"
    ]["sections"]:
        assert s["presented_state"] in (gr.STATE_UNAVAILABLE, gr.STATE_NOT_TESTED)


@pytest.mark.parametrize(
    "doc", [None, {"sample_id": SAMPLE, "verdict": "maybe"}, {"sample_id": "OTHER", "verdict": "pass"}]
)
def test_unusable_sample_qc_counts_as_failed(run_dir: Path, doc: Any) -> None:
    name = "sample_qc.json"
    if doc is not None:
        _write(run_dir / name, doc)
    result = _run(run_dir, sample_qc={"document": name})
    assert result["sample_qc"]["verdict"] == "fail"
    assert result["unified_report"]["sample_qc"]["verdict"] == "fail"


def test_sample_qc_not_assessed_is_shown_but_does_not_block(run_dir: Path) -> None:
    qc = _write(run_dir / "sample_qc.json", {"sample_id": SAMPLE, "verdict": "not_assessed", "blocking_reasons": []})
    result = _run(run_dir, sample_qc={"document": qc})
    mt = next(
        s for s in result["unified_report"]["clinician_report"]["sections"] if s["analysis_type"] == "mitochondrial"
    )
    assert not mt.get("blocked_by_sample_qc")
    from report.unified_report import render_clinician_markdown

    assert "were not assessed" in render_clinician_markdown(result["unified_report"])


def test_research_layers_stay_research_only_and_patient_report_is_withheld_until_release(run_dir: Path) -> None:
    report = _run(run_dir)["unified_report"]
    by = {s["analysis_type"]: s for s in report["clinician_report"]["sections"]}
    assert by["mitochondrial"]["research_use_only"] is True
    assert by["small_variant"]["research_use_only"] is False
    assert report["patient_report"]["released"] is False and report["patient_report"]["sections"] == []
    released = _run(run_dir, review={"status": "released"})["unified_report"]["patient_report"]
    patient = {s["analysis_type"]: s for s in released["sections"]}
    # a technically tested layer never reaches the patient as a result
    assert patient["mitochondrial"]["presented_state"] == gr.STATE_UNAVAILABLE


def test_supplementary_sections_attach_to_the_small_variant_document(run_dir: Path) -> None:
    cfg = _write(
        run_dir / "mosaic.json",
        {"het_vaf_min": 0.3, "het_vaf_max": 0.7, "hom_vaf_min": 0.9, "min_depth": 10, "threshold_source": "SYNTHETIC"},
    )
    result = _run(run_dir, supplementary={"mosaicism": {"config": cfg}})
    doc = result["documents"]["small_variant"]
    assert gr.validate_document(doc) == []
    assert [s["analysis"] for s in doc["supplementary_sections"]] == ["mosaicism_flag"]
    assert result["supplementary_problems"] == []
    with pytest.raises(wf.ManifestError, match="unknown supplementary analysis 'aneuploidy'"):
        _run(run_dir, supplementary={"aneuploidy": {"assay_type": "wgs"}})  # now a registry layer, not a supplementary section


def test_cli_writes_a_checksummed_bundle(run_dir: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    out = tmp_path_factory.mktemp("bundle")
    assert wf.main(["--manifest", str(run_dir / "analysis_manifest.json"), "--out", str(out)]) == 0
    bundle = json.loads((out / "bundle_manifest.json").read_text())
    assert bundle["schema_version"] == wf.BUNDLE_SCHEMA
    names = {f["name"] for f in bundle["files"]}
    assert {f"{t}.json" for t in gr.ANALYSIS_TYPES} <= names
    assert {"unified_report.json", "clinician_report.md", "patient_report.md"} <= names
    for f in bundle["files"]:
        assert hashlib.sha256((out / f["name"]).read_bytes()).hexdigest() == f["sha256"]
    assert bundle["section_states"]["structural_variant"] == gr.STATE_NOT_TESTED
    assert "not available yet" in (out / "patient_report.md").read_text()


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda m: m.update(schema_version="other"), "schema_version"),
        (lambda m: m.update(assembly="hg19"), "assembly"),
        (lambda m: m.update(ordered_layers=["pharmacogenomics"]), "ordered_layers"),
        (lambda m: m["layers"].update(rna={"confg": "x"}), "unknown keys"),
        (lambda m: m["layers"].update(proteomics={}), "unknown layer"),
        (lambda m: m.update(supplementary={"upd": {}}), "unknown supplementary"),
        (lambda m: m.pop("reference"), "reference"),
        (lambda m: m.update(sample_qc={"doc": "x"}), "sample_qc"),
    ],
)
def test_invalid_manifests_are_refused(run_dir: Path, mutate: Any, message: str) -> None:
    raw = json.loads((run_dir / "analysis_manifest.json").read_text())
    mutate(raw)
    (run_dir / "analysis_manifest.json").write_text(json.dumps(raw))
    with pytest.raises(wf.ManifestError, match=message):
        wf.load_manifest(run_dir / "analysis_manifest.json")
    assert wf.main(["--manifest", str(run_dir / "analysis_manifest.json"), "--out", str(run_dir / "o")]) == 2


def _family_inputs(run_dir: Path) -> Dict[str, Any]:
    """The family engine's synthetic trio, with the proband renamed to this manifest's sample."""
    import importlib.util

    fam = FIX / "engine_family"
    spec = importlib.util.spec_from_file_location("engine_family_synth_wf", fam / "synth.py")
    assert spec is not None and spec.loader is not None
    synth = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(synth)
    (run_dir / "trio.ped").write_text((fam / "trio.ped").read_text().replace("CHILD", SAMPLE), encoding="utf-8")
    (run_dir / "trio.vcf").write_text((fam / "trio_multi.vcf").read_text().replace("CHILD", SAMPLE), encoding="utf-8")
    (run_dir / "genes.bed").write_bytes((fam / "genes.bed").read_bytes())
    cfg = _write(run_dir / "family.json", synth.config())
    return {"ped": "trio.ped", "vcf": "trio.vcf", "config": cfg, "gene_intervals": "genes.bed"}


def test_family_observations_attach_without_touching_findings(run_dir: Path) -> None:
    baseline = _run(run_dir)["documents"]["small_variant"]
    result = _run(run_dir, supplementary={"family": _family_inputs(run_dir)})
    assert result["supplementary_problems"] == []
    doc = result["documents"]["small_variant"]
    assert gr.validate_document(doc) == []
    (fam,) = [s for s in doc["supplementary_sections"] if s["analysis"] == "family_segregation"]
    assert fam["proband_id"] == SAMPLE and fam["applied_to_acmg_classification"] is False
    assert doc["findings"] == baseline["findings"] and doc["section_state"] == baseline["section_state"]


def test_family_with_missing_inputs_is_a_problem_not_a_section(run_dir: Path) -> None:
    inputs = _family_inputs(run_dir)
    del inputs["ped"]
    result = _run(run_dir, supplementary={"family": inputs})
    assert result["supplementary_problems"] == ["family:ped_missing"]
    inputs = _family_inputs(run_dir)
    inputs["vcfs"] = {"DAD": "trio.vcf"}
    result = _run(run_dir, supplementary={"family": inputs})
    assert result["supplementary_problems"] == ["family:vcf_and_vcfs_are_exclusive_and_vcfs_must_map_ped_ids"]


def _snv_gate(run_dir: Path, minimum: int) -> str:
    return _write(
        run_dir / f"sample_qc_cfg_{minimum}.json",
        {"metrics": {"snv_count": {"min": minimum, "required": True, "threshold_source": "SYNTHETIC test threshold"}}},
    )


def test_sample_qc_computed_in_the_workflow_gates_the_report(run_dir: Path) -> None:
    passed = _run(run_dir, sample_qc={"config": _snv_gate(run_dir, 1)})
    assert passed["sample_qc"]["schema_version"] == "geper-sample-qc/1"
    assert passed["sample_qc"]["verdict"] == "pass", passed["sample_qc"]["blocking_reasons"]
    assert passed["unified_report"]["sample_qc"]["verdict"] == "pass"

    failed = _run(run_dir, sample_qc={"config": _snv_gate(run_dir, 10**9)})
    assert failed["sample_qc"]["verdict"] == "fail"
    by = {s["analysis_type"]: s for s in failed["unified_report"]["clinician_report"]["sections"]}
    assert by["small_variant"].get("blocked_by_sample_qc")


def test_sample_qc_that_cannot_run_is_a_fail_never_a_pass(run_dir: Path) -> None:
    missing = _run(run_dir, sample_qc={"config": "absent.json"})
    assert missing["sample_qc"]["verdict"] == "fail"
    assert missing["sample_qc"]["blocking_reasons"][0].startswith("sample_qc_not_run:input_missing")
    bad = _run(run_dir, sample_qc={"config": _write(run_dir / "bad_cfg.json", {"metrics": {}, "x": 1})})
    assert bad["sample_qc"]["verdict"] == "fail"
    assert bad["sample_qc"]["blocking_reasons"][0].startswith("sample_qc_refused:")


def test_computed_sample_qc_is_written_to_the_bundle(run_dir: Path, tmp_path_factory: pytest.TempPathFactory) -> None:
    manifest = json.loads((run_dir / "analysis_manifest.json").read_text())
    manifest["sample_qc"] = {"config": _snv_gate(run_dir, 1)}
    (run_dir / "analysis_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    out = tmp_path_factory.mktemp("bundle_qc")
    assert wf.main(["--manifest", str(run_dir / "analysis_manifest.json"), "--out", str(out)]) == 0
    bundle = json.loads((out / "bundle_manifest.json").read_text())
    assert "sample_qc.json" in {f["name"] for f in bundle["files"]} and bundle["sample_qc_verdict"] == "pass"


@pytest.mark.parametrize(
    "block",
    [{"document": "x.json", "config": "c.json"}, {"vcf": "calls.vcf"}, {"config": "c.json", "threshold": 3}],
)
def test_malformed_sample_qc_block_is_refused(run_dir: Path, block: Dict[str, Any]) -> None:
    manifest = json.loads((run_dir / "analysis_manifest.json").read_text())
    manifest["sample_qc"] = block
    (run_dir / "analysis_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(wf.ManifestError):
        wf.load_manifest(run_dir / "analysis_manifest.json")


_SEX_REASON = "genetic_sex:sex_mismatch:declared=female:inferred=XY-consistent:possible_sample_swap"


def test_genetic_sex_is_not_displayed_by_default(run_dir: Path) -> None:
    from report.unified_report import render_clinician_markdown, render_patient_markdown

    qc = _write(
        run_dir / "qc_sex.json",
        {"sample_id": SAMPLE, "verdict": "fail", "blocking_reasons": [_SEX_REASON, "contamination:too_high"]},
    )
    result = _run(run_dir, sample_qc={"document": qc})
    reasons = result["unified_report"]["sample_qc"]["blocking_reasons"]
    assert result["unified_report"]["sample_qc"]["verdict"] == "fail"  # the gate still blocks
    assert reasons == [wf.GENETIC_SEX_WITHHELD, "contamination:too_high"]
    text = render_clinician_markdown(result["unified_report"]) + render_patient_markdown(result["unified_report"])
    assert "XY" not in text and "declared=female" not in text
    # the laboratory's own copy is untouched
    assert result["sample_qc"]["blocking_reasons"][0] == _SEX_REASON
    shown = _run(run_dir, sample_qc={"document": qc, "show_genetic_sex": True})
    assert shown["unified_report"]["sample_qc"]["blocking_reasons"][0] == _SEX_REASON
