"""Heteroplasmy calling rule: configuration, Wilson CI, strand check, thresholds, limit of detection and false positives.

All data are SYNTHETIC (geper/engines/mitochondrial/synthetic.py). Passing these tests shows the rule behaves exactly as
configured on idealised data; it is NOT an analytical validation (no truth material is involved).
"""

from __future__ import annotations

import math
import os
import random
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engines.mitochondrial.caller import (  # noqa: E402
    CallerConfig,
    ConfigError,
    call_all,
    call_position,
    detection_limit,
    strand_check,
    wilson_interval,
)
from engines.mitochondrial.pileup import PositionCounts, iter_mpileup  # noqa: E402
from engines.mitochondrial.reference import reference_from_fasta  # noqa: E402
from engines.mitochondrial.synthetic import sensitivity_table, split_strands, write_pileup  # noqa: E402
from pipeline.mtdna.population import HOMOPLASMIC_MIN, heteroplasmy_context  # noqa: E402

RCRS_FASTA = Path(__file__).resolve().parents[2] / "test_data" / "rcrs_raw.fasta"

CFG = CallerConfig(
    min_depth=100,
    min_alt_reads=10,
    min_heteroplasmy=0.03,
    min_strand_alt_reads=3,
    source="synthetic engineering-test configuration (not a validated clinical threshold)",
)

AFS = (0.01, 0.02, 0.05, 0.10, 0.20, 0.50, 1.00)
DEPTHS = (50, 100, 500, 1000, 2000, 5000)


def _site(depth: int, alt_reads: int, *, ref="A", alt="G", strands=None, pos=1000) -> PositionCounts:
    pc = PositionCounts(pos=pos, ref=ref)
    af, ar = strands if strands is not None else split_strands(alt_reads)
    pc.fwd[alt], pc.rev[alt] = af, ar
    rf, rr = split_strands(depth - af - ar)
    pc.fwd[ref], pc.rev[ref] = rf, rr
    return pc


class TestConfig:
    def test_no_defaults(self):
        with pytest.raises(TypeError):
            CallerConfig()  # type: ignore[call-arg]
        with pytest.raises(ConfigError, match="missing"):
            CallerConfig.from_mapping(
                {"min_depth": 100, "min_alt_reads": 10, "min_heteroplasmy": 0.03, "min_strand_alt_reads": 3}
            )

    @pytest.mark.parametrize(
        "kwargs, fragment",
        [
            ({"source": " "}, "source"),
            ({"min_depth": 0}, "min_depth"),
            ({"min_alt_reads": 2.5}, "min_alt_reads"),
            ({"min_heteroplasmy": 0.0}, "min_heteroplasmy"),
            ({"min_heteroplasmy": 1.5}, "min_heteroplasmy"),
            ({"min_strand_alt_reads": 6}, "both strands"),
        ],
    )
    def test_invalid_values_refused(self, kwargs, fragment):
        base = CFG.to_dict() | kwargs
        with pytest.raises(ConfigError, match=fragment):
            CallerConfig(**base)

    def test_from_mapping_round_trip(self):
        assert CallerConfig.from_mapping(CFG.to_dict()) == CFG


class TestWilson:
    @pytest.mark.parametrize(
        "k, n, lo_ref, hi_ref",
        # Newcombe RG (1998) Stat Med 17:857-872, Table I, method 3 (Wilson score without continuity correction)
        [(81, 263, 0.2553, 0.3662), (15, 148, 0.0624, 0.1605), (0, 20, 0.0, 0.1611), (1, 29, 0.0061, 0.1718)],
    )
    def test_published_values(self, k, n, lo_ref, hi_ref):
        lo, hi = wilson_interval(k, n)
        assert lo == pytest.approx(lo_ref, abs=1e-4) and hi == pytest.approx(hi_ref, abs=1e-4)

    def test_bounds_at_zero_and_all(self):
        lo, hi = wilson_interval(0, 50)
        assert lo == 0.0 and 0 < hi < 0.08
        lo, hi = wilson_interval(50, 50)
        assert hi == 1.0 and 0.92 < lo < 1.0

    def test_interval_contains_point_and_narrows_with_depth(self):
        widths = []
        for n in (100, 1000, 10000):
            lo, hi = wilson_interval(n // 10, n)
            assert lo < 0.1 < hi
            widths.append(hi - lo)
        assert widths == sorted(widths, reverse=True)

    @pytest.mark.parametrize("k, n", [(1, 0), (-1, 5), (6, 5)])
    def test_invalid(self, k, n):
        with pytest.raises(ValueError):
            wilson_interval(k, n)


class TestStrandAndThresholds:
    def test_strand_check(self):
        assert strand_check(3, 3, CFG)[0] is True
        ok, note = strand_check(20, 2, CFG)
        assert ok is False and "strand imbalance" in note

    def test_one_strand_call_is_uncertain_not_dropped(self):
        (call,) = call_position(_site(1000, 100, strands=(100, 0)), CFG)
        assert call.call_status == "uncertain" and not call.strand_ok

    def test_balanced_call_is_detected(self):
        (call,) = call_position(_site(1000, 100), CFG)
        assert call.call_status == "detected" and call.allele_fraction == pytest.approx(0.1)
        assert call.ci95[0] < 0.1 < call.ci95[1]
        assert call.hgvs_m == "m.1000A>G"

    def test_below_min_alt_reads_not_called(self):
        assert call_position(_site(200, 9), CFG) == []  # 4.5 % but only 9 reads
        assert len(call_position(_site(200, 10), CFG)) == 1

    def test_below_min_heteroplasmy_not_called(self):
        assert call_position(_site(1000, 29), CFG) == []  # 2.9 %
        assert len(call_position(_site(1000, 30), CFG)) == 1  # exactly 3 %: called (>=)

    def test_below_min_depth_not_analysed(self):
        assert call_position(_site(99, 99), CFG) == []
        assert detection_limit(99, CFG) is None

    def test_rcrs_placeholder_call_is_flagged_uncertain(self):
        pc = PositionCounts(pos=3107, ref="N")
        pc.fwd["C"], pc.rev["C"] = 500, 500
        (call,) = call_position(pc, CFG)
        assert call.flags == ["rcrs_n_placeholder:3107"] and call.call_status == "uncertain"

    def test_indel_calls(self):
        pc = _site(1000, 0, ref="T")
        pc.indels[("ins", "C")] = [100, 100]
        pc.indels[("del", "TA")] = [30, 30]
        calls = {(c.ref, c.alt): c for c in call_position(pc, CFG)}
        assert set(calls) == {("T", "TC"), ("TTA", "T")}
        assert calls[("T", "TC")].hgvs_m == "m.1000_1001insC"
        assert calls[("TTA", "T")].hgvs_m == "m.1001_1002del"
        assert calls[("T", "TC")].allele_fraction == pytest.approx(0.2)

    def test_heteroplasmy_state_comes_from_population_module(self):
        for alt_reads in (40, 300, 960, 1000):
            (call,) = call_position(_site(1000, alt_reads), CFG)
            expected = heteroplasmy_context(
                {"status": "found", "value": alt_reads / 1000, "alt_depth": alt_reads, "depth": 1000}
            )
            assert call.heteroplasmy == expected
        (homo,) = call_position(_site(1000, int(HOMOPLASMIC_MIN * 1000)), CFG)
        assert homo.heteroplasmy["state"] == "homoplasmic"


class TestDetectionLimit:
    @pytest.mark.parametrize("depth, expected", [(100, 0.10), (200, 0.05), (333, 10 / 333), (500, 0.03), (5000, 0.03)])
    def test_formula(self, depth, expected):
        assert detection_limit(depth, CFG) == pytest.approx(expected)

    def test_lod_grid_detects_exactly_when_rule_says(self):
        """Noise-free expected counts: called iff depth >= min_depth, alt >= min_alt_reads and AF >= min_heteroplasmy."""
        table = {}
        for af in AFS:
            for depth in DEPTHS:
                alt = round(af * depth)
                called = bool(call_position(_site(depth, alt), CFG))
                should = depth >= CFG.min_depth and alt >= CFG.min_alt_reads and alt / depth >= CFG.min_heteroplasmy
                assert called == should, (af, depth, alt)
                lod = detection_limit(depth, CFG)
                if lod is not None:
                    assert called == (alt / depth >= lod), (af, depth)
                table[(af, depth)] = called
        assert table[(0.01, 5000)] is False and table[(0.02, 5000)] is False
        assert table[(0.05, 500)] is True and table[(0.05, 100)] is False  # 5 reads < 10
        assert all(table[(af, d)] for af in (0.10, 0.20, 0.50, 1.00) for d in DEPTHS if d >= 100)
        assert not any(table[(af, 50)] for af in AFS)

    def test_sampled_sensitivity_table(self, capsys):
        """Binomial read sampling (seeded) around the deterministic rule; the table is printed for the engine docs."""
        reps = 200
        sens = sensitivity_table(AFS, DEPTHS, CFG, replicates=reps, seed=20261208)
        with capsys.disabled():
            print("\nsynthetic sensitivity (fraction of", reps, "replicates called), rows AF, columns depth", DEPTHS)
            for af in AFS:
                print(f"  {af:>5.0%} " + " ".join(f"{sens[(af, d)]:>6.3f}" for d in DEPTHS))
        # Never called below the analysable depth; always called well above every threshold.
        assert all(sens[(af, 50)] == 0.0 for af in AFS)
        assert all(sens[(af, d)] == 1.0 for af in (0.10, 0.20, 0.50, 1.00) for d in (500, 1000, 2000, 5000))
        assert sens[(0.05, 1000)] == 1.0 and sens[(0.05, 5000)] == 1.0
        assert sens[(0.01, 5000)] == 0.0 and sens[(0.02, 5000)] == 0.0
        # Sensitivity is monotone in AF at every depth.
        for d in DEPTHS:
            col = [sens[(af, d)] for af in AFS]
            assert col == sorted(col), d


class TestFalsePositives:
    def test_uniform_half_percent_error_at_1000x_makes_no_call(self, tmp_path):
        ref = reference_from_fasta(RCRS_FASTA)
        path = tmp_path / "noise.pileup"
        write_pileup(str(path), ref.sequence, depth=1000, error_rate=0.005, seed=7)
        with open(path, encoding="ascii") as fh:
            cs = call_all(iter_mpileup(fh, ref), CFG)
        # the 3107 'N' placeholder carries deletions only, so nothing is called there either
        assert cs.calls == []
        assert cs.fraction_at_min_depth == 1.0

    def test_higher_error_per_allele_still_below_threshold(self):
        """1.5 % total error (0.5 % per wrong allele) at 1000x and 5000x over 2,000 sampled sites per depth."""
        rng = random.Random(11)
        for depth in (1000, 5000):
            for _ in range(2000):
                pc = PositionCounts(pos=2000, ref="A")
                n_err = rng.binomialvariate(depth, 0.015)
                for _e in range(n_err):
                    b = rng.choice("CGT")
                    (pc.fwd if rng.randrange(2) else pc.rev)[b] += 1
                pc.fwd["A"], pc.rev["A"] = split_strands(depth - n_err)
                assert call_position(pc, CFG) == []

    def test_expected_false_call_probability_is_negligible(self):
        # P(Binomial(1000, 0.005/3) >= 30) per allele, union over 16,569 x 3 alleles: far below 1e-9.
        n, p, k = 1000, 0.005 / 3, 30
        tail = sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(k, n + 1))
        assert tail * 16569 * 3 < 1e-9
