"""Audit STEP 6: GEPER's OWN alignment and calling stages on a public GIAB HG002 region, scored against the NIST v4.2.1 truth.

  reads (FASTQ from the NHGRI 60x BAM) -> kim_pipeline bwa_runner.run_bwa_mem -> samtools sort/index
  -> kim_pipeline VariantCallingStage.run (FreeBayes + the pipeline's bcftools PASS filter)
  -> bcftools norm (left-align + split multi-allelics, both truth and query) -> region-restricted comparison.

The scorer is rtg vcfeval (run separately, see audit/2026-12-17/README.md); this script also writes a simple allele-exact
comparison (split, atomised (-a) and left-aligned CHROM/POS/REF/ALT + genotype) inside the confident BED so the result exists even without rtg.
Usage: python audit/2026-12-17/giab/run_giab.py <data_dir> <out_dir>
"""

from __future__ import annotations

import gzip
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "..", "kim_pipeline"))

from pipeline.alignment.bwa_runner import run_bwa_mem  # noqa: E402
from pipeline.variant_calling.stage import VariantCallingStage  # noqa: E402


def sh(*cmd: str) -> None:
    subprocess.run(cmd, check=True)


def load(vcf: str, bed: list[tuple[str, int, int]]) -> dict[tuple, str]:
    out = {}
    opener = gzip.open if vcf.endswith(".gz") else open
    with opener(vcf, "rt") as fh:
        for line in fh:
            if line.startswith("#"):
                continue
            f = line.rstrip("\n").split("\t")
            chrom, pos, ref, alt = f[0], int(f[1]), f[3], f[4]
            if f[6] not in ("PASS", "."):
                continue
            if not any(c == chrom and s < pos <= e for c, s, e in bed):
                continue
            fmt = f[8].split(":")
            gt = f[9].split(":")[fmt.index("GT")].replace("|", "/")
            gt = "/".join(sorted(gt.split("/")))
            if gt in ("0/0", "./.", "."):
                continue
            kind = "SNP" if len(ref) == 1 and len(alt) == 1 else "INDEL"
            out[(chrom, pos, ref, alt)] = (gt, kind)
    return out


def main(data: str, out: str) -> None:
    d, o = Path(data), Path(out)
    o.mkdir(parents=True, exist_ok=True)
    ref = str(d / "chr20.fa")
    if (o / "variant_calling_result.json").exists() and os.environ.get("QA_GIAB_RESCORE"):
        rd = json.loads((o / "variant_calling_result.json").read_text())
        return score(d, o, ref, rd)
    sam = run_bwa_mem(
        str(d / "reads_R1.fastq.gz"),
        str(d / "reads_R2.fastq.gz"),
        ref,
        str(o / "aln.sam"),
        sample_id="HG002",
        threads=4,
        index_dir=str(d / "bwa_index"),
    )
    sh("samtools", "sort", "-@", "4", "-o", str(o / "aln.bam"), sam)
    sh("samtools", "index", str(o / "aln.bam"))
    os.remove(sam)
    result = VariantCallingStage().run(str(o / "aln.bam"), ref, str(o / "vc"), sample_id="HG002", threads=4)
    rd = result.to_dict()
    (o / "variant_calling_result.json").write_text(json.dumps(rd, indent=1, default=str))
    score(d, o, ref, rd)


def score(d: Path, o: Path, ref: str, rd: dict) -> None:
    pass_vcf = rd["filtered_vcf_path"]  # the stage's PASS output: what the pipeline hands to annotation
    for name, src in (("query", pass_vcf), ("truth", str(d / "truth.vcf.gz"))):
        sh(
            "bash",
            "-c",
            f"bcftools norm -m -any -a --atom-overlaps . -f {ref} {src} | bcftools norm -m -any -f {ref} - -Oz -o {o}/{name}.norm.vcf.gz && tabix -f -p vcf {o}/{name}.norm.vcf.gz",
        )
    bed = [(c, int(s), int(e)) for c, s, e in (line.split()[:3] for line in open(d / "truth.bed"))]
    truth, query = load(f"{o}/truth.norm.vcf.gz", bed), load(f"{o}/query.norm.vcf.gz", bed)
    summary = {"pass_vcf": pass_vcf, "confident_bp": sum(e - s for _, s, e in bed)}
    for kind in ("SNP", "INDEL"):
        t = {k: v[0] for k, v in truth.items() if v[1] == kind}
        q = {k: v[0] for k, v in query.items() if v[1] == kind}
        tp = len(t.keys() & q.keys())
        gt_ok = sum(1 for k in t.keys() & q.keys() if t[k] == q[k])
        fp, fn = len(q.keys() - t.keys()), len(t.keys() - q.keys())
        summary[kind] = {
            "truth": len(t),
            "query": len(q),
            "TP_allele": tp,
            "TP_genotype": gt_ok,
            "FP": fp,
            "FN": fn,
            "precision": round(tp / (tp + fp), 4) if tp + fp else None,
            "recall": round(tp / (tp + fn), 4) if tp + fn else None,
            "genotype_concordance": round(gt_ok / tp, 4) if tp else None,
            "FN_examples": sorted(t.keys() - q.keys())[:10],
            "FP_examples": sorted(q.keys() - t.keys())[:10],
        }
    (o / "giab_summary.json").write_text(json.dumps(summary, indent=1))
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
