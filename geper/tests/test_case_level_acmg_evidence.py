"""
Laboratory-asserted case-level ACMG/AMP evidence (pipeline/case_evidence.py) through ACMGRuleEngine.evaluate().

For every case-level criterion: a positive case (data meeting the published definition triggers it), a negative case
(data not meeting it gives "not_triggered", never a forced trigger), and the independent-review checkpoint (an entry
without a second, different reviewer is never counted). Plus the parser's refusals and the default: no case evidence
means every one of these criteria is reported exactly as before.
"""

import copy
import json

import pytest

from pipeline.acmg_rules import _NEVER_INTEGRATED_ACMG_CODES, ACMGRuleEngine
from pipeline.case_evidence import (
    CASE_LEVEL_CODES,
    CaseEvidenceError,
    load_case_evidence,
    parse_case_evidence,
)

VARIANT = {"chrom": "chr7", "pos": 117559590, "ref": "A", "alt": "G"}

_REVIEWED = {
    "asserted_by": "scientist.a",
    "asserted_at": "2026-11-02T10:00:00Z",
    "reviewed_by": "director.b",
    "reviewed_at": "2026-11-03T09:00:00Z",
    "evidence_reference": "LAB-CASE-0042",
}


def _doc(*entries):
    return {"schema": "geper.case_evidence/1", "assembly": "GRCh38", "entries": list(entries)}


def _entry(criterion, data, **extra):
    return {"criterion": criterion, "variant": dict(VARIANT), "data": data, **_REVIEWED, **extra}


def _evaluate(*entries):
    evidence = parse_case_evidence(_doc(*entries)).for_variant("7", 117559590, "a", "g")
    out = ACMGRuleEngine().evaluate(
        variant_dict={"chrom": "7", "pos": 117559590, "ref": "A", "alt": "G"}, case_evidence=evidence
    )
    return out["all_criteria"], out


def _status(criteria, code):
    return criteria[code]["status"], criteria[code]["strength"]


POSITIVE = [
    ("PS2", {"parentage": "confirmed", "phenotype_consistent": True, "family_history_absent": True}, "strong"),
    ("PM6", {"parentage": "assumed", "phenotype_consistent": True, "family_history_absent": True}, "moderate"),
    ("PM3", {"inheritance": "recessive", "phase": "trans", "other_variant_classification": "pathogenic"}, "moderate"),
    ("BP2", {"phase": "cis", "other_variant_classification": "pathogenic"}, "supporting"),
    ("PP1", {"inheritance": "dominant", "informative_meioses": 3, "families": 1}, "supporting"),
    ("BS4", {"affected_noncarriers": 2, "phenocopy_considered": True}, "strong"),
    (
        "BS2",
        {
            "inheritance": "dominant",
            "zygosity": "heterozygous",
            "unaffected_adults": 3,
            "full_penetrance_by_observed_age": True,
        },
        "strong",
    ),
    ("BP5", {"alternate_molecular_basis": "NM_000000.0:c.1A>G in GENEX", "multilocus_contribution_excluded": True}, "supporting"),
    ("PS4", {"odds_ratio": 12.0, "ci_lower": 3.1}, "strong"),
]

NEGATIVE = [
    ("PS2", {"parentage": "assumed", "phenotype_consistent": True, "family_history_absent": True}),
    ("PS2", {"parentage": "confirmed", "phenotype_consistent": False, "family_history_absent": True}),
    ("PM6", {"parentage": "assumed", "phenotype_consistent": True, "family_history_absent": False}),
    ("PM3", {"inheritance": "dominant", "phase": "trans", "other_variant_classification": "pathogenic"}),
    ("PM3", {"inheritance": "recessive", "phase": "unknown", "other_variant_classification": "pathogenic"}),
    ("PM3", {"inheritance": "recessive", "phase": "trans", "other_variant_classification": "uncertain_significance"}),
    ("BP2", {"phase": "trans", "other_variant_classification": "pathogenic", "inheritance": "recessive"}),
    ("BP2", {"phase": "cis", "other_variant_classification": "likely_benign"}),
    ("PP1", {"inheritance": "dominant", "informative_meioses": 2, "families": 1}),
    ("PP1", {"inheritance": "recessive", "informative_meioses": 6, "families": 1}),
    ("BS4", {"affected_noncarriers": 1, "phenocopy_considered": False}),
    ("BS4", {"affected_noncarriers": 0, "phenocopy_considered": True}),
    ("BS2", {"inheritance": "recessive", "zygosity": "heterozygous", "unaffected_adults": 5, "full_penetrance_by_observed_age": True}),
    ("BS2", {"inheritance": "dominant", "zygosity": "heterozygous", "unaffected_adults": 2, "full_penetrance_by_observed_age": False}),
    ("BP5", {"alternate_molecular_basis": "GENEX", "multilocus_contribution_excluded": False}),
    ("PS4", {"odds_ratio": 4.0, "ci_lower": 2.0}),
    ("PS4", {"odds_ratio": 9.0, "ci_lower": 0.8}),
]


def test_every_case_level_code_has_a_positive_case():
    assert {code for code, _, _ in POSITIVE} == set(CASE_LEVEL_CODES)


@pytest.mark.parametrize("code,data,strength", POSITIVE, ids=[p[0] for p in POSITIVE])
def test_data_meeting_the_definition_triggers_at_the_default_strength(code, data, strength):
    criteria, _ = _evaluate(_entry(code, data))
    assert _status(criteria, code) == ("triggered", strength)
    details = criteria[code]["details"]["case_level_evidence"]
    assert details["independently_reviewed"] is True
    assert details["evidence_reference"] == "LAB-CASE-0042"
    assert criteria[code]["evidence_sources"] == ["Laboratory case evidence"]


@pytest.mark.parametrize("code,data", NEGATIVE, ids=[f"{n[0]}-{i}" for i, n in enumerate(NEGATIVE)])
def test_data_not_meeting_the_definition_is_not_triggered(code, data):
    criteria, _ = _evaluate(_entry(code, data))
    assert criteria[code]["status"] == "not_triggered"
    assert criteria[code]["rationale"].startswith("Laboratory case evidence")


@pytest.mark.parametrize("code,data,_strength", POSITIVE, ids=[p[0] for p in POSITIVE])
def test_an_entry_without_an_independent_reviewer_is_never_counted(code, data, _strength):
    for review in ({"reviewed_by": None, "reviewed_at": None}, {"reviewed_by": "scientist.a"}):
        raw = _entry(code, data)
        raw.update(review)
        raw = {k: v for k, v in raw.items() if v is not None}
        criteria, out = _evaluate(raw)
        assert criteria[code]["status"] == "not_evaluated"
        assert criteria[code]["details"]["independent_review_pending"] is True
        assert "independently reviewed" in criteria[code]["rationale"]


@pytest.mark.parametrize(
    "meioses,families,strength",
    [(3, 1, "supporting"), (4, 1, "moderate"), (5, 1, "strong"), (2, 2, "supporting"), (3, 3, "moderate"), (4, 2, "strong")],
)
def test_pp1_strength_follows_jarvik_and_browning_2016(meioses, families, strength):
    criteria, _ = _evaluate(_entry("PP1", {"inheritance": "dominant", "informative_meioses": meioses, "families": families}))
    assert _status(criteria, "PP1") == ("triggered", strength)


def test_pp1_accepts_a_laboratory_computed_probability_for_other_models():
    data = {"inheritance": "recessive", "cosegregation_probability": 1 / 20, "families": 1}
    criteria, _ = _evaluate(_entry("PP1", data))
    assert _status(criteria, "PP1") == ("triggered", "moderate")


def test_a_stated_basis_allows_a_modulated_strength_and_is_printed():
    raw = _entry(
        "PS2",
        {"parentage": "confirmed", "phenotype_consistent": True, "family_history_absent": True},
        strength="very_strong",
        strength_basis="ClinGen SVI de novo recommendation v1.1, 4 points (two confirmed probands)",
    )
    criteria, _ = _evaluate(raw)
    assert _status(criteria, "PS2") == ("triggered", "very_strong")
    assert "ClinGen SVI de novo recommendation v1.1" in criteria["PS2"]["rationale"]


def test_pm3_with_a_likely_pathogenic_partner_needs_a_stated_basis():
    data = {"inheritance": "recessive", "phase": "trans", "other_variant_classification": "likely_pathogenic"}
    criteria, _ = _evaluate(_entry("PM3", data))
    assert criteria["PM3"]["status"] == "not_triggered"
    criteria, _ = _evaluate(_entry("PM3", data, strength="supporting", strength_basis="ClinGen SVI PM3 v1.0"))
    assert _status(criteria, "PM3") == ("triggered", "supporting")


def test_case_evidence_moves_the_classification_through_the_points_table():
    _, without = _evaluate()
    criteria, with_de_novo = _evaluate(
        _entry("PS2", {"parentage": "confirmed", "phenotype_consistent": True, "family_history_absent": True})
    )
    assert criteria["PS2"]["status"] == "triggered"
    assert with_de_novo["pathogenic_points"] == (without["pathogenic_points"] or 0) + 4


def test_without_case_evidence_every_case_level_criterion_is_unchanged():
    baseline = ACMGRuleEngine().evaluate(variant_dict={"chrom": "7", "pos": 117559590, "ref": "A", "alt": "G"})
    explicit = ACMGRuleEngine().evaluate(
        variant_dict={"chrom": "7", "pos": 117559590, "ref": "A", "alt": "G"}, case_evidence={}
    )
    assert baseline == explicit
    by_code = baseline["all_criteria"]
    for code in set(_NEVER_INTEGRATED_ACMG_CODES) - {"PP5", "PP2"}:
        assert by_code[code]["status"] == "not_evaluated"


def test_mitochondrial_variants_do_not_take_nuclear_case_level_rules():
    raw = _entry("PS2", {"parentage": "confirmed", "phenotype_consistent": True, "family_history_absent": True})
    raw["variant"] = {"chrom": "chrM", "pos": 3243, "ref": "A", "alt": "G"}
    evidence = parse_case_evidence(_doc(raw)).for_variant("MT", 3243, "A", "G")
    out = ACMGRuleEngine().evaluate(variant_dict={"chrom": "MT", "pos": 3243, "ref": "A", "alt": "G"}, case_evidence=evidence)
    ps2 = out["all_criteria"]["PS2"]
    assert ps2["status"] == "not_evaluated"
    assert "McCormick" in ps2["rationale"]


def test_refuted_gene_validity_keeps_pp1_not_triggered_whatever_the_pedigree():
    evidence = parse_case_evidence(
        _doc(_entry("PP1", {"inheritance": "dominant", "informative_meioses": 6, "families": 2}))
    ).for_variant("7", 117559590, "A", "G")
    clingen = {"found": True, "gene_symbol": "GENEX", "clinical_validity_summary": "Refuted"}
    out = ACMGRuleEngine().evaluate(
        variant_dict={"chrom": "7", "pos": 117559590, "ref": "A", "alt": "G"},
        clingen_result=clingen,
        case_evidence=evidence,
    )
    pp1 = out["all_criteria"]["PP1"]
    assert pp1["status"] == "not_triggered"
    assert "Refuted" in pp1["rationale"]


# ---------------------------------------------------------------------------
# Parser refusals: a malformed file is refused whole.
# ---------------------------------------------------------------------------

_GOOD = _entry("BS4", {"affected_noncarriers": 1, "phenocopy_considered": True})


@pytest.mark.parametrize(
    "mutate,message",
    [
        (lambda d: d.update(schema="other/1"), "schema"),
        (lambda d: d.update(assembly="GRCh37"), "GRCh38"),
        (lambda d: d["entries"][0].update(criterion="PP5"), "not case-level"),
        (lambda d: d["entries"][0].update(criterion="PVS1"), "not case-level"),
        (lambda d: d["entries"][0].pop("asserted_by"), "asserted_by"),
        (lambda d: d["entries"][0].pop("evidence_reference"), "evidence_reference"),
        (lambda d: d["entries"][0].update(variant={"chrom": "7", "pos": "x", "ref": "A", "alt": "G"}), "variant"),
        (lambda d: d["entries"][0].update(strength="strong"), "strength_basis"),
        (lambda d: d["entries"][0].update(strength="huge", strength_basis="x"), "strength"),
        (lambda d: d["entries"].append(copy.deepcopy(d["entries"][0])), "second BS4"),
        (lambda d: d.update(entries={}), "list"),
    ],
)
def test_malformed_files_are_refused(mutate, message):
    document = _doc(copy.deepcopy(_GOOD))
    mutate(document)
    with pytest.raises(CaseEvidenceError, match=message):
        parse_case_evidence(document)


def test_pp1_strength_cannot_be_supplied_because_it_is_computed():
    raw = _entry("PP1", {"inheritance": "dominant", "informative_meioses": 3, "families": 1}, strength="strong", strength_basis="x")
    with pytest.raises(CaseEvidenceError, match="PP1 strength is computed"):
        parse_case_evidence(_doc(raw))


def test_load_reads_a_file_and_refuses_invalid_json(tmp_path):
    good = tmp_path / "case.json"
    good.write_text(json.dumps(_doc(_GOOD)))
    assert len(load_case_evidence(str(good)).entries) == 1
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    with pytest.raises(CaseEvidenceError, match="not valid JSON"):
        load_case_evidence(str(bad))
