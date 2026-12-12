"""
scripts/validation/clinical_validation.py: the executable validation framework. The rules under test are the ones that keep it
honest: no study passes without criteria a named person approved, synthetic data is never clinical evidence, the pack never
says "validated", and each metric is computed correctly on data whose answer is known.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("geper_clinical_validation", _ROOT / "scripts/validation/clinical_validation.py")
assert _spec and _spec.loader
cv = importlib.util.module_from_spec(_spec)
sys.modules["geper_clinical_validation"] = cv
_spec.loader.exec_module(cv)

HEADER = "##fileformat=VCFv4.2\n##contig=<ID=chr1,length=248956422>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS\n"


def _vcf(path: Path, records):
    path.write_text(HEADER + "".join(f"chr1\t{p}\t.\t{r}\t{a}\t.\tPASS\t.\tGT\t{gt}\n" for p, r, a, gt in records))
    return path.name


TRUTH = [(100, "A", "G", "0/1"), (200, "C", "T", "1/1"), (300, "G", "A", "0/1"), (400, "AT", "A", "0/1"), (500, "C", "CG", "0/1")]
QUERY = [(100, "A", "G", "0/1"), (200, "C", "T", "0/1"), (400, "AT", "A", "0/1"), (600, "T", "C", "0/1")]


def _results(path: Path, calls):
    doc = {
        "variants": [
            {"variant": {"chrom": "chr1", "pos": p, "ref": r, "alt": a}, "interpretation": {"acmg_evaluation": {"classification": c}}}
            for (p, r, a), c in calls
        ]
    }
    path.write_text(json.dumps(doc))
    return path.name


def _criteria(approved=True, **studies):
    return {
        "schema": cv.CRITERIA_SCHEMA,
        "approved_by": "Dr Lab Director" if approved else None,
        "approved_at": "2026-12-01" if approved else None,
        "approver_role": "Laboratory director",
        "studies": studies,
    }


def _plan(studies):
    return {"schema": cv.PLAN_SCHEMA, "geper_version": "test", "studies": studies}


@pytest.fixture
def accuracy_inputs(tmp_path):
    return {"truth_vcf": _vcf(tmp_path / "truth.vcf", TRUTH), "query_vcf": _vcf(tmp_path / "query.vcf", QUERY)}


# ── statistics ────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_wilson_interval_matches_published_values():
    lo, hi = cv.wilson_interval(95, 100)
    assert lo == pytest.approx(0.8882, abs=1e-3) and hi == pytest.approx(0.9785, abs=1e-3)
    assert cv.wilson_interval(0, 0) == (None, None)
    lo, hi = cv.wilson_interval(20, 20)
    assert hi == 1.0 and lo == pytest.approx(0.8389, abs=1e-3)


def test_kappa_is_one_for_perfect_agreement_and_zero_for_chance():
    assert cv.cohen_kappa([("A", "A"), ("B", "B")], ["A", "B"]) == pytest.approx(1.0)
    assert cv.cohen_kappa([("A", "A"), ("A", "B"), ("B", "A"), ("B", "B")], ["A", "B"]) == pytest.approx(0.0)


# ── V-1 ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_accuracy_counts_are_exact_on_a_known_pair(tmp_path, accuracy_inputs):
    result = cv.run_accuracy(accuracy_inputs, str(tmp_path))
    snv, indel = result["metrics"]["SNV"], result["metrics"]["INDEL"]
    assert (snv["tp"], snv["fp"], snv["fn"]) == (2, 1, 1)
    assert snv["recall"] == pytest.approx(2 / 3) and snv["precision"] == pytest.approx(2 / 3)
    assert snv["genotype_concordance"] == pytest.approx(0.5)
    assert (indel["tp"], indel["fp"], indel["fn"]) == (1, 0, 1)
    assert snv["recall_ci_lower"] < snv["recall"] < snv["recall_ci_upper"]
    assert "NOT a replacement for hap.py" in result["limitations"][0]


# ── acceptance rules ──────────────────────────────────────────────────────────────────────────────────────────────────
def test_no_approved_criteria_means_criteria_not_set_never_pass(tmp_path, accuracy_inputs):
    plan = _plan({"V-1": {"data_origin": "reference_material", "inputs": accuracy_inputs}})
    for criteria in (_criteria(approved=False, **{"V-1": {"snv_recall_min": 0.1}}), _criteria()):
        pack = cv.build_pack(plan, criteria, str(tmp_path))
        assert pack["studies"]["V-1"]["status"] == cv.CRITERIA_NOT_SET
        assert pack["overall_status"] == "INCOMPLETE"


def test_approved_criteria_give_pass_or_fail_from_the_numbers(tmp_path, accuracy_inputs):
    plan = _plan({"V-1": {"data_origin": "reference_material", "inputs": accuracy_inputs}})
    passing = cv.build_pack(plan, _criteria(**{"V-1": {"snv_recall_min": 0.6}}), str(tmp_path))
    failing = cv.build_pack(plan, _criteria(**{"V-1": {"snv_recall_min": 0.99, "indel_recall_min": 0.4}}), str(tmp_path))
    assert passing["studies"]["V-1"]["status"] == cv.PASS
    assert failing["studies"]["V-1"]["status"] == cv.FAIL
    assert failing["overall_status"] == "CRITERIA_FAILED"
    met = {c["criterion"]: c["met"] for c in failing["studies"]["V-1"]["acceptance_checks"]}
    assert met == {"snv_recall_min": False, "indel_recall_min": True}


def test_synthetic_data_is_demonstration_only_even_when_numbers_pass(tmp_path, accuracy_inputs):
    plan = _plan({"V-1": {"data_origin": "synthetic", "inputs": accuracy_inputs}})
    pack = cv.build_pack(plan, _criteria(**{"V-1": {"snv_recall_min": 0.1}}), str(tmp_path))
    assert pack["studies"]["V-1"]["status"] == cv.DEMONSTRATION_ONLY
    assert pack["overall_status"] == "NOT_CLINICAL_EVIDENCE"
    assert "Nothing in this pack is clinical evidence" in cv.to_markdown(pack)


def test_unknown_criteria_keys_and_origins_are_refused(tmp_path, accuracy_inputs):
    with pytest.raises(cv.ValidationInputError, match="unknown key"):
        cv.load_criteria(_criteria(**{"V-1": {"looks_fine": True}}))
    with pytest.raises(cv.ValidationInputError, match="data_origin"):
        cv.build_pack(_plan({"V-1": {"data_origin": "trust_me", "inputs": accuracy_inputs}}), _criteria(), str(tmp_path))


def test_the_best_overall_status_still_requires_human_sign_off(tmp_path, accuracy_inputs):
    studies = {s: {"data_origin": "laboratory_specimen", "external_result": {"outcome": "x"}} for s in ("V-5", "V-7")}
    studies["V-1"] = {"data_origin": "reference_material", "inputs": accuracy_inputs}
    pack = cv.build_pack(_plan(studies), _criteria(**{"V-1": {"snv_recall_min": 0.5}}), str(tmp_path))
    assert pack["overall_status"] == "INCOMPLETE"  # V-2, V-3, V-4, V-6 not run
    assert pack["sign_off"] == {"laboratory_director": None, "clinical_lead": None, "note": pack["sign_off"]["note"]}
    assert "validated" not in pack["overall_status"].lower()


def test_unrun_studies_are_reported_not_run(tmp_path):
    pack = cv.build_pack(_plan({}), _criteria(), str(tmp_path))
    assert {s["status"] for s in pack["studies"].values()} == {cv.NOT_RUN}


# ── V-2 ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_reproducibility_reports_the_worst_pair_and_classification_identity(tmp_path):
    reps = [_vcf(tmp_path / f"r{i}.vcf", TRUTH) for i in range(2)] + [_vcf(tmp_path / "r2.vcf", TRUTH[:4] + [(500, "C", "CG", "1/1")])]
    docs = [_results(tmp_path / f"d{i}.json", [((100, "A", "G"), "Pathogenic")]) for i in range(2)]
    result = cv.run_reproducibility({"replicate_vcfs": reps, "replicate_result_documents": docs}, str(tmp_path))
    assert len(result["metrics"]["pairs"]) == 3
    assert result["metrics"]["min_pairwise_genotype_concordance"] == pytest.approx(0.5)  # one of the two INDELs differs in dosage
    assert result["metrics"]["classification_reproducible"] is True


# ── V-3 / V-4 ─────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_classification_concordance_counts_majors_and_tiers():
    geper = {"v1": "Pathogenic", "v2": "Likely Pathogenic", "v3": "VUS", "v4": "Benign", "v5": "Likely Benign"}
    truth = {"v1": "Pathogenic", "v2": "Pathogenic", "v3": "Likely Benign", "v4": "Pathogenic", "v5": "LB", "v6": "B"}
    m = cv.classification_concordance(geper, truth)
    assert m["n"] == 5
    assert m["five_tier_agreement"] == pytest.approx(2 / 5)
    assert m["three_tier_agreement"] == pytest.approx(3 / 5)
    assert m["major_discordances"] == 1 and m["major_discordance_list"][0]["variant"] == "v4"
    assert m["truth_without_geper_call"] == ["v6"]


def test_classification_study_reads_results_json_and_flags_missing_blinding(tmp_path):
    (tmp_path / "truth.csv").write_text("variant,classification\nchr1:100:A>G,Pathogenic\nchr1:200:C>T,Benign\n")
    _results(tmp_path / "res.json", [((100, "A", "G"), "Likely Pathogenic"), ((200, "C", "T"), "Benign")])
    out = cv.run_classification({"truth_labels_csv": "truth.csv", "geper_results_json": "res.json"}, str(tmp_path))
    assert out["metrics"]["three_tier_agreement"] == 1.0
    assert any("does not record" in lim for lim in out["limitations"])


def test_an_unrecognised_label_is_refused():
    with pytest.raises(cv.ValidationInputError):
        cv.normalise_tier("probably fine")


# ── V-6 ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
def test_negative_sample_specificity(tmp_path):
    docs = [
        _results(tmp_path / "n1.json", []),
        _results(tmp_path / "n2.json", [((100, "A", "G"), "Uncertain Significance")]),
        _results(tmp_path / "n3.json", [((100, "A", "G"), "Likely Pathogenic")]),
    ]
    m = cv.run_negatives({"negative_result_documents": docs}, str(tmp_path))["metrics"]
    assert m["specificity"] == pytest.approx(2 / 3)
    assert m["samples_with_reportable_finding"] == ["n3.json"]


# ── shipped files and CLI ─────────────────────────────────────────────────────────────────────────────────────────────
def test_the_shipped_criteria_template_sets_nothing():
    template = json.loads((_ROOT / "scripts/validation/acceptance_criteria.template.json").read_text())
    criteria = cv.load_criteria(template)
    assert criteria["approved"] is False
    assert all(v is None for study in template["studies"].values() for v in study.values())
    assert set(template["studies"]) == set(cv.CRITERIA_KEYS)


def test_the_command_line_writes_both_files(tmp_path, accuracy_inputs):
    (tmp_path / "plan.json").write_text(json.dumps(_plan({"V-1": {"data_origin": "synthetic", "inputs": accuracy_inputs}})))
    (tmp_path / "criteria.json").write_text(json.dumps(_criteria()))
    out = tmp_path / "out"
    rc = cv.main(["--plan", str(tmp_path / "plan.json"), "--criteria", str(tmp_path / "criteria.json"), "--out-dir", str(out)])
    assert rc == 0
    assert json.loads((out / "evidence_pack.json").read_text())["overall_status"] == "NOT_CLINICAL_EVIDENCE"
    assert (out / "evidence_pack.md").read_text().startswith("# GEPER clinical validation evidence pack")
