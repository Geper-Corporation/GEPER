"""Bridge stage 3 (bridge/genomic_analysis.py + combined_pipeline.run_genomic_analysis).

Synthetic inputs only; nothing here is validation. What is pinned:
- the laboratory configuration is refused when malformed, never half-applied;
- Kim's extension artefacts are used only when their sealed sha256 still matches;
- without a laboratory configuration only the small-variant layer is ordered;
- a failure of this stage is recorded on the result and never raised (the small-variant report stays the output);
- end to end, the real workflow writes the bundle from a GEPER results file and a Kim work directory.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

from bridge import genomic_analysis as ga
from bridge.combined_pipeline import CombinedPipelineResult, run_genomic_analysis

REPO = Path(__file__).resolve().parents[2]
GEPER_ROOT = REPO / "geper"
SV_FIX = GEPER_ROOT / "tests" / "fixtures" / "engine_small_variant"
SAMPLE = "SYNTH_S1"  # the sample in synthetic_geper_results.json


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _kim_work_dir(tmp_path: Path, *, tamper: bool = False, mpileup_status: str = "produced") -> Path:
    work = tmp_path / "kim" / SAMPLE
    ext = work / "genomic_extensions"
    ext.mkdir(parents=True)
    (ext / "chrM.mpileup").write_text("chrM\t1\tG\t0\t\t\n", encoding="utf-8")
    (ext / "idxstats.tsv").write_text("chr1\t248956422\t100\t0\n*\t0\t0\t0\n", encoding="utf-8")
    artifacts = []
    for role, name, status in (
        ("chrm_mpileup", "chrM.mpileup", mpileup_status),
        ("idxstats", "idxstats.tsv", "produced"),
    ):
        artifacts.append(
            {
                "role": role,
                "path": name,
                "status": status,
                "reason": None if status == "produced" else "synthetic failure",
                "sha256": _sha(ext / name),
            }
        )
    (ext / "extensions_manifest.json").write_text(
        json.dumps({"schema": ga.EXTENSIONS_SCHEMA, "artifacts": artifacts}), encoding="utf-8"
    )
    if tamper:
        (ext / "chrM.mpileup").write_text("chrM\t1\tG\t9\t,,,,,,,,,\t#########\n", encoding="utf-8")
    (work / "checkpoint.json").write_text(
        json.dumps({"run_id": "SYNTH-BRIDGE-RUN", "input_manifest": {"reference_sha256": "0" * 64}}), encoding="utf-8"
    )
    return work


def _lab_config(tmp_path: Path, body: Dict[str, Any]) -> str:
    path = tmp_path / "lab" / "lab.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict({"schema_version": ga.LAB_CONFIG_SCHEMA}, **body)), encoding="utf-8")
    return str(path)


# --- laboratory configuration ---------------------------------------------------------------------------------------


def test_lab_config_paths_become_absolute_and_default_orders_small_variant_only(tmp_path: Path) -> None:
    lab = ga.load_lab_config(
        _lab_config(
            tmp_path,
            {
                "layers": {"mitochondrial": {"caller_config": "c.json", "qc_config": "q.json", "rcrs_fasta": "r.fa"}},
                "supplementary": {"roh": {"assay_type": "wgs", "config": "roh.json"}},
            },
        )
    )
    assert lab["ordered_layers"] == ["small_variant"]
    assert lab["layers"]["mitochondrial"]["caller_config"] == str((tmp_path / "lab" / "c.json").resolve())
    assert lab["supplementary"]["roh"]["assay_type"] == "wgs"
    assert Path(lab["supplementary"]["roh"]["config"]).is_absolute()


@pytest.mark.parametrize(
    "body",
    [
        {"schema_version": "something-else/1"},
        {"unexpected": 1},
        {"ordered_layers": "small_variant"},
        {"layers": {"copy_number_variant": {"vcf": "x.vcf"}}},
        {"layers": {"mitochondrial": {"threshold": 0.1}}},
        {"supplementary": {"telepathy": {}}},
        {"supplementary": {"aneuploidy": {"cutoff": 3}}},
        {"sample_qc": {"document": "qc.json", "extra": 1}},
        {"layers": {"mitochondrial": {"caller_config": ""}}},
    ],
)
def test_malformed_lab_config_is_refused(tmp_path: Path, body: Dict[str, Any]) -> None:
    with pytest.raises(ga.LabConfigError):
        ga.load_lab_config(_lab_config(tmp_path, body))


def test_unreadable_lab_config_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ga.LabConfigError):
        ga.load_lab_config(str(tmp_path / "absent.json"))


# --- Kim extension artefacts ----------------------------------------------------------------------------------------


def test_verified_artifacts_accept_matching_checksums(tmp_path: Path) -> None:
    found, problems = ga.verified_extension_artifacts(str(_kim_work_dir(tmp_path)))
    assert set(found) == {"chrm_mpileup", "idxstats"}
    assert problems == []


def test_checksum_mismatch_drops_the_artifact(tmp_path: Path) -> None:
    found, problems = ga.verified_extension_artifacts(str(_kim_work_dir(tmp_path, tamper=True)))
    assert "chrm_mpileup" not in found
    assert "chrm_mpileup:sha256_mismatch" in problems


def test_not_produced_artifact_is_a_problem_not_an_input(tmp_path: Path) -> None:
    found, problems = ga.verified_extension_artifacts(str(_kim_work_dir(tmp_path, mpileup_status="failed")))
    assert "chrm_mpileup" not in found
    assert any(p.startswith("chrm_mpileup:failed") for p in problems)


def test_missing_extensions_manifest_is_reported(tmp_path: Path) -> None:
    found, problems = ga.verified_extension_artifacts(str(tmp_path))
    assert found == {} and problems == ["genomic_extensions_manifest_missing"]


def test_artifact_path_escaping_the_extensions_directory_is_refused(tmp_path: Path) -> None:
    work = _kim_work_dir(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    mpath = work / "genomic_extensions" / "extensions_manifest.json"
    manifest = json.loads(mpath.read_text())
    manifest["artifacts"][0].update(path="../../../outside.txt", sha256=_sha(outside))
    mpath.write_text(json.dumps(manifest), encoding="utf-8")
    found, problems = ga.verified_extension_artifacts(str(work))
    assert "chrm_mpileup" not in found and "chrm_mpileup:artifact_missing" in problems


# --- manifest assembly ----------------------------------------------------------------------------------------------


def _build(tmp_path: Path, lab: Any, work: Path, case: Any = None) -> Any:
    tmp_path.mkdir(parents=True, exist_ok=True)
    results = tmp_path / "geper_results.json"
    results.write_text("{}", encoding="utf-8")
    vcf = tmp_path / "in.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n", encoding="utf-8")
    return ga.build_analysis_manifest(
        sample_id=SAMPLE,
        run_id="R1",
        assembly="GRCh38",
        reference={"name": "ref.fa", "version": "GRCh38", "fasta_sha256": None},
        geper_results_json=str(results),
        geper_vcf=str(vcf),
        qc_metrics_json=str(tmp_path / "absent_qc.json"),
        caller_manifest=None,
        kim_work_dir=str(work),
        lab_config=lab,
        case_inputs=case,
    )


def test_without_lab_config_only_small_variant_is_ordered(tmp_path: Path) -> None:
    manifest, _ = _build(tmp_path, None, _kim_work_dir(tmp_path))
    assert manifest["ordered_layers"] == ["small_variant"]
    assert set(manifest["layers"]) == {"small_variant"}
    assert manifest["supplementary"] == {}
    assert "qc_metrics" not in manifest["layers"]["small_variant"]  # absent file is not passed on
    assert "fasta_sha256" not in manifest["reference"]  # empty values are dropped
    assert manifest["schema_version"] == ga.ANALYSIS_MANIFEST_SCHEMA


def test_mito_layer_only_when_configured_and_artifact_verifies(tmp_path: Path) -> None:
    lab = ga.load_lab_config(
        _lab_config(
            tmp_path,
            {
                "ordered_layers": ["small_variant", "mitochondrial"],
                "layers": {"mitochondrial": {"caller_config": "c.json", "qc_config": "q.json"}},
                "supplementary": {
                    "aneuploidy": {"config": "a.json", "assay_type": "wgs"},
                    "roh": {"assay_type": "wgs"},
                },
            },
        )
    )
    ok, _ = _build(tmp_path / "ok", lab, _kim_work_dir(tmp_path / "ok"))
    assert ok["layers"]["mitochondrial"]["input_format"] == "mpileup"
    assert ok["layers"]["aneuploidy"]["idxstats"].endswith("idxstats.tsv")
    assert ok["layers"]["roh"]["vcf"].endswith("in.vcf")

    bad, problems = _build(tmp_path / "bad", lab, _kim_work_dir(tmp_path / "bad", tamper=True))
    # Ordered but without a verified input: the workflow will report it unavailable, never absent or negative.
    assert "mitochondrial" in bad["ordered_layers"] and "mitochondrial" not in bad["layers"]
    assert "chrm_mpileup:sha256_mismatch" in problems


# --- run_genomic_analysis -------------------------------------------------------------------------------------------


def _result(tmp_path: Path, work: Path, results_json: Path) -> CombinedPipelineResult:
    out = tmp_path / "geper_out"
    out.mkdir(exist_ok=True)
    result = CombinedPipelineResult(sample_id=SAMPLE)
    result.kim_work_dir = str(work)
    result.geper_output_dir = str(out)
    result.geper_results_json = str(results_json)
    return result


def test_failure_is_recorded_not_raised(tmp_path: Path) -> None:
    work = _kim_work_dir(tmp_path)
    result = _result(tmp_path, work, tmp_path / "results.json")
    run_genomic_analysis(
        result,
        kim_output_dir=str(tmp_path / "kim"),
        sample_id=SAMPLE,
        assembly="GRCh38",
        reference_fasta=None,
        geper_vcf=str(tmp_path / "in.vcf"),
        qc_metrics_json=None,
        caller_manifest=None,
        geper_root=GEPER_ROOT,
        geper_python=sys.executable,
        lab_analysis_config=str(tmp_path / "missing_lab.json"),
    )
    assert result.genomic_results_dir is None
    assert result.genomic_results_error and "laboratory analysis configuration" in result.genomic_results_error


def test_missing_run_id_is_recorded(tmp_path: Path) -> None:
    work = _kim_work_dir(tmp_path)
    (work / "checkpoint.json").write_text("{}", encoding="utf-8")
    result = _result(tmp_path, work, tmp_path / "results.json")
    run_genomic_analysis(
        result,
        kim_output_dir=str(tmp_path / "kim"),
        sample_id=SAMPLE,
        assembly="GRCh38",
        reference_fasta=None,
        geper_vcf=str(tmp_path / "in.vcf"),
        qc_metrics_json=None,
        caller_manifest=None,
        geper_root=GEPER_ROOT,
        geper_python=sys.executable,
        lab_analysis_config=None,
    )
    assert result.genomic_results_dir is None and "run_id" in str(result.genomic_results_error)


def test_end_to_end_bundle_from_real_workflow(tmp_path: Path) -> None:
    work = _kim_work_dir(tmp_path)
    results = tmp_path / "geper_results.json"
    results.write_bytes((SV_FIX / "synthetic_geper_results.json").read_bytes())
    vcf = tmp_path / "calls.vcf"
    vcf.write_bytes((SV_FIX / "synthetic_calls.vcf").read_bytes())
    lab = _lab_config(
        tmp_path,
        {
            "ordered_layers": ["small_variant", "mitochondrial"],
            # No mitochondrial configuration: ordered, so it must surface as unavailable rather than vanish.
        },
    )
    result = _result(tmp_path, work, results)
    run_genomic_analysis(
        result,
        kim_output_dir=str(tmp_path / "kim"),
        sample_id=SAMPLE,
        assembly="GRCh38",
        reference_fasta=None,
        geper_vcf=str(vcf),
        qc_metrics_json=None,
        caller_manifest=None,
        geper_root=GEPER_ROOT,
        geper_python=sys.executable,
        lab_analysis_config=lab,
    )
    assert result.genomic_results_error is None, result.genomic_results_error
    out = Path(str(result.genomic_results_dir))
    bundle = json.loads((out / "bundle_manifest.json").read_text())
    for entry in bundle["files"]:
        assert _sha(out / entry["name"]) == entry["sha256"]
    small = json.loads((out / "small_variant.json").read_text())
    # No Kim caller manifest supplied here, so caller completion is not attested and the layer is fail-closed.
    assert small["completion"]["status"] == "not_attested"
    assert bundle["section_states"]["small_variant"] == "unavailable"
    mito = json.loads((out / "mitochondrial.json").read_text())
    assert mito["completion"]["status"] == "failed"  # ordered, no inputs -> unavailable, never negative
    report = json.loads((out / "unified_report.json").read_text())
    assert report["sample_qc"]["verdict"] == "not_supplied"
    assert (tmp_path / "geper_out" / "analysis_manifest.json").is_file()


def test_sample_qc_config_is_computed_from_geper_vcf_and_kim_idxstats(tmp_path: Path) -> None:
    lab = ga.load_lab_config(_lab_config(tmp_path, {"sample_qc": {"config": "qc.json", "fingerprint_panel": "p.tsv"}}))
    manifest, _ = _build(tmp_path, lab, _kim_work_dir(tmp_path))
    qc = manifest["sample_qc"]
    assert qc["vcf"].endswith("in.vcf") and qc["idxstats"].endswith("idxstats.tsv")
    assert Path(qc["config"]).is_absolute() and Path(qc["fingerprint_panel"]).is_absolute()


@pytest.mark.parametrize(
    "block", [{"document": "d.json", "config": "c.json"}, {"fingerprint_panel": "p.tsv"}, {"config": "c", "ped": "f"}]
)
def test_malformed_sample_qc_lab_block_is_refused(tmp_path: Path, block: Dict[str, Any]) -> None:
    with pytest.raises(ga.LabConfigError):
        ga.load_lab_config(_lab_config(tmp_path, {"sample_qc": block}))


# ── per-case inputs ──────────────────────────────────────────────────────────────────────────────────────────────────────


def _case_file(tmp_path: Path, body: Dict[str, Any]) -> str:
    path = tmp_path / "case" / "case.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body), encoding="utf-8")
    return str(path)


def test_case_inputs_resolve_relative_to_the_case_file_and_must_exist(tmp_path: Path) -> None:
    (tmp_path / "case").mkdir()
    (tmp_path / "case" / "s.idxstats").write_text("chr1\t1\t1\t0\n", encoding="utf-8")
    case = ga.load_case_inputs(
        _case_file(
            tmp_path, {"declared_sex": "unknown", "files": {"idxstats": "s.idxstats"}, "ordered_layers": ["rna"]}
        )
    )
    assert case["declared_sex"] is None  # "unknown" and absent both mean not recorded
    assert case["files"]["idxstats"] == str((tmp_path / "case" / "s.idxstats").resolve())
    assert case["ordered_layers"] == ["rna"]
    with pytest.raises(ga.CaseInputError, match="file not found"):
        ga.load_case_inputs(_case_file(tmp_path, {"files": {"ped": "absent.ped"}}))


@pytest.mark.parametrize(
    "body",
    [
        {"nope": 1},
        {"ordered_layers": ["telepathy"]},
        {"declared_sex": "x"},
        {"files": {"idxstats": "s.vcf"}},
        {"files": {"family_vcf": "j.vcf"}, "parent_vcfs": {"P": "p.vcf"}},
    ],
)
def test_malformed_case_inputs_are_refused(tmp_path: Path, body: Dict[str, Any]) -> None:
    (tmp_path / "case").mkdir()
    for n in ("s.vcf", "j.vcf", "p.vcf"):
        (tmp_path / "case" / n).write_text("x", encoding="utf-8")
    with pytest.raises(ga.CaseInputError):
        ga.load_case_inputs(_case_file(tmp_path, body))


def test_case_inputs_feed_the_manifest_family_sample_qc_and_orders(tmp_path: Path) -> None:
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    for n in ("trio.ped", "dad.vcf", "mom.vcf", "s.idxstats", "fp.json"):
        (case_dir / n).write_text("x", encoding="utf-8")
    case = ga.load_case_inputs(
        _case_file(
            tmp_path,
            {
                "ordered_layers": ["small_variant", "rna"],
                "declared_sex": "female",
                "files": {"ped": "trio.ped", "idxstats": "s.idxstats", "expected_fingerprint": "fp.json"},
                "parent_vcfs": {"DAD": "dad.vcf", "MOM": "mom.vcf"},
            },
        )
    )
    lab = ga.load_lab_config(
        _lab_config(
            tmp_path,
            {
                "supplementary": {
                    "family": {"config": "fam.json"},
                    "aneuploidy": {"config": "a.json", "assay_type": "wgs"},
                },
                "sample_qc": {"config": "qc.json"},
            },
        )
    )
    manifest, problems = _build(tmp_path / "w", lab, tmp_path / "no_kim", case=case)
    assert manifest["ordered_layers"] == ["small_variant", "rna"]  # the case's order overrides the laboratory default
    fam = manifest["supplementary"]["family"]
    assert fam["ped"].endswith("trio.ped") and set(fam["vcfs"]) == {SAMPLE, "DAD", "MOM"}
    assert manifest["layers"]["aneuploidy"]["idxstats"].endswith("s.idxstats")  # case file when Kim has none
    qc = manifest["sample_qc"]
    assert (
        qc["declared_sex"] == "female"
        and qc["ped"].endswith("trio.ped")
        and qc["expected_fingerprint"].endswith("fp.json")
    )
    assert "rna:no_production_input_source" in problems


def test_family_without_a_pedigree_or_any_parental_file_is_a_problem_not_a_section(tmp_path: Path) -> None:
    lab = ga.load_lab_config(_lab_config(tmp_path, {"supplementary": {"family": {"config": "fam.json"}}}))
    manifest, problems = _build(tmp_path / "a", lab, tmp_path / "none")
    assert "family" not in manifest["supplementary"] and "family:ped_not_supplied" in problems
    (tmp_path / "ped.ped").write_text("x", encoding="utf-8")
    case = {
        "ordered_layers": None,
        "declared_sex": None,
        "files": {"ped": str(tmp_path / "ped.ped")},
        "parent_vcfs": {},
    }
    manifest, problems = _build(tmp_path / "b", lab, tmp_path / "none", case=case)
    assert "family" not in manifest["supplementary"] and "family:no_parental_or_joint_vcf" in problems
