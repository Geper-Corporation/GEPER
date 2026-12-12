"""geper/engines/sample_qc: identity fingerprint, PED parsing / pedigree kinship, and KING-robust relatedness. SYNTHETIC data.

The synthetic family (fixtures/engine_sample_qc/synthetic_vcf.py ``family``) has parent-offspring, full-sibling,
half-sibling, grandparent, avuncular, half-avuncular and unrelated pairs plus a duplicate; the kinship classes recovered
here are recorded in docs/engines/SAMPLE_QC_ENGINE.md.
"""

from __future__ import annotations

import pathlib
from typing import Dict, List, Tuple

import pytest

from engines.sample_qc import fingerprint as fp
from engines.sample_qc import ped as qc_ped
from engines.sample_qc import relatedness as rel
from engines.sample_qc import vcf as qc_vcf
from engines.sample_qc.config import MetricConfig
from tests.test_engine_sample_qc_support import FIXTURES, TEST_SOURCE, sv

N_SITES = 20000


@pytest.fixture(scope="module")
def fam() -> Tuple[List[object], Dict[str, List[int]]]:
    sites, g = sv.family(seed=101, n_sites=N_SITES)
    g = dict(g)
    g["C1dup"] = list(g["C1"])
    return sites, g


def mc(name: str, **params: object) -> MetricConfig:
    return MetricConfig.from_mapping(name, {"threshold_source": TEST_SOURCE, **params})


def write_single(tmp: pathlib.Path, name: str, sites: List[object], dos: List[int], *, hom_ref: bool = True) -> str:
    return sv.write_vcf(str(tmp / f"{name}.vcf.gz"), sv.joint({name: dos}, sites), include_hom_ref=hom_ref)


# ── fingerprint ───────────────────────────────────────────────────────────────────────────────────────────────────────────


def panel_file(tmp: pathlib.Path, sites: List[object], n: int = 120) -> str:
    p = tmp / "panel.tsv"
    p.write_text(sv.panel_text(sites[:n], "GRCh38"), encoding="utf-8")
    return str(p)


def observed(vcf: str, panel: str, policy: str = "missing") -> fp.Fingerprint:
    pnl = fp.parse_panel(pathlib.Path(panel).read_text(encoding="utf-8"))
    g = fp.PanelGenotyper(pnl, policy)
    qc_vcf.scan(vcf, assembly="GRCh38", filter_policy="pass_only", consumers=[g])
    return g.fingerprint("obs")


FP_CFG = {"min_sites": 30, "min_concordance": 0.95}


def test_same_sample_fingerprint_is_concordant(tmp_path: pathlib.Path, fam: Tuple) -> None:
    sites, g = fam
    vcf = write_single(tmp_path, "C1", sites, g["C1"])
    panel = panel_file(tmp_path, sites)
    text = fp.make_fingerprint(
        vcf_path=vcf, panel_path=panel, sample_id="C1", assembly="GRCh38", out_path=str(tmp_path / "C1.fp")
    )
    assert text.startswith(fp.FINGERPRINT_MAGIC) and (tmp_path / "C1.fp").read_text(encoding="utf-8") == text
    expected = fp.parse_fingerprint(text)
    rec = fp.fingerprint_metric(observed(vcf, panel), expected, mc("fingerprint", **FP_CFG))
    assert rec["verdict"] == "pass" and rec["value"] == 1.0
    assert rec["detail"]["informative_sites"] == 120 and rec["detail"]["discordant_sites"] == 0


@pytest.mark.parametrize("other", ["C2", "U", "F"])
def test_swapped_sample_fails_fingerprint(tmp_path: pathlib.Path, fam: Tuple, other: str) -> None:
    sites, g = fam
    panel = panel_file(tmp_path, sites)
    expected = fp.parse_fingerprint(
        fp.make_fingerprint(
            vcf_path=write_single(tmp_path, "C1", sites, g["C1"]), panel_path=panel, sample_id="C1", assembly="GRCh38"
        )
    )
    swapped = write_single(tmp_path, other, sites, g[other])
    rec = fp.fingerprint_metric(observed(swapped, panel), expected, mc("fingerprint", **FP_CFG))
    assert rec["verdict"] == "fail" and rec["value"] < 0.8
    assert rec["detail"]["discordant_sites"] == len([d for d in rec["detail"]["discordant_list"]])
    assert "possible_sample_swap" in rec["reasons"][-1]


def test_variant_only_vcf_needs_absent_site_policy(tmp_path: pathlib.Path, fam: Tuple) -> None:
    sites, g = fam
    panel = panel_file(tmp_path, sites)
    full = observed(write_single(tmp_path, "C1", sites, g["C1"]), panel)
    vo = write_single(tmp_path, "C1vo", sites, g["C1"], hom_ref=False)
    missing = observed(vo, panel, "missing")
    hom_ref = observed(vo, panel, "hom_ref")
    n_hom_ref = sum(1 for v in full.genotypes.values() if v == 0)
    assert sum(1 for v in missing.genotypes.values() if v is None) == n_hom_ref > 0
    assert hom_ref.genotypes == full.genotypes


def test_too_few_informative_sites_is_not_assessed(tmp_path: pathlib.Path, fam: Tuple) -> None:
    sites, g = fam
    panel = panel_file(tmp_path, sites, n=10)
    vcf = write_single(tmp_path, "C1", sites, g["C1"])
    expected = fp.parse_fingerprint(
        fp.make_fingerprint(vcf_path=vcf, panel_path=panel, sample_id="C1", assembly="GRCh38")
    )
    rec = fp.fingerprint_metric(observed(vcf, panel), expected, mc("fingerprint", **FP_CFG))
    assert rec["verdict"] == "not_assessed" and rec["value"] == 1.0
    assert any(r.startswith("too_few_informative_sites:10<30") for r in rec["reasons"])


def test_fingerprint_missing_inputs_are_not_assessed() -> None:
    for o, e in ((None, None),):
        rec = fp.fingerprint_metric(o, e, mc("fingerprint", **FP_CFG))
        assert rec["verdict"] == "not_assessed"
        assert "fingerprint_panel_not_supplied" in rec["reasons"]


def test_fingerprint_assembly_mismatch_is_refused() -> None:
    a = fp.Fingerprint("GRCh38", "a", "x", {("1", 1, "A", "G"): 1})
    b = fp.Fingerprint("GRCh37", "b", "x", {("1", 1, "A", "G"): 1})
    with pytest.raises(qc_vcf.SampleQcRefusal):
        fp.compare_fingerprints(a, b)


@pytest.mark.parametrize(
    "text, code",
    [
        ("chr1\t10\tA\tG\n", "panel_assembly_missing_or_unsupported"),
        ("#assembly=hg19\nchr1\t10\tA\tG\n", "panel_assembly_missing_or_unsupported"),
        ("#assembly=GRCh38\nchr1\t10\tA\n", "panel_malformed"),
        ("#assembly=GRCh38\nchr1\tx\tA\tG\n", "panel_position_invalid"),
        ("#assembly=GRCh38\nchr1\t10\tA\tAT\n", "panel_site_not_a_biallelic_snv"),
        ("#assembly=GRCh38\nchr1\t10\tA\tG\n1\t10\tA\tG\n", "panel_site_duplicated"),
        ("#assembly=GRCh38\n", "panel_empty"),
    ],
)
def test_panel_parse_refusals(text: str, code: str) -> None:
    with pytest.raises(qc_vcf.SampleQcRefusal) as exc:
        fp.parse_panel(text)
    assert exc.value.reasons[0].startswith(code)


def test_fixture_panel_parses() -> None:
    pnl = fp.parse_panel((FIXTURES / "panel_grch38.tsv").read_text(encoding="utf-8"))
    assert pnl.assembly == "GRCh38" and len(pnl.sites) == 2


@pytest.mark.parametrize(
    "text, code",
    [
        ("#assembly=GRCh38\nchr1\t10\tA\tG\t1\n", "fingerprint_magic_line_missing"),
        (fp.FINGERPRINT_MAGIC + "\n#assembly=GRCh38\nchr1\t10\tA\tG\t3\n", "fingerprint_genotype_invalid"),
        (fp.FINGERPRINT_MAGIC + "\n#assembly=GRCh38\nchr1\t10\tA\tG\n", "fingerprint_malformed"),
    ],
)
def test_fingerprint_parse_refusals(text: str, code: str) -> None:
    with pytest.raises(qc_vcf.SampleQcRefusal) as exc:
        fp.parse_fingerprint(text)
    assert exc.value.reasons[0].startswith(code)


def test_panel_allele_mismatch_is_counted_and_a_no_call(tmp_path: pathlib.Path) -> None:
    p = tmp_path / "m.vcf"
    p.write_text(
        "##fileformat=VCFv4.2\n##SYNTHETIC=test\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tS1\n"
        "chr1\t100\t.\tA\tT\t50\tPASS\t.\tGT\t0/1\n"
        "chr1\t200\t.\tC\tT\t50\tLowQual\t.\tGT\t0/1\n"
        "chr1\t300\t.\tG\tA,C\t50\tPASS\t.\tGT\t1/2\n",
        encoding="utf-8",
    )
    pnl = fp.parse_panel("#assembly=GRCh38\nchr1\t100\tA\tG\nchr1\t200\tC\tT\nchr1\t300\tG\tA\n")
    g = fp.PanelGenotyper(pnl, "hom_ref")
    qc_vcf.scan(str(p), assembly="GRCh38", filter_policy="pass_only", consumers=[g])
    out = g.fingerprint("S1").genotypes
    assert out[("1", 100, "A", "G")] == 0  # absent (allele mismatch) -> hom_ref policy
    assert out[("1", 200, "C", "T")] is None  # filtered: never hom-ref
    assert out[("1", 300, "G", "A")] is None  # multiallelic
    assert g.counts["allele_mismatch_records"] == 1 and g.counts["filtered_records"] == 1


# ── PED ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_pedigree_kinship_values() -> None:
    ped = qc_ped.parse_ped((FIXTURES / "family.ped").read_text(encoding="utf-8"))
    k = qc_ped.expected_kinship
    assert k(ped, "C1", "C1") == 0.5
    assert k(ped, "F", "C1") == k(ped, "C1", "C2") == 0.25
    assert k(ped, "F", "M") == k(ped, "U", "C1") == 0.0
    assert k(ped, "C1", "H") == k(ped, "F", "G") == k(ped, "C2", "G") == 0.125
    assert k(ped, "G", "H") == 0.0625
    assert k(ped, "C1", "NOPE") is None
    inbred = qc_ped.parse_ped(
        "f A 0 0 1 1\nf B 0 0 2 1\nf C A B 1 1\nf D A B 2 1\nf E C D 1 1\n"
    )  # sib-mating: E's inbreeding coefficient = phi(C, D) = 1/4
    assert qc_ped.expected_kinship(inbred, "E", "E") == 0.625
    two = qc_ped.parse_ped("f1 A 0 0 1 1\nf2 B 0 0 1 1\n")
    assert qc_ped.expected_kinship(two, "A", "B") == 0.0


@pytest.mark.parametrize(
    "text, code",
    [
        ("f A 0 0 1\n", "ped_line_malformed"),
        ("f A 0 0 1 1\nf A 0 0 1 1\n", "ped_duplicate_individual"),
        ("f A X 0 1 1\n", "ped_parent_not_listed:father"),
        ("f A 0 0 2 1\nf B A 0 1 1\n", "ped_father_sex_contradiction"),
        ("f A 0 0 1 1\nf B 0 A 1 1\n", "ped_mother_sex_contradiction"),
        ("f A A 0 1 1\n", "ped_individual_is_own_parent"),
        ("f A B 0 1 1\nf B A 0 1 1\n", "ped_ancestry_cycle"),
        ("g A 0 0 1 1\nf B A 0 1 1\n", "ped_parent_not_listed:father"),
        ("# only a comment\n", "ped_empty"),
    ],
)
def test_ped_refusals(text: str, code: str) -> None:
    with pytest.raises(qc_vcf.SampleQcRefusal) as exc:
        qc_ped.parse_ped(text)
    assert exc.value.reasons[0].startswith(code)


# ── KING-robust ───────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_king_formula_and_class_bounds() -> None:
    c = rel.PairCounts(n_sites=100, het_a=40, het_b=40, both_het=40, opposite_hom=0)
    assert rel.king_robust(c) == 0.5
    c = rel.PairCounts(n_sites=100, het_a=30, het_b=50, both_het=10, opposite_hom=5)
    assert rel.king_robust(c) == pytest.approx((10 - 10) / 60 + 0.5 - 0.25 * 80 / 30)
    assert rel.king_robust(rel.PairCounts(n_sites=5)) is None
    assert rel.classify_kinship(0.36) == rel.DUPLICATE
    assert rel.classify_kinship(2**-1.5) == rel.FIRST
    assert rel.classify_kinship(0.25) == rel.FIRST
    assert rel.classify_kinship(0.125) == rel.SECOND
    assert rel.classify_kinship(0.0625) == rel.THIRD
    assert rel.classify_kinship(2**-4.5) == rel.UNRELATED
    assert rel.classify_kinship(-0.2) == rel.UNRELATED
    assert [round(b, 4) for _, b in rel.KING_LOWER_BOUNDS] == [0.3536, 0.1768, 0.0884, 0.0442]


EXPECTED_CLASSES = {
    ("C1", "C1dup"): rel.DUPLICATE,
    ("F", "C1"): rel.FIRST,
    ("M", "C2"): rel.FIRST,
    ("C1", "C2"): rel.FIRST,
    ("C1", "G"): rel.FIRST,
    ("C1", "H"): rel.SECOND,
    ("F", "G"): rel.SECOND,
    ("C2", "G"): rel.SECOND,
    ("G", "H"): rel.THIRD,
    ("F", "M"): rel.UNRELATED,
    ("U", "C1"): rel.UNRELATED,
    ("M2", "C2"): rel.UNRELATED,
}


def _pairs(g: Dict[str, List[int]], sites: List[object], tmp: pathlib.Path) -> Dict[frozenset, Dict]:
    vcf = sv.write_vcf(str(tmp / "joint.vcf.gz"), sv.joint(g, sites))
    names = list(g)
    in_file = rel.InFilePairs(names)
    qc_vcf.scan(vcf, assembly="GRCh38", filter_policy="pass_only", consumers=[in_file])
    ped = qc_ped.parse_ped((FIXTURES / "family.ped").read_text(encoding="utf-8"))
    return {frozenset(k): rel.pair_result(k[0], k[1], pc, ped, 1000) for k, pc in in_file.named().items()}


def test_kinship_classes_are_recovered_from_a_joint_vcf(tmp_path: pathlib.Path, fam: Tuple) -> None:
    sites, g = fam
    pairs = _pairs(g, sites, tmp_path)
    for (a, b), cls in EXPECTED_CLASSES.items():
        p = pairs[frozenset((a, b))]
        assert p["inferred_class"] == cls, (a, b, p["kinship"])
    assert pairs[frozenset(("F", "C1"))]["ibs0_fraction"] == 0.0  # parent-offspring never share zero alleles IBD
    assert pairs[frozenset(("C1", "C2"))]["ibs0_fraction"] > 0.01
    # every pair declared in the PED agrees with the inference
    declared = [p for p in pairs.values() if p["declared_class"] is not None]
    assert declared and all(p["status"] == "pass" for p in declared)


def test_relatedness_metric_pass_fail_and_not_assessed(tmp_path: pathlib.Path, fam: Tuple) -> None:
    sites, g = fam
    sub = {k: g[k] for k in ("F", "M", "C1")}
    vcf = sv.write_vcf(str(tmp_path / "trio.vcf"), sv.joint(sub, sites))
    in_file = rel.InFilePairs(list(sub))
    qc_vcf.scan(vcf, assembly="GRCh38", filter_policy="pass_only", consumers=[in_file])
    cfg = mc("relatedness", min_sites=1000)
    good = qc_ped.parse_ped("f F 0 0 1 1\nf M 0 0 2 1\nf C1 F M 2 2\n")
    pairs = [rel.pair_result(a, b, pc, good, 1000) for (a, b), pc in in_file.named().items()]
    assert rel.relatedness_metric(pairs, good, cfg, genotyped_samples=list(sub))["verdict"] == "pass"
    # Declared father is not the biological father (mis-attributed parentage / swap): FAIL with reason.
    bad = qc_ped.parse_ped("f F 0 0 1 1\nf M 0 0 2 1\nf X 0 0 1 1\nf C1 X M 2 2\n")
    pairs = [rel.pair_result(a, b, pc, bad, 1000) for (a, b), pc in in_file.named().items()]
    rec = rel.relatedness_metric(pairs, bad, cfg, genotyped_samples=list(sub))
    assert rec["verdict"] == "fail"
    assert any(
        r.startswith("relationship_mismatch:F~C1:declared=unrelated:inferred=first_degree") for r in rec["reasons"]
    )
    assert rec["detail"]["ped_individuals_without_genotypes"] == ["X"]
    # No PED: inferred classes reported, verdict not_assessed.
    pairs = [rel.pair_result(a, b, pc, None, 1000) for (a, b), pc in in_file.named().items()]
    rec = rel.relatedness_metric(pairs, None, cfg, genotyped_samples=list(sub))
    assert rec["verdict"] == "not_assessed" and all(p["inferred_class"] for p in rec["detail"]["pairs"])
    # Too few sites: pair not assessed, metric not assessed (never pass).
    pairs = [rel.pair_result(a, b, pc, good, 10**6) for (a, b), pc in in_file.named().items()]
    rec = rel.relatedness_metric(pairs, good, cfg, genotyped_samples=list(sub))
    assert rec["verdict"] == "not_assessed"
    # One sample only.
    assert rel.relatedness_metric([], good, cfg, genotyped_samples=["C1"])["verdict"] == "not_assessed"


def test_cross_file_relatedness_and_variant_only_guard(tmp_path: pathlib.Path, fam: Tuple) -> None:
    sites, g = fam
    tables = {}
    for name, hom_ref in (("F", True), ("C1", True), ("U", True), ("Fvo", False), ("C1vo", False)):
        dos = g[name.replace("vo", "")]
        path = write_single(tmp_path, name, sites, dos, hom_ref=hom_ref)
        t = rel.GenotypeTable(name)
        qc_vcf.scan(path, assembly="GRCh38", filter_policy="pass_only", consumers=[t])
        tables[name] = t
    pc, reasons = rel.cross_file_counts(tables["F"], tables["C1"], "missing")
    assert not reasons and rel.classify_kinship(rel.king_robust(pc) or 0) == rel.FIRST
    pc, reasons = rel.cross_file_counts(tables["U"], tables["C1"], "missing")
    assert rel.classify_kinship(rel.king_robust(pc) or 0) == rel.UNRELATED
    # Variant-only VCFs: refused under the 'missing' policy (intersection of variant sites inflates kinship)...
    pc, reasons = rel.cross_file_counts(tables["Fvo"], tables["C1vo"], "missing")
    assert reasons and reasons[0].startswith("no_explicit_hom_ref_calls")
    p = rel.pair_result("Fvo", "C1vo", pc, None, 1000, reasons)
    assert p["status"] == "not_assessed" and p["inferred_class"] is None
    # ...and usable when the laboratory declares absent = hom-ref.
    pc, reasons = rel.cross_file_counts(tables["Fvo"], tables["C1vo"], "hom_ref")
    assert not reasons and rel.classify_kinship(rel.king_robust(pc) or 0) == rel.FIRST
