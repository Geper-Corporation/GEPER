"""geper/engines/family/analysis.py: Mendelian QC, de novo candidates, inherited patterns, X/PAR handling, compound-het phase,
the supplementary-section contract and performance. SYNTHETIC trios only (fixtures/engine_family/synth.py documents the truth).
"""

from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import pytest

from engines.family import ACMG_NOTE, SCHEMA, analyse_family
from engines.family.analysis import CTX_AUTOSOMAL, CTX_X_NONPAR, CTX_X_PAR, mendelian_status, site_context
from engines.family.genotypes import Call
from engines.family.pars import PARS, par_name
from engines.small_variant import adapter as sva
from shared import genomic_result as gr

FIX = Path(__file__).parent / "fixtures" / "engine_family"
_spec = importlib.util.spec_from_file_location("engine_family_synth", FIX / "synth.py")
assert _spec is not None and _spec.loader is not None
synth = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(synth)

PED = str(FIX / "trio.ped")
MULTI = str(FIX / "trio_multi.vcf")
GENES = str(FIX / "genes.bed")


def _run(vcf=MULTI, ped=PED, **kw):
    kw.setdefault("config", synth.config())
    return analyse_family(ped_path=ped, proband_id="CHILD", vcf_paths=vcf, assembly="GRCh38", **kw)


@pytest.fixture(scope="module")
def section():
    return _run(gene_intervals_path=GENES)


def _obs(section, obs_id):
    return next(o for o in section["observations"] if o["observation_id"] == obs_id)


def _ids(section, prefix=""):
    return {o["observation_id"] for o in section["observations"] if o["type"].startswith(prefix)}


def _call(gt: str) -> Call:
    alleles = tuple(None if a == "." else int(a) for a in gt.replace("|", "/").split("/"))
    return Call(alleles, "|" in gt, 99, 40, None, None, None, "PASS", "variant_record", gt)


# ── Mendelian consistency and trio QC ───────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "child, father, mother, expected",
    [
        ("0/1", "0/1", "0/0", "consistent"),
        ("1/1", "0/1", "0/1", "consistent"),
        ("0/1", "0/0", "0/0", "inconsistent"),
        ("1/1", "0/0", "0/1", "inconsistent"),
        ("0/0", "1/1", "0/1", "inconsistent"),
        ("0/1", "./.", "0/0", "undetermined"),
    ],
)
def test_autosomal_mendelian_status(child, father, mother, expected):
    calls = [_call(child), _call(father), _call(mother)]
    assert mendelian_status(CTX_AUTOSOMAL, "male", calls)[0] == expected


def test_x_nonpar_male_needs_only_the_mother():
    assert mendelian_status(CTX_X_NONPAR, "male", [_call("1"), None, _call("0/1")])[0] == "consistent"
    assert mendelian_status(CTX_X_NONPAR, "male", [_call("1"), None, _call("0/0")])[0] == "inconsistent"
    assert mendelian_status(CTX_X_NONPAR, "male", [_call("0/1"), None, _call("0/1")]) == (
        "inconsistent",
        "proband_ploidy_anomalous",
    )
    assert mendelian_status(CTX_X_NONPAR, "female", [_call("0/1"), _call("1"), _call("0/0")])[0] == "consistent"
    assert mendelian_status(CTX_X_NONPAR, "female", [_call("1/1"), _call("0"), _call("0/1")])[0] == "inconsistent"
    assert mendelian_status(CTX_X_NONPAR, "unknown", [_call("1"), _call("0"), _call("0/1")])[0] == "undetermined"


def test_mendelian_error_rate_over_high_quality_autosomal_sites(section):
    m = section["qc"]["metrics"]
    # 300 background + 2:1000, 2:2000, 2:4000, 3:x (8), 4:1000, 5:1000 are HQ; 2:3000 (father DP 5) and 2:5000 (no-call) not.
    assert m["high_quality_autosomal_informative_sites"] == 300 + 3 + 8 + 2
    assert m["high_quality_autosomal_inconsistent_sites"] == 3  # 2:1000 and 2:4000 (de novo) and 5:1000
    assert m["mendelian_error_rate"] == pytest.approx(3 / 313, abs=1e-8)
    assert {(e["locus"]["chrom"], e["locus"]["pos"]) for e in m["inconsistent_examples"]} == {
        ("2", 1000),
        ("2", 4000),
        ("5", 1000),
    }
    assert section["qc"]["verdict"] == "pass" and section["status"] == "completed"


def test_failed_trio_qc_is_unavailable_never_a_negative():
    out = _run(config=synth.config(mendelian_max_error_rate=0.001), gene_intervals_path=GENES)
    assert out["status"] == "unavailable" and out["qc"]["verdict"] == "fail"
    assert out["status_reasons"][0] == "trio_qc_failed"
    assert out["status_reasons"][1].startswith("mendelian_error_rate_above_maximum")
    assert out["observations"] == [] and out["findings"] == [] and out["filtered_candidates"] == []
    assert "NOT a finding of no de novo" in out["statement"]


def test_too_few_informative_sites_is_unavailable():
    out = _run(config=synth.config(mendelian_min_informative_sites=10_000))
    assert out["status"] == "unavailable"
    assert out["status_reasons"][1].startswith("mendelian_informative_sites_below_minimum:313<10000")


def test_a_swapped_father_fails_trio_qc(tmp_path):
    """Sample-swap simulation: the 'father' column is an unrelated individual (alternating genotypes)."""
    sites = []
    for chrom, pos, ref, alt, (c, d, m) in synth.SITES:
        if chrom == "1":
            d = synth.g("1/1") if c[0] in ("0/0",) or c[0] == "0/1" and m[0] == "0/1" else synth.g("0/0")
        sites.append((chrom, pos, ref, alt, (c, d, m)))
    p = tmp_path / "swap.vcf"
    p.write_text(synth.multi_sample_vcf(sites))
    out = _run(vcf=str(p))
    assert out["status"] == "unavailable"
    assert out["qc"]["metrics"]["mendelian_error_rate"] > 0.05


# ── de novo candidates ──────────────────────────────────────────────────────────────────────────────────────────────────


def test_true_de_novo_is_reported_with_parental_depths_and_filters(section):
    o = _obs(section, "family:de_novo:2:1000:C>T")
    assert o["type"] == "possible_de_novo"
    assert o["genotypes"]["father"]["dp"] == 40 and o["genotypes"]["father"]["allele_balance"] == 0.0
    assert o["genotypes"]["mother"]["dp"] == 38 and o["genotypes"]["proband"]["allele_balance"] == 0.5
    assert set(o["filters_passed"]) == {
        "proband_filter_pass",
        "proband_gq",
        "proband_depth",
        "proband_allele_balance",
        "father_filter_pass",
        "father_gq",
        "father_depth",
        "father_allele_balance",
        "mother_filter_pass",
        "mother_gq",
        "mother_depth",
        "mother_allele_balance",
    }
    assert o["flags"] == []
    assert o["reviewer_criteria_to_consider"] == ["PS2", "PM6"]


def test_inherited_variant_is_not_a_de_novo_candidate(section):
    assert "family:de_novo:2:2000:G>A" not in _ids(section)
    assert all(f["candidate_id"] != "family:de_novo:2:2000:G>A" for f in section["filtered_candidates"])


def test_low_depth_parent_is_filtered_not_reported(section):
    assert "family:de_novo:2:3000:A>G" not in _ids(section)
    filtered = next(f for f in section["filtered_candidates"] if f["candidate_id"] == "family:de_novo:2:3000:A>G")
    assert filtered["failed_filters"] == ["father_gq", "father_depth"]
    assert filtered["genotypes"]["father"]["dp"] == 5


def test_parental_alt_reads_raise_a_mosaicism_caveat(section):
    o = _obs(section, "family:de_novo:2:4000:T>C")
    assert any(f.startswith("parental_alt_reads_present:father:3") for f in o["flags"])
    assert o["genotypes"]["father"]["allele_balance"] == 0.075


def test_parental_alt_reads_above_the_threshold_are_filtered():
    out = _run(config=synth.config(de_novo_max_parent_ab=0.05))
    f = next(x for x in out["filtered_candidates"] if x["candidate_id"] == "family:de_novo:2:4000:T>C")
    assert f["failed_filters"] == ["father_allele_balance"]


def test_parental_no_call_leaves_de_novo_status_undetermined(section):
    u = next(x for x in section["unanalysed"] if x["id"] == "de_novo_status_undetermined")
    assert u["count"] == 1 and u["examples"][0]["unknown_parents"] == ["father"]
    assert u["examples"][0]["locus"]["pos"] == 5000


def test_child_allele_balance_outside_the_het_window_is_filtered(tmp_path):
    sites = synth.background() + [("2", 1000, "C", "T", (synth.g("0/1", 36, 4), synth.g("0/0"), synth.g("0/0")))]
    p = tmp_path / "ab.vcf"
    p.write_text(synth.multi_sample_vcf(sites))
    out = _run(vcf=str(p))
    assert out["filtered_candidates"][0]["failed_filters"] == ["proband_allele_balance"]
    assert not _ids(out, "possible_de_novo")
    assert "No de novo candidate passed the configured filters" in out["statement"]


# ── X chromosome and PARs ───────────────────────────────────────────────────────────────────────────────────────────────


def test_par_table_matches_the_grc_coordinates():
    assert PARS["GRCh38"]["X"] == (("PAR1", 10_001, 2_781_479), ("PAR2", 155_701_383, 156_030_895))
    assert PARS["GRCh37"]["X"] == (("PAR1", 60_001, 2_699_520), ("PAR2", 154_931_044, 155_260_560))
    assert PARS["GRCh38"]["Y"][1] == ("PAR2", 56_887_903, 57_217_415)
    assert PARS["GRCh37"]["Y"][0] == ("PAR1", 10_001, 2_649_520)
    assert par_name("GRCh38", "X", 2_781_479) == "PAR1" and par_name("GRCh38", "X", 2_781_480) is None
    assert par_name("GRCh37", "X", 60_000) is None and par_name("GRCh37", "X", 60_001) == "PAR1"
    assert site_context("GRCh38", "X", 155_701_383) == CTX_X_PAR
    assert site_context("GRCh38", "X", 5_000_000) == CTX_X_NONPAR


def test_x_par_site_in_a_male_is_treated_as_diploid(section):
    o = _obs(section, "family:de_novo:X:1000000:C>T")
    assert o["type"] == "possible_de_novo" and o["locus"]["par"] == "PAR1" and o["locus"]["context"] == "x_par"


def test_x_linked_hemizygous_male_with_carrier_mother(section):
    o = _obs(section, "family:x_linked_hemizygous_maternal_carrier:X:5000000:C>T")
    assert "carrier" in o["inheritance_pattern_consistency"]
    assert "father_gq" not in {f["name"] for f in o["filters"]}  # father does not transmit X to a son


def test_hemizygous_de_novo_in_a_male(section):
    o = _obs(section, "family:de_novo:X:6000000:G>A")
    assert o["type"] == "possible_de_novo_hemizygous"
    assert {f["name"] for f in o["filters"]} >= {"proband_allele_balance", "mother_depth"}
    assert not any(f["name"].startswith("father") for f in o["filters"])


def test_heterozygous_non_par_x_in_a_male_is_a_ploidy_anomaly_not_a_de_novo(section):
    assert not any(":X:7000000:" in i for i in _ids(section))
    u = next(x for x in section["unanalysed"] if x["id"] == "proband_ploidy_anomalies")
    assert u["examples"][0]["pos"] == 7_000_000


def test_female_proband_x_de_novo_needs_the_father(tmp_path):
    ped = tmp_path / "f.ped"
    ped.write_text(synth.PED_TEXT.replace("CHILD\tDAD\tMOM\t1", "CHILD\tDAD\tMOM\t2"))
    sites = synth.background() + [
        ("X", 8_000_000, "C", "T", (synth.g("0/1"), synth.g("0", 30, 0, dp=30), synth.g("0/0")))
    ]
    p = tmp_path / "f.vcf"
    p.write_text(synth.multi_sample_vcf(sites))
    out = _run(vcf=str(p), ped=str(ped))
    o = _obs(out, "family:de_novo:X:8000000:C>T")
    assert o["type"] == "possible_de_novo" and any(f["name"] == "father_depth" for f in o["filters"])


def test_unknown_proband_sex_leaves_non_par_x_unanalysed(tmp_path):
    ped = tmp_path / "u.ped"
    ped.write_text(synth.PED_TEXT.replace("CHILD\tDAD\tMOM\t1", "CHILD\tDAD\tMOM\t0"))
    out = _run(ped=str(ped))
    assert not any(":X:5000000:" in i or ":X:6000000:" in i for i in _ids(out))
    assert "family:de_novo:X:1000000:C>T" in _ids(out)  # PAR is diploid whatever the sex
    assert any(u["id"] == "X_nonPAR" for u in out["unanalysed"])


# ── inherited patterns ──────────────────────────────────────────────────────────────────────────────────────────────────


def test_recessive_homozygous_with_both_parents_heterozygous(section):
    assert _ids(section, "recessive_homozygous") == {"family:recessive_homozygous_both_parents_heterozygous:4:1000:A>T"}


# ── compound heterozygosity ─────────────────────────────────────────────────────────────────────────────────────────────


def _gene(section, gene):
    return _obs(section, f"family:compound_heterozygosity:{gene}")


def test_compound_het_in_trans_by_parental_transmission(section):
    o = _gene(section, "GENEA")
    assert [p["phase"] for p in o["pairs"]] == ["in_trans"]
    assert o["pairs"][0]["evidence"] == ["parental_transmission:in_trans"]
    assert [v["parental_origin"] for v in o["variants"]] == ["paternal", "maternal"]
    assert o["inheritance_pattern_consistency"].startswith("consistent with compound heterozygosity")
    assert o["reviewer_criteria_to_consider"] == ["PM3"]


def test_compound_het_in_cis(section):
    o = _gene(section, "GENEB")
    assert [p["phase"] for p in o["pairs"]] == ["in_cis"]
    assert o["inheritance_pattern_consistency"].startswith("compound heterozygosity NOT established")
    assert o["reviewer_criteria_to_consider"] == ["BP2"]


def test_compound_het_phase_unknown_is_never_called_in_trans(section):
    o = _gene(section, "GENEC")
    assert [p["phase"] for p in o["pairs"]] == ["phase_unknown"]
    assert o["pairs"][0]["evidence"] == []
    assert [v["parental_origin"] for v in o["variants"]] == ["ambiguous_both_parents_carry"] * 2
    assert "NOT established" in o["inheritance_pattern_consistency"]


def test_read_backed_phase_set(section):
    o = _gene(section, "GENED")
    assert o["pairs"][0]["read_backed_phase"] == "in_trans" and o["pairs"][0]["transmission_phase"] == "undetermined"
    assert o["pairs"][0]["phase"] == "in_trans"


def test_phased_genotypes_with_different_or_missing_phase_sets_are_not_used(tmp_path):
    base = [s for s in synth.SITES if not (s[0] == "3" and s[1] in (71000, 72000))]
    for ps_b in ("99999", None):
        sites = base + [
            ("3", 71000, "C", "T", (synth.g("0|1", ps="71000"), synth.g("0/1"), synth.g("0/1"))),
            ("3", 72000, "G", "A", (synth.g("1|0", ps=ps_b), synth.g("0/1"), synth.g("0/1"))),
        ]
        p = tmp_path / f"ps_{ps_b}.vcf"
        p.write_text(synth.multi_sample_vcf(sites))
        o = _gene(_run(vcf=str(p), gene_intervals_path=GENES), "GENED")
        assert o["pairs"][0]["phase"] == "phase_unknown"


def test_conflicting_transmission_and_read_backed_phase(tmp_path):
    sites = [s for s in synth.SITES if not (s[0] == "3" and s[1] in (11000, 12000))] + [
        ("3", 11000, "C", "T", (synth.g("0|1", ps="7"), synth.g("0/1"), synth.g("0/0"))),
        ("3", 12000, "G", "A", (synth.g("0|1", ps="7"), synth.g("0/0"), synth.g("0/1"))),
    ]
    p = tmp_path / "conflict.vcf"
    p.write_text(synth.multi_sample_vcf(sites))
    o = _gene(_run(vcf=str(p), gene_intervals_path=GENES), "GENEA")
    assert o["pairs"][0]["phase"] == "conflicting_evidence"
    assert "NOT established" in o["inheritance_pattern_consistency"]


def test_results_json_restricts_grouping_to_its_variants(section):
    out = _run(results_json_path=str(FIX / "results_subset.json"))
    genes = {o["gene"] for o in out["observations"] if o["type"] == "compound_heterozygous_candidate"}
    assert genes == {"GENEA"}  # GENEB has one results-JSON variant only
    assert _gene(out, "GENEA")["pairs"] == _gene(section, "GENEA")["pairs"]
    assert any(i["role"] == "geper_results_json" for i in out["inputs"])


def test_no_gene_source_means_compound_het_is_unanalysed():
    out = _run()
    assert not [o for o in out["observations"] if o["type"] == "compound_heterozygous_candidate"]
    assert any(u["id"] == "compound_heterozygosity" for u in out["unanalysed"])


def test_gene_over_the_variant_cap_is_unanalysed(tmp_path):
    bed = tmp_path / "wide.bed"
    bed.write_text("#assembly=GRCh38\n3\t9999\t40000\tWIDE\n")
    out = _run(gene_intervals_path=str(bed), config=synth.config(comphet_max_variants_per_gene=4))
    assert len(_gene(out, "WIDE")["pairs"]) == 6
    out = _run(gene_intervals_path=str(bed), config=synth.config(comphet_max_variants_per_gene=3))
    assert "family:compound_heterozygosity:WIDE" not in _ids(out)
    u = next(x for x in out["unanalysed"] if x["id"] == "compound_heterozygosity:WIDE")
    assert u["reason"].startswith("4 heterozygous variants exceed")


# ── section contract, ACMG boundary ─────────────────────────────────────────────────────────────────────────────────────


def test_section_shape(section):
    assert section["section"] == section["analysis"] == "family_segregation"
    assert section["schema"] == SCHEMA == "geper-family-observations/1"
    assert section["registry_status"] == "no_registry_layer"
    assert section["applied_to_acmg_classification"] is False
    assert {i["role"] for i in section["inputs"]} == {"pedigree", "vcf:multi_sample", "gene_intervals"}
    for i in section["inputs"]:
        assert len(i["sha256"]) == 64 and i["size_bytes"] > 0
    assert all(v["source"] for v in section["config"].values())
    assert section["par_source"].startswith("Genome Reference Consortium")
    json.dumps(section)


def test_every_observation_is_marked_not_applied_to_acmg(section):
    assert ACMG_NOTE == (
        "not applied to ACMG/AMP classification; requires reviewer assessment (PS2/PM6/PM3/BP2 candidates)"
    )
    assert section["observations"]
    for o in section["observations"]:
        assert o["acmg_note"] == ACMG_NOTE and o["applied_to_acmg_classification"] is False
    for f in section["findings"]:
        assert f["call_status"] == "uncertain" and f["interpretation"]["category"] == "unclassified"
        assert f["interpretation"]["kind"] == "observation" and ACMG_NOTE in f["interpretation"]["classification"]
        assert "acmg_evaluation" not in json.dumps(f)


def test_attaches_to_a_small_variant_document_without_changing_it(section):
    results = json.loads(
        (Path(__file__).parent / "fixtures" / "engine_small_variant" / "synthetic_geper_results.json").read_text()
    )
    results.pop("run_fingerprint", None)
    doc = sva.adapt_results(results)
    out = sva.attach_supplementary_sections(doc, [section])
    assert gr.validate_document(out) == []
    assert out["findings"] == doc["findings"] and out["section_state"] == doc["section_state"]
    assert out["supplementary_sections"][-1]["schema"] == SCHEMA


def test_acmg_rules_module_is_untouched_by_this_engine():
    src = (Path(__file__).resolve().parents[1] / "engines" / "family").rglob("*.py")
    for path in src:
        imports = [ln for ln in path.read_text().splitlines() if ln.lstrip().startswith(("import ", "from "))]
        assert not [ln for ln in imports if "acmg" in ln or "pipeline" in ln or "report" in ln], path


# ── accuracy on the synthetic truth set, and performance ────────────────────────────────────────────────────────────────


def test_synthetic_truth_set_accuracy(section):
    truth_de_novo = {"family:de_novo:2:1000:C>T", "family:de_novo:2:4000:T>C", "family:de_novo:X:1000000:C>T",
                     "family:de_novo:X:6000000:G>A"}  # fmt: skip
    assert _ids(section, "possible_de_novo") == truth_de_novo  # 4/4 recalled, 0 false positives
    assert _ids(section, "x_linked") == {"family:x_linked_hemizygous_maternal_carrier:X:5000000:C>T"}
    phases = {o["gene"]: o["pairs"][0]["phase"] for o in section["observations"] if o.get("gene")}
    assert phases == {"GENEA": "in_trans", "GENEB": "in_cis", "GENEC": "phase_unknown", "GENED": "in_trans"}


def test_performance_on_a_large_trio(tmp_path):
    sites = synth.background(n=100_000, start=1_000, step=100) + synth.PLANTED
    p = tmp_path / "big.vcf"
    p.write_text(synth.multi_sample_vcf(sites))
    started = time.perf_counter()
    out = _run(vcf=str(p), gene_intervals_path=GENES)
    elapsed = time.perf_counter() - started
    assert out["status"] == "completed"
    assert out["qc"]["metrics"]["high_quality_autosomal_informative_sites"] == 100_000 + 13
    assert _ids(out, "possible_de_novo") == _ids(_run(gene_intervals_path=GENES), "possible_de_novo")
    assert elapsed < 60, f"100k-site trio took {elapsed:.1f}s"
