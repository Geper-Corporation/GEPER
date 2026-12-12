"""False-positive / false-negative evaluation of the Riggs 2020 classifier on a small, labelled, SYNTHETIC truth set.

THIS IS NOT A VALIDATION. The truth labels are what the designed scenario should receive under Riggs et al. 2020 given
complete information; the reference data are the synthetic fixtures. The point is to measure, reproducibly, how the
engine behaves when information is missing (it under-calls: false negatives, never false positives) — not to estimate
clinical accuracy. An analytical validation needs an independent truth set (e.g. ClinGen-curated CNVs from Riggs et al.
2020's supplementary examples; GIAB HG002 SV benchmarks for breakpoints).

Scenarios (6 jittered instances each, seed 20261208):
  truth positive : complete HI gene loss; complete HI region loss; 5' coding HI loss (exon structure supplied);
                   5' coding HI loss on a gene WITHOUT exon structure (expected FN); loss of >=35 genes; complete TS gain
  truth benign   : loss within a listed benign loss; gain within a listed benign gain with identical gene content;
                   loss within a benign region that is NOT in the supplied list (expected FN)
  truth VUS      : intergenic loss; loss of 25-30 genes
"""

from __future__ import annotations

import random
from typing import Any, Callable, Dict, List, Tuple

from engines.cnv_sv import riggs2020 as rg
from tests.test_engine_cnv_sv_support import full_bundle

Case = Tuple[str, str, str, int, int, str]  # scenario, direction, chrom, start, end, truth category


def _scenarios() -> Dict[str, Tuple[str, str, str, Callable[[random.Random, int], Tuple[int, int]]]]:
    return {
        "complete_hi_gene": ("positive", rg.LOSS, "1", lambda r, k: (999_000 - r.randint(0, 50_000), 1_100_001 + r.randint(0, 50_000))),
        "complete_hi_region": ("positive", rg.LOSS, "1", lambda r, k: (3_990_000 - r.randint(0, 40_000), 4_200_001 + r.randint(0, 50_000))),
        "hi_5prime_coding_structure": ("positive", rg.LOSS, "1", lambda r, k: (950_000 + r.randint(0, 40_000), 1_000_100 + r.randint(0, 40_000))),
        "hi_5prime_no_structure": ("positive", rg.LOSS, "1", lambda r, k: (2_450_000 + r.randint(0, 40_000), 2_500_500 + r.randint(0, 40_000))),
        "loss_35_plus_genes": ("positive", rg.LOSS, "2", lambda r, k: (9_990_000, 10_695_000 + k * 20_000)),
        "complete_ts_gain": ("positive", rg.GAIN, "1", lambda r, k: (2_990_000 - r.randint(0, 20_000), 3_040_001 + r.randint(0, 50_000))),
        "within_listed_benign_loss": ("benign", rg.LOSS, "1", lambda r, k: (8_000_000 + r.randint(1_000, 50_000), 8_200_000 - r.randint(1_000, 50_000))),
        "benign_gain_identical_genes": ("benign", rg.GAIN, "1", lambda r, k: (9_000_000 + r.randint(1_000, 40_000), 9_210_001 + r.randint(1_000, 80_000))),
        "within_unlisted_benign_loss": ("benign", rg.LOSS, "1", lambda r, k: (12_000_000 + r.randint(0, 50_000), 12_150_000 + r.randint(0, 50_000))),
        "intergenic_loss": ("uncertain", rg.LOSS, "1", lambda r, k: (6_000_000 + r.randint(0, 400_000), 6_450_000 + r.randint(0, 400_000))),
        "loss_25_to_30_genes": ("uncertain", rg.LOSS, "2", lambda r, k: (9_990_000, 10_495_000 + k * 20_000)),
    }  # fmt: skip


def truth_set() -> List[Case]:
    rnd = random.Random(20261208)
    out: List[Case] = []
    for name, (truth, direction, chrom, make) in _scenarios().items():
        for k in range(6):
            s, e = make(rnd, k)
            out.append((name, direction, chrom, s, e, truth))
    return out


def evaluate() -> Dict[str, Any]:
    ref = full_bundle()
    rows = [(case, rg.score_cnv(case[1], case[2], case[3], case[4], ref).category) for case in truth_set()]
    out: Dict[str, Any] = {}
    for cls in ("positive", "benign"):
        tp = sum(1 for c, pred in rows if c[5] == cls and pred == cls)
        fn = sum(1 for c, pred in rows if c[5] == cls and pred != cls)
        fp = sum(1 for c, pred in rows if c[5] != cls and pred == cls)
        out[cls] = {
            "tp": tp,
            "fn": fn,
            "fp": fp,
            "sensitivity": round(tp / (tp + fn), 3),
            "precision": round(tp / (tp + fp), 3) if tp + fp else float("nan"),
        }
    out["by_scenario"] = {}
    for name in _scenarios():
        preds = [pred for c, pred in rows if c[0] == name]
        out["by_scenario"][name] = {p: preds.count(p) for p in sorted(set(preds))}
    return out


def test_truth_set_size_and_labels() -> None:
    cases = truth_set()
    assert len(cases) == 66
    assert {c[5] for c in cases} == {"positive", "benign", "uncertain"}


def test_synthetic_sensitivity_and_precision() -> None:
    result = evaluate()
    print("\nSYNTHETIC truth-set evaluation (not a validation):", result)
    # positive (P/LP): 36 truth positives; the 6 on a gene without exon structure are under-called (VUS)
    assert result["positive"] == {"tp": 30, "fn": 6, "fp": 0, "sensitivity": 0.833, "precision": 1.0}
    # benign (LB/B): 18 truth benign; the 6 in a benign region missing from the supplied list are under-called (VUS)
    assert result["benign"] == {"tp": 12, "fn": 6, "fp": 0, "sensitivity": 0.667, "precision": 1.0}
    assert result["by_scenario"]["hi_5prime_no_structure"] == {"uncertain": 6}
    assert result["by_scenario"]["within_unlisted_benign_loss"] == {"uncertain": 6}


def test_missing_data_only_ever_causes_false_negatives_never_false_positives() -> None:
    """Withholding each dataset in turn never creates a positive or benign call the full data does not make."""
    full = full_bundle()
    for withheld in ("genes", "dosage", "benign_regions", "exon_structures", "hi_predictor_counts"):
        partial = full_bundle(**{withheld: None})
        for _, direction, chrom, s, e, _truth in truth_set():
            with_all = rg.score_cnv(direction, chrom, s, e, full).category
            without = rg.score_cnv(direction, chrom, s, e, partial).category
            if without in ("positive", "benign"):
                assert without == with_all, (withheld, s, e)
