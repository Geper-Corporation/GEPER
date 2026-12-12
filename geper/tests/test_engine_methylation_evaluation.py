"""False-positive / false-negative evaluation of the region-range rule on a SYNTHETIC labelled set.

SYNTHETIC: every region, read and range here is simulated. This measures only how binomial read-sampling noise at a given
depth moves a region's coverage-weighted fraction across a fixed range. It is NOT an analytical validation: real data adds
PCR/mapping bias, CpG-density effects, tissue and age effects, mosaicism and range uncertainty from a finite control set.

Simulation (seeded, deterministic)
  * 10 CpGs per region; each CpG's true level = region truth + uniform(-0.05, 0.05) (between-CpG heterogeneity).
  * Every CpG gets exactly ``depth`` reads; methylated reads ~ Binomial(depth, true level).
  * Range [0.40, 0.60] (stands in for a laboratory range); min_cpg_depth 1, min_cpgs_per_region 5.
  * Classes: normal (truth 0.50); gross abnormal (0.05 / 0.95, complete loss or gain); mosaic abnormal (0.30 / 0.70).
  * Sensitivity = abnormal regions reported outside range / abnormal regions.
    Specificity = normal regions reported within range / normal regions.
The whole engine runs on the simulated files (parse -> aggregate -> compare -> document).
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Dict, List, Tuple

from engines.methylation import run_methylation_analysis
from shared.genomic_result import validate_document

N_PER_CLASS = 200
DEPTHS: Tuple[int, ...] = (5, 10, 20, 30)
CLASSES: Tuple[Tuple[str, float], ...] = (
    ("normal", 0.50),
    ("gross_hypo", 0.05),
    ("gross_hyper", 0.95),
    ("mosaic_hypo", 0.30),
    ("mosaic_hyper", 0.70),
)
QC = {
    "config_id": "SYNTHETIC-EVAL",
    "threshold_source": "SYNTHETIC evaluation configuration",
    "min_cpg_depth": 1,
    "min_cpgs_per_region": 5,
    "min_conversion_rate": 0.99,
    "min_mean_cpg_depth": 1,
    "min_target_cpg_fraction_covered": 0.5,
}


def _simulate(tmp: Path, depth: int, seed: int) -> Dict[str, str]:
    rng = random.Random(seed)
    bed = ["#assembly=GRCh38", "# SYNTHETIC evaluation regions"]
    ranges = [
        "#assembly=GRCh38",
        "region_id\tlower\tupper\tsource\tn_controls\tvalidated\thypo_classification\thypo_category\t"
        "hyper_classification\thyper_category",
    ]
    cov: List[str] = []
    truth: Dict[str, str] = {}
    start = 1_000_000
    for cls, level in CLASSES:
        for i in range(N_PER_CLASS):
            rid = f"{cls}_{i:03d}"
            truth[rid] = cls
            bed.append(f"chr1\t{start}\t{start + 200}\t{rid}\t10")
            ranges.append(f"{rid}\t0.40\t0.60\tSYNTHETIC\t50\tno\t.\t.\t.\t.")
            for k in range(10):
                p = min(1.0, max(0.0, level + rng.uniform(-0.05, 0.05)))
                m = rng.binomialvariate(depth, p)
                pos1 = start + 10 * (k + 1) + 1
                cov.append(f"chr1\t{pos1}\t{pos1}\t{100 * m / depth:.6f}\t{m}\t{depth - m}")
            start += 1000
    files = {"bed": "\n".join(bed), "ranges": "\n".join(ranges), "cov": "\n".join(cov), "qc": json.dumps(QC)}
    paths: Dict[str, str] = {}
    for key, text in files.items():
        out = tmp / f"eval_{depth}.{key}"
        out.write_text(text + "\n", encoding="utf-8")
        paths[key] = str(out)
    paths["truth"] = json.dumps(truth)
    return paths


def evaluate(tmp: Path, seed: int = 20261208) -> Dict[int, Dict[str, float]]:
    """{depth: {class: fraction of regions reported OUTSIDE the range}}."""
    out: Dict[int, Dict[str, float]] = {}
    for depth in DEPTHS:
        p = _simulate(tmp, depth, seed + depth)
        doc = run_methylation_analysis(
            sample_id="SYNTHETIC-EVAL",
            run_id=f"SYNTHETIC-EVAL-{depth}",
            assembly="GRCh38",
            reference={"name": "synthetic", "version": "0"},
            calls_path=p["cov"],
            calls_format="bismark_cov",
            assay="bisulfite_seq",
            regions_path=p["bed"],
            ranges_path=p["ranges"],
            qc_config_path=p["qc"],
            conversion_rate=0.999,
            conversion_rate_source="SYNTHETIC",
        )
        assert validate_document(doc) == []
        assert doc["unanalysed_scope"] == []
        truth: Dict[str, str] = json.loads(p["truth"])
        outside = {f["locus"]["region_id"] for f in doc["findings"] if f["call_status"] == "detected"}
        out[depth] = {
            cls: sum(1 for rid, c in truth.items() if c == cls and rid in outside) / N_PER_CLASS for cls, _ in CLASSES
        }
    return out


def table(result: Dict[int, Dict[str, float]]) -> str:
    lines = [
        "| Depth/CpG | Specificity (normal 0.50) | Sens. gross (0.05/0.95) | Sens. mosaic (0.30/0.70) |",
        "|---|---|---|---|",
    ]
    for d, r in result.items():
        spec = 1 - r["normal"]
        gross = (r["gross_hypo"] + r["gross_hyper"]) / 2
        mosaic = (r["mosaic_hypo"] + r["mosaic_hyper"]) / 2
        lines.append(f"| {d} | {spec:.3f} | {gross:.3f} | {mosaic:.3f} |")
    return "\n".join(lines)


def test_sensitivity_specificity_on_synthetic_binomial_set(tmp_path: Path) -> None:
    r = evaluate(tmp_path)
    print("\nSYNTHETIC evaluation (n=%d regions per class per depth)\n%s" % (N_PER_CLASS, table(r)))
    for d in DEPTHS:
        # complete loss/gain of methylation is never missed at any simulated depth
        assert r[d]["gross_hypo"] == 1.0 and r[d]["gross_hyper"] == 1.0
    # specificity rises with depth and is high at 20x and above
    assert 1 - r[30]["normal"] >= 0.99 and 1 - r[20]["normal"] >= 0.97
    assert r[5]["normal"] >= r[30]["normal"]
    # mosaic (0.30/0.70) detection is depth dependent
    assert (r[30]["mosaic_hypo"] + r[30]["mosaic_hyper"]) / 2 >= 0.95


def test_evaluation_is_deterministic(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    assert evaluate(a) == evaluate(b)
