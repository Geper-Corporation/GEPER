"""Performance benchmark: 10,000 synthetic CNVs scored against 20,000 synthetic genes (+ dosage, benign regions).
Each chromosome carries one 2.3 Mb gene, as real chromosomes do, so the index's longest-item window is realistic.

The bound asserted is deliberately generous (CI machines vary); the measured time is printed and recorded in
docs/engines/CNV_SV_ENGINE.md.
"""

from __future__ import annotations

import random
import time

from engines.cnv_sv import reference_data as rd
from engines.cnv_sv import riggs2020 as rg

GENOME_CHROMS = [str(c) for c in range(1, 23)]


def _synthetic_reference(n_genes: int = 20_000, seed: int = 7) -> rd.ReferenceBundle:
    rnd = random.Random(seed)
    genes, dosage, benign = [], [], []
    per_chrom = n_genes // len(GENOME_CHROMS)
    for chrom in GENOME_CHROMS:
        for i in range(per_chrom):
            s = 1_000_000 + i * 6_000 + rnd.randint(0, 2_000)
            e = s + (2_300_000 if i == 1 else rnd.choice((1_000, 5_000, 20_000, 150_000)))  # one 2.3 Mb gene/chrom
            sym = f"PERF{chrom}_{i}"
            genes.append(rd.GeneInterval(sym, chrom, s, e, "protein_coding" if i % 5 else "lncRNA", "+"))
            if i % 40 == 0:
                dosage.append(
                    rd.DosageRecord("gene", sym, chrom, s, e, rnd.choice((0, 1, 2, 3, 30, 40)), rnd.choice((0, 3)))
                )
            if i % 97 == 0:
                benign.append(
                    rd.BenignRegion(f"B{chrom}_{i}", chrom, s, s + 300_000, rnd.choice(("loss", "gain")), "perf")
                )
    return rd.ReferenceBundle("GRCh38", genes=genes, dosage=dosage, benign_regions=benign, hi_predictor_counts={})


def test_10k_cnvs_against_20k_genes() -> None:
    t0 = time.perf_counter()
    ref = _synthetic_reference()
    build = time.perf_counter() - t0
    rnd = random.Random(11)
    cnvs = []
    for _ in range(10_000):
        chrom = rnd.choice(GENOME_CHROMS)
        s = rnd.randint(1_000_000, 6_000_000)
        cnvs.append((rnd.choice((rg.LOSS, rg.GAIN)), chrom, s, s + rnd.choice((10_000, 100_000, 1_000_000, 3_000_000))))
    t1 = time.perf_counter()
    classes = [rg.score_cnv(d, c, s, e, ref).classification for d, c, s, e in cnvs]
    score = time.perf_counter() - t1
    print(f"\nindex build: {build:.2f}s for {len(ref.genes or [])} genes; scoring: {score:.2f}s for {len(cnvs)} CNVs")
    assert len(classes) == 10_000
    assert len(set(classes)) >= 3  # the synthetic data exercises several classes
    assert score < 300  # generous: CI hardware varies
