"""geper/engines/genome_wide/roh.py: runs of homozygosity and the uniparental-isodisomy PATTERN flag.

All genotypes are SYNTHETIC (seeded random, variant-only VCF-like data: het / hom-alt / missing at ~30 kb spacing). Includes the
false-positive / false-negative evaluation on synthetic genomes recorded in docs/engines/ADDITIONAL_CAPABILITIES.md.
"""

from __future__ import annotations

import gzip
import random
from typing import Dict, Iterator, List, Sequence, Tuple

import pytest

from engines.genome_wide import common, roh
from shared import analysis_registry as ar
from shared import genomic_result as gr

Record = Tuple[str, int, str, str, str, str]
CFG = roh.RohConfig()


def synth_genome(
    *,
    assembly: str = "GRCh38",
    planted: Sequence[Tuple[str, int, int]] = (),
    spacing: int = 30_000,
    p_het: float = 0.6,
    p_missing: float = 0.005,
    het_error_in_roh: float = 0.002,
    seed: int = 1,
    prefix: str = "",
    chromosomes: Sequence[str] = common.AUTOSOMES,
    extra: Sequence[Record] = (),
) -> Iterator[Record]:
    """SYNTHETIC variant-only genotypes. ``planted`` = (chrom, start, end) runs where every call is hom-alt (bar a small
    genotyping-error rate)."""
    rng = random.Random(seed)
    lengths = common.AUTOSOME_LENGTHS[assembly]
    for c in chromosomes:
        runs = [(s, e) for pc, s, e in planted if pc == c]
        pos = rng.randint(1, spacing)
        while pos <= lengths[c]:
            r = rng.random()
            if r < p_missing:
                gt = "./."
            elif any(s <= pos <= e for s, e in runs):
                gt = "0/1" if rng.random() < het_error_in_roh else "1/1"
            else:
                gt = "0/1" if rng.random() < p_het else "1/1"
            yield (prefix + c, pos, "A", "G", "PASS", gt)
            pos += rng.randint(spacing // 2, spacing * 3 // 2)
    yield from extra


def _validate_findings(findings: List[Dict]) -> None:
    """The observation findings must be valid in the shared finding shape (checked inside a throwaway document)."""
    doc = ar.build_result(
        analysis_type=gr.SMALL_VARIANT,
        performed=True,
        sample_id="SYNTH",
        run_id="SYNTH",
        engine={"name": "x", "version": "1"},
        assembly="GRCh38",
        reference={"name": "GRCh38", "version": "GRCh38"},
        inputs=[{"role": "vcf", "name": "x", "sha256": "0" * 64}],
        completion={"status": "completed", "attested_by": "test"},
        qc={"verdict": "pass", "metrics": [{"name": "m", "verdict": "pass", "threshold": 1, "threshold_source": "t"}]},
        analysed_scope=[{"kind": "genome", "id": "x"}],
        findings=findings,
    )
    assert gr.validate_document(doc) == []
    assert all(f["call_status"] == "uncertain" for f in findings)
    assert all(f["interpretation"]["category"] in ("unclassified", "uncertain") for f in findings)
    if findings:
        assert doc["section_state"] == gr.STATE_UNCERTAIN  # an observation never makes a section positive or negative


def _overlap(a: Tuple[int, int], b: Tuple[int, int]) -> int:
    return max(0, min(a[1], b[1]) - max(a[0], b[0]) + 1)


# ── positive and negative cases ─────────────────────────────────────────────────────────────────────────────────────────


def test_an_outbred_synthetic_genome_has_no_runs_and_no_flag():
    res = roh.detect_roh(synth_genome(seed=3), assembly="GRCh38", assay_type="wgs")
    assert res.qc_verdict == "pass"
    assert res.segments == [] and res.total_autosomal_roh_bp == 0
    assert res.upid_flags == [] and res.multi_chromosome_pattern is False
    assert res.to_findings() == []


def test_a_planted_10mb_run_is_found_and_reported_as_an_observation():
    planted = ("5", 40_000_000, 50_000_000)
    res = roh.detect_roh(synth_genome(planted=[planted], seed=4), assembly="GRCh38", assay_type="wgs")
    assert len(res.segments) == 1
    seg = res.segments[0]
    assert seg.chrom == "5"
    assert _overlap((seg.start, seg.end), planted[1:]) / (planted[2] - planted[1] + 1) > 0.95
    assert res.upid_flags == []  # 10 Mb of a 181 Mb chromosome is not "extensive"
    findings = res.to_findings()
    assert [f["finding_id"] for f in findings] == [f"roh:5:{seg.start}-{seg.end}"]
    assert findings[0]["interpretation"]["classification"] == "run of homozygosity (observation)"
    _validate_findings(findings)


def test_whole_chromosome_isodisomy_pattern_is_flagged_and_worded_as_an_observation():
    planted = ("15", 1, common.AUTOSOME_LENGTHS["GRCh38"]["15"])
    res = roh.detect_roh(synth_genome(planted=[planted], seed=5), assembly="GRCh38", assay_type="wgs")
    assert res.upid_flags == ["15"]
    assert res.per_chromosome["15"]["roh_fraction"] > 0.9
    flag = next(f for f in res.to_findings() if f["finding_id"] == "roh_upid_pattern:15")
    assert flag["interpretation"]["classification"] == (
        "pattern compatible with uniparental isodisomy -- confirm with trio/microarray"
    )
    assert flag["interpretation"]["category"] == "unclassified"
    _validate_findings(res.to_findings())
    section = res.to_section()
    assert section["registry_status"] == "no_registry_layer"
    assert any("heterodisomy is not detectable" in x for x in section["limitations"])


def test_extensive_runs_on_several_chromosomes_are_not_a_upd_flag():
    lengths = common.AUTOSOME_LENGTHS["GRCh38"]
    planted = [("2", 1, lengths["2"]), ("9", 1, lengths["9"])]
    res = roh.detect_roh(synth_genome(planted=planted, seed=6), assembly="GRCh38", assay_type="wgs")
    assert res.upid_flags == [] and res.multi_chromosome_pattern is True


def test_one_extensive_chromosome_on_a_high_background_is_not_a_upd_flag():
    lengths = common.AUTOSOME_LENGTHS["GRCh38"]
    planted = [("4", 1, lengths["4"])] + [(c, 20_000_000, 45_000_000) for c in ("1", "2", "3", "5", "6", "7", "8")]
    res = roh.detect_roh(synth_genome(planted=planted, seed=7), assembly="GRCh38", assay_type="wgs")
    assert res.upid_flags == [] and res.multi_chromosome_pattern is True


def test_heterodisomy_is_not_detectable_by_construction():
    """Uniparental heterodisomy keeps normal heterozygosity: nothing to see, by design."""
    res = roh.detect_roh(synth_genome(seed=8), assembly="GRCh38", assay_type="wgs")
    assert res.upid_flags == []


# ── QC failures ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_too_few_snvs_fails_qc_and_observes_nothing():
    planted = ("15", 1, common.AUTOSOME_LENGTHS["GRCh38"]["15"])
    res = roh.detect_roh(synth_genome(planted=[planted], spacing=300_000, seed=9), assembly="GRCh38", assay_type="wgs")
    assert res.qc_verdict == "fail"
    assert res.qc_reasons[0].startswith("autosomal_biallelic_snvs_below_minimum")
    assert res.segments == [] and res.upid_flags == [] and res.to_findings() == []


def test_high_missingness_fails_qc():
    res = roh.detect_roh(synth_genome(p_missing=0.2, seed=10), assembly="GRCh38", assay_type="wgs")
    assert res.qc_verdict == "fail"
    assert any(r.startswith("genotype_missingness_above_maximum") for r in res.qc_reasons)


# ── refusals: assay, assembly, naming, ordering ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("assay", ["exome", "panel"])
def test_sparse_assays_are_refused(assay):
    with pytest.raises(common.GenomeWideRefusal) as exc:
        roh.detect_roh(iter(()), assembly="GRCh38", assay_type=assay)
    assert exc.value.reasons[0].startswith(f"assay_type_not_supported:{assay}")


def test_array_data_is_accepted_and_unknown_assays_are_refused():
    assert roh.detect_roh(synth_genome(seed=11), assembly="GRCh38", assay_type="array").qc_verdict == "pass"
    with pytest.raises(common.GenomeWideRefusal):
        roh.detect_roh(iter(()), assembly="GRCh38", assay_type="rna")


@pytest.mark.parametrize("assembly", ["hg19", "T2T", None])
def test_unsupported_assembly_is_refused(assembly):
    with pytest.raises(common.GenomeWideRefusal):
        roh.detect_roh(iter(()), assembly=assembly, assay_type="wgs")  # type: ignore[arg-type]


def test_grch37_coordinates_are_checked_against_grch37_lengths():
    res = roh.detect_roh(synth_genome(assembly="GRCh37", seed=12), assembly="GRCh37", assay_type="wgs")
    assert res.qc_verdict == "pass"
    assert res.per_chromosome["1"]["chromosome_length_bp"] == 249250621
    # a GRCh37 chr1 position beyond the GRCh38 chr1 end, analysed as GRCh38, is refused
    with pytest.raises(common.GenomeWideRefusal) as exc:
        roh.detect_roh(iter([("1", 249_000_000, "A", "G", "PASS", "0/1")]), assembly="GRCh38", assay_type="wgs")
    assert exc.value.reasons[0].startswith("position_beyond_GRCh38_chromosome_end")


def test_header_contig_lengths_must_match_the_declared_assembly():
    meta = ["##contig=<ID=1,length=249250621>"]  # GRCh37 chr1
    with pytest.raises(common.GenomeWideRefusal) as exc:
        roh.detect_roh(iter(()), assembly="GRCh38", assay_type="wgs", header_meta=meta)
    assert exc.value.reasons == ["contig_length_contradicts_GRCh38:1=249250621"]


def test_chr_prefixed_names_are_kept_and_mixed_naming_is_refused():
    planted = ("chr15", 1, common.AUTOSOME_LENGTHS["GRCh38"]["15"])
    res = roh.detect_roh(
        synth_genome(planted=[("15",) + planted[1:]], prefix="chr", seed=13), assembly="GRCh38", assay_type="wgs"
    )
    assert res.upid_flags == ["chr15"]
    mixed = [("chr1", 100, "A", "G", "PASS", "0/1"), ("2", 100, "A", "G", "PASS", "0/1")]
    with pytest.raises(common.GenomeWideRefusal) as exc:
        roh.detect_roh(iter(mixed), assembly="GRCh38", assay_type="wgs")
    assert exc.value.reasons == ["chromosome_naming_mixed:chr_and_bare"]


def test_unsorted_input_is_refused():
    recs = [("1", 200, "A", "G", "PASS", "0/1"), ("1", 100, "A", "G", "PASS", "0/1")]
    with pytest.raises(common.GenomeWideRefusal):
        roh.detect_roh(iter(recs), assembly="GRCh38", assay_type="wgs")


def test_sex_chromosomes_and_non_snvs_are_not_analysed():
    extra = [
        ("X", 5_000_000, "A", "G", "PASS", "1/1"),
        ("Y", 5_000_000, "A", "G", "PASS", "1"),
        ("MT", 100, "A", "G", "PASS", "1/1"),
        ("1_KI270706v1_random", 10, "A", "G", "PASS", "1/1"),
        ("22", 50_000_000, "A", "G,T", "PASS", "1/2"),
        ("22", 50_000_001, "AT", "A", "PASS", "0/1"),
        ("22", 50_000_002, "A", "G", "LowQual", "0/1"),
    ]
    res = roh.detect_roh(synth_genome(seed=14, extra=extra), assembly="GRCh38", assay_type="wgs")
    assert res.skipped_records == {
        "not_snv": 1,
        "multiallelic": 1,
        "filtered": 1,
        "sex_chromosome": 2,
        "mitochondrial": 1,
        "other_contig": 1,
    }
    reasons = {u["chrom"]: u["reason"] for u in res.unanalysed}
    assert "never infers sex" in reasons["X"] and "never infers sex" in reasons["Y"]


def test_config_validation():
    with pytest.raises(ValueError):
        roh.RohConfig(window_threshold=1.5)
    with pytest.raises(ValueError):
        roh.RohConfig(window_snps=1)


# ── file input ──────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_gzip_vcf_input(tmp_path):
    path = tmp_path / "synthetic.vcf.gz"
    planted = ("15", 1, common.AUTOSOME_LENGTHS["GRCh38"]["15"])
    with gzip.open(path, "wt") as fh:
        fh.write("##fileformat=VCFv4.2\n##source=SYNTHETIC\n##contig=<ID=15,length=101991189>\n")
        fh.write("#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSYNTH\n")
        for c, pos, ref, alt, filt, gt in synth_genome(planted=[planted], seed=15):
            fh.write(f"{c}\t{pos}\t.\t{ref}\t{alt}\t50\t{filt}\t.\tGT:DP\t{gt}:30\n")
    res = roh.detect_roh_vcf(str(path), assembly="GRCh38", assay_type="wgs")
    assert res.upid_flags == ["15"]
    with pytest.raises(common.GenomeWideRefusal):
        roh.detect_roh_vcf(str(path), assembly="GRCh37", assay_type="wgs")  # header contig length is GRCh38's


def test_multi_sample_vcf_needs_a_sample(tmp_path):
    path = tmp_path / "two.vcf"
    path.write_text(
        "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tA\tB\n1\t100\t.\tA\tG\t50\tPASS\t.\tGT\t0/1\t1/1\n"
    )
    with pytest.raises(common.GenomeWideRefusal) as exc:
        roh.detect_roh_vcf(str(path), assembly="GRCh38", assay_type="wgs")
    assert exc.value.reasons == ["multi_sample_vcf_requires_sample"]
    res = roh.detect_roh_vcf(str(path), assembly="GRCh38", assay_type="wgs", sample="B")
    assert res.qc_verdict == "fail"  # one SNV: QC fails, nothing observed


# ── synthetic FP / FN evaluation ────────────────────────────────────────────────────────────────────────────────────────


def evaluate(n_genomes: int = 12, seed: int = 100) -> Dict[str, float]:
    """SYNTHETIC evaluation: each genome gets 3 planted runs (2-30 Mb) on random autosomes. Recall = planted bp covered by
    called runs / planted bp, per size class; false-positive bp = called bp outside any planted run."""
    rng = random.Random(seed)
    lengths = common.AUTOSOME_LENGTHS["GRCh38"]
    planted_bp = {"2-5Mb": 0, "5-30Mb": 0}
    covered_bp = {"2-5Mb": 0, "5-30Mb": 0}
    fp_bp = 0
    called_bp = 0
    for g in range(n_genomes):
        planted = []
        for c in rng.sample(common.AUTOSOMES, 3):
            size = rng.randint(2_000_000, 30_000_000)
            start = rng.randint(1, lengths[c] - size)
            planted.append((c, start, start + size - 1))
        res = roh.detect_roh(synth_genome(planted=planted, seed=seed + g), assembly="GRCh38", assay_type="wgs")
        for c, s, e in planted:
            cls = "2-5Mb" if e - s + 1 < 5_000_000 else "5-30Mb"
            planted_bp[cls] += e - s + 1
            covered_bp[cls] += sum(_overlap((seg.start, seg.end), (s, e)) for seg in res.segments if seg.chrom == c)
        for seg in res.segments:
            called_bp += seg.length_bp
            inside = sum(_overlap((seg.start, seg.end), (s, e)) for c, s, e in planted if c == seg.chrom)
            fp_bp += seg.length_bp - inside
    return {
        "recall_2_5mb": covered_bp["2-5Mb"] / planted_bp["2-5Mb"] if planted_bp["2-5Mb"] else float("nan"),
        "recall_5_30mb": covered_bp["5-30Mb"] / planted_bp["5-30Mb"],
        "false_positive_bp": fp_bp,
        "false_positive_fraction_of_called": fp_bp / called_bp if called_bp else 0.0,
    }


def test_synthetic_false_positive_and_false_negative_rates():
    m = evaluate()
    assert m["recall_5_30mb"] > 0.95
    assert m["false_positive_fraction_of_called"] < 0.02
    no_roh_fp = sum(
        len(roh.detect_roh(synth_genome(seed=500 + i), assembly="GRCh38", assay_type="wgs").segments) for i in range(5)
    )
    assert no_roh_fp == 0
