"""RNA engine: false-positive / false-negative evaluation on a SYNTHETIC labelled set with noise, and a performance benchmark.

SYNTHETIC ONLY. These numbers measure whether the code finds what a simulator planted under the simulator's own noise
model. They are not analytical validation: real RNA-seq has biases (3' bias, NMD, mapping artefacts, batch effects) that this
simulator does not reproduce. Each test prints its confusion counts (pytest -s shows them); docs/engines/RNA_ENGINE.md
records the values from the run that accompanied this commit.
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Set, Tuple

import numpy as np

from engines.rna import RnaConfig, analyse_expression, analyse_junctions, parse_gtf, parse_sj_out_tab
from engines.rna.common import ParseIssues
from engines.rna.expression import CountsMatrix

CFG = RnaConfig.engineering_defaults()
MIN_READS = int(CFG.junction_min_unique_reads.value)
MIN_USAGE = CFG.junction_min_usage.value


@dataclass
class SimGene:
    gid: str
    chrom: str
    strand: str
    exons: List[Tuple[int, int]]


def _simulate_annotation(rng: random.Random, n_genes: int, contigs: int = 5) -> List[SimGene]:
    genes = []
    pos = {f"chr{c}": 10_000 for c in range(1, contigs + 1)}
    for i in range(n_genes):
        chrom = f"chr{1 + i % contigs}"
        strand = "+" if rng.random() < 0.5 else "-"
        n_ex = rng.randint(4, 9)
        p = pos[chrom]
        exons = []
        for _ in range(n_ex):
            exons.append((p, p + 99))
            p += 100 + rng.randint(1000, 3000)
        pos[chrom] = p + 20_000
        genes.append(SimGene(f"SG{i:05d}", chrom, strand, exons))
    return genes


def _write_gtf(path: Path, genes: List[SimGene]) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("##description: SYNTHETIC simulated annotation (GRCh38)\n")
        for g in genes:
            for s, e in g.exons:
                fh.write(
                    f'{g.chrom}\tSIM\texon\t{s}\t{e}\t.\t{g.strand}\t.\tgene_id "{g.gid}"; transcript_id "{g.gid}.1";\n'
                )


def _introns(g: SimGene) -> List[Tuple[int, int]]:
    return [(g.exons[i][1] + 1, g.exons[i + 1][0] - 1) for i in range(len(g.exons) - 1)]


def test_junction_detection_fp_fn_on_synthetic_labelled_set(tmp_path: Path) -> None:
    rng = random.Random(20261208)
    genes = _simulate_annotation(rng, 400)
    _write_gtf(tmp_path / "sim.gtf", genes)
    rows: Dict[Tuple[str, int, int, int], int] = {}
    truth: Set[Tuple[str, int, int]] = set()
    by_design_undetectable: Set[Tuple[str, int, int]] = set()

    def add(chrom: str, s: int, e: int, strand: str, reads: int) -> None:
        key = (chrom, s, e, 1 if strand == "+" else 2)
        rows[key] = rows.get(key, 0) + reads

    for g in genes:
        if rng.random() < 0.15:
            continue  # not expressed: no reads at all
        level = math.exp(rng.gauss(math.log(60), 0.8))
        introns = _introns(g)
        base = [max(0, int(round(level * rng.uniform(0.6, 1.4)))) for _ in introns]
        for (s, e), r in zip(introns, base):
            add(g.chrom, s, e, g.strand, r)
        kind = rng.random()
        if kind < 0.12 and len(g.exons) >= 3:  # planted exon skip
            k = rng.randint(1, len(g.exons) - 2)
            s, e = g.exons[k - 1][1] + 1, g.exons[k + 1][0] - 1
            u = rng.uniform(0.05, 0.5)
            r = int(round(base[k - 1] * u / (1 - u)))
            add(g.chrom, s, e, g.strand, r)
            detectable = r >= MIN_READS and u >= MIN_USAGE
            (truth if detectable else by_design_undetectable).add((g.chrom.removeprefix("chr"), s, e))
        elif kind < 0.22:  # planted cryptic site: shift one end 30-80 bp into the intron
            k = rng.randrange(len(introns))
            s, e = introns[k]
            shift = rng.randint(30, 80)
            s2, e2 = (s + shift, e) if rng.random() < 0.5 else (s, e - shift)
            u = rng.uniform(0.05, 0.5)
            r = int(round(base[k] * u / (1 - u)))
            add(g.chrom, s2, e2, g.strand, r)
            detectable = r >= MIN_READS and u >= MIN_USAGE
            (truth if detectable else by_design_undetectable).add((g.chrom.removeprefix("chr"), s2, e2))
        # noise 1: low-count unannotated junctions (sequencing/alignment noise), below the read threshold
        for _ in range(rng.randint(0, 3)):
            s = rng.randint(g.exons[0][0] + 5, g.exons[-1][1] - 200)
            add(g.chrom, s, s + rng.randint(80, 900), g.strand, rng.randint(1, MIN_READS - 1))
        # noise 3: alignment-artefact junctions ABOVE the read threshold at sites nothing else uses. The engine has no
        # artefact model or cohort comparison, so these are expected false positives; they are counted, not hidden.
        if rng.random() < 0.05:
            s = rng.randint(g.exons[0][0] + 5, g.exons[-1][1] - 200)
            add(g.chrom, s, s + rng.randint(80, 900), g.strand, rng.randint(MIN_READS, 2 * MIN_READS))
        # noise 2: low-usage physiological skipping (usage 1-5 %), below the usage threshold
        if len(g.exons) >= 3 and rng.random() < 0.3:
            k = rng.randint(1, len(g.exons) - 2)
            s, e = g.exons[k - 1][1] + 1, g.exons[k + 1][0] - 1
            r = int(base[k - 1] * rng.uniform(0.01, 0.05))
            if (g.chrom.removeprefix("chr"), s, e) not in truth:
                add(g.chrom, s, e, g.strand, r)
    sj_path = tmp_path / "SJ.out.tab"
    with open(sj_path, "w", encoding="utf-8") as fh:
        for (chrom, s, e, st), r in sorted(rows.items()):
            fh.write(f"{chrom}\t{s}\t{e}\t{st}\t1\t0\t{r}\t0\t40\n")

    ja = analyse_junctions(parse_sj_out_tab(sj_path), parse_gtf(tmp_path / "sim.gtf"), CFG, tissue="simulated")
    called = {(f["finding_id"].split(":")[2], *map(int, f["finding_id"].split(":")[3].split("-"))) for f in ja.findings}
    tp = len(called & truth)
    fp = len(called - truth - by_design_undetectable)
    fn = len(truth - called)
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    print(
        f"\n[synthetic junction eval] planted detectable={len(truth)} below-threshold-by-design="
        f"{len(by_design_undetectable)} called={len(called)} TP={tp} FP={fp} FN={fn} "
        f"precision={precision:.3f} recall={recall:.3f}"
    )
    assert len(truth) >= 40
    # Bounds state what this simulator measured (see the module docstring), not a clinical sensitivity or specificity.
    # Misses would come from planted events whose realised usage falls under MIN_USAGE; false positives come from noise
    # class 3 (artefact junctions above the read threshold), which this engine cannot tell from real events.
    assert precision >= 0.75
    assert recall >= 0.85


def test_expression_outlier_fp_fn_on_synthetic_labelled_set() -> None:
    rng = np.random.default_rng(20261208)
    n_genes, n_cohort = 2000, 79
    mu = np.exp(rng.normal(math.log(300), 1.2, size=n_genes))
    disp = rng.uniform(0.1, 0.3, size=n_genes)  # per-gene biological variability (log scale)
    sf = rng.uniform(0.6, 1.6, size=n_cohort + 1)
    lam = mu[:, None] * sf[None, :] * np.exp(rng.normal(0, 1, size=(n_genes, n_cohort + 1)) * disp[:, None])
    counts = rng.poisson(lam).astype(np.float64)
    planted = rng.choice(n_genes, size=20, replace=False)
    for i, g in enumerate(planted):
        counts[g, 0] = rng.poisson(lam[g, 0] * (0.08 if i < 10 else 10.0))
    genes = [f"E{i:05d}" for i in range(n_genes)]
    m = CountsMatrix(genes, ["P"] + [f"R{i}" for i in range(n_cohort)], 0, counts, ParseIssues(), n_genes)
    res = analyse_expression(m, CFG, tissue="simulated")
    called = {f["raw_record"]["gene"] for f in res.findings}
    truth = {genes[g] for g in planted}
    assessed_truth = truth & set(res.assessed_genes)
    tp, fp, fn = len(called & truth), len(called - truth), len(assessed_truth - called)
    print(
        f"\n[synthetic expression eval] genes={n_genes} cohort={n_cohort} planted={len(truth)} "
        f"planted_assessed={len(assessed_truth)} called={len(called)} TP={tp} FP={fp} FN={fn}"
    )
    assert fp <= 2
    assert tp >= 0.9 * len(assessed_truth)


def test_performance_benchmark_300k_junctions_and_20k_by_100_matrix(tmp_path: Path) -> None:
    rng = random.Random(7)
    genes = _simulate_annotation(rng, 20_000, contigs=22)
    _write_gtf(tmp_path / "big.gtf", genes)
    lines = []
    for g in genes:
        for s, e in _introns(g):
            lines.append((g.chrom, s, e, 1 if g.strand == "+" else 2, rng.randint(0, 200)))
    while len(lines) < 300_000:
        g = genes[rng.randrange(len(genes))]
        s = rng.randint(g.exons[0][0], g.exons[-1][1] - 100)
        lines.append((g.chrom, s, s + rng.randint(60, 5000), 1 if g.strand == "+" else 2, rng.randint(1, 20)))
    seen = set()
    with open(tmp_path / "SJ.out.tab", "w", encoding="utf-8") as fh:
        for chrom, s, e, st, r in lines[:300_000]:
            if (chrom, s, e, st) in seen:
                continue
            seen.add((chrom, s, e, st))
            fh.write(f"{chrom}\t{s}\t{e}\t{st}\t1\t0\t{r}\t0\t40\n")

    t0 = time.perf_counter()
    ann = parse_gtf(tmp_path / "big.gtf")
    sj = parse_sj_out_tab(tmp_path / "SJ.out.tab")
    ja = analyse_junctions(sj, ann, CFG, tissue="simulated")
    t_junctions = time.perf_counter() - t0

    nrng = np.random.default_rng(3)
    counts = nrng.poisson(nrng.uniform(1, 2000, size=(20_000, 1))[:, [0] * 101]).astype(np.float64)
    m = CountsMatrix([f"G{i}" for i in range(20_000)], [f"S{i}" for i in range(101)], 0, counts, ParseIssues(), 20_000)
    t1 = time.perf_counter()
    res = analyse_expression(m, CFG, tissue="simulated")
    t_expr = time.perf_counter() - t1
    print(
        f"\n[benchmark] junction rows={len(sj.junctions)} genes={len(ann.genes)} annotation+parse+analyse="
        f"{t_junctions:.2f}s; expression 20000 genes x 101 samples={t_expr:.2f}s"
    )
    assert len(sj.junctions) >= 290_000 and len(ja.calls) == len(sj.junctions)
    assert res.refused_reason is None and res.cohort_size == 100
    # generous ceilings: a regression guard for accidental quadratic behaviour, not a performance claim
    assert t_junctions < 120
    assert t_expr < 60
