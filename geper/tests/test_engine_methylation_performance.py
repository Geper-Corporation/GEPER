"""Performance benchmark: a SYNTHETIC 2,000,000-CpG Bismark coverage file (gzip) through the whole engine.

A whole-genome bisulfite run reports about 28 million CpGs; that is too large for CI, so 2 million is used and the time is
recorded. Parsing is streamed and only CpGs inside target regions are kept, so memory does not grow with the file.
The time bound is deliberately generous (a CI-noise guard, not a performance claim); measured values are in
docs/engines/METHYLATION_ENGINE.md.
"""

from __future__ import annotations

import gzip
import json
import time
from pathlib import Path

from engines.methylation import run_methylation_analysis
from shared.genomic_result import validate_document

N_CPGS = 2_000_000
N_REGIONS = 2_000
TIME_BOUND_S = 240.0


def test_two_million_cpgs(tmp_path: Path) -> None:
    calls = tmp_path / "synthetic_2M.cov.gz"
    per_chrom = N_CPGS // 10
    with gzip.open(calls, "wt", compresslevel=1) as fh:
        for c in range(1, 11):
            chunk = []
            for i in range(per_chrom):
                pos = 1_000_000 + 25 * i
                m = (i * 7) % 21
                chunk.append(f"chr{c}\t{pos}\t{pos}\t{100 * m / 20:.4g}\t{m}\t{20 - m}\n")
            fh.write("".join(chunk))
    bed = tmp_path / "regions.bed"
    lines = ["#assembly=GRCh38", "# SYNTHETIC benchmark regions"]
    for r in range(N_REGIONS):
        c = 1 + r % 10
        start = 1_000_000 + 2_000 * (r // 10)
        lines.append(f"chr{c}\t{start}\t{start + 500}\tBENCH_{r:05d}\t20")
    bed.write_text("\n".join(lines) + "\n", encoding="utf-8")
    qc = tmp_path / "qc.json"
    qc.write_text(
        json.dumps(
            {
                "threshold_source": "SYNTHETIC benchmark",
                "min_cpg_depth": 10,
                "min_cpgs_per_region": 5,
                "min_conversion_rate": 0.99,
                "min_mean_cpg_depth": 10,
                "min_target_cpg_fraction_covered": 0.5,
            }
        ),
        encoding="utf-8",
    )
    t0 = time.perf_counter()
    doc = run_methylation_analysis(
        sample_id="SYNTHETIC-BENCH",
        run_id="SYNTHETIC-BENCH",
        assembly="GRCh38",
        reference={"name": "synthetic", "version": "0"},
        calls_path=str(calls),
        calls_format="bismark_cov",
        assay="bisulfite_seq",
        regions_path=str(bed),
        qc_config_path=str(qc),
        conversion_rate=0.999,
        conversion_rate_source="SYNTHETIC",
    )
    elapsed = time.perf_counter() - t0
    print(f"\nSYNTHETIC benchmark: {N_CPGS} CpGs, {N_REGIONS} regions: {elapsed:.1f} s ({N_CPGS / elapsed:,.0f} CpG/s)")
    assert validate_document(doc) == []
    assert doc["inputs"][0]["parse"]["records_valid"] == N_CPGS
    assert len(doc["analysed_scope"]) == N_REGIONS and doc["qc"]["verdict"] == "pass"
    assert elapsed < TIME_BOUND_S
