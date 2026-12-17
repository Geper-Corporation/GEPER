"""
The ACMG/AMP points-to-class boundaries of `ACMGRuleEngine._combine`, pinned for every net score (QA_REPORT.md QA-F12).

Mutation testing showed that moving any class boundary by one point (`net >= 6` -> `>= 7`, `net <= -7` -> `< -7`,
`net <= -1` -> `<= -2`) left all 1,363 ACMG-related tests passing: a one-point drift that moves a variant between Likely
Pathogenic and VUS would have shipped unnoticed. These tests fail on each of those mutants.

Reference: Tavtigian et al. 2020 (Hum Mutat 41:1734), the points form of ACMG/AMP 2015 adopted by ClinGen SVI: supporting 1,
moderate 2, strong 4, very strong 8; Pathogenic >= 10, Likely Pathogenic 6..9, VUS 0..5, Likely Benign -1..-6, Benign <= -7.
"""

from __future__ import annotations

import itertools

import pytest

from pipeline.acmg_rules import ACMGRuleEngine, CriterionResult

POINTS = {"supporting": 1, "moderate": 2, "strong": 4, "very_strong": 8}


def published_class(net: int) -> str:
    if net >= 10:
        return "Pathogenic"
    if net >= 6:
        return "Likely Pathogenic"
    if net <= -7:
        return "Benign"
    if net <= -1:
        return "Likely Benign"
    return "Uncertain Significance"


def _criterion(code: str, direction: str, strength: str) -> CriterionResult:
    return CriterionResult(
        code=code, direction=direction, strength=strength, status="triggered", rationale="boundary test"
    )


def _supporting(pathogenic: int, benign: int) -> dict:
    """Neutral codes only: never BA1 or BP6, the two codes `_combine` treats specially."""
    out = {f"TEST_P{i}": _criterion(f"TEST_P{i}", "pathogenic", "supporting") for i in range(pathogenic)}
    out.update({f"TEST_B{i}": _criterion(f"TEST_B{i}", "benign", "supporting") for i in range(benign)})
    return out


@pytest.mark.parametrize("net", range(-12, 15))
def test_every_net_score_from_minus_12_to_14_maps_to_the_published_class(net):
    # Both directions present (+2 / +2 cancel), so the class depends on the net, not on one side being empty.
    result = ACMGRuleEngine._combine(_supporting(max(net, 0) + 2, max(-net, 0) + 2))
    assert result.net_points == net
    assert result.classification == published_class(net)


@pytest.mark.parametrize(
    "net, expected",
    [
        (-8, "Benign"),
        (-7, "Benign"),
        (-6, "Likely Benign"),
        (-2, "Likely Benign"),
        (-1, "Likely Benign"),
        (0, "Uncertain Significance"),
        (5, "Uncertain Significance"),
        (6, "Likely Pathogenic"),
        (9, "Likely Pathogenic"),
        (10, "Pathogenic"),
    ],
)
def test_each_side_of_each_boundary_with_one_direction_only(net, expected):
    assert ACMGRuleEngine._combine(_supporting(max(net, 0), max(-net, 0))).classification == expected


@pytest.mark.parametrize(
    "strengths",
    [combo for size in range(1, 4) for combo in itertools.combinations_with_replacement(sorted(POINTS), size)],
)
def test_mixed_strengths_are_summed_by_points_before_the_class_is_chosen(strengths):
    pathogenic = {f"TEST_P{i}": _criterion(f"TEST_P{i}", "pathogenic", s) for i, s in enumerate(strengths)}
    net = sum(POINTS[s] for s in strengths)
    result = ACMGRuleEngine._combine(pathogenic)
    assert result.net_points == net
    assert result.classification == published_class(net)
    benign = {f"TEST_B{i}": _criterion(f"TEST_B{i}", "benign", s) for i, s in enumerate(strengths)}
    result = ACMGRuleEngine._combine(benign)
    assert result.net_points == -net
    assert result.classification == published_class(-net)
