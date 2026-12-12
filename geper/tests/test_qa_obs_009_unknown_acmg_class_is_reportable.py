"""
QA-OBS-009 regression: an ACMG class outside the closed vocabulary is counted as REPORTABLE, never silently as negative.

`reportable_variant_count` decides whether the opt-in negative-result pathway may claim "none met the criteria for reporting". It used to
count only exact-case members of REPORTABLE_CLASSES, so `"pathogenic"`, `"VUS"` or `"garbage"` counted as NOT reportable. Now only an
exact `Benign` / `Likely Benign` is left out; anything else, including a missing or non-string class, is reportable.
"""

from __future__ import annotations

import pytest

from report import negative_result as nr


def _variant(cls):
    return {"interpretation": {"acmg_evaluation": {"classification": cls}}}


@pytest.mark.parametrize("cls", ["Pathogenic", "Likely Pathogenic", "Uncertain Significance"])
def test_every_member_of_the_reportable_vocabulary_counts(cls):
    assert nr.reportable_variant_count([_variant(cls)]) == 1


@pytest.mark.parametrize("cls", ["Benign", "Likely Benign"])
def test_only_exact_benign_classes_are_left_out(cls):
    assert nr.reportable_variant_count([_variant(cls)]) == 0


@pytest.mark.parametrize(
    "cls",
    ["pathogenic", "PATHOGENIC", "Likely pathogenic", "likely_pathogenic", "VUS", "Uncertain significance", "benign", "Benign ", "garbage", "", " ", 0, 1.5, ["Benign"], {"x": 1}, True],
)
def test_anything_outside_the_vocabulary_is_reportable(cls):
    assert nr.reportable_variant_count([_variant(cls)]) == 1


def test_a_missing_class_or_a_malformed_variant_is_reportable():
    assert nr.reportable_variant_count([{}, {"interpretation": None}, {"interpretation": {"acmg_evaluation": None}}, _variant(None), "not a mapping"]) == 5


def test_a_mixed_list_counts_each_variant_once():
    variants = [_variant("Benign"), _variant("Likely Benign"), _variant("Pathogenic"), _variant("garbage"), _variant(None)]
    assert nr.reportable_variant_count(variants) == 3


def test_the_empty_list_is_zero():
    assert nr.reportable_variant_count([]) == 0


def test_the_vocabulary_constants_are_disjoint_and_closed():
    assert nr.REPORTABLE_CLASSES.isdisjoint(nr.NON_REPORTABLE_CLASSES)
    assert nr.NON_REPORTABLE_CLASSES == frozenset({"Benign", "Likely Benign"})
