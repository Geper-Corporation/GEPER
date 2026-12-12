"""geper/engines/sample_qc: per-metric tests (Ti/Tv, het/hom-alt, counts, genetic sex, contamination). SYNTHETIC data only.

Accuracy numbers asserted here are recorded in docs/engines/SAMPLE_QC_ENGINE.md. Thresholds are TEST-ONLY.
"""

from __future__ import annotations

import pathlib
import random
from typing import Any, Dict, Optional

import pytest

from engines.sample_qc import sex as qc_sex
from engines.sample_qc import vcf as qc_vcf
from engines.sample_qc.config import MetricConfig
from engines.sample_qc.contamination import HomAltAlleleBalance, contamination_metric
from engines.sample_qc.metrics import VariantStats, count_metric, het_hom_metric, titv_metric
from tests.test_engine_sample_qc_support import SEX_CFG, TEST_SOURCE, sv


def mc(name: str, **params: Any) -> MetricConfig:
    return MetricConfig.from_mapping(name, {"threshold_source": TEST_SOURCE, **params})


def scan_one(path: str, *consumers: Any, assembly: str = "GRCh38") -> None:
    qc_vcf.scan(path, assembly=assembly, filter_policy="pass_only", consumers=list(consumers))


# ── Ti/Tv, het/hom, counts ────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("titv", [2.0, 3.0, 1.0])
def test_titv_recovers_the_simulated_ratio(tmp_path: pathlib.Path, titv: float) -> None:
    p = sv.write_vcf(str(tmp_path / "t.vcf"), sv.single_sample(n_auto=20000, titv=titv, seed=11), include_hom_ref=False)
    st = VariantStats()
    scan_one(p, st)
    rec = titv_metric(st, mc("titv_ratio", min=1.8, max=2.3))
    assert rec["value"] == pytest.approx(titv, rel=0.06)
    assert rec["verdict"] == ("pass" if titv == 2.0 else "fail")
    assert rec["threshold_source"] == TEST_SOURCE


def test_het_hom_ratio_and_counts(tmp_path: pathlib.Path) -> None:
    p = sv.write_vcf(str(tmp_path / "h.vcf"), sv.single_sample(n_auto=10000, seed=12), include_hom_ref=False)
    st = VariantStats()
    scan_one(p, st)
    rec = het_hom_metric(st, mc("het_hom_alt_ratio", min=0.5, max=5.0, min_sites=1000))
    # E[2pq] / E[q^2] with q ~ U(0.05, 0.95): (1/3 - ... ) -> about 1.13 under HWE.
    assert 0.95 < rec["value"] < 1.35 and rec["verdict"] == "pass"
    assert rec["detail"]["het"] + rec["detail"]["hom_alt"] == rec["detail"]["n_sites"]
    snv = count_metric("snv_count", st.snv, st, mc("snv_count", min=st.snv + 1))
    assert snv["verdict"] == "fail" and snv["reasons"][0].startswith("snv_count_below_min")


def test_metrics_without_threshold_or_data_are_never_pass(tmp_path: pathlib.Path) -> None:
    st = VariantStats()
    for rec in (
        titv_metric(st, None),
        titv_metric(st, mc("titv_ratio", min_sites=10)),
        titv_metric(st, mc("titv_ratio", min=1.0, min_sites=10)),
        het_hom_metric(st, mc("het_hom_alt_ratio", min=0.1)),
        count_metric("indel_count", 0, st, None),
    ):
        assert rec["verdict"] == "not_assessed", rec
        assert rec["reasons"]


def test_indel_counting(tmp_path: pathlib.Path) -> None:
    p = tmp_path / "i.vcf"
    p.write_text(
        "##fileformat=VCFv4.2\n##SYNTHETIC=test\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chr1\t10\t.\tA\tAT\t50\tPASS\t.\tGT\t0/1\n"
        "chr1\t20\t.\tAT\tA\t50\tPASS\t.\tGT\t1/1\n"
        "chr1\t30\t.\tAT\tA\t50\tPASS\t.\tGT\t0/0\n"
        "chrX\t40\t.\tA\tAC\t50\tPASS\t.\tGT\t0/1\n"
        "chrM\t50\t.\tA\tAC\t50\tPASS\t.\tGT\t0/1\n"
        "chr1\t60\t.\tA\t<DEL>\t50\tPASS\t.\tGT\t0/1\n",
        encoding="utf-8",
    )
    st = VariantStats()
    scan_one(str(p), st)
    assert (st.indel, st.snv, st.other_type) == (3, 0, 1)
    assert count_metric("indel_count", st.indel, st, mc("indel_count", max=2))["verdict"] == "fail"


# ── genetic sex ───────────────────────────────────────────────────────────────────────────────────────────────────────────


def sex_doc(
    tmp_path: pathlib.Path,
    *,
    vcf_sex: str,
    idx_sex: Optional[str],
    declared: Optional[str],
    n_x: int = 400,
    cfg: Optional[Dict[str, Any]] = None,
    assembly: str = "GRCh38",
) -> Dict[str, Any]:
    v = sv.single_sample(sex=vcf_sex, n_auto=500, n_x=n_x, assembly=assembly, seed=21)
    p = sv.write_vcf(str(tmp_path / f"{vcf_sex}.vcf"), v, include_hom_ref=False, assembly=assembly)
    xh = qc_sex.XHeterozygosity(assembly)
    scan_one(p, xh, assembly=assembly)
    idx = qc_sex.idxstats_ratios(sv.idxstats(sex=idx_sex, assembly=assembly), assembly) if idx_sex else None
    config = mc("genetic_sex", **{k: v for k, v in (cfg or SEX_CFG).items() if k != "threshold_source"})
    return qc_sex.sex_metric(xh, idx, config, declared)


@pytest.mark.parametrize("sex", ["XX", "XY"])
@pytest.mark.parametrize("with_idx", [True, False])
def test_sex_category_is_recovered(tmp_path: pathlib.Path, sex: str, with_idx: bool) -> None:
    declared = "female" if sex == "XX" else "male"
    rec = sex_doc(tmp_path, vcf_sex=sex, idx_sex=sex if with_idx else None, declared=declared)
    assert rec["value"] == f"{sex}-consistent"
    assert rec["verdict"] == "pass"
    calls = rec["detail"]["evidence_calls"]
    assert calls["x_heterozygosity"] == rec["value"]
    if with_idx:
        assert calls["y_depth_ratio"] == calls["x_depth_ratio"] == rec["value"]


@pytest.mark.parametrize("sex, declared", [("XX", "male"), ("XY", "female"), ("XY", "XX")])
def test_declared_sex_mismatch_is_a_fail(tmp_path: pathlib.Path, sex: str, declared: str) -> None:
    rec = sex_doc(tmp_path, vcf_sex=sex, idx_sex=sex, declared=declared)
    assert rec["verdict"] == "fail"
    assert rec["reasons"][-1].startswith("sex_mismatch:") and "possible_sample_swap" in rec["reasons"][-1]


def test_no_declared_sex_is_not_assessed_but_category_reported(tmp_path: pathlib.Path) -> None:
    for declared in (None, "unknown"):
        rec = sex_doc(tmp_path, vcf_sex="XY", idx_sex="XY", declared=declared)
        assert rec["value"] == "XY-consistent" and rec["verdict"] == "not_assessed"


def test_unrecognised_declared_sex_is_refused(tmp_path: pathlib.Path) -> None:
    with pytest.raises(qc_vcf.SampleQcRefusal):
        sex_doc(tmp_path, vcf_sex="XY", idx_sex=None, declared="M?")


def test_discordant_evidence_is_ambiguous_never_a_category(tmp_path: pathlib.Path) -> None:
    # chrX heterozygous (two X) with chrY present (e.g. 47,XXY): the engine says ambiguous and holds for review.
    rec = sex_doc(tmp_path, vcf_sex="XX", idx_sex="XY", declared="male")
    assert rec["value"] == "ambiguous" and rec["verdict"] == "not_assessed"
    assert any("ambiguous" in r for r in rec["reasons"])


def test_missing_sex_data_is_not_assessed(tmp_path: pathlib.Path) -> None:
    # No chrX sites and no idxstats: nothing is inferred from missing data.
    rec = sex_doc(tmp_path, vcf_sex="XX", idx_sex=None, declared="female", n_x=0)
    assert rec["value"] == "not_assessed" and rec["verdict"] == "not_assessed"
    assert any(r.startswith("too_few_chrX_nonpar_sites") for r in rec["reasons"])
    # idxstats alone can still give a category.
    rec = sex_doc(tmp_path, vcf_sex="XX", idx_sex="XX", declared="female", n_x=0)
    assert rec["value"] == "XX-consistent" and rec["verdict"] == "pass"


def test_unconfigured_sex_metric_is_not_assessed(tmp_path: pathlib.Path) -> None:
    xh = qc_sex.XHeterozygosity("GRCh38")
    rec = qc_sex.sex_metric(xh, None, None, "female")
    assert rec["value"] == "not_assessed" and rec["verdict"] == "not_assessed"


def test_too_few_autosomal_reads_blocks_depth_evidence() -> None:
    idx = qc_sex.idxstats_ratios(sv.idxstats(sex="XY", reads_per_base=1e-7), "GRCh38")
    xh = qc_sex.XHeterozygosity("GRCh38")
    config = mc("genetic_sex", **{k: v for k, v in SEX_CFG.items() if k != "threshold_source"})
    rec = qc_sex.sex_metric(xh, idx, config, "male")
    assert rec["value"] == "not_assessed"
    assert any(r.startswith("too_few_autosomal_reads") for r in rec["reasons"])


@pytest.mark.parametrize(
    "assembly, pos, inside",
    [
        ("GRCh38", 10000, False),
        ("GRCh38", 10001, True),
        ("GRCh38", 2781479, True),
        ("GRCh38", 2781480, False),
        ("GRCh38", 155701383, True),
        ("GRCh38", 156030895, True),
        ("GRCh38", 156030896, False),
        ("GRCh37", 60000, False),
        ("GRCh37", 60001, True),
        ("GRCh37", 2699520, True),
        ("GRCh37", 2699521, False),
        ("GRCh37", 154931044, True),
        ("GRCh37", 155260560, True),
    ],
)
def test_par_boundaries(assembly: str, pos: int, inside: bool) -> None:
    assert qc_sex.in_par(assembly, "X", pos) is inside


def test_par_table_is_cited() -> None:
    assert "Genome Reference Consortium" in qc_sex.PAR_SOURCE
    assert qc_sex.PAR_REGIONS["GRCh37"]["Y"][1] == (59034050, 59363566)
    assert qc_sex.PAR_REGIONS["GRCh38"]["Y"][1] == (56887903, 57217415)


@pytest.mark.parametrize("assembly", ["GRCh37", "GRCh38"])
def test_par_differs_between_assemblies(tmp_path: pathlib.Path, assembly: str) -> None:
    """An XY sample with diploid (heterozygous-capable) sites in chrX:2,699,521-2,781,479, which is PAR1 in GRCh38 but not in
    GRCh37. With GRCh38 those sites are excluded and the sample is XY-consistent; with GRCh37 they count as non-PAR."""
    rng = random.Random(31)
    v = sv.single_sample(sex="XY", n_auto=300, n_x=400, n_par=0, assembly=assembly, seed=31)
    for s in sv.make_sites(rng, 600, chroms=["X"], start=sv.PAR_DIFF_WINDOW[0] + 100, step=130):
        d = sv.hwe(rng, s.af)
        ref, alt = sv.reads_for(rng, d / 2, 40)
        v.sites.append(s)
        v.calls.append([sv.Call(sv.call_from_reads(ref, alt), (ref, alt))])
    p = sv.write_vcf(str(tmp_path / "par.vcf"), v, include_hom_ref=False, assembly=assembly)
    xh = qc_sex.XHeterozygosity(assembly)
    scan_one(p, xh, assembly=assembly)
    config = mc("genetic_sex", **{k: v for k, v in SEX_CFG.items() if k != "threshold_source"})
    rec = qc_sex.sex_metric(xh, None, config, "male")
    if assembly == "GRCh38":
        assert rec["value"] == "XY-consistent" and rec["verdict"] == "pass"
        assert rec["detail"]["x_par_sites_excluded"] > 300
    else:
        assert rec["value"] != "XY-consistent" and rec["verdict"] != "pass"
        assert rec["detail"]["x_par_sites_excluded"] == 0


def test_haploid_x_calls_are_counted_not_used(tmp_path: pathlib.Path) -> None:
    v = sv.single_sample(sex="XY", n_auto=50, n_x=200, n_par=0, seed=41)
    for site, calls in zip(v.sites, v.calls):
        if calls[0].dosage == 2 and site.chrom == "X":
            calls[0].gt = "1"
    p = sv.write_vcf(str(tmp_path / "hap.vcf"), v, include_hom_ref=False)
    xh = qc_sex.XHeterozygosity("GRCh38")
    scan_one(p, xh)
    assert xh.haploid > 50 and xh.hom_alt == 0
    config = mc("genetic_sex", **{k: v for k, v in SEX_CFG.items() if k != "threshold_source"})
    assert qc_sex.sex_metric(xh, None, config, "male")["value"] == "not_assessed"


def test_idxstats_refusals() -> None:
    text = sv.idxstats(sex="XX")
    with pytest.raises(qc_vcf.SampleQcRefusal):
        qc_sex.idxstats_ratios(text, "GRCh37")  # lengths contradict the assembly
    no_y = "\n".join(line for line in text.splitlines() if not line.startswith("chrY")) + "\n"
    with pytest.raises(qc_vcf.SampleQcRefusal) as exc:
        qc_sex.idxstats_ratios(no_y, "GRCh38")
    assert exc.value.reasons == ["chromosomes_missing:Y"]
    with pytest.raises(qc_vcf.SampleQcRefusal):
        qc_sex.idxstats_ratios("chr1\t5\tx\t0\n", "GRCh38")


@pytest.mark.parametrize("sex, x, y", [("XX", 1.0, 0.004), ("XY", 0.5, 0.3)])
def test_idxstats_ratios_recover_simulated_dosage(sex: str, x: float, y: float) -> None:
    r = qc_sex.idxstats_ratios(sv.idxstats(sex=sex), "GRCh38")
    assert r["x_ratio"] == pytest.approx(x, abs=0.03)
    assert r["y_ratio"] == pytest.approx(y, abs=0.03)


# ── contamination ─────────────────────────────────────────────────────────────────────────────────────────────────────────

CONTAM = {"max": 0.03, "min_sites": 200, "min_depth": 10, "max_depth": 200, "min_gq": 20, "af_info_field": "AF"}


def contam(
    tmp_path: pathlib.Path, c: float, *, error: float = 0.0, seed: int = 51, af: bool = True, **cfg: Any
) -> Dict:
    v = sv.single_sample(n_auto=20000, n_x=0, n_par=0, contamination=c, error=error, seed=seed)
    p = sv.write_vcf(str(tmp_path / f"c{c}.vcf.gz"), v, include_hom_ref=False, af_info=af)
    params = {**CONTAM, **cfg}
    if not af:
        params.pop("af_info_field")
    config = mc("contamination", **params)
    acc = HomAltAlleleBalance(config)
    scan_one(p, acc)
    return contamination_metric(acc, config)


@pytest.mark.parametrize("c", [0.01, 0.02, 0.05])
def test_charr_recovers_simulated_contamination(tmp_path: pathlib.Path, c: float) -> None:
    rec = contam(tmp_path, c)
    assert rec["value"] == pytest.approx(c, rel=0.2), rec["detail"]
    assert rec["detail"]["charr_pooled"] == pytest.approx(c, rel=0.2)
    assert rec["verdict"] == ("fail" if c > 0.03 else "pass")
    assert "CHARR" in rec["method"]


def test_clean_sample_estimate_is_near_zero(tmp_path: pathlib.Path) -> None:
    rec = contam(tmp_path, 0.0)
    assert rec["value"] < 0.002 and rec["verdict"] == "pass"


def test_sequencing_error_sets_a_floor(tmp_path: pathlib.Path) -> None:
    # A 0.2 % symmetric error rate alone gives a non-zero estimate: documented as a limitation.
    rec = contam(tmp_path, 0.0, error=0.002)
    assert 0.002 < rec["value"] < 0.02


def test_without_af_field_uncorrected_estimate_is_not_judged_by_default(tmp_path: pathlib.Path) -> None:
    rec = contam(tmp_path, 0.05, af=False)
    assert rec["verdict"] == "not_assessed"
    assert rec["reasons"][0].startswith("no_population_af_field")
    # The uncorrected allele balance estimates c * mean(p_ref): an UNDER-estimate.
    assert rec["value"] < 0.05 * 0.8
    allowed = contam(tmp_path, 0.05, af=False, allow_uncorrected=True)
    # Why it is off by default: a TRUE 5 % contamination passes a 3 % limit when the uncorrected value is judged.
    assert allowed["verdict"] == "pass" and "UNDER-estimate" in allowed["method"]
    assert allowed["value"] == rec["value"]


def test_missing_ad_or_gq_excludes_sites_and_too_few_is_not_assessed(tmp_path: pathlib.Path) -> None:
    rec = contam(tmp_path, 0.0, min_sites=10**6)
    assert rec["verdict"] == "not_assessed" and any(r.startswith("too_few_sites") for r in rec["reasons"])
    p = tmp_path / "noad.vcf"
    p.write_text(
        "##fileformat=VCFv4.2\n##SYNTHETIC=test\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chr1\t10\t.\tA\tG\t50\tPASS\tAF=0.5\tGT\t1/1\n"
        "chr1\t20\t.\tA\tG\t50\tPASS\tAF=0.5\tGT:AD\t1/1:0,30\n"
        "chr1\t30\t.\tA\tG\t50\tPASS\t.\tGT:AD:GQ\t1/1:1,30:50\n"
        "chr1\t40\t.\tA\tG\t50\tPASS\tAF=1.0\tGT:AD:GQ\t1/1:0,30:50\n"
        "chr1\t50\t.\tA\tG\t50\tPASS\tAF=0.5\tGT:AD:GQ\t1/1:0,3:50\n"
        "chr1\t60\t.\tA\tG\t50\tPASS\tAF=0.5\tGT:AD:GQ\t1/1:0,30:5\n",
        encoding="utf-8",
    )
    config = mc("contamination", **CONTAM)
    acc = HomAltAlleleBalance(config)
    scan_one(str(p), acc)
    assert acc.excluded == {
        "ad_missing_or_invalid": 1,
        "depth_out_of_range": 1,
        "gq_missing": 1,
        "gq_below_min": 1,
        "af_missing_or_invalid": 1,
        "af_ref_frequency_zero": 1,
    }
    rec = contamination_metric(acc, config)
    assert rec["verdict"] == "not_assessed" and rec["detail"]["not_a_replacement_for"].startswith("VerifyBamID2")


def test_unconfigured_contamination_is_not_assessed() -> None:
    rec = contamination_metric(HomAltAlleleBalance(None), None)
    assert rec["verdict"] == "not_assessed" and rec["reasons"] == ["metric_not_configured"]
