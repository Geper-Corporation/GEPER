"""geper/engines/genome_wide/mosaicism.py (possible-mosaicism flags) and common.py (assemblies, naming). SYNTHETIC data only."""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from engines.genome_wide import common, mosaicism
from engines.small_variant import adapter as sva
from shared import genomic_result as gr

REPO = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "engine_small_variant" / "synthetic_geper_results.json"
# TEST-ONLY window: not a laboratory-approved value.
CFG = mosaicism.MosaicismConfig(
    het_vaf_min=0.3, het_vaf_max=0.7, hom_vaf_min=0.9, min_depth=20, threshold_source="TEST-ONLY window"
)


def _results():
    return json.loads(FIXTURE.read_text())


def _vaf(doc, index, value, depth, **extra):
    state = doc["variants"][index]["variant"]["variant_allele_fractions"]["SYNTH_S1"]
    state.update({"value": value, "depth": depth, "alt_depth": int(round(value * depth)) if depth else None, **extra})


def test_a_low_vaf_nuclear_call_is_flagged_as_an_observation():
    res = mosaicism.screen_results(_results(), config=CFG)
    assert [f["finding_id"] for f in res.flagged] == ["17:43094298:A>C"]  # VAF 9/50 = 0.18
    flag = res.flagged[0]
    assert flag["side"] == "below_het_window" and flag["vaf"] == 0.18 and flag["depth"] == 50
    finding = res.to_findings()[0]
    assert finding["interpretation"]["classification"] == "possible mosaicism or artefact"
    assert finding["interpretation"]["category"] == "unclassified" and finding["call_status"] == "uncertain"
    assert res.assessed == 3


def test_the_detection_floor_is_read_from_the_kim_pipeline_config_not_hardcoded():
    floor, source = mosaicism.read_caller_detection_floor()
    text = (REPO / "kim_pipeline" / "config" / "default.yaml").read_text()
    block = text.split("\nvariant_calling:", 1)[1].split("\n\n", 1)[0]
    line = next(x for x in block.splitlines() if x.strip().startswith("min_alternate_fraction:"))
    assert floor == float(line.split(":", 1)[1].split("#", 1)[0])
    assert source == "kim_pipeline/config/default.yaml: variant_calling.min_alternate_fraction"
    res = mosaicism.screen_results(_results(), config=CFG)
    assert res.limitations[0].startswith(
        f"Detection floor: the in-house caller (FreeBayes) runs with --min-alternate-fraction {floor}"
    )
    assert res.to_section()["caller_detection_floor"] == {"min_alternate_fraction": floor, "source": source}


def test_a_different_configured_floor_is_reported(tmp_path):
    cfg = tmp_path / "custom.yaml"
    cfg.write_text(
        "qc:\n  min_alternate_fraction: 0.9\nvariant_calling:\n  threads: 1\n  min_alternate_fraction: 0.05  # low\n"
    )
    floor, _ = mosaicism.read_caller_detection_floor(str(cfg))
    assert floor == 0.05


@pytest.mark.parametrize(
    "content,expected",
    [
        (None, "unreadable"),
        ("variant_calling:\n  min_alternate_fraction: abc\n", "not a number"),
        ("other: 1\n", "not found"),
    ],
)
def test_an_unreadable_floor_is_unknown_and_says_so(tmp_path, content, expected):
    path = tmp_path / "c.yaml"
    if content is not None:
        path.write_text(content)
    floor, source = mosaicism.read_caller_detection_floor(str(path))
    assert floor is None and expected in source
    res = mosaicism.screen_results(_results(), config=CFG, caller_config_path=str(path))
    assert "detection floor is UNKNOWN" in res.limitations[0]


def test_high_vaf_above_the_het_window_is_flagged_and_homozygous_calls_are_not():
    doc = _results()
    _vaf(doc, 0, 0.8, 60)
    _vaf(doc, 1, 0.97, 60)
    res = mosaicism.screen_results(doc, config=CFG)
    sides = {f["finding_id"]: f["side"] for f in res.flagged}
    assert sides == {"7:117559590:G>A": "above_het_window", "17:43094298:A>C": "below_het_window"}


def test_window_boundaries_are_inclusive():
    doc = _results()
    _vaf(doc, 0, 0.3, 60)
    _vaf(doc, 1, 0.7, 60)
    _vaf(doc, 2, 0.9, 60)
    assert mosaicism.screen_results(doc, config=CFG).flagged == []


def test_calls_that_cannot_be_assessed_are_counted_not_flagged():
    doc = _results()
    _vaf(doc, 0, 0.1, 10)  # below min depth
    doc["variants"][1]["variant"]["variant_allele_fractions"]["SYNTH_S1"] = {
        "status": "found",
        "value": 0.1,
        "depth": None,
    }
    doc["variants"][2]["variant"]["chrom"] = "chrM"
    extra = copy.deepcopy(doc["variants"][0])
    extra["variant"]["variant_allele_fractions"] = {}
    doc["variants"].append(extra)
    res = mosaicism.screen_results(doc, config=CFG)
    assert res.flagged == [] and res.assessed == 0
    assert res.not_assessable == {
        "mitochondrial": 1,
        "no_measured_vaf": 1,
        "no_depth_denominator": 1,
        "depth_below_minimum": 1,
    }


def test_sample_selection_and_refusals():
    doc = _results()
    doc["vcf_samples"] = ["SYNTH_S1", "OTHER"]
    with pytest.raises(common.GenomeWideRefusal):
        mosaicism.screen_results(doc, config=CFG)
    assert len(mosaicism.screen_results(doc, config=CFG, sample="SYNTH_S1").flagged) == 1
    with pytest.raises(common.GenomeWideRefusal):
        mosaicism.screen_results(doc, config=CFG, sample="NOPE")
    with pytest.raises(common.GenomeWideRefusal):
        mosaicism.screen_results({"variants": "x"}, config=CFG)
    with pytest.raises(common.GenomeWideRefusal):
        mosaicism.screen_results({"variants": [1]}, config=CFG)


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(het_vaf_min=0.6, het_vaf_max=0.4, hom_vaf_min=0.9, min_depth=20, threshold_source="x"),
        dict(het_vaf_min=0.3, het_vaf_max=0.7, hom_vaf_min=0.9, min_depth=0, threshold_source="x"),
        dict(het_vaf_min=0.3, het_vaf_max=0.7, hom_vaf_min=0.9, min_depth=20, threshold_source=""),
    ],
)
def test_config_validation(kwargs):
    with pytest.raises(ValueError):
        mosaicism.MosaicismConfig(**kwargs)


def test_flags_link_to_small_variant_findings_and_attach_without_changing_the_document():
    doc = _results()
    del doc["run_fingerprint"]
    sv_doc = sva.adapt_results(doc)
    res = mosaicism.screen_results(doc, config=CFG)
    sv_ids = {f["finding_id"] for f in sv_doc["findings"]}
    assert {f["finding_id"] for f in res.flagged} <= sv_ids
    out = sva.attach_supplementary_sections(sv_doc, [res.to_section()])
    assert gr.validate_document(out) == []
    assert out["section_state"] == sv_doc["section_state"] and out["findings"] == sv_doc["findings"]


# ── common ──────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_chromosome_lengths_match_the_clinical_reference_table():
    spec = importlib.util.spec_from_file_location(
        "_clinical_reference", REPO / "clinical" / "genome_analysis" / "reference.py"
    )
    assert spec and spec.loader
    ref = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = ref  # dataclasses resolve annotations through sys.modules
    try:
        spec.loader.exec_module(ref)
    finally:
        sys.modules.pop(spec.name, None)
    for assembly in ("GRCh37", "GRCh38"):
        table = {c.name: c.length_bp for c in ref.chromosomes_for(assembly)}
        assert common.AUTOSOME_LENGTHS[assembly] == {c: table[c] for c in common.AUTOSOMES}
        assert common.SEX_CHROMOSOME_LENGTHS[assembly] == {c: table[c] for c in ("X", "Y")}


@pytest.mark.parametrize(
    "name,canonical", [("chr1", "1"), ("1", "1"), ("chrX", "X"), ("x", "X"), ("chrM", "MT"), ("MT", "MT"), ("M", "MT")]
)
def test_canonical_chrom(name, canonical):
    assert common.canonical_chrom(name) == canonical


def test_naming_style():
    assert common.naming_style(["chr1", "chr2", "chrUn_x"]) == "chr"
    assert common.naming_style(["1", "2", "GL000192.1"]) == "bare"
    with pytest.raises(common.GenomeWideRefusal):
        common.naming_style(["chr1", "2"])


@pytest.mark.parametrize(
    "gt,cls",
    [
        ("0/1", "het"),
        ("1|0", "het"),
        ("1/1", "hom"),
        ("0/0", "hom"),
        ("./.", "missing"),
        ("1", "missing"),
        ("", "missing"),
    ],
)
def test_genotype_class(gt, cls):
    assert common.genotype_class(gt) == cls


def test_an_observation_can_never_be_positive_or_benign():
    for category in ("positive", "benign"):
        with pytest.raises(ValueError):
            common.observation_finding(
                finding_id="x",
                locus={},
                classification="x",
                category=category,
                scheme="x",
                raw_record={},
                confirm_with="x",
            )
