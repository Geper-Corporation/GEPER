"""geper/engines/family/ped.py and config.py: pedigree validation and threshold configuration. SYNTHETIC data only."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from engines.family import ConfigRefusal, PedRefusal, analyse_family, parse_ped
from engines.family.config import REQUIRED, load_config
from engines.family.ped import SEX_FEMALE, SEX_MALE, SEX_UNKNOWN, parse_ped_lines

FIX = Path(__file__).parent / "fixtures" / "engine_family"
_spec = importlib.util.spec_from_file_location("engine_family_synth", FIX / "synth.py")
assert _spec is not None and _spec.loader is not None
synth = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(synth)


def test_trio_ped_parses():
    ped = parse_ped(str(FIX / "trio.ped"))
    assert ped.family_id == "FAM1"
    assert ped.parents_of("CHILD") == ("DAD", "MOM")
    assert ped.individuals["CHILD"].sex == SEX_MALE and ped.individuals["MOM"].sex == SEX_FEMALE
    assert ped.individuals["CHILD"].phenotype == "affected"


def test_comments_blank_lines_and_spaces_are_accepted():
    ped = parse_ped_lines(["# header", "", "F C D M 0 2", "F D 0 0 1 1", "F M 0 0 2 -9"])
    assert ped.individuals["C"].sex == SEX_UNKNOWN and ped.individuals["M"].phenotype == "missing"


@pytest.mark.parametrize(
    "lines, reason",
    [
        (["F C D M 1"], "ped_line_malformed:line1:5_columns"),
        (["F C D M 1 2 AA"], "ped_line_malformed:line1:7_columns"),
        (["F C 0 0 3 2"], "ped_sex_invalid:line1:3"),
        (["F C 0 0 1 7"], "ped_phenotype_invalid:line1:7"),
        (["F C 0 0 1 2", "G D 0 0 1 1"], "ped_multiple_families:F,G"),
        (["F C D M 1 2", "F D 0 0 1 1"], "ped_parent_not_listed:mother:M"),
        (["F C D M 1 2", "F D 0 0 2 1", "F M 0 0 2 1"], "ped_father_sex_contradiction:D:female"),
        (["F C D M 1 2", "F D 0 0 1 1", "F M 0 0 1 1"], "ped_mother_sex_contradiction:M:male"),
        (["F C P P 1 2", "F P 0 0 1 1"], "ped_same_individual_both_parents:C"),
        (["F C C 0 1 2"], "ped_individual_is_own_parent:C"),
        ([], "ped_empty"),
    ],
)
def test_invalid_pedigrees_are_refused(lines, reason):
    with pytest.raises(PedRefusal) as exc:
        parse_ped_lines(lines)
    assert reason in exc.value.reasons


def test_duplicate_individual_is_refused():
    with pytest.raises(PedRefusal) as exc:
        parse_ped(str(FIX / "ped_duplicate.ped"))
    assert exc.value.reasons == ["ped_duplicate_individual:DAD"]


def test_ancestry_cycle_is_refused():
    lines = ["F A B C 1 2", "F B A D 1 1", "F C 0 0 2 1", "F D 0 0 2 1"]
    with pytest.raises(PedRefusal) as exc:
        parse_ped_lines(lines)
    assert any(r.startswith("ped_ancestry_cycle:") for r in exc.value.reasons)


def test_three_generation_pedigree_without_cycle_is_accepted():
    lines = ["F GF 0 0 1 1", "F GM 0 0 2 1", "F D GF GM 1 1", "F M 0 0 2 1", "F C D M 2 2"]
    assert parse_ped_lines(lines).parents_of("C") == ("D", "M")


# ── config ──────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_complete_config_loads_with_sources():
    cfg = load_config(synth.config())
    assert set(cfg.to_dict()) == set(REQUIRED)
    assert all(v["source"] == synth.TEST_SOURCE for v in cfg.to_dict().values())


def test_there_are_no_defaults():
    with pytest.raises(ConfigRefusal) as exc:
        load_config({})
    assert sorted(exc.value.reasons) == sorted(f"config_missing:{k}" for k in REQUIRED)


@pytest.mark.parametrize(
    "mutate, reason",
    [
        (lambda c: c.pop("de_novo_min_parent_dp"), "config_missing:de_novo_min_parent_dp"),
        (lambda c: c.update(extra={"value": 1, "source": "x"}), "config_unknown_key:extra"),
        (lambda c: c["mendelian_min_gq"].update(source=""), "config_source_missing:mendelian_min_gq"),
        (lambda c: c["mendelian_min_gq"].update(value="20"), "config_value_not_numeric:mendelian_min_gq"),
        (lambda c: c["mendelian_min_dp"].update(value=10.5), "config_value_not_integer:mendelian_min_dp"),
        (lambda c: c["de_novo_max_parent_ab"].update(value=1.5), "config_value_out_of_range:de_novo_max_parent_ab"),
        (lambda c: c["de_novo_child_min_ab"].update(value=0.8), "config_child_ab_range_inverted"),
    ],
)
def test_invalid_config_is_refused(mutate, reason):
    cfg = synth.config()
    mutate(cfg)
    with pytest.raises(ConfigRefusal) as exc:
        load_config(cfg)
    assert reason in exc.value.reasons


# ── pedigree-driven availability ────────────────────────────────────────────────────────────────────────────────────────


def test_proband_without_parents_in_pedigree_is_unavailable_not_negative(tmp_path):
    ped = tmp_path / "solo.ped"
    ped.write_text("FAM1\tCHILD\t0\tMOM\t1\t2\nFAM1\tMOM\t0\t0\t2\t1\n")
    out = analyse_family(
        ped_path=str(ped),
        proband_id="CHILD",
        vcf_paths=str(FIX / "trio_multi.vcf"),
        assembly="GRCh38",
        config=synth.config(),
    )
    assert out["status"] == "unavailable"
    assert out["status_reasons"] == ["parent_missing_from_pedigree:father"]
    assert out["observations"] == [] and out["findings"] == []
    assert "NOT a finding of no de novo" in out["statement"]


def test_proband_not_in_pedigree_is_refused():
    from engines.family import FamilyRefusal

    with pytest.raises(FamilyRefusal):
        analyse_family(
            ped_path=str(FIX / "trio.ped"),
            proband_id="NOBODY",
            vcf_paths=str(FIX / "trio_multi.vcf"),
            assembly="GRCh38",
            config=synth.config(),
        )


def test_one_parser_serves_both_engines_and_they_agree_on_the_same_text():
    """The family engine and the sample-QC engine share engines/pedigree.py: the same PED gives the same individuals, and a
    PED that one refuses for a structural fault the other refuses too (each in its own error type)."""
    from engines.family.ped import PedRefusal
    from engines.family.ped import parse_ped_lines as family_parse
    from engines.sample_qc.ped import parse_ped as qc_parse
    from engines.sample_qc.vcf import SampleQcRefusal

    text = "F C D M 1 2\nF D 0 0 1 1\nF M 0 0 2 1\n"
    a, b = family_parse(text.splitlines()), qc_parse(text)
    assert list(a.individuals) == list(b.individuals) and a.individuals == b.individuals
    assert a.parents_of("C") == b.parents_of("C") == ("D", "M")
    assert b.expected_kinship("C", "D") == 0.25
    for bad in ("F C D M 1 2\nF D 0 0 2 1\nF M 0 0 2 1\n", "F A B 0 1 1\nF B A 0 1 1\n"):
        with pytest.raises(PedRefusal) as fam:
            family_parse(bad.splitlines())
        with pytest.raises(SampleQcRefusal) as qc:
            qc_parse(bad)
        assert fam.value.reasons == qc.value.reasons
    # only the family engine insists on one family; sample QC reads several and treats different families as unrelated
    two = "F1 A 0 0 1 1\nF2 B 0 0 1 1\n"
    with pytest.raises(PedRefusal):
        family_parse(two.splitlines())
    assert qc_parse(two).expected_kinship("A", "B") == 0.0
