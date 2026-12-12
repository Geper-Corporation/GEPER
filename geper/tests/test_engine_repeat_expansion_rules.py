"""Repeat-expansion engine: interpretation rules.

CI spanning a category boundary; the beyond-read-length guard (never an exact size); FXN biallelic logic; FMR1 without sex
inference; locus-level call status. All inputs are synthetic allele calls.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Sequence

import pytest

from engines.repeat_expansion.catalogue import load_catalogue
from engines.repeat_expansion.interpret import LOWER_BOUND_NOTE, interpret_allele, interpret_locus
from engines.repeat_expansion.parsers import AlleleCall

CAT = load_catalogue()
READ = 150


def A(n: int, lo: int | None = None, hi: int | None = None, so: str = "SPANNING") -> AlleleCall:
    return AlleleCall(n, n if lo is None else lo, n if hi is None else hi, so)


def allele(locus: str, a: AlleleCall, read: int = READ) -> Dict[str, Any]:
    return interpret_allele(CAT.locus(locus), a, read, 0)


def locus(name: str, alleles: Sequence[AlleleCall], read: int = READ) -> Dict[str, Any]:
    return interpret_locus(CAT.locus(name), alleles, read)


# ── CI spanning a boundary ─────────────────────────────────────────────────────────────────────────────────────────────


def test_ci_spanning_reduced_and_full_penetrance_is_read_as_reduced_never_positive() -> None:
    r = allele("HTT", A(40, 38, 42))  # point estimate is full penetrance; CI is not
    assert r["category"] == "uncertain"
    assert r["classification"] == "reduced_penetrance"
    assert r["categories_spanned"] == ["reduced_penetrance", "full_penetrance"]
    assert any("spans a category boundary" in n for n in r["notes"])


def test_ci_spanning_normal_and_intermediate_is_intermediate_never_benign() -> None:
    r = allele("HTT", A(26, 25, 27))
    assert (r["category"], r["classification"]) == ("uncertain", "intermediate")


def test_ci_spanning_three_categories_picks_most_severe_uncertain() -> None:
    r = allele("HTT", A(36, 30, 41))
    assert r["classification"] == "reduced_penetrance"
    assert r["category"] == "uncertain"


def test_ci_on_the_boundary_but_not_across_it_is_not_spanning() -> None:
    r = allele("HTT", A(41, 40, 43))
    assert (r["category"], r["classification"]) == ("positive", "full_penetrance")
    assert r["notes"] == []


def test_dominant_locus_with_ci_spanning_full_boundary_is_uncertain_not_positive() -> None:
    r = locus("HTT", [A(17), A(40, 39, 41)])
    assert r["category"] == "uncertain"
    assert r["call_status"] == "detected"


# ── beyond read length: never an exact size ────────────────────────────────────────────────────────────────────────────


def test_inrepeat_support_gives_lower_bound_only_and_confirmation_note() -> None:
    r = allele("HTT", A(45, 30, 60, "INREPEAT"))
    assert r["sizing"] == "lower_bound_estimate"
    assert r["exact_size_repeat_units"] is None
    assert r["lower_bound_repeat_units"] == 30
    assert LOWER_BOUND_NOTE in r["notes"]
    assert r["orthogonal_confirmation_required"] is True
    assert (r["category"], r["classification"]) == ("uncertain", "expansion_suspected")


def test_flanking_support_is_also_a_lower_bound() -> None:
    r = allele("DMPK", A(30, 25, 35, "FLANKING"))
    assert r["sizing"] == "lower_bound_estimate" and r["exact_size_repeat_units"] is None


def test_spanning_reads_but_ci_at_read_length_is_a_lower_bound() -> None:
    # 50 CAG = 150 bp = read length: spanning reads cannot measure it.
    r = allele("HTT", A(45, 45, 50, "SPANNING"), read=150)
    assert r["sizing"] == "lower_bound_estimate"
    assert r["exact_size_repeat_units"] is None
    assert any("read_length_150bp" in x for x in r["lower_bound_reasons"])
    # one unit shorter (49 x 3 = 147 bp) is still measurable
    r2 = allele("HTT", A(45, 45, 49, "SPANNING"), read=150)
    assert r2["sizing"] == "spanning_reads_within_read_length"
    assert r2["exact_size_repeat_units"] == 45


def test_read_length_comes_from_configuration_not_a_guess() -> None:
    a = A(60, 60, 60)  # 180 bp CAG
    assert allele("HTT", a, read=150)["sizing"] == "lower_bound_estimate"
    assert allele("HTT", a, read=250)["sizing"] == "spanning_reads_within_read_length"


def test_lower_bound_already_pathogenic_is_detected_positive_with_confirmation() -> None:
    r = locus("C9orf72", [A(2), A(800, 60, 1500, "INREPEAT")])
    assert r["call_status"] == "detected"
    assert r["category"] == "positive"
    assert r["classification"] == "pathogenic"
    assert r["orthogonal_confirmation_required"] is True
    assert LOWER_BOUND_NOTE in r["notes"]
    big = r["alleles"][1]
    assert big["exact_size_repeat_units"] is None and big["lower_bound_repeat_units"] == 60


def test_lower_bound_below_pathogenic_is_uncertain_call() -> None:
    r = locus("C9orf72", [A(2), A(40, 20, 90, "INREPEAT")])
    assert r["call_status"] == "uncertain"
    assert r["category"] == "uncertain"
    assert r["classification"] == "expansion_suspected"


@pytest.mark.parametrize("so", ["INREPEAT", "FLANKING", "SPANNING"])
def test_no_lower_bound_allele_ever_reports_an_exact_size(so: str) -> None:
    for n in (30, 60, 120, 300, 1000):
        r = allele("FMR1", A(n, n - 5, n + 50, so))
        if r["sizing"] == "lower_bound_estimate":
            assert r["exact_size_repeat_units"] is None
            assert "exact" not in json.dumps(r["notes"]).lower()


# ── FXN: autosomal recessive ───────────────────────────────────────────────────────────────────────────────────────────


def test_fxn_one_full_allele_is_a_carrier_uncertain_not_positive() -> None:
    r = locus("FXN", [A(9), A(700, 600, 900, "INREPEAT")])
    assert r["category"] == "uncertain"
    assert r["classification"] == "monoallelic_expansion_carrier"
    assert r["call_status"] == "detected"  # the lower bound itself is in the full range


def test_fxn_both_alleles_full_is_positive() -> None:
    r = locus("FXN", [A(700, 600, 900, "INREPEAT"), A(900, 800, 1100, "INREPEAT")])
    assert r["category"] == "positive"
    assert r["classification"].startswith("biallelic_")
    assert r["orthogonal_confirmation_required"] is True


def test_fxn_one_full_one_premutation_is_uncertain() -> None:
    r = locus("FXN", [A(40, 39, 41), A(700, 600, 900, "INREPEAT")])
    assert r["category"] == "uncertain"
    assert r["classification"] == "one_positive_allele_and_one_uncertain_allele"


def test_fxn_single_reported_allele_is_never_positive() -> None:
    r = locus("FXN", [A(700, 600, 900, "INREPEAT")])
    assert r["category"] == "uncertain"
    assert r["classification"] == "allele_count_not_two_for_biallelic_locus"


def test_fxn_both_normal_is_benign() -> None:
    assert locus("FXN", [A(8), A(9)])["category"] == "benign"


def test_dominant_locus_single_full_allele_is_positive() -> None:
    assert locus("ATXN3", [A(20), A(65, 64, 66)])["category"] == "positive"


# ── FMR1: X-linked, no sex inference ───────────────────────────────────────────────────────────────────────────────────


def test_fmr1_single_allele_is_reported_per_allele_without_sex_inference() -> None:
    r = locus("FMR1", [A(30)])
    assert len(r["alleles"]) == 1
    assert r["category"] == "benign"
    text = json.dumps(r).lower()
    for word in ("male", 'hemizygous"', "inferred_sex", '"sex"'):
        assert word not in text
    assert any("sex is not inferred" in n for n in r["notes"])


def test_fmr1_two_alleles_premutation_and_normal_reported_per_allele() -> None:
    r = locus("FMR1", [A(30), A(80, 75, 85, "FLANKING")])
    assert [a["allele_index"] for a in r["alleles"]] == [0, 1]
    assert r["alleles"][0]["classification"] == "normal"
    assert r["alleles"][1]["sizing"] == "lower_bound_estimate"  # 85 x 3 = 255 bp >= 150
    assert r["category"] == "uncertain"
    assert r["call_status"] == "uncertain"


def test_fmr1_premutation_sized_with_long_reads_is_premutation() -> None:
    r = locus("FMR1", [A(30), A(80, 78, 82)], read=15_000)
    assert r["classification"] == "premutation"
    assert r["category"] == "uncertain"
    assert r["call_status"] == "detected"
