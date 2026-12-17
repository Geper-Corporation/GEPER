"""Audit STEP 2/3 follow-up: pin the ACMG/AMP points-to-class boundaries of `ACMGRuleEngine._combine`.

Mutation testing (mutmut, audit/2026-12-17/mutation/run_mutmut.sh acmg) showed that moving any class boundary by one point
(`net >= 6` -> `>= 7`, `net <= -7` -> `< -7`, `net <= -1` -> `<= -2`) leaves all 1363 tests in the 53 ACMG-related test files
passing. The current boundaries are correct, so these tests pass today. They exist so that a one-point drift, which would
move a variant between Likely Pathogenic and VUS, fails the build.

Reference: Tavtigian et al. 2020 (Hum Mutat 41:1734), the points form of ACMG/AMP 2015 adopted by ClinGen SVI:
supporting 1, moderate 2, strong 4, very strong 8; Pathogenic >= 10, Likely Pathogenic 6..9, VUS 0..5,
Likely Benign -1..-6, Benign <= -7.
"""

from __future__ import annotations

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

acmg = pytest.importorskip("pipeline.acmg_rules")
ACMGRuleEngine, CriterionResult = acmg.ACMGRuleEngine, acmg.CriterionResult

POINTS = {"supporting": 1, "moderate": 2, "strong": 4, "very_strong": 8}


def expected_class(net: float) -> str:
    if net >= 10:
        return "Pathogenic"
    if net >= 6:
        return "Likely Pathogenic"
    if net <= -7:
        return "Benign"
    if net <= -1:
        return "Likely Benign"
    return "Uncertain Significance"


def _crit(code: str, direction: str, strength: str) -> CriterionResult:
    return CriterionResult(code=code, direction=direction, strength=strength, status="triggered", rationale="qa")


def _criteria_for(path: int, benign: int) -> dict:
    """`path` pathogenic and `benign` benign points, as supporting-strength criteria with neutral codes (never BA1 or BP6,
    the two codes `_combine` treats specially)."""
    out = {f"QA_P{i}": _crit(f"QA_P{i}", "pathogenic", "supporting") for i in range(path)}
    out.update({f"QA_B{i}": _crit(f"QA_B{i}", "benign", "supporting") for i in range(benign)})
    return out


@pytest.mark.parametrize("net", list(range(-12, 15)))
def test_A1_every_net_score_maps_to_the_published_class(net):
    criteria = _criteria_for(max(net, 0) + 2, max(-net, 0) + 2)  # +2/+2 so both sides are non-empty and cancel
    result = ACMGRuleEngine._combine(criteria)
    assert result.net_points == net
    assert result.classification == expected_class(net), (net, result.classification)


@pytest.mark.parametrize(
    "net, cls",
    [
        (-7, "Benign"),
        (-6, "Likely Benign"),
        (-1, "Likely Benign"),
        (0, "Uncertain Significance"),
        (5, "Uncertain Significance"),
        (6, "Likely Pathogenic"),
        (9, "Likely Pathogenic"),
        (10, "Pathogenic"),
    ],
)
def test_A2_each_boundary_itself(net, cls):
    assert ACMGRuleEngine._combine(_criteria_for(max(net, 0), max(-net, 0))).classification == cls


strength = st.sampled_from(sorted(POINTS))


@settings(max_examples=300, deadline=None)
@given(st.lists(st.tuples(st.sampled_from(["pathogenic", "benign"]), strength), max_size=10))
def test_A3_classification_is_a_function_of_the_net_points_only(items):
    criteria = {f"QA_{i}": _crit(f"QA_{i}", d, s) for i, (d, s) in enumerate(items)}
    net = sum(POINTS[s] * (1 if d == "pathogenic" else -1) for d, s in items)
    result = ACMGRuleEngine._combine(criteria)
    assert result.net_points == net
    assert result.classification == expected_class(net)
