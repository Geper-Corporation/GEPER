"""geper/engines/sample_qc end to end: ``run_sample_qc`` -> ``geper-sample-qc/1``; verdict rule, validation, digest, no
findings, refusals and a performance check. SYNTHETIC data only; thresholds are TEST-ONLY."""

from __future__ import annotations

import copy
import json
import pathlib
import time
from typing import Any, Dict, List, Optional, Sequence

import pytest

from engines.sample_qc import SCHEMA_VERSION, SampleQcRefusal, make_fingerprint, run_sample_qc, validate_sample_qc
from engines.sample_qc.config import METRIC_NAMES, ConfigError, SampleQcConfig
from engines.sample_qc.engine import overall_verdict
from shared import genomic_result as gr
from tests.test_engine_sample_qc_support import FIXTURES, full_cfg, sv


def run(
    tmp: pathlib.Path,
    *,
    sex: str = "XX",
    declared: Optional[str] = "female",
    contamination: float = 0.0,
    cfg: Optional[Dict[str, Any]] = None,
    idx: bool = True,
    seed: int = 7,
    **kw: Any,
) -> Dict[str, Any]:
    vcf = kw.pop("vcf_path", None) or sv.write_vcf(
        str(tmp / f"S1_{sex}_{contamination}.vcf.gz"),
        sv.single_sample(sex=sex, n_auto=8000, contamination=contamination, error=0.0, seed=seed),
        include_hom_ref=False,
    )
    idx_path = None
    if idx:
        idx_path = tmp / "S1.idxstats"
        idx_path.write_text(sv.idxstats(sex=sex), encoding="utf-8")
    return run_sample_qc(
        sample_id=kw.pop("sample_id", "S1"),
        run_id="RUN-1",
        assembly="GRCh38",
        reference="GRCh38_no_alt.fa (SYNTHETIC test label)",
        vcf_path=vcf,
        idxstats_path=str(idx_path) if idx_path else None,
        config=full_cfg() if cfg is None else cfg,
        declared_sex=declared,
        **kw,
    )


def metric(doc: Dict[str, Any], name: str) -> Dict[str, Any]:
    return next(m for m in doc["metrics"] if m["name"] == name)


def test_clean_sample_passes_and_document_is_valid(tmp_path: pathlib.Path) -> None:
    doc = run(tmp_path)
    assert validate_sample_qc(doc) == []
    assert doc["schema_version"] == SCHEMA_VERSION == "geper-sample-qc/1"
    assert doc["verdict"] == "pass" and doc["blocking_reasons"] == []
    assert [m["name"] for m in doc["metrics"]] == list(METRIC_NAMES)
    assert {i["role"] for i in doc["inputs"]} == {"vcf", "idxstats"}
    assert doc["digest_sha256"] == gr.document_digest(doc)
    assert doc["limitations"]
    json.dumps(doc)  # JSON-serialisable


def test_document_carries_no_findings_and_no_section_state(tmp_path: pathlib.Path) -> None:
    doc = run(tmp_path)
    flat = json.dumps(doc)
    for forbidden in ('"findings"', '"section_state"', '"call_status"', '"negative"'):
        assert forbidden not in flat
    bad = copy.deepcopy(doc)
    bad["findings"] = []
    bad["digest_sha256"] = gr.document_digest(bad)
    assert "forbidden_key:findings" in validate_sample_qc(bad)


def test_contaminated_sample_fails_with_reason(tmp_path: pathlib.Path) -> None:
    doc = run(tmp_path, contamination=0.08)
    assert doc["verdict"] == "fail"
    assert any(r.startswith("contamination:contamination_estimate_above_max") for r in doc["blocking_reasons"])
    assert metric(doc, "contamination")["value"] == pytest.approx(0.08, rel=0.2)
    assert validate_sample_qc(doc) == []


def test_sex_swap_fails(tmp_path: pathlib.Path) -> None:
    doc = run(tmp_path, sex="XY", declared="female")
    assert doc["verdict"] == "fail"
    assert any(r.startswith("genetic_sex:sex_mismatch") for r in doc["blocking_reasons"])


def test_required_metric_not_assessed_blocks(tmp_path: pathlib.Path) -> None:
    # genetic_sex is required; with no declared sex it is not assessed, so the sample is not_assessed, never pass.
    doc = run(tmp_path, declared=None)
    assert doc["verdict"] == "not_assessed"
    assert doc["blocking_reasons"] == [
        "required_metric_not_assessed:genetic_sex:declared_sex_not_supplied:nothing_to_compare"
    ]
    assert validate_sample_qc(doc) == []


def test_missing_optional_inputs_never_pass(tmp_path: pathlib.Path) -> None:
    cfg = full_cfg()
    cfg["metrics"]["fingerprint"]["required"] = True
    doc = run(tmp_path, cfg=cfg)
    assert doc["verdict"] == "not_assessed"
    assert any(r.startswith("required_metric_not_assessed:fingerprint") for r in doc["blocking_reasons"])
    assert metric(doc, "relatedness")["verdict"] == "not_assessed"


def test_empty_config_is_not_assessed_not_pass(tmp_path: pathlib.Path) -> None:
    doc = run(tmp_path, cfg={"metrics": {}})
    assert doc["verdict"] == "not_assessed" and doc["blocking_reasons"] == ["no_metric_assessed"]
    assert all(m["verdict"] == "not_assessed" for m in doc["metrics"])


def test_empty_vcf_is_not_assessed(tmp_path: pathlib.Path) -> None:
    p = tmp_path / "empty.vcf"
    p.write_text("##fileformat=VCFv4.2\n##SYNTHETIC=test\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n")
    doc = run(tmp_path, vcf_path=str(p), idx=False, cfg=full_cfg(snv_count=None))
    assert doc["verdict"] == "not_assessed"
    assert all(m["verdict"] == "not_assessed" for m in doc["metrics"])


@pytest.mark.parametrize(
    "metrics, expected",
    [
        ([("a", "pass", False), ("b", "fail", False)], "fail"),
        ([("a", "pass", True), ("b", "not_assessed", True)], "not_assessed"),
        ([("a", "pass", True), ("b", "not_assessed", False)], "pass"),
        ([("a", "not_assessed", False)], "not_assessed"),
        ([("a", "fail", False), ("b", "not_assessed", True)], "fail"),
    ],
)
def test_overall_verdict_rule(metrics: Sequence[tuple], expected: str) -> None:
    ms: List[Dict[str, Any]] = [{"name": n, "verdict": v, "required": r, "reasons": ["x"]} for n, v, r in metrics]
    assert overall_verdict(ms)[0] == expected


def test_validation_detects_tampering(tmp_path: pathlib.Path) -> None:
    doc = run(tmp_path)
    t = copy.deepcopy(doc)
    t["verdict"] = "fail"
    assert "digest_mismatch" in validate_sample_qc(t)
    t["digest_sha256"] = gr.document_digest(t)
    assert any(e.startswith("verdict_inconsistent_with_metrics") for e in validate_sample_qc(t))
    t = copy.deepcopy(doc)
    t["metrics"] = t["metrics"][:-1]
    t["digest_sha256"] = gr.document_digest(t)
    assert any(e.startswith("metrics:names_must_be_exactly") for e in validate_sample_qc(t))
    t = copy.deepcopy(doc)
    t["inputs"][0]["sha256"] = "abc"
    t["digest_sha256"] = gr.document_digest(t)
    assert "inputs[0]:sha256_invalid" in validate_sample_qc(t)
    assert validate_sample_qc([]) == ["document_not_a_mapping"]
    assert validate_sample_qc({})[0] == "missing:schema_version"


def test_inputs_are_hashed(tmp_path: pathlib.Path) -> None:
    import hashlib

    doc = run(tmp_path)
    vcf = next(i for i in doc["inputs"] if i["role"] == "vcf")
    path = tmp_path / vcf["name"]
    assert vcf["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert vcf["size_bytes"] == path.stat().st_size


def test_fingerprint_and_ped_end_to_end(tmp_path: pathlib.Path) -> None:
    sites, g = sv.family(seed=202, n_sites=6000)
    trio = {k: g[k] for k in ("F", "M", "C1")}
    joint = sv.write_vcf(str(tmp_path / "trio.vcf.gz"), sv.joint(trio, sites))
    panel = tmp_path / "panel.tsv"
    panel.write_text(sv.panel_text(sites[:100], "GRCh38"), encoding="utf-8")
    c1_only = sv.write_vcf(str(tmp_path / "c1.vcf"), sv.joint({"C1": g["C1"]}, sites))
    fp_path = tmp_path / "C1.fingerprint.tsv"
    make_fingerprint(vcf_path=c1_only, panel_path=str(panel), sample_id="C1", assembly="GRCh38", out_path=str(fp_path))
    ped = tmp_path / "trio.ped"
    ped.write_text("# SYNTHETIC\nf F 0 0 1 1\nf M 0 0 2 1\nf C1 F M 2 2\n", encoding="utf-8")
    cfg = full_cfg(genetic_sex=None, contamination=None, titv_ratio=None)
    doc = run(
        tmp_path,
        vcf_path=joint,
        idx=False,
        sample_id="C1",
        cfg=cfg,
        fingerprint_panel_path=str(panel),
        expected_fingerprint_path=str(fp_path),
        ped_path=str(ped),
    )
    assert validate_sample_qc(doc) == []
    assert doc["vcf_sample_column"] == "C1"
    assert metric(doc, "fingerprint")["verdict"] == "pass"
    rel = metric(doc, "relatedness")
    assert rel["verdict"] == "pass" and rel["value"]["pairs_compared"] == 3
    assert doc["verdict"] == "pass"
    # The same run against another sample's expected fingerprint and a pedigree naming the wrong father fails.
    other = tmp_path / "F.fingerprint.tsv"
    f_only = sv.write_vcf(str(tmp_path / "f.vcf"), sv.joint({"F": g["F"]}, sites))
    make_fingerprint(vcf_path=f_only, panel_path=str(panel), sample_id="F", assembly="GRCh38", out_path=str(other))
    ped.write_text("# SYNTHETIC\nf F 0 0 1 1\nf M 0 0 2 1\nf C1 0 M 2 2\n", encoding="utf-8")
    doc = run(
        tmp_path,
        vcf_path=joint,
        idx=False,
        sample_id="C1",
        cfg=cfg,
        fingerprint_panel_path=str(panel),
        expected_fingerprint_path=str(other),
        ped_path=str(ped),
    )
    assert doc["verdict"] == "fail"
    assert any(r.startswith("fingerprint:fingerprint_concordance_below_min") for r in doc["blocking_reasons"])
    assert any(r.startswith("relatedness:relationship_mismatch:F~C1") for r in doc["blocking_reasons"])


def test_related_single_sample_vcfs(tmp_path: pathlib.Path) -> None:
    sites, g = sv.family(seed=303, n_sites=6000)
    paths = {k: sv.write_vcf(str(tmp_path / f"{k}.vcf.gz"), sv.joint({k: g[k]}, sites)) for k in ("F", "M", "C1", "C2")}
    ped = tmp_path / "fam.ped"
    ped.write_text("# SYNTHETIC\nf F 0 0 1 1\nf M 0 0 2 1\nf C1 F M 2 2\nf C2 F M 1 1\n", encoding="utf-8")
    cfg = full_cfg(genetic_sex=None, contamination=None, titv_ratio=None)
    doc = run(
        tmp_path,
        vcf_path=paths["C1"],
        idx=False,
        sample_id="C1",
        cfg=cfg,
        ped_path=str(ped),
        related_vcf_paths=[paths["F"], paths["M"], paths["C2"]],
    )
    rel = metric(doc, "relatedness")
    assert rel["verdict"] == "pass" and rel["value"]["pairs_compared"] == 6
    assert sum(1 for i in doc["inputs"] if i["role"] == "related_vcf") == 3
    assert validate_sample_qc(doc) == []
    with pytest.raises(SampleQcRefusal):
        run(tmp_path, vcf_path=paths["C1"], idx=False, sample_id="C1", cfg=cfg, related_vcf_paths=[paths["C1"]])


@pytest.mark.parametrize(
    "kw, code",
    [
        ({"sample_id": "NOPE"}, "sample_not_in_multi_sample_vcf"),
        ({"declared": "maybe"}, "declared_sex_unrecognised"),
    ],
)
def test_refusals(tmp_path: pathlib.Path, kw: Dict[str, Any], code: str) -> None:
    sites, g = sv.family(seed=1, n_sites=50)
    multi = sv.write_vcf(str(tmp_path / "m.vcf"), sv.joint({k: g[k] for k in ("F", "M")}, sites))
    args: Dict[str, Any] = {"vcf_path": multi, "idx": False, "sample_id": "F"}
    if "declared" in kw:
        args["declared"] = kw.pop("declared")
    args.update(kw)
    with pytest.raises(SampleQcRefusal) as exc:
        run(tmp_path, **args)
    assert exc.value.reasons[0].startswith(code)


def test_refuses_bad_assembly_config_and_missing_files(tmp_path: pathlib.Path) -> None:
    vcf = str(FIXTURES / "malformed_short_record.vcf")
    common: Dict[str, Any] = {
        "sample_id": "S1",
        "run_id": "R",
        "reference": "ref",
        "vcf_path": vcf,
        "config": full_cfg(),
    }
    with pytest.raises(SampleQcRefusal):
        run_sample_qc(assembly="hg19", **common)
    with pytest.raises(SampleQcRefusal) as exc:
        run_sample_qc(assembly="GRCh38", **common)
    assert exc.value.reasons[0].startswith("vcf_record_malformed")
    with pytest.raises(SampleQcRefusal):
        run_sample_qc(assembly="GRCh38", idxstats_path=str(tmp_path / "missing.txt"), **common)
    with pytest.raises(ConfigError):
        run_sample_qc(assembly="GRCh38", **{**common, "config": {"metrics": {}, "x": 1}})
    with pytest.raises(SampleQcRefusal):
        run_sample_qc(assembly="GRCh38", **{**common, "run_id": " "})


def test_config_object_and_mapping_give_the_same_document(tmp_path: pathlib.Path) -> None:
    a = run(tmp_path)
    b = run(tmp_path, cfg=SampleQcConfig.from_mapping(full_cfg()))  # type: ignore[arg-type]
    assert a == b


def test_performance_streaming(tmp_path: pathlib.Path) -> None:
    """200,000-record gzip VCF through every per-sample metric in one pass. The 1,000,000-record measurement is reported in
    docs/engines/SAMPLE_QC_ENGINE.md (kept out of the test suite for run time)."""
    v = sv.single_sample(n_auto=196000, n_x=3000, n_par=1000, seed=9)
    path = sv.write_vcf(str(tmp_path / "big.vcf.gz"), v)
    start = time.perf_counter()
    doc = run(tmp_path, vcf_path=path)
    elapsed = time.perf_counter() - start
    assert doc["vcf_scans"][0]["records"] == 200000
    assert validate_sample_qc(doc) == []
    assert elapsed < 30.0, elapsed
