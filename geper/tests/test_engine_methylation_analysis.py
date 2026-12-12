"""Methylation engine: weighted-fraction math, range comparison at exact boundaries, region lookup, region/range/QC file
parsing, conversion-rate computation. All data SYNTHETIC."""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from typing import Any, Optional, Tuple

import pytest

from engines.methylation.analysis import (
    ABOVE,
    BELOW,
    WITHIN,
    RegionAccumulator,
    RegionIndex,
    RegionMeasurement,
    accumulate,
    compare,
    measure_region,
    region_finding,
    weighted_fraction,
)
from engines.methylation.model import CpGSite, MethylationInputError
from engines.methylation.qc import (
    conversion_from_chh,
    metric,
    overall_verdict,
    parse_bismark_report_conversion,
    qc_config_from_mapping,
)
from engines.methylation.regions import (
    RANGE_COLUMNS,
    ReferenceRange,
    Region,
    parse_reference_ranges,
    parse_region_set,
)

FIX = Path(__file__).parent / "fixtures" / "engine_methylation"


def _rng(lower: str, upper: str, validated: bool = False) -> ReferenceRange:
    return ReferenceRange(
        "R",
        Fraction(lower),
        Fraction(upper),
        lower,
        upper,
        "SYNTHETIC",
        10,
        validated,
        "SYN hypo" if validated else None,
        "positive" if validated else None,
        "SYN hyper" if validated else None,
        "uncertain" if validated else None,
    )


def _write(tmp_path: Path, name: str, text: str) -> str:
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


# ── weighted fraction ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_weighted_fraction_is_coverage_weighted_not_mean_of_fractions() -> None:
    # site A 1/1 (100%), site B 1/9 (10%): mean of fractions 0.55, coverage-weighted 2/10 = 0.2
    assert weighted_fraction([(1, 0), (1, 8)]) == Fraction(2, 10)
    assert weighted_fraction([]) is None
    assert weighted_fraction([(0, 0)]) is None


def test_measure_region_uses_only_cpgs_at_min_depth() -> None:
    region = Region("R", "chr1", 0, 100, 3)
    acc = RegionAccumulator(counts={(10, "."): [9, 1], (20, "."): [1, 9], (30, "."): [4, 0]})
    m = measure_region(region, acc, is_array=False, min_cpg_depth=10, min_cpgs_per_region=2)
    assert m.cpgs_reported == 3 and m.cpgs_covered == 2 and m.depth_sum_reported == 24
    assert m.fraction == Fraction(10, 20) and m.analysed
    low = measure_region(region, acc, is_array=False, min_cpg_depth=10, min_cpgs_per_region=3)
    assert not low.analysed and low.fraction is None
    assert low.unanalysed_reason == "insufficient_coverage:2_cpgs_at_depth>=10<3"


def test_measure_region_without_configured_parameters_is_unanalysed() -> None:
    region = Region("R", "chr1", 0, 100, None)
    acc = RegionAccumulator(counts={(10, "."): [9, 1]})
    for depth, n in ((None, 1), (1, None)):
        m = measure_region(region, acc, is_array=False, min_cpg_depth=depth, min_cpgs_per_region=n)
        assert not m.analysed and str(m.unanalysed_reason).startswith("analysis_parameters_not_configured")


def test_measure_array_region_mean_beta() -> None:
    region = Region("R", "chr1", 0, 100, None)
    acc = RegionAccumulator(betas=[Fraction("0.48"), Fraction("0.52"), Fraction("0.5")])
    m = measure_region(region, acc, is_array=True, min_cpg_depth=None, min_cpgs_per_region=3)
    assert m.analysed and m.fraction == Fraction(1, 2)


def test_accumulate_merges_same_position_and_ignores_off_target() -> None:
    idx = RegionIndex([Region("A", "chr1", 100, 200, None), Region("B", "1", 150, 250, None)])
    sites = [
        CpGSite("chr1", 99, ".", 5, 5),  # before A
        CpGSite("chr1", 100, ".", 1, 1),  # A start (inclusive)
        CpGSite("1", 100, ".", 1, 3),  # same CpG, other naming
        CpGSite("chr1", 160, ".", 2, 0),  # A and B (overlap)
        CpGSite("chr1", 200, ".", 7, 7),  # A end is exclusive -> only B
        CpGSite("chr1", 250, ".", 9, 9),  # B end exclusive -> none
        CpGSite("chr2", 160, ".", 9, 9),  # other chromosome
    ]
    a, b = accumulate(sites, idx)
    assert a.counts == {(100, "."): [2, 4], (160, "."): [2, 0]}
    assert b.counts == {(160, "."): [2, 0], (200, "."): [7, 7]}


def test_region_index_overlapping_and_nested() -> None:
    regions = [
        Region("big", "1", 0, 1000, None),
        Region("small", "1", 10, 20, None),
        Region("late", "1", 500, 510, None),
    ]
    idx = RegionIndex(regions)
    assert sorted(regions[i].region_id for i in idx.lookup("chr1", 15)) == ["big", "small"]
    assert [regions[i].region_id for i in idx.lookup("1", 600)] == ["big"]
    assert idx.lookup("1", 1000) == [] and idx.lookup("2", 15) == []


# ── range comparison: exact boundaries ─────────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "fraction,expected",
    [
        (Fraction(40, 100), WITHIN),  # == lower
        (Fraction(60, 100), WITHIN),  # == upper
        (Fraction(3999, 10000), BELOW),
        (Fraction(6001, 10000), ABOVE),
        (Fraction(1, 2), WITHIN),
        (Fraction(0), BELOW),
        (Fraction(1), ABOVE),
    ],
)
def test_compare_inclusive_bounds(fraction: Fraction, expected: str) -> None:
    assert compare(fraction, _rng("0.40", "0.60")) == expected


def test_boundary_exact_from_counts() -> None:
    """2/5 reads methylated is exactly 0.4: no floating-point error pushes it below a 0.40 lower bound."""
    assert weighted_fraction([(1, 2), (1, 1)]) == Fraction(2, 5)
    assert compare(Fraction(2, 5), _rng("0.4", "0.6")) == WITHIN
    assert compare(Fraction(7, 10) * Fraction(3, 7) + Fraction(1, 10), _rng("0.4", "0.6")) == WITHIN  # 0.3 + 0.1


def _measure(frac: Fraction) -> RegionMeasurement:
    return RegionMeasurement(Region("R", "chr1", 0, 100, 10), False, 10, 10, 0, 0, 0, frac, None)


@pytest.mark.parametrize(
    "frac,validated,expect",
    [
        (Fraction(1, 2), False, ("uncertain", "unclassified")),
        (Fraction(1, 2), True, None),
        (Fraction(1, 10), False, ("detected", "uncertain")),
        (Fraction(9, 10), False, ("detected", "uncertain")),
        (Fraction(1, 10), True, ("detected", "positive")),
        (Fraction(9, 10), True, ("detected", "uncertain")),
    ],
)
def test_region_finding_rules(frac: Fraction, validated: bool, expect: Optional[Tuple[str, str]]) -> None:
    f = region_finding(_measure(frac), _rng("0.4", "0.6", validated), assembly="GRCh38", range_evidence=None)
    if expect is None:
        assert f is None
    else:
        assert f is not None and (f["call_status"], f["interpretation"]["category"]) == expect


def test_region_finding_without_range_is_unclassified_observation() -> None:
    f = region_finding(_measure(Fraction(1, 2)), None, assembly="GRCh38", range_evidence=None)
    assert f is not None
    assert f["call_status"] == "uncertain" and f["interpretation"]["category"] == "unclassified"
    assert f["raw_record"]["comparison"] == "no_reference_range"


def test_validated_range_copies_file_classification() -> None:
    f = region_finding(_measure(Fraction(1, 10)), _rng("0.4", "0.6", True), assembly="GRCh38", range_evidence=None)
    assert f is not None and f["interpretation"]["classification"] == "SYN hypo"


# ── region set / range files ───────────────────────────────────────────────────────────────────────────────────────────────
def test_region_set_fixture() -> None:
    rs = parse_region_set(str(FIX / "synthetic_regions_grch38.bed"), "GRCh38")
    assert [r.region_id for r in rs.regions][:2] == ["SYNTH_NORMAL", "SYNTH_HYPO"]
    assert rs.directives["region_set_id"] == "SYNTHETIC-TEST-REGIONS"


@pytest.mark.parametrize(
    "body,match",
    [
        ("chr1\t10\t20\n", "region_set_malformed"),
        ("chr1\t20\t10\tR\n", "region_set_malformed"),
        ("chr1\t10\t20\tR\nchr1\t30\t40\tR\n", "duplicate"),
        ("chr1\ta\t20\tR\n", "non-integer"),
        ("chr1\t10\t20\tR\t0\n", "region_set_malformed"),
        ("chr21\t46709980\t46709990\tR\n", "assembly_mismatch"),  # beyond GRCh38 chr21 length
        ("", "region_set_empty"),
    ],
)
def test_region_set_refusals(tmp_path: Path, body: str, match: str) -> None:
    p = _write(tmp_path, "r.bed", "#assembly=GRCh38\n" + body)
    with pytest.raises(MethylationInputError, match=match):
        parse_region_set(p, "GRCh38")


def test_region_set_requires_declared_assembly(tmp_path: Path) -> None:
    with pytest.raises(MethylationInputError, match="region_set_assembly_not_declared"):
        parse_region_set(_write(tmp_path, "r.bed", "chr1\t10\t20\tR\n"), "GRCh38")


def test_reference_ranges_fixture() -> None:
    rs = parse_reference_ranges(str(FIX / "synthetic_ranges_validated.tsv"), "GRCh38", "bisulfite_seq")
    r = rs.ranges["SYNTH_HYPO"]
    assert r.validated and r.lower == Fraction(2, 5) and r.hypo_category == "positive"


@pytest.mark.parametrize(
    "row,match",
    [
        ("R\t0.6\t0.4\tsrc\t10\tno\t.\t.\t.\t.", "lower > upper"),
        ("R\t0.4\t1.2\tsrc\t10\tno\t.\t.\t.\t.", "not in"),
        ("R\t0.4\t0.6\t\t10\tno\t.\t.\t.\t.", "empty"),
        ("R\t0.4\t0.6\tsrc\t0\tno\t.\t.\t.\t.", "n_controls"),
        ("R\t0.4\t0.6\tsrc\t10\tmaybe\t.\t.\t.\t.", "validated"),
        ("R\t0.4\t0.6\tsrc\t10\tno\tPathogenic\tpositive\t.\t.", "unvalidated range may not carry"),
        ("R\t0.4\t0.6\tsrc\t10\tyes\tX\tpositive\t.\t.", "validated range needs"),
        ("R\t0.4\t0.6\tsrc\t10\tyes\tX\tpathogenic\tY\tbenign", "validated range needs"),
        ("R\t0.4\t0.6\tsrc", "columns"),
    ],
)
def test_reference_range_refusals(tmp_path: Path, row: str, match: str) -> None:
    p = _write(tmp_path, "r.tsv", "#assembly=GRCh38\n" + "\t".join(RANGE_COLUMNS) + "\n" + row + "\n")
    with pytest.raises(MethylationInputError, match=match):
        parse_reference_ranges(p, "GRCh38", "bisulfite_seq")


def test_reference_ranges_header_and_assay(tmp_path: Path) -> None:
    with pytest.raises(MethylationInputError, match="header row"):
        parse_reference_ranges(_write(tmp_path, "a.tsv", "#assembly=GRCh38\nR\t0.4\n"), "GRCh38", "em_seq")
    p = _write(tmp_path, "b.tsv", "#assembly=GRCh38\n#assay=methylation_array\n" + "\t".join(RANGE_COLUMNS) + "\n")
    with pytest.raises(MethylationInputError, match="assay_mismatch"):
        parse_reference_ranges(p, "GRCh38", "em_seq")


# ── conversion and QC config ───────────────────────────────────────────────────────────────────────────────────────────────
def test_conversion_from_chh() -> None:
    assert conversion_from_chh(0.0) == 1.0
    assert conversion_from_chh(0.004) == pytest.approx(0.996)
    with pytest.raises(ValueError):
        conversion_from_chh(1.5)


def test_parse_bismark_report_conversion() -> None:
    est = parse_bismark_report_conversion(str(FIX / "synthetic_splitting_report_good.txt"))
    assert est.chh_methylation_percent == 0.4 and est.conversion_rate == pytest.approx(0.996)
    low = parse_bismark_report_conversion(str(FIX / "synthetic_splitting_report_low_conversion.txt"))
    assert low.conversion_rate == pytest.approx(0.97)


def test_conversion_report_refusals(tmp_path: Path) -> None:
    with pytest.raises(MethylationInputError, match="no 'C methylated in CHH"):
        parse_bismark_report_conversion(_write(tmp_path, "a.txt", "C methylated in CpG context:\t70.0%\n"))
    conflicting = "C methylated in CHH context:\t0.5%\nC methylated in CHH context:\t0.9%\n"
    with pytest.raises(MethylationInputError, match="conflicting"):
        parse_bismark_report_conversion(_write(tmp_path, "b.txt", conflicting))


def test_qc_config_validation() -> None:
    cfg = qc_config_from_mapping({"threshold_source": "SYN", "min_cpg_depth": 10, "min_conversion_rate": 0.99})
    assert cfg.min_cpg_depth == 10 and cfg.min_mean_cpg_depth is None
    bad: Any
    for bad in (
        {"min_cpg_depth": 0},
        {"min_cpg_depth": 2.5},
        {"min_conversion_rate": 1.5},
        {"threshold_source": ""},
        {"min_depth": 10},  # unknown key: a typo must not silently disable a threshold
        [],
    ):
        with pytest.raises(MethylationInputError):
            qc_config_from_mapping(bad)


def test_metric_verdicts() -> None:
    assert metric("x", 0.99, 0.99, "s")["verdict"] == "pass"  # boundary passes
    assert metric("x", 0.98, 0.99, "s")["verdict"] == "fail"
    assert metric("x", None, 0.99, "s")["verdict"] == "not_assessed"
    assert metric("x", 0.99, None, "s")["verdict"] == "not_assessed"
    assert metric("x", 0.99, 0.99, None)["verdict"] == "not_assessed"
    assert overall_verdict([]) == "not_assessed"
    assert overall_verdict([{"verdict": "pass"}, {"verdict": "not_assessed"}]) == "not_assessed"
    assert overall_verdict([{"verdict": "fail"}, {"verdict": "not_assessed"}]) == "fail"
