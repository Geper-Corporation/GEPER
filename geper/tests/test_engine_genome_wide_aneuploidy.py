"""geper/engines/genome_wide/aneuploidy.py: whole-chromosome dosage screen from samtools idxstats. SYNTHETIC read counts only.

Includes the synthetic false-positive / false-negative evaluation recorded in docs/engines/ADDITIONAL_CAPABILITIES.md.
"""

from __future__ import annotations

import random
from typing import Dict, Mapping, Optional

import pytest

from engines.genome_wide import aneuploidy as an
from engines.genome_wide import common
from shared import analysis_registry as ar
from shared import genomic_result as gr

# TEST-ONLY thresholds: not laboratory-approved values.
CFG = an.AneuploidyConfig(
    deviation_threshold=0.25,
    min_autosomal_mapped_reads=10_000_000,
    max_deviating_chromosomes=3,
    threshold_source="TEST-ONLY values in geper/tests/test_engine_genome_wide_aneuploidy.py",
)


def mappability(seed: int = 42) -> Dict[str, float]:
    """SYNTHETIC per-chromosome effective-length factors (real genomes differ by N content, GC and mappability)."""
    rng = random.Random(seed)
    return {c: rng.uniform(0.80, 1.05) for c in common.AUTOSOMES}


def synth_idxstats(
    *,
    assembly: str = "GRCh38",
    total_reads: float = 6e8,
    copies: Optional[Mapping[str, float]] = None,
    effective: Optional[Mapping[str, float]] = None,
    noise_sd: float = 0.003,
    seed: int = 1,
    prefix: str = "chr",
    sex_counts: bool = True,
) -> str:
    rng = random.Random(seed)
    lengths = common.AUTOSOME_LENGTHS[assembly]
    total_len = sum(lengths.values())
    lines = []
    for c in common.AUTOSOMES:
        cn = (copies or {}).get(c, 2.0)
        eff = (effective or {}).get(c, 1.0)
        mapped = int(total_reads * lengths[c] / total_len * eff * cn / 2.0 * (1 + rng.gauss(0, noise_sd)))
        lines.append(f"{prefix}{c}\t{lengths[c]}\t{mapped}\t{mapped // 200}")
    if sex_counts:
        for c, frac in (("X", 0.025), ("Y", 0.004)):
            length = common.SEX_CHROMOSOME_LENGTHS[assembly][c]
            lines.append(f"{prefix}{c}\t{length}\t{int(total_reads * frac)}\t0")
    lines.append(f"{prefix}M\t16569\t200000\t0" if prefix else "MT\t16569\t200000\t0")
    lines.append(f"{prefix}Un_KI270302v1\t2274\t12\t0")
    lines.append("*\t0\t0\t3000000")
    return "\n".join(lines) + "\n"


def _validate_findings(findings):
    doc = ar.build_result(
        analysis_type=gr.SMALL_VARIANT,
        performed=True,
        sample_id="SYNTH",
        run_id="SYNTH",
        engine={"name": "x", "version": "1"},
        assembly="GRCh38",
        reference={"name": "GRCh38", "version": "GRCh38"},
        inputs=[{"role": "idxstats", "name": "x", "sha256": "0" * 64}],
        completion={"status": "completed", "attested_by": "test"},
        qc={"verdict": "pass", "metrics": [{"name": "m", "verdict": "pass", "threshold": 1, "threshold_source": "t"}]},
        analysed_scope=[{"kind": "genome", "id": "x"}],
        findings=findings,
    )
    assert gr.validate_document(doc) == []


# ── positive and negative ───────────────────────────────────────────────────────────────────────────────────────────────


def test_a_euploid_sample_is_not_flagged():
    res = an.screen(synth_idxstats(), assembly="GRCh38", assay_type="wgs", config=CFG)
    assert res.qc_verdict == "pass" and res.flagged == [] and res.to_findings() == []
    assert all(abs(v - 1.0) < 0.05 for v in res.ratios.values())


def test_trisomy_21_is_flagged_as_uncertain_with_the_confirmatory_test_named():
    res = an.screen(synth_idxstats(copies={"21": 3}), assembly="GRCh38", assay_type="wgs", config=CFG)
    assert [f["chrom"] for f in res.flagged] == ["chr21"]
    f = res.flagged[0]
    assert (
        f["direction"] == "gain" and 1.45 < f["ratio"] < 1.55 and f["estimated_copies"] == pytest.approx(3.0, abs=0.1)
    )
    finding = res.to_findings()[0]
    assert finding["interpretation"]["classification"] == (
        "possible whole-chromosome copy-number change -- confirm by karyotype/microarray"
    )
    assert finding["interpretation"]["category"] == "uncertain" and finding["call_status"] == "uncertain"
    _validate_findings(res.to_findings())


def test_a_monosomy_is_flagged_as_a_loss():
    res = an.screen(synth_idxstats(copies={"22": 1}), assembly="GRCh38", assay_type="wgs", config=CFG)
    assert [(f["chrom"], f["direction"]) for f in res.flagged] == [("chr22", "loss")]


def test_low_level_mosaic_trisomy_below_the_threshold_is_missed_and_this_is_expected():
    # 20% mosaic trisomy 18: ratio ~1.10, below the 0.25 threshold -> a documented false negative
    res = an.screen(synth_idxstats(copies={"18": 2.2}), assembly="GRCh38", assay_type="wgs", config=CFG)
    assert res.flagged == []
    assert any("mosaic aneuploidy below the threshold" in x for x in res.limitations)


# ── sex chromosomes are never assessed ──────────────────────────────────────────────────────────────────────────────────


def test_x_and_y_are_unanalysed_whatever_their_counts():
    res = an.screen(synth_idxstats(copies={"21": 3}), assembly="GRCh38", assay_type="wgs", config=CFG)
    reasons = {u["chrom"]: u["reason"] for u in res.unanalysed}
    assert reasons["chrX"] == reasons["chrY"] == "not assessed: the platform never infers sex"
    assert "chrX" not in res.ratios and "chrY" not in res.ratios
    section = res.to_section()
    assert section["registry_status"] == "no_registry_layer"


def test_x_and_y_are_reported_unanalysed_even_when_absent_from_idxstats():
    res = an.screen(synth_idxstats(sex_counts=False), assembly="GRCh38", assay_type="wgs", config=CFG)
    assert {"X", "Y"} <= {u["chrom"] for u in res.unanalysed}


# ── QC failures ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_too_few_reads_fails_qc_and_flags_nothing():
    res = an.screen(synth_idxstats(total_reads=1e6, copies={"21": 3}), assembly="GRCh38", assay_type="wgs", config=CFG)
    assert res.qc_verdict == "fail" and res.flagged == [] and res.to_findings() == []


def test_widespread_deviation_is_treated_as_technical():
    copies = {c: 3 for c in ("1", "3", "5", "7", "9")}
    res = an.screen(synth_idxstats(copies=copies), assembly="GRCh38", assay_type="wgs", config=CFG)
    assert res.qc_verdict == "fail" and res.flagged == []
    assert res.qc_reasons[0].startswith("too_many_deviating_chromosomes:5>3")


def test_zero_reads_fails_qc():
    res = an.screen(synth_idxstats(total_reads=0), assembly="GRCh38", assay_type="wgs", config=CFG)
    assert res.qc_verdict == "fail" and "median_autosomal_read_density_zero" in res.qc_reasons


# ── refusals ────────────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("assay", ["exome", "panel", "array"])
def test_non_wgs_assays_are_refused(assay):
    with pytest.raises(common.GenomeWideRefusal) as exc:
        an.screen(synth_idxstats(), assembly="GRCh38", assay_type=assay, config=CFG)
    assert exc.value.reasons[0] == f"assay_type_not_supported:{assay}:aneuploidy_screen_requires_wgs"


def test_idxstats_from_another_assembly_is_refused():
    with pytest.raises(common.GenomeWideRefusal) as exc:
        an.screen(synth_idxstats(assembly="GRCh37"), assembly="GRCh38", assay_type="wgs", config=CFG)
    assert exc.value.reasons[0].startswith("chromosome_length_contradicts_GRCh38:chr1=249250621")


@pytest.mark.parametrize("assembly", ["GRCh37", "GRCh38"])
def test_both_assemblies(assembly):
    res = an.screen(
        synth_idxstats(assembly=assembly, copies={"13": 3}, prefix=""), assembly=assembly, assay_type="wgs", config=CFG
    )
    assert [f["chrom"] for f in res.flagged] == ["13"]


def test_missing_autosome_is_refused():
    text = "\n".join(line for line in synth_idxstats().splitlines() if not line.startswith("chr7\t"))
    with pytest.raises(common.GenomeWideRefusal) as exc:
        an.screen(text, assembly="GRCh38", assay_type="wgs", config=CFG)
    assert exc.value.reasons == ["autosomes_missing:7"]


def test_mixed_naming_and_malformed_input_are_refused():
    text = synth_idxstats().replace("chr2\t", "2\t", 1)
    with pytest.raises(common.GenomeWideRefusal) as exc:
        an.screen(text, assembly="GRCh38", assay_type="wgs", config=CFG)
    assert exc.value.reasons == ["chromosome_naming_mixed:chr_and_bare"]
    for bad in ("", "chr1\t10\n", "chr1\tx\t1\t0\n", "chr1\t10\t-1\t0\n"):
        with pytest.raises(common.GenomeWideRefusal):
            an.parse_idxstats(bad)


def test_config_has_no_defaults_and_validates():
    with pytest.raises(TypeError):
        an.AneuploidyConfig()  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        an.AneuploidyConfig(0.25, 1, 3, " ")
    with pytest.raises(ValueError):
        an.AneuploidyConfig(1.5, 1, 3, "x")


# ── baseline from euploid controls ──────────────────────────────────────────────────────────────────────────────────────


def test_without_a_baseline_mappability_differences_mimic_dosage_changes_and_a_baseline_removes_them():
    eff = mappability()
    eff["19"] = 0.60  # a synthetic chromosome that is hard to map
    sample = synth_idxstats(effective=eff, seed=2)
    raw = an.screen(sample, assembly="GRCh38", assay_type="wgs", config=CFG)
    assert "chr19" in [f["chrom"] for f in raw.flagged]  # a false positive without a baseline
    assert any("No euploid-control baseline" in x for x in raw.limitations)
    baseline = an.build_baseline([synth_idxstats(effective=eff, seed=s) for s in range(10, 15)], assembly="GRCh38")
    corrected = an.screen(sample, assembly="GRCh38", assay_type="wgs", config=CFG, baseline=baseline)
    assert corrected.flagged == [] and corrected.baseline_used
    tri = an.screen(
        synth_idxstats(effective=eff, copies={"19": 3}, seed=3),
        assembly="GRCh38",
        assay_type="wgs",
        config=CFG,
        baseline=baseline,
    )
    assert [f["chrom"] for f in tri.flagged] == ["chr19"]


def test_baseline_rules():
    with pytest.raises(common.GenomeWideRefusal):
        an.build_baseline([synth_idxstats()], assembly="GRCh38")
    baseline = an.build_baseline([synth_idxstats(seed=s) for s in range(3)], assembly="GRCh38")
    with pytest.raises(common.GenomeWideRefusal):
        an.screen(synth_idxstats(assembly="GRCh37"), assembly="GRCh37", assay_type="wgs", config=CFG, baseline=baseline)


# ── synthetic FP / FN evaluation ────────────────────────────────────────────────────────────────────────────────────────


def evaluate(n_euploid: int = 200, seed: int = 1000, noise_sd: float = 0.01) -> Dict[str, float]:
    """SYNTHETIC: euploid samples (false positives) and full / 50% mosaic / 20% mosaic trisomies of every autosome (sensitivity),
    all with the same synthetic mappability profile and a 10-control baseline."""
    eff = mappability()
    baseline = an.build_baseline(
        [synth_idxstats(effective=eff, noise_sd=noise_sd, seed=seed + 10_000 + i) for i in range(10)], assembly="GRCh38"
    )
    fp_samples = 0
    for i in range(n_euploid):
        res = an.screen(
            synth_idxstats(effective=eff, noise_sd=noise_sd, seed=seed + i),
            assembly="GRCh38",
            assay_type="wgs",
            config=CFG,
            baseline=baseline,
        )
        fp_samples += bool(res.flagged) or res.qc_verdict != "pass"
    detected = {}
    for label, cn in (("full_trisomy", 3.0), ("mosaic_70pct", 2.7), ("mosaic_50pct", 2.5), ("mosaic_20pct", 2.2)):
        hits = 0
        for j, c in enumerate(common.AUTOSOMES):
            res = an.screen(
                synth_idxstats(effective=eff, copies={c: cn}, noise_sd=noise_sd, seed=seed + 500 + j),
                assembly="GRCh38",
                assay_type="wgs",
                config=CFG,
                baseline=baseline,
            )
            hits += [f["chrom"] for f in res.flagged] == [f"chr{c}"]
        detected[label] = hits / len(common.AUTOSOMES)
    return {
        "false_positive_sample_rate": fp_samples / n_euploid,
        **{f"sensitivity_{k}": v for k, v in detected.items()},
    }


def test_synthetic_false_positive_and_false_negative_rates():
    m = evaluate()
    assert m["false_positive_sample_rate"] == 0.0
    assert m["sensitivity_full_trisomy"] == 1.0
    assert m["sensitivity_mosaic_70pct"] == 1.0
    assert 0.0 < m["sensitivity_mosaic_50pct"] < 1.0  # ratio ~1.25 sits on the 0.25 threshold: detection is a coin toss
    assert m["sensitivity_mosaic_20pct"] == 0.0  # below the threshold: a known, documented false negative
