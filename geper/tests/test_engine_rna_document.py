"""RNA engine: files -> geper-genomic-result/1 document. Golden synthetic fixture, fail-closed rules, refusals, boundaries.

Golden: geper/tests/fixtures/engine_rna/golden_document.json (SYNTHETIC; regenerate deliberately with
GEPER_REGEN_RNA_GOLDEN=1 after an intended change, and review the diff).
"""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict

import pytest

from engines.rna import RnaConfig, RnaInputError, run_rna_analysis
from shared import analysis_registry as ar
from shared import genomic_result as gr

FIX = Path(__file__).resolve().parent / "fixtures" / "engine_rna"
GOLDEN = FIX / "golden_document.json"
ENGINE_DIR = Path(__file__).resolve().parent.parent / "engines" / "rna"
CFG = RnaConfig.engineering_defaults()
FOCUS = [
    {"variant_id": "V1", "chrom": "chr1", "pos": 2050},
    {"variant_id": "V2", "chrom": "3", "pos": 30050},
    {"variant_id": "V3", "chrom": "chr2", "pos": 5050},
]


def _kwargs(**over: Any) -> Dict[str, Any]:
    kw: Dict[str, Any] = dict(
        sample_id="SYNTH-S1",
        run_id="SYNTH-R1",
        tissue="whole blood",
        assembly="GRCh38",
        reference={"name": "GRCh38", "version": "GRCh38_no_alt_analysis_set (synthetic test)"},
        config=CFG,
        annotation_gtf=FIX / "annotation.gtf",
        annotation_info={"name": "SYNTHETIC test annotation", "version": "1", "assembly": "GRCh38"},
        star_log_final=FIX / "Log.final.out",
        sj_out_tab=FIX / "SJ.out.tab",
        counts_matrix=FIX / "counts.tsv",
        patient_sample="PATIENT_SYNTH",
        arriba_fusions=FIX / "fusions.tsv",
        focus_variants=FOCUS,
        tool_versions={"STAR": "2.7.11b (synthetic)", "Arriba": "2.4.0 (synthetic)"},
    )
    kw.update(over)
    return kw


def _doc(**over: Any) -> Dict[str, Any]:
    return run_rna_analysis(**_kwargs(**over))


# ── golden ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def _lf_copies(tmp_path: Path) -> Dict[str, Any]:
    """Fixture copies with LF line endings, so input sha256 values (and the golden digest) do not depend on a Windows
    checkout's core.autocrlf conversion."""
    out: Dict[str, Any] = {}
    for key, name in (
        ("annotation_gtf", "annotation.gtf"),
        ("sj_out_tab", "SJ.out.tab"),
        ("star_log_final", "Log.final.out"),
        ("counts_matrix", "counts.tsv"),
        ("arriba_fusions", "fusions.tsv"),
    ):
        text = (FIX / name).read_bytes().replace(b"\r\n", b"\n")
        (tmp_path / name).write_bytes(text)
        out[key] = tmp_path / name
    return out


def test_golden_document(tmp_path: Path) -> None:
    doc = _doc(**_lf_copies(tmp_path))
    if os.environ.get("GEPER_REGEN_RNA_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert json.loads(json.dumps(doc)) == json.loads(GOLDEN.read_text(encoding="utf-8"))


def test_full_document_validates_and_is_uncertain() -> None:
    doc = _doc()
    assert gr.validate_document(doc) == []
    assert doc["analysis_type"] == "rna" and doc["performed"] is True
    assert doc["section_state"] == "uncertain"
    assert doc["validation_status"] == ar.validation_status("rna")
    assert doc["engine"] == {"name": "geper-rna", "version": "0.1.0", "ruleset_version": "geper-rna-observation/1"}
    assert doc["completion"]["status"] == "completed"
    roles = {i["role"] for i in doc["inputs"]}
    assert roles == {
        "transcript_annotation_gtf",
        "star_log_final_out",
        "star_sj_out_tab",
        "expression_counts_matrix",
        "arriba_fusion_calls",
    }
    assert all(re.fullmatch("[0-9a-f]{64}", i["sha256"]) for i in doc["inputs"])
    ann = next(p for p in doc["provenance"] if p["source"] == "SYNTHETIC test annotation")
    assert ann["version"] == "1" and ann["status"] == "version_known"
    assert any("Tissue of origin: whole blood" in lim for lim in doc["limitations"])


def test_planted_positive_events_present() -> None:
    by = {f["finding_id"]: f for f in _doc()["findings"]}
    assert by["rna:junction:1:1101-2999:+"]["raw_record"]["event"] == "exon_skipping"
    assert by["rna:expression:GA"]["call_status"] == "detected"
    assert by["rna:fusion:arriba:GENEX--GENEY:5:100000-7:200000"]["call_status"] == "detected"
    assert by["rna:fusion:arriba:GENEP--GENEQ:4:50000-4:90000"]["call_status"] == "uncertain"
    assert all(f["interpretation"]["category"] == "unclassified" for f in by.values())


def test_star_fusion_optional_input() -> None:
    doc = _doc(arriba_fusions=None, star_fusion_predictions=FIX / "star-fusion.fusion_predictions.tsv")
    fus = [f for f in doc["findings"] if f["finding_id"].startswith("rna:fusion:")]
    assert [f["call_status"] for f in fus] == ["detected", "uncertain"]
    assert gr.validate_document(doc) == []


# ── no negative from missing facts ────────────────────────────────────────────────────────────────────────────────────────
def test_missing_sub_analyses_are_unanalysed_scope() -> None:
    doc = _doc(counts_matrix=None, arriba_fusions=None)
    reasons = {u["id"]: u["reason"] for u in doc["unanalysed_scope"]}
    assert reasons["GRCh38:expression_outliers"] == "gene counts matrix not supplied"
    assert reasons["GRCh38:fusions"] == "fusion caller output not supplied"
    assert gr.validate_document(doc) == []


def test_no_findings_never_negative_without_qc() -> None:
    doc = _doc(
        counts_matrix=None, arriba_fusions=None, focus_variants=[], star_log_final=None, genes_of_interest=["GENEE"]
    )
    assert doc["findings"] == []
    assert doc["section_state"] == "unavailable"
    assert "qc_not_assessed" in doc["section_state_reasons"]
    assert doc["completion"]["status"] == "not_attested"


def test_negative_only_within_stated_scope() -> None:
    """The only path to 'negative': QC passed, completion attested, every record analysed and no observation in scope.
    Even then the unsupplied sub-analyses stay in unanalysed_scope with their reasons."""
    doc = _doc(counts_matrix=None, arriba_fusions=None, focus_variants=[], genes_of_interest=["GENEE"])
    assert doc["findings"] == [] and doc["section_state"] == "negative"
    assert [a["id"] for a in doc["analysed_scope"]] == ["GENEE (GE)"]
    unan = {u["id"] for u in doc["unanalysed_scope"]}
    assert {"GRCh38:expression_outliers", "GRCh38:fusions", "GRCh38:intron_retention"} <= unan


def test_cohort_too_small_makes_document_unavailable() -> None:
    doc = _doc(counts_matrix=FIX / "counts_small_cohort.tsv")
    assert doc["section_state"] == "unavailable"
    assert "qc_metric_failed:expression_reference_cohort_size" in doc["section_state_reasons"]
    assert "records_not_analysed:unsupported" in doc["section_state_reasons"]
    refusal = next(u for u in doc["unanalysed_scope"] if u["id"] == "GRCh38:expression_outliers")
    assert "below the configured minimum of 50" in refusal["reason"]
    assert not any(f["finding_id"].startswith("rna:expression:") for f in doc["findings"])


def test_qc_failure_makes_document_unavailable(tmp_path: Path) -> None:
    log = tmp_path / "Log.final.out"
    log.write_text((FIX / "Log.final.out").read_text(encoding="utf-8").replace("88.50%", "35.00%"), encoding="utf-8")
    doc = _doc(star_log_final=log)
    assert doc["section_state"] == "unavailable" and doc["qc"]["verdict"] == "fail"
    assert "qc_metric_failed:star_uniquely_mapped_reads_pct" in doc["section_state_reasons"]


def test_malformed_junction_line_makes_document_unavailable(tmp_path: Path) -> None:
    sj = tmp_path / "SJ.out.tab"
    sj.write_text((FIX / "SJ.out.tab").read_text(encoding="utf-8") + "chr1\t5\tbad\n", encoding="utf-8")
    doc = _doc(sj_out_tab=sj)
    assert doc["record_counts"]["invalid"] == 1
    assert doc["section_state"] == "unavailable" and "records_not_analysed:invalid" in doc["section_state_reasons"]


# ── reference / annotation mismatch ───────────────────────────────────────────────────────────────────────────────────────
def test_contig_naming_chr_vs_bare_is_harmonised_and_recorded(tmp_path: Path) -> None:
    bare = tmp_path / "annotation_bare.gtf"
    bare.write_text(
        "\n".join(
            line[3:] if line.startswith("chr") else line
            for line in (FIX / "annotation.gtf").read_text(encoding="utf-8").splitlines()
        )
        + "\n",
        encoding="utf-8",
    )
    doc_chr = _doc()
    doc_bare = _doc(annotation_gtf=bare)
    assert [f["finding_id"] for f in doc_bare["findings"]] == [f["finding_id"] for f in doc_chr["findings"]]
    assert any("Contig naming harmonised explicitly" in lim for lim in doc_bare["limitations"])
    assert not any("Contig naming harmonised" in lim for lim in doc_chr["limitations"])


def test_annotation_header_build_mismatch_refused() -> None:
    with pytest.raises(RnaInputError, match="contradicting declared assembly GRCh37"):
        _doc(assembly="GRCh37", annotation_info={"name": "x", "version": "1"})


def test_annotation_info_assembly_mismatch_refused() -> None:
    with pytest.raises(RnaInputError, match="annotation assembly GRCh37"):
        _doc(annotation_info={"name": "x", "version": "1", "assembly": "GRCh37"})


def test_reference_assembly_mismatch_and_unsupported_assembly_refused() -> None:
    with pytest.raises(RnaInputError, match="reference assembly"):
        _doc(reference={"name": "GRCh37", "version": "x", "assembly": "GRCh37"})
    with pytest.raises(RnaInputError, match="not supported"):
        _doc(assembly="CHM13")


def test_disjoint_contigs_refused(tmp_path: Path) -> None:
    gtf = tmp_path / "other.gtf"
    gtf.write_text('chr21\tS\texon\t1\t10\t.\t+\t.\tgene_id "Z"; transcript_id "Z1";\n', encoding="utf-8")
    with pytest.raises(RnaInputError, match="reference/annotation mismatch"):
        _doc(annotation_gtf=gtf, focus_variants=[])


def test_shifted_coordinates_fail_annotation_concordance_qc(tmp_path: Path) -> None:
    """Junctions from another build land off the annotated introns: the concordance QC metric fails."""
    rows = []
    for line in (FIX / "SJ.out.tab").read_text(encoding="utf-8").splitlines():
        c = line.split("\t")
        c[1], c[2] = str(int(c[1]) + 37), str(int(c[2]) + 37)
        rows.append("\t".join(c))
    sj = tmp_path / "SJ.out.tab"
    sj.write_text("\n".join(rows) + "\n", encoding="utf-8")
    doc = _doc(sj_out_tab=sj, focus_variants=[])
    assert "qc_metric_failed:sj_annotated_junction_read_fraction" in doc["section_state_reasons"]


def test_malformed_annotation_refused(tmp_path: Path) -> None:
    gtf = tmp_path / "a.gtf"
    gtf.write_text((FIX / "annotation.gtf").read_text(encoding="utf-8") + "chr1\tS\texon\tx\t5\n", encoding="utf-8")
    with pytest.raises(RnaInputError, match="malformed exon line"):
        _doc(annotation_gtf=gtf)


# ── required inputs and configuration ─────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("tissue", ["", "   ", None])
def test_tissue_of_origin_is_required(tissue: Any) -> None:
    with pytest.raises(RnaInputError, match="tissue"):
        _doc(tissue=tissue)


def test_other_required_inputs() -> None:
    with pytest.raises(RnaInputError, match="no RNA sub-analysis input"):
        _doc(sj_out_tab=None, counts_matrix=None, arriba_fusions=None, focus_variants=[])
    with pytest.raises(RnaInputError, match="transcript annotation"):
        _doc(annotation_gtf=None)
    with pytest.raises(RnaInputError, match="patient_sample"):
        _doc(patient_sample=None)
    with pytest.raises(RnaInputError, match="focus variants"):
        _doc(sj_out_tab=None)


def test_config_requires_every_threshold_and_source() -> None:
    full = {
        k: {"value": v["value"], "source": v["source"]} for k, v in CFG.to_dict().items() if k != "analysed_contigs"
    }
    assert RnaConfig.from_mapping(full) == CFG
    for name in full:
        broken = dict(full)
        broken[name] = {"value": full[name]["value"]}
        with pytest.raises(RnaInputError, match=f"{name}.source"):
            RnaConfig.from_mapping(broken)
    missing = dict(full)
    del missing["junction_min_usage"]
    with pytest.raises(RnaInputError, match="junction_min_usage"):
        RnaConfig.from_mapping(missing)
    bad = dict(full)
    bad["junction_min_usage"] = {"value": 1.5, "source": "x"}
    with pytest.raises(RnaInputError, match="junction_min_usage"):
        RnaConfig.from_mapping(bad)


def test_every_qc_metric_carries_threshold_source() -> None:
    for m in _doc()["qc"]["metrics"]:
        assert m["threshold_source"] and m["threshold"] is not None and m["comparison"] in (">=", "<=")


# ── boundaries: ACMG and module ownership ─────────────────────────────────────────────────────────────────────────────────
ACMG_CODE = re.compile(r"\b(PVS1|PS[1-4]|PM[1-6]|PP[1-5]|BA1|BS[1-4]|BP[1-7])\b")


def test_findings_never_carry_an_acmg_criterion() -> None:
    doc = _doc()
    for f in doc["findings"]:
        assert ACMG_CODE.search(json.dumps(f)) is None, f["finding_id"]
        assert f["interpretation"]["category"] == "unclassified"
        assert "acmg" not in json.dumps(f["interpretation"]).lower()


def test_engine_imports_nothing_from_acmg_or_pipeline() -> None:
    allowed_roots = {"__future__", "dataclasses", "gzip", "hashlib", "io", "pathlib", "re", "typing", "numpy", "shared"}
    for py in ENGINE_DIR.glob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0:
                assert (node.module or "").split(".")[0] in allowed_roots, (py.name, node.module)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    assert a.name.split(".")[0] in allowed_roots, (py.name, a.name)


def test_presented_state_is_gated_by_registry() -> None:
    """The registry row for rna is read at presentation time; the engine cannot widen what a patient report shows."""
    doc = _doc()
    state, _ = ar.presented_section_state(doc, ar.AUDIENCE_PATIENT)
    assert state == "unavailable"


def test_document_is_deterministic(tmp_path: Path) -> None:
    copy_dir = tmp_path / "copy"
    shutil.copytree(FIX, copy_dir)
    a = _doc()
    b = _doc(
        annotation_gtf=copy_dir / "annotation.gtf",
        sj_out_tab=copy_dir / "SJ.out.tab",
        star_log_final=copy_dir / "Log.final.out",
        counts_matrix=copy_dir / "counts.tsv",
        arriba_fusions=copy_dir / "fusions.tsv",
    )
    assert a["digest_sha256"] == b["digest_sha256"]
