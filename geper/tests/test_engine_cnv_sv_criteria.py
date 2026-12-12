"""Riggs et al. 2020 CNV criteria, one by one, and the classification thresholds (geper/engines/cnv_sv/riggs2020.py).

Synthetic intervals only. Each test builds the smallest reference bundle that makes one criterion apply.
"""

from __future__ import annotations

import pytest

from engines.cnv_sv import reference_data as rd
from engines.cnv_sv import riggs2020 as rg
from tests.test_engine_cnv_sv_support import bundle, criterion, gene, met_codes

HI = rd.DosageRecord("gene", "HIG", "1", 100_000, 200_000, 3, 0)
TS = rd.DosageRecord("gene", "TSG", "1", 100_000, 200_000, 0, 3)
HIG = gene("HIG", "1", 100_000, 200_000)
STRUCT_PLUS = rd.ExonStructure(
    "HIG", "1", "+", ((100_000, 100_200), (120_000, 120_300), (150_000, 150_300), (190_000, 200_000)), 100_100, 192_000
)
STRUCT_MINUS = rd.ExonStructure(
    "HIG", "1", "-", ((100_000, 105_000), (120_000, 120_200), (199_000, 200_000)), 103_000, 199_500
)


def loss(s: int, e: int, ref: rd.ReferenceBundle) -> dict:
    return rg.score_cnv(rg.LOSS, "1", s, e, ref).to_dict()


def gain(s: int, e: int, ref: rd.ReferenceBundle, chrom: str = "1") -> dict:
    return rg.score_cnv(rg.GAIN, chrom, s, e, ref).to_dict()


# ── thresholds ───────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "points,expected",
    [
        (200, rg.PATHOGENIC),
        (100, rg.PATHOGENIC),
        (99, rg.PATHOGENIC),
        (98, rg.LIKELY_PATHOGENIC),
        (90, rg.LIKELY_PATHOGENIC),
        (89, rg.VUS),
        (0, rg.VUS),
        (-89, rg.VUS),
        (-90, rg.LIKELY_BENIGN),
        (-98, rg.LIKELY_BENIGN),
        (-99, rg.BENIGN),
        (-160, rg.BENIGN),
    ],
)
def test_classification_threshold_boundaries(points: int, expected: str) -> None:
    assert rg.classify_points(points) == expected


@pytest.mark.parametrize(
    "cls,cat",
    [
        (rg.PATHOGENIC, "positive"),
        (rg.LIKELY_PATHOGENIC, "positive"),
        (rg.VUS, "uncertain"),
        (rg.LIKELY_BENIGN, "benign"),
        (rg.BENIGN, "benign"),
    ],
)
def test_category_mapping(cls: str, cat: str) -> None:
    assert rg.category_for(cls) == cat


def test_point_values_match_riggs_2020_tables() -> None:
    loss_pts = {d.code: d.points for d in rg.LOSS_CRITERIA}
    gain_pts = {d.code: d.points for d in rg.GAIN_CRITERIA}
    assert loss_pts == {
        "1A": 0, "1B": -60, "2A": 100, "2B": 0, "2C-1": 90, "2C-2": 0, "2D-1": 0, "2D-2": 90, "2D-3": 30,
        "2D-4": 90, "2E": 0, "2F": -100, "2G": 0, "2H": 15, "3A": 0, "3B": 45, "3C": 90, "4": 0, "5": 0,
    }  # fmt: skip
    assert gain_pts == {
        "1A": 0, "1B": -60, "2A": 100, "2B": 0, "2C": -100, "2D": -100, "2E": 0, "2F": -100, "2G": 0, "2H": 0,
        "2I": 0, "2J": 0, "2K": 45, "2L": 0, "3A": 0, "3B": 45, "3C": 90, "4": 0, "5": 0,
    }  # fmt: skip


# ── section 1 ────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_1a_gene_present() -> None:
    r = loss(1, 1000, bundle(genes=[gene("G", "1", 500, 600)]))
    assert criterion(r, "1A")["status"] == "met" and criterion(r, "1B")["status"] == "not_met"


def test_1a_noncoding_gene_counts_as_functional_element() -> None:
    r = loss(1, 1000, bundle(genes=[gene("NC", "1", 500, 600, biotype="lncRNA")]))
    assert "1A" in met_codes(r) and r["total_points"] == 0


def test_1a_supplied_functional_element() -> None:
    el = rd.FunctionalElement("ENH1", "1", 400, 450, "enhancer")
    r = loss(1, 1000, bundle(genes=[], elements=[el]))
    assert "1A" in met_codes(r)


def test_1b_no_genes_scores_minus_0_60_and_records_unassessed_elements() -> None:
    r = loss(1, 1000, bundle(genes=[]))
    c = criterion(r, "1B")
    assert c["status"] == "met" and c["points"] == -0.6
    assert "regulatory/functional elements" in c["reasons"][0]
    assert r["classification"] == rg.VUS


def test_section1_not_evaluated_without_gene_annotation() -> None:
    r = loss(1, 1000, bundle(genes=None))
    assert criterion(r, "1A")["status"] == criterion(r, "1B")["status"] == "not_evaluated"
    assert all(criterion(r, c)["status"] == "not_evaluated" for c in ("3A", "3B", "3C"))


def test_established_hi_region_without_genes_is_functional() -> None:
    region = rd.DosageRecord("region", "ISCA-X", "1", 100, 200, 3, None)
    r = loss(1, 1000, bundle(genes=[], dosage=[region]))
    assert met_codes(r)[:2] == ["1A", "2A"] and r["classification"] == rg.PATHOGENIC


# ── loss section 2 ───────────────────────────────────────────────────────────────────────────────────────────────────


def test_loss_2a_complete_overlap_hi_gene() -> None:
    r = loss(90_000, 210_000, bundle(genes=[HIG], dosage=[HI]))
    assert criterion(r, "2A")["points"] == 1.0 and r["classification"] == rg.PATHOGENIC
    assert r["category"] == "positive"


def test_loss_2a_counted_once_for_two_hi_genes() -> None:
    hi2 = rd.DosageRecord("gene", "HIG2", "1", 300_000, 310_000, 3, 0)
    r = loss(90_000, 320_000, bundle(genes=[HIG], dosage=[HI, hi2]))
    assert r["total_points"] == 1.0 and len(criterion(r, "2A")["evidence"]) == 2


def test_hi_score_below_3_is_not_established() -> None:
    weak = rd.DosageRecord("gene", "HIG", "1", 100_000, 200_000, 2, 0)
    r = loss(90_000, 210_000, bundle(genes=[HIG], dosage=[weak]))
    assert "2A" not in met_codes(r) and r["classification"] == rg.VUS


def test_loss_2b_partial_hi_region() -> None:
    region = rd.DosageRecord("region", "ISCA-X", "1", 100_000, 200_000, 3, None)
    r = loss(150_000, 250_000, bundle(genes=[], dosage=[region]))
    assert "2B" in met_codes(r) and criterion(r, "2B")["points"] == 0


def test_loss_2c1_5prime_coding() -> None:
    r = loss(90_000, 130_000, bundle(genes=[HIG], dosage=[HI], exons={"HIG": STRUCT_PLUS}))
    assert "2C-1" in met_codes(r) and r["total_points"] == 0.9 and r["classification"] == rg.LIKELY_PATHOGENIC


def test_loss_2c2_5prime_utr_only() -> None:
    r = loss(90_000, 100_050, bundle(genes=[HIG], dosage=[HI], exons={"HIG": STRUCT_PLUS}))
    assert "2C-2" in met_codes(r) and r["total_points"] == 0


def test_loss_2c1_minus_strand_5prime_is_high_coordinate_end() -> None:
    r = loss(199_200, 210_000, bundle(genes=[HIG], dosage=[HI], exons={"HIG": STRUCT_MINUS}))
    assert "2C-1" in met_codes(r)


def test_loss_2d1_3prime_utr_only() -> None:
    r = loss(195_000, 210_000, bundle(genes=[HIG], dosage=[HI], exons={"HIG": STRUCT_PLUS}))
    assert "2D-1" in met_codes(r) and r["total_points"] == 0


@pytest.mark.parametrize("flag,code,points", [(True, "2D-2", 0.9), (False, "2D-3", 0.3)])
def test_loss_2d2_2d3_last_exon_only(flag: bool, code: str, points: float) -> None:
    s = rd.ExonStructure("HIG", "1", "+", STRUCT_PLUS.exons, 100_100, 192_000, last_exon_pathogenic_variants=flag)
    r = loss(180_000, 210_000, bundle(genes=[HIG], dosage=[HI], exons={"HIG": s}))
    assert code in met_codes(r) and r["total_points"] == points


def test_loss_last_exon_only_without_variant_data_is_not_evaluated() -> None:
    r = loss(180_000, 210_000, bundle(genes=[HIG], dosage=[HI], exons={"HIG": STRUCT_PLUS}))
    assert criterion(r, "2D-2")["status"] == criterion(r, "2D-3")["status"] == "not_evaluated"
    assert r["classification"] == rg.VUS and not r["robust_to_unevaluated_criteria"]


def test_loss_2d2_minus_strand_last_exon_is_low_coordinate_end() -> None:
    s = rd.ExonStructure("HIG", "1", "-", STRUCT_MINUS.exons, 103_000, 199_500, last_exon_pathogenic_variants=True)
    r = loss(90_000, 104_000, bundle(genes=[HIG], dosage=[HI], exons={"HIG": s}))
    assert "2D-2" in met_codes(r)


def test_loss_2d4_other_exons_involved() -> None:
    r = loss(140_000, 210_000, bundle(genes=[HIG], dosage=[HI], exons={"HIG": STRUCT_PLUS}))
    assert "2D-4" in met_codes(r) and r["total_points"] == 0.9


def test_loss_2e_intronic_is_scored_zero() -> None:
    r = loss(130_000, 140_000, bundle(genes=[HIG], dosage=[HI], exons={"HIG": STRUCT_PLUS}))
    c = criterion(r, "2E")
    assert c["status"] == "met" and c["points"] == 0


def test_loss_2e_exonic_is_not_evaluated() -> None:
    r = loss(115_000, 125_000, bundle(genes=[HIG], dosage=[HI], exons={"HIG": STRUCT_PLUS}, predictors={}))
    assert criterion(r, "2E")["status"] == "not_evaluated"
    assert r["score_bounds_if_unevaluated_sections_1_3_were_scored"]["upper"] == 0.9


def test_loss_partial_hi_gene_without_exon_structure_is_not_evaluated() -> None:
    r = loss(150_000, 250_000, bundle(genes=[HIG], dosage=[HI], exons=None))
    assert all(criterion(r, c)["status"] == "not_evaluated" for c in ("2C-1", "2D-4"))
    assert r["classification"] == rg.VUS


def test_loss_2f_within_benign_loss() -> None:
    b = rd.BenignRegion("B", "1", 1_000, 50_000, "loss", "test")
    r = loss(2_000, 40_000, bundle(genes=[gene("G", "1", 3_000, 4_000)], benign=[b], predictors={}))
    assert "2F" in met_codes(r) and r["classification"] == rg.BENIGN and r["category"] == "benign"
    assert r["robust_to_unevaluated_criteria"]


def test_loss_benign_gain_region_does_not_apply_to_loss() -> None:
    b = rd.BenignRegion("B", "1", 1_000, 50_000, "gain", "test")
    r = loss(2_000, 40_000, bundle(genes=[gene("G", "1", 3_000, 4_000)], benign=[b], predictors={}))
    assert "2F" not in met_codes(r)


def test_loss_2g_benign_plus_material_and_2f_supersedes_2g() -> None:
    b1 = rd.BenignRegion("B1", "1", 1_000, 50_000, "loss", "test")
    b2 = rd.BenignRegion("B2", "1", 30_000, 45_000, "loss", "test")
    r = loss(20_000, 60_000, bundle(genes=[gene("G", "1", 3_000, 4_000)], benign=[b2], predictors={}))
    assert "2G" in met_codes(r)
    r2 = loss(35_000, 40_000, bundle(genes=[gene("G", "1", 35_500, 36_000)], benign=[b1, b2], predictors={}))
    assert "2F" in met_codes(r2) and r2["total_points"] == -1.0


def test_loss_2h_two_predictors() -> None:
    g = gene("G", "1", 500, 600)
    r = loss(1, 1000, bundle(genes=[g], predictors={"G": 2}))
    assert criterion(r, "2H")["points"] == 0.15
    r1 = loss(1, 1000, bundle(genes=[g], predictors={"G": 1}))
    assert criterion(r1, "2H")["status"] == "not_met"
    r0 = loss(1, 1000, bundle(genes=[g], predictors=None))
    assert criterion(r0, "2H")["status"] == "not_evaluated"


def _genes(n: int, chrom: str = "2") -> list:
    return [gene(f"G{i}", chrom, 1_000 + i * 100, 1_050 + i * 100) for i in range(n)]


@pytest.mark.parametrize(
    "n,code,points", [(0, "3A", 0), (24, "3A", 0), (25, "3B", 0.45), (34, "3B", 0.45), (35, "3C", 0.9)]
)
def test_loss_section3_gene_count_boundaries(n: int, code: str, points: float) -> None:
    ref = bundle(genes=_genes(n))
    r = rg.score_cnv(rg.LOSS, "2", 1, 100_000, ref).to_dict()
    assert code in met_codes(r) and criterion(r, code)["points"] == points


@pytest.mark.parametrize("n,code,points", [(34, "3A", 0), (35, "3B", 0.45), (49, "3B", 0.45), (50, "3C", 0.9)])
def test_gain_section3_gene_count_boundaries(n: int, code: str, points: float) -> None:
    r = gain(1, 100_000, bundle(genes=_genes(n)), chrom="2")
    assert code in met_codes(r) and criterion(r, code)["points"] == points


def test_noncoding_genes_do_not_count_in_section3() -> None:
    ref = bundle(genes=[gene(f"N{i}", "2", 1_000 + i * 100, 1_050 + i * 100, biotype="lncRNA") for i in range(40)])
    r = rg.score_cnv(rg.LOSS, "2", 1, 100_000, ref).to_dict()
    assert "3A" in met_codes(r)


def test_sections_4_and_5_always_not_evaluated() -> None:
    r = loss(90_000, 210_000, bundle(genes=[HIG], dosage=[HI]))
    assert criterion(r, "4")["status"] == criterion(r, "5")["status"] == "not_evaluated"


# ── gain section 2 ───────────────────────────────────────────────────────────────────────────────────────────────────


def test_gain_2a_complete_ts() -> None:
    r = gain(90_000, 210_000, bundle(genes=[gene("TSG", "1", 100_000, 200_000)], dosage=[TS]))
    assert "2A" in met_codes(r) and r["classification"] == rg.PATHOGENIC


def test_gain_2b_partial_ts() -> None:
    r = gain(150_000, 210_000, bundle(genes=[gene("TSG", "1", 100_000, 200_000)], dosage=[TS]))
    assert "2B" in met_codes(r) and r["total_points"] == 0
    assert "2L" not in met_codes(r)  # an established TS gene is not "of no established significance"


BG = rd.BenignRegion("BG", "1", 10_000, 100_000, "gain", "test")
G1, G2 = gene("A", "1", 20_000, 30_000), gene("B", "1", 60_000, 70_000)


def _gain_benign(s: int, e: int, genes: list) -> dict:
    return gain(s, e, bundle(genes=genes, dosage=[], benign=[BG]))


def test_gain_2c_identical_gene_content() -> None:
    r = _gain_benign(15_000, 80_000, [G1, G2])
    assert "2C" in met_codes(r) and r["classification"] == rg.BENIGN


def test_gain_2d_smaller_no_gene_interrupted() -> None:
    r = _gain_benign(15_000, 40_000, [G1, G2])
    assert "2D" in met_codes(r) and r["total_points"] == -1.0


def test_gain_2e_smaller_interrupting_gene() -> None:
    r = _gain_benign(25_000, 40_000, [G1, G2])
    assert "2E" in met_codes(r) and "2L" in met_codes(r) and r["total_points"] == 0


def test_gain_2f_larger_no_additional_genes() -> None:
    r = _gain_benign(5_000, 120_000, [G1, G2])
    assert "2F" in met_codes(r) and criterion(r, "2F")["points"] == -1.0


def test_gain_2g_larger_with_additional_gene() -> None:
    r = _gain_benign(5_000, 120_000, [G1, G2, gene("C", "1", 110_000, 115_000)])
    assert "2G" in met_codes(r) and r["classification"] == rg.VUS


def test_gain_2g_partial_overlap() -> None:
    r = _gain_benign(90_000, 150_000, [G1, G2])
    assert "2G" in met_codes(r)


def test_gain_benign_group_counts_once() -> None:
    bg2 = rd.BenignRegion("BG2", "1", 12_000, 90_000, "gain", "test")
    r = gain(15_000, 40_000, bundle(genes=[G1, G2], dosage=[], benign=[BG, bg2]))
    assert r["total_points"] == -1.0


def test_gain_2h_hi_gene_contained_scores_zero() -> None:
    r = gain(90_000, 210_000, bundle(genes=[HIG], dosage=[HI]))
    assert "2H" in met_codes(r) and r["total_points"] == 0


def test_gain_2i_intragenic_hi_not_evaluated() -> None:
    r = gain(120_000, 130_000, bundle(genes=[HIG], dosage=[HI]))
    assert criterion(r, "2I")["status"] == "not_evaluated"


def test_gain_2j_2k_phenotype_dependent_not_evaluated() -> None:
    r = gain(150_000, 250_000, bundle(genes=[HIG], dosage=[HI]))
    assert criterion(r, "2J")["status"] == criterion(r, "2K")["status"] == "not_evaluated"
    assert r["score_bounds_if_unevaluated_sections_1_3_were_scored"]["upper"] == 0.45


def test_gain_2l_breakpoint_in_gene_of_unknown_significance() -> None:
    r = gain(25_000, 40_000, bundle(genes=[G1], dosage=[]))
    assert "2L" in met_codes(r) and r["total_points"] == 0


# ── missing data never produces benign ───────────────────────────────────────────────────────────────────────────────


def test_benign_class_with_missing_dosage_is_reported_uncertain() -> None:
    b = rd.BenignRegion("B", "1", 1_000, 50_000, "loss", "test")
    r = loss(2_000, 40_000, bundle(genes=[gene("G", "1", 3_000, 4_000)], dosage=None, benign=[b], predictors={}))
    assert r["classification"] == rg.BENIGN
    assert r["category"] == "uncertain"
    assert any(n.startswith("benign_classification_not_robust") for n in r["notes"])


def test_no_reference_data_at_all_is_vus_never_benign() -> None:
    r = loss(1, 1000, bundle(genes=None, dosage=None, benign=None))
    assert r["classification"] == rg.VUS and r["category"] == "uncertain" and r["total_points"] == 0


def test_benign_requires_benign_data() -> None:
    r = loss(1, 1000, bundle(genes=[], dosage=[], benign=None))
    assert r["category"] != "benign"


def test_score_never_exceeds_evidence_property() -> None:
    """Property: total equals the sum of met criteria points, and every met point value is a Riggs table value."""
    ref = bundle(genes=[HIG, G1, G2], dosage=[HI, TS], benign=[BG], exons={"HIG": STRUCT_PLUS}, predictors={})
    allowed = {d.code: {d.points, 0} for d in rg.LOSS_CRITERIA + rg.GAIN_CRITERIA}
    for direction in (rg.LOSS, rg.GAIN):
        for s in range(1_000, 260_000, 23_000):
            for length in (5_000, 40_000, 150_000):
                r = rg.score_cnv(direction, "1", s, s + length, ref).to_dict()
                met = [c for c in r["criteria"] if c["status"] == "met"]
                assert round(sum(c["points"] for c in met), 2) == r["total_points"]
                for c in met:
                    assert round(c["points"] * 100) in allowed[c["code"]]
                assert r["classification"] == rg.classify_points(round(r["total_points"] * 100))


def test_invalid_direction_and_interval_refused() -> None:
    with pytest.raises(ValueError):
        rg.score_cnv("sideways", "1", 1, 2, bundle())
    with pytest.raises(ValueError):
        rg.score_cnv(rg.LOSS, "1", 5, 2, bundle())
