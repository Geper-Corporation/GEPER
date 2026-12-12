"""Regenerate the SYNTHETIC methylation engine fixtures in this directory (no patient data, no clinical coordinates).

    python geper/tests/fixtures/engine_methylation/generate_synthetic_fixtures.py

Golden ``expected_*.json`` documents are regenerated separately (see test_engine_methylation_golden.py).
"""

from __future__ import annotations

import gzip
import json
import os

OUT = os.path.dirname(os.path.abspath(__file__))
CHROM = "chr22"
HDR = "# SYNTHETIC TEST DATA - not derived from any patient; coordinates are arbitrary, NOT clinical regions\n"
# region_id, start0, (methylated, unmethylated) reads per CpG after strand merging
REGIONS = [
    ("SYNTH_NORMAL", 1000000, (10, 10)),
    ("SYNTH_HYPO", 2000000, (2, 18)),
    ("SYNTH_HYPER", 3000000, (18, 2)),
    ("SYNTH_LOWCOV", 4000000, (1, 2)),
    ("SYNTH_NORANGE", 5000000, (12, 8)),
]
RANGE_COLS = (
    "region_id\tlower\tupper\tsource\tn_controls\tvalidated\thypo_classification\thypo_category\t"
    "hyper_classification\thyper_category\n"
)


def cpgs(start0: int) -> list[int]:
    """0-based forward-strand C positions of the 10 synthetic CpGs in a region."""
    return [start0 + 10 * (i + 1) for i in range(10)]


def write(name: str, text: str) -> None:
    with open(os.path.join(OUT, name), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


def main() -> None:
    for asm in ("GRCh38", "GRCh37"):
        body = "".join(f"{CHROM}\t{s}\t{s + 200}\t{rid}\t10\n" for rid, s, _ in REGIONS)
        write(
            f"synthetic_regions_{asm.lower()}.bed",
            HDR + f"#assembly={asm}\n#region_set_id=SYNTHETIC-TEST-REGIONS\n#version=test-1\n" + body,
        )
    src = "SYNTHETIC: invented for tests, no controls"
    unval = "".join(f"{rid}\t0.40\t0.60\t{src}\t20\tno\t.\t.\t.\t.\n" for rid, _, _ in REGIONS[:4])
    write(
        "synthetic_ranges_unvalidated.tsv",
        HDR + "#assembly=GRCh38\n#range_set_id=SYNTHETIC-RANGES\n#version=test-1\n" + RANGE_COLS + unval,
    )
    val = "".join(
        f"{rid}\t0.40\t0.60\t{src}\t20\tyes\tSYNTHETIC hypomethylation class (test only)\tpositive\t"
        "SYNTHETIC hypermethylation class (test only)\tuncertain\n"
        for rid, _, _ in REGIONS[:4]
    )
    write(
        "synthetic_ranges_validated.tsv",
        HDR + "#assembly=GRCh38\n#range_set_id=SYNTHETIC-RANGES-VALIDATED\n#version=test-1\n" + RANGE_COLS + val,
    )

    cov, rep, mk = [], [], []
    for p in (500000, 500010):  # off-target sites
        cov.append(f"{CHROM}\t{p + 1}\t{p + 1}\t50\t5\t5")
        rep.append(f"{CHROM}\t{p + 1}\t+\t5\t5\tCG\tCGA")
    for _rid, s, (m, u) in REGIONS:
        for p in cpgs(s):
            cov.append(f"{CHROM}\t{p + 1}\t{p + 1}\t{100 * m / (m + u):.6g}\t{m}\t{u}")
            mf, uf = m // 2, u // 2
            rep.append(f"{CHROM}\t{p + 1}\t+\t{mf}\t{uf}\tCG\tCGA")
            rep.append(f"{CHROM}\t{p + 2}\t-\t{m - mf}\t{u - uf}\tCG\tCGT")
            rep.append(f"{CHROM}\t{p + 4}\t+\t0\t7\tCHH\tCTA")
            for strand, pos, mm, uu in (("+", p, mf, uf), ("-", p + 1, m - mf, u - uf)):
                dd = mm + uu
                pct = 100 * mm / dd if dd else 0.0
                tail = f"{pos}\t{pos + 1}\t255,0,0\t{dd}"
                mk.append(f"{CHROM}\t{pos}\t{pos + 1}\tm\t{dd}\t{strand}\t{tail}\t{pct:.2f}\t{mm}\t{uu}\t0\t0\t0\t0\t0")
                mk.append(f"{CHROM}\t{pos}\t{pos + 1}\th\t{dd}\t{strand}\t{tail}\t0.00\t0\t{dd}\t0\t0\t0\t0\t0")
    write("synthetic_sample.bismark.cov", "\n".join(cov) + "\n")
    with gzip.GzipFile(os.path.join(OUT, "synthetic_sample.bismark.cov.gz"), "wb", mtime=0) as g:
        g.write(("\n".join(cov) + "\n").encode())
    write("synthetic_sample.CpG_report.txt", "\n".join(rep) + "\n")
    write("synthetic_sample.modkit.bed", "\n".join(mk) + "\n")

    man = [HDR.rstrip("\n"), "#assembly=GRCh38", "probe_id\tchrom\tpos"]
    beta = ["probe_id\tbeta"]
    betas = {"SYNTH_NORMAL": 0.5, "SYNTH_HYPO": 0.1, "SYNTH_HYPER": 0.9, "SYNTH_LOWCOV": None, "SYNTH_NORANGE": 0.6}
    k = 0
    for rid, s, _ in REGIONS:
        for i, p in enumerate(cpgs(s)[:6]):
            k += 1
            man.append(f"synth_cg{k:04d}\t{CHROM}\t{p + 1}")
            b = betas[rid]
            if b is None:
                beta.append(f"synth_cg{k:04d}\t{'0.5' if i < 2 else 'NA'}")
            else:
                beta.append(f"synth_cg{k:04d}\t{b + (0.02 if i % 2 else -0.02):.2f}")
    beta.append("synth_unmapped_0001\t0.5")
    write("synthetic_array_manifest_grch38.tsv", "\n".join(man) + "\n")
    write("synthetic_array_beta.tsv", "\n".join(beta) + "\n")

    for chh, name in (
        (0.4, "synthetic_splitting_report_good.txt"),
        (3.0, "synthetic_splitting_report_low_conversion.txt"),
    ):
        write(
            name,
            "SYNTHETIC TEST DATA - layout modelled on a Bismark methylation extractor splitting report\n\n"
            "Final Cytosine Methylation Report\n=================================\n"
            "Total number of C's analysed:\t1000000\n\n"
            f"C methylated in CpG context:\t75.1%\nC methylated in CHG context:\t{chh:.1f}%\n"
            f"C methylated in CHH context:\t{chh:.1f}%\n\n",
        )
    src_q = "SYNTHETIC test configuration: not a laboratory-approved threshold"
    seq = {
        "config_id": "SYNTHETIC-QC",
        "version": "test-1",
        "threshold_source": src_q,
        "min_cpg_depth": 10,
        "min_cpgs_per_region": 5,
        "min_conversion_rate": 0.99,
        "min_mean_cpg_depth": 10,
        "min_target_cpg_fraction_covered": 0.75,
    }
    arr = {
        "config_id": "SYNTHETIC-QC-ARRAY",
        "version": "test-1",
        "threshold_source": src_q,
        "min_cpgs_per_region": 3,
        "min_conversion_rate": 0.99,
        "min_target_cpg_fraction_covered": 0.75,
    }
    write("synthetic_qc_config.json", json.dumps(seq, indent=2) + "\n")
    write("synthetic_qc_config_array.json", json.dumps(arr, indent=2) + "\n")


if __name__ == "__main__":
    main()
