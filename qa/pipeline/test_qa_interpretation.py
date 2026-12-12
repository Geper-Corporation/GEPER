# ruff: noqa: F811, F401, F403, E402, E731, E741, PGH004, B018
"""QA areas 5, 6, 7 (logic level): QC gate, outcome classification, ACMG combine, VCF parser.
Run (py3.12 venv): cd geper && GEPER_DEV_INSECURE=1 python -m pytest ../qa/pipeline/test_qa_interpretation.py -c pytest.ini -p no:cacheprovider"""

import os
import sys
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "geper"))
from report import negative_result as nr  # noqa: E402
from pipeline.acmg_rules import ACMGRuleEngine, CriterionResult  # noqa: E402

ENV = {
    "GEPER_QC_MEAN_COVERAGE_DEPTH_PASS_MIN": "30",
    "GEPER_QC_BASES_AT_20X_PASS_MIN": "90",
    "GEPER_QC_Q30_SCORE_PASS_MIN": "85",
}


@pytest.fixture()
def thresholds(monkeypatch):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)


@pytest.fixture()
def no_thresholds(monkeypatch):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)


def M(depth=40, b20=95, q30=90):
    mk = lambda v: {"status": "found", "value": v} if v is not None else {"status": "not_run"}
    return {"mean_coverage_depth": mk(depth), "bases_at_20x": mk(b20), "q30_score": mk(q30)}


def _state(qc, lims=True):
    return nr.qc_gate(qc, lims_status_passed=lims)["state"]


# ---- 5 QC
def test_qc_all_good_resolved(thresholds):
    assert _state(M()) == "resolved"


def test_qc_failed_low_coverage_blocked(thresholds):
    assert _state(M(depth=5)) == "blocked"


def test_bases_at_20x_below_threshold_blocked(thresholds):
    assert _state(M(b20=50)) == "blocked"


def test_lims_passed_contradicted_by_measurement(thresholds):
    r = nr.qc_gate(M(depth=5), lims_status_passed=True)
    assert r["state"] == "blocked" and "lims_passed_contradicted_by_measurement" in r["reasons"]


def test_lims_failed_but_measurements_good_not_resolved(thresholds):
    assert _state(M(), lims=False) != "resolved"


@pytest.mark.parametrize("qc", [None, {}, {"mean_coverage_depth": None}, M(None, None, None), M(b20=None)])
def test_missing_qc_values_never_resolved(thresholds, qc):
    assert _state(qc) in ("unresolved", "blocked")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1, "high", None, True])
def test_garbage_qc_values_never_resolved(thresholds, bad):
    qc = M()
    qc["mean_coverage_depth"] = {"status": "found", "value": bad}
    assert _state(qc) != "resolved"


def test_no_thresholds_configured_never_resolved(no_thresholds):
    assert _state(M(1000, 100, 100)) == "unresolved"


# ---- 6/7 outcome classification: negatives only when all facts established
def _cls(**kw):
    base = dict(vcf_record_count=0, qc=nr.evaluate_qc(M()), variant_caller_completed=True)
    base.update(kw)
    return nr.classify_outcome(**base)["outcome"]


def test_clean_negative_only_when_everything_established(thresholds):
    assert _cls() == "no_variants_in_validated_scope"


def test_qc_fail_never_negative(thresholds):
    assert _cls(qc=nr.evaluate_qc(M(depth=3))) == "qc_failed"


@pytest.mark.parametrize(
    "kw",
    [
        dict(variant_caller_completed=None),
        dict(variant_caller_completed=False),
        dict(run_status={"status": "degraded", "reasons": ["x"]}),
        dict(records_not_analysed={"total": 2}),
        dict(vcf_record_count=-1),
    ],
)
def test_unknowns_push_to_incomplete(thresholds, kw):
    assert _cls(**kw) == "analysis_incomplete"


def test_no_thresholds_gives_incomplete_not_negative(no_thresholds):
    assert _cls(qc=nr.evaluate_qc(M())) == "analysis_incomplete"


def _v(cls):
    return {"interpretation": {"acmg_evaluation": {"classification": cls}}}


@pytest.mark.parametrize(
    "cls,expected",
    [
        ("Pathogenic", 1),
        ("Likely Pathogenic", 1),
        ("Uncertain Significance", 1),
        ("Likely Benign", 0),
        ("Benign", 0),
        (None, 1),
        ("garbage", 1),  # QA-OBS-009 (fixed): a class outside the closed vocabulary is reportable, never silently negative
        ("pathogenic", 1),
        ("VUS", 1),
    ],
)
def test_reportable_counts(cls, expected):
    assert nr.reportable_variant_count([_v(cls)]) == expected


def test_vus_only_run_is_never_a_negative(thresholds):
    """VUS-only result: reportable_count>0 so classify_outcome refuses to produce a negative."""
    n = nr.reportable_variant_count([_v("Uncertain Significance")])
    assert n == 1
    with pytest.raises(ValueError):
        nr.classify_outcome(
            vcf_record_count=1, qc=nr.evaluate_qc(M()), variant_caller_completed=True, reportable_count=n
        )


def test_benign_only_is_no_reportable_variants_not_clean_negative(thresholds):
    n = nr.reportable_variant_count([_v("Benign"), _v("Likely Benign")])
    assert (
        nr.classify_outcome(
            vcf_record_count=2, qc=nr.evaluate_qc(M()), variant_caller_completed=True, reportable_count=n
        )["outcome"]
        == "no_reportable_variants"
    )


# ---- 6 ACMG combine
def C(code, direction, strength):
    return CriterionResult(code=code, direction=direction, strength=strength, status="triggered", rationale="qa")


def combine(*cs):
    return ACMGRuleEngine._combine({c.code: c for c in cs}).classification


def test_acmg_no_evidence_is_vus():
    assert combine() == "Uncertain Significance"


def test_acmg_pvs1_ps1_pathogenic():
    assert combine(C("PVS1", "pathogenic", "very_strong"), C("PS1", "pathogenic", "strong")) == "Pathogenic"


def test_acmg_likely_pathogenic():
    assert combine(C("PVS1", "pathogenic", "very_strong"), C("PM2", "pathogenic", "moderate")) in (
        "Likely Pathogenic",
        "Pathogenic",
    )


def test_acmg_ba1_benign():
    assert combine(C("BA1", "benign", "stand_alone")) == "Benign"


def test_acmg_ba1_with_strong_pathogenic_is_vus():
    assert combine(C("BA1", "benign", "stand_alone"), C("PS1", "pathogenic", "strong")) == "Uncertain Significance"


def test_acmg_conflicting_evidence_does_not_overcall():
    r = combine(C("PS1", "pathogenic", "strong"), C("BS1", "benign", "strong"))
    assert r == "Uncertain Significance"


def test_acmg_not_evaluated_criteria_do_not_count():
    c = CriterionResult(
        code="PVS1", direction="pathogenic", strength="very_strong", status="not_evaluated", rationale="no data"
    )
    assert combine(c) == "Uncertain Significance"


def test_acmg_single_supporting_pathogenic_stays_vus():
    assert combine(C("PP3", "pathogenic", "supporting")) == "Uncertain Significance"


# ---- 4 VCF parser
from pipeline.vcf_parser import VCFParser  # noqa: E402

HDR = "##fileformat=VCFv4.2\n##contig=<ID=1>\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n"


def P(tmp_path, body, hdr=HDR, name="t.vcf"):
    p = tmp_path / name
    p.write_text(hdr + body)
    vp = VCFParser(str(p))
    return vp, vp.parse()


def test_vcf_valid_snv(tmp_path):
    vp, v = P(tmp_path, "1\t100\t.\tA\tG\t50\tPASS\t.\n")
    assert len(v) == 1 and v[0].pos == 100


def test_vcf_empty_body_zero_records(tmp_path):
    assert P(tmp_path, "")[1] == []


@pytest.mark.parametrize(
    "line",
    [
        "1\tabc\t.\tA\tG\t50\tPASS\t.\n",
        "1\t100\t.\tA\n",
        "1\t100\t.\tA\tG,\tPASS\t.\n",
        "1\t-5\t.\tA\tG\t50\tPASS\t.\n",
        "1\t100\t.\t\tG\t50\tPASS\t.\n",
        "garbage line without tabs\n",
        "1\t100\t.\tA\tG\t50\tPASS\t.\textra\tcols\n",
    ],
)
def test_vcf_malformed_record_is_error_or_skip_never_crash(tmp_path, line):
    from utils.exceptions import VCFParsingError

    try:
        vp, v = P(tmp_path, line)
    except VCFParsingError:
        return
    assert v == [] or all(x.pos > 0 for x in v)


def test_vcf_symbolic_and_star_counted_not_silently_dropped(tmp_path):
    vp, v = P(tmp_path, "1\t100\t.\tA\t<DEL>\t50\tPASS\tSVTYPE=DEL\n1\t200\t.\tA\t*\t50\tPASS\t.\n")
    assert vp.unanalysed_summary() is not None and vp.unanalysed_summary()["total"] == 2


def test_vcf_missing_header_rejected(tmp_path):

    p = tmp_path / "n.vcf"
    p.write_text("1\t100\t.\tA\tG\t50\tPASS\t.\n")
    with pytest.raises(Exception):
        VCFParser(str(p)).parse()


def test_vcf_missing_file(tmp_path):
    with pytest.raises(Exception):
        VCFParser(str(tmp_path / "x.vcf")).parse()


def test_vcf_truncated_gzip(tmp_path):
    import gzip

    raw = gzip.compress((HDR + "1\t100\t.\tA\tG\t50\tPASS\t.\n" * 2000).encode())
    p = tmp_path / "t.vcf.gz"
    p.write_bytes(raw[: len(raw) // 2])
    with pytest.raises(Exception):
        VCFParser(str(p)).parse()
