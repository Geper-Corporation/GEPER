"""RNA engine: expression-outlier math (size factors, robust z), cohort-size refusal, planted outlier and negative case."""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest

from engines.rna import RnaConfig, RnaInputError, analyse_expression, parse_counts_matrix, robust_z, size_factors
from engines.rna.common import ParseIssues
from engines.rna.expression import CountsMatrix

FIX = Path(__file__).resolve().parent / "fixtures" / "engine_rna"
CFG = RnaConfig.engineering_defaults()


def test_size_factors_median_of_ratios_by_hand() -> None:
    counts = np.array([[10.0, 20.0], [100.0, 200.0], [5.0, 10.0], [0.0, 3.0]])
    sf = size_factors(counts)
    # geometric mean per gene g = sqrt(a*b); ratios a/g = 1/sqrt(2), b/g = sqrt(2) for every positive gene
    assert sf[0] == pytest.approx(1 / math.sqrt(2)) and sf[1] == pytest.approx(math.sqrt(2))


def test_size_factors_refuse_without_shared_positive_genes() -> None:
    with pytest.raises(RnaInputError, match="size factors"):
        size_factors(np.array([[0.0, 1.0], [1.0, 0.0]]))


def test_robust_z_by_hand() -> None:
    cohort = np.array([[1.0, 2.0, 3.0, 4.0, 5.0], [7.0, 7.0, 7.0, 7.0, 7.0]])
    patient = np.array([11.0, 9.0])
    z, med, sd = robust_z(patient, cohort)
    # gene 1: median 3, MAD = median(|-2,-1,0,1,2|) = 1, sd = 1.4826
    assert med[0] == 3.0 and sd[0] == pytest.approx(1.4826)
    assert z[0] == pytest.approx((11 - 3) / 1.4826)
    assert math.isnan(z[1]) and sd[1] == 0.0


def _matrix(n_cohort: int, outlier_factor: float = 1.0, seed: int = 1) -> CountsMatrix:
    rng = np.random.default_rng(seed)
    genes = [f"G{i}" for i in range(30)]
    mu = rng.uniform(50, 2000, size=len(genes))
    sf = rng.uniform(0.7, 1.4, size=n_cohort + 1)
    counts = np.round(mu[:, None] * sf[None, :] * np.exp(rng.normal(0, 0.15, size=(len(genes), n_cohort + 1))))
    counts[0, 0] = round(counts[0, 0] * outlier_factor)
    return CountsMatrix(genes, ["P"] + [f"R{i}" for i in range(n_cohort)], 0, counts, ParseIssues(), len(genes))


def test_planted_outlier_is_found() -> None:
    res = analyse_expression(_matrix(60, outlier_factor=0.05), CFG, tissue="fibroblast")
    assert res.refused_reason is None
    assert [f["finding_id"] for f in res.findings] == ["rna:expression:G0"]
    f = res.findings[0]
    assert f["interpretation"]["category"] == "unclassified"
    assert f["interpretation"]["classification"] == "expression outlier observation: under-expression"
    assert f["raw_record"]["z_score"] < -4 and f["raw_record"]["cohort_size"] == 60


def test_over_expression_direction() -> None:
    res = analyse_expression(_matrix(60, outlier_factor=20.0), CFG, tissue="fibroblast")
    assert [f["interpretation"]["classification"] for f in res.findings] == [
        "expression outlier observation: over-expression"
    ]


def test_no_outlier_negative_case() -> None:
    res = analyse_expression(_matrix(60, outlier_factor=1.0), CFG, tissue="fibroblast")
    assert res.findings == [] and res.record_counts["detected"] == 30


def test_cohort_below_minimum_is_refused() -> None:
    res = analyse_expression(_matrix(49, outlier_factor=0.05), CFG, tissue="fibroblast")
    assert res.findings == [] and res.refused_reason is not None
    assert "49 samples is below the configured minimum of 50" in res.refused_reason
    assert "Brechtmann" in res.refused_reason
    assert res.record_counts == {"detected": 0, "uncertain": 0, "unsupported": 30, "invalid": 0}


def test_cohort_exactly_at_minimum_runs() -> None:
    assert analyse_expression(_matrix(50), CFG, tissue="fibroblast").refused_reason is None


def test_fixture_planted_outlier_and_not_expressed_gene() -> None:
    m = parse_counts_matrix(FIX / "counts.tsv", "PATIENT_SYNTH")
    res = analyse_expression(m, CFG, tissue="whole blood")
    assert [f["finding_id"] for f in res.findings] == ["rna:expression:GA"]
    assert res.not_expressed_genes == ["GC"]
    small = parse_counts_matrix(FIX / "counts_small_cohort.tsv", "PATIENT_SYNTH")
    assert analyse_expression(small, CFG, tissue="whole blood").refused_reason is not None


def test_genes_of_interest_filters_findings() -> None:
    res = analyse_expression(_matrix(60, outlier_factor=0.05), CFG, tissue="x", genes_of_interest=["G5"])
    assert res.findings == []
