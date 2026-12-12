"""Repeat-expansion engine: false-positive / false-negative evaluation on a labelled SYNTHETIC set, and performance.

The labelled set (fixtures/engine_repeat_expansion/labelled_synthetic_set.json) is invented: true genotypes and caller
outputs are both synthetic, and the truth labels use the same UNVERIFIED catalogue thresholds. It checks that the rules
behave as designed (never a false positive, never a non-benign truth reported benign); it is NOT an analytical validation.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from collections import Counter
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List, Tuple

from engines.repeat_expansion import RepeatEngineConfig, analyse_bytes, interpret_locus, load_catalogue
from engines.repeat_expansion.parsers import AlleleCall
from shared.genomic_result import validate_document

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "engine_repeat_expansion"
CAT = load_catalogue()


def _builder() -> ModuleType:
    spec = importlib.util.spec_from_file_location("repeat_synthetic_vcf", FIXTURES / "synthetic_vcf.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


B = _builder()


def _evaluate() -> Tuple[Counter[Tuple[str, str]], List[Dict[str, Any]]]:
    data = json.loads((FIXTURES / "labelled_synthetic_set.json").read_text())
    confusion: Counter[Tuple[str, str]] = Counter()
    rows = []
    for case in data["cases"]:
        alleles = [AlleleCall(c[0], c[1], c[2], c[3]) for c in case["call"]]
        r = interpret_locus(CAT.locus(case["locus"]), alleles, data["read_length_bp"])
        confusion[(case["truth_category"], r["category"])] += 1
        rows.append({"id": case["id"], "truth": case["truth_category"], "predicted": r["category"]})
    return confusion, rows


def test_labelled_synthetic_set_has_no_false_positive_and_no_unsafe_false_negative() -> None:
    confusion, rows = _evaluate()
    total = sum(confusion.values())
    false_pos = sum(n for (t, p), n in confusion.items() if p == "positive" and t != "positive")
    unsafe_fn = sum(n for (t, p), n in confusion.items() if p == "benign" and t != "benign")
    downgraded = [r["id"] for r in rows if r["truth"] == "positive" and r["predicted"] == "uncertain"]
    conservative = [r["id"] for r in rows if r["truth"] == "benign" and r["predicted"] == "uncertain"]
    print(f"\nlabelled synthetic set: n={total} confusion={dict(confusion)}")
    print(f"false positives={false_pos} unsafe false negatives={unsafe_fn}")
    print(f"positives downgraded to uncertain={downgraded} benign read as uncertain={conservative}")
    assert total == 32
    assert false_pos == 0
    assert unsafe_fn == 0
    # By design: a CI spanning the full-penetrance boundary, and a full mutation whose short-read lower bound is still in
    # the premutation range, are reported as uncertain (needing confirmation), not positive.
    assert downgraded == ["htt-07", "fmr1-05"]
    # By design: a CI spanning the normal/premutation boundary is read as the more uncertain category.
    assert conservative == ["dmpk-04"]
    assert confusion[("positive", "positive")] == 9
    assert confusion[("benign", "benign")] == 9
    assert confusion[("uncertain", "uncertain")] == 11


def test_performance_50k_record_vcf() -> None:
    recs = [B.record(k, v) for k, v in B.NORMAL.items()]
    for i in range(50_000 - len(recs)):
        recs.append(B.record(f"OFFCAT{i}", [B.S(9), B.S(11)], contig=f"synthetic_contig_{10 + i % 20}", pos=1000 + i))
    data = B.vcf(recs).encode()
    cfg = RepeatEngineConfig(
        sample_id="SYNTH-PERF",
        run_id="SYNTH-PERF-RUN",
        assembly="GRCh38",
        reference={"name": "synthetic-reference", "version": "test-1"},
        read_length_bp=150,
        read_length_source="test configuration",
        min_locus_coverage=20.0,
        min_locus_coverage_source="test configuration",
        completion_attested_by="test harness (synthetic)",
    )
    t0 = time.perf_counter()
    doc = analyse_bytes(data, "perf.vcf", cfg)
    elapsed = time.perf_counter() - t0
    print(f"\n50,000-record synthetic VCF ({len(data) / 1e6:.1f} MB): {elapsed:.2f} s")
    assert validate_document(doc) == []
    assert doc["section_state"] == "negative"
    assert len(doc["findings"]) == 6
    assert len(doc["unanalysed_scope"]) == 50_000 - 6
    assert elapsed < 60.0, f"50k-record VCF took {elapsed:.1f} s"
