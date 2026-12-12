#!/usr/bin/env python3
"""Small-variant concordance: a query VCF against a truth VCF (e.g. GIAB HG001-HG007), optionally within confident regions.

Usage
  python scripts/validation/vcf_concordance.py --truth HG002_truth.vcf.gz --query run.vcf.gz \\
      --regions HG002_confident.bed --json-out concordance.json --md-out concordance.md
  python scripts/validation/vcf_concordance.py --benchmark 500000      # synthetic timing run, no input files

What it computes
  TP / FP / FN, recall (sensitivity) = TP / (TP + FN), precision = TP / (TP + FP), F1, and genotype concordance (TP whose
  ALT-allele dosage agrees / TP), for SNV, MNV, complex, and insertions and deletions by size bin (1-5, 6-15, 16-49, 50+ bp),
  plus SNV and INDEL totals.

Representation handling -- MINIMAL, and said so in every report
  * Multi-allelic records are split into one comparison unit per ALT allele; the sample's dosage of that ALT is kept.
  * Each REF/ALT pair is trimmed of its common suffix, then of its common prefix (keeping one base), with POS adjusted.
  * There is NO left-alignment (that needs the reference sequence) and NO haplotype-aware matching. Two representations of
    the same event that differ by a shift within a repeat, or that split one complex event into several records, are NOT
    matched. This tool is not a replacement for hap.py / vcfeval (GA4GH benchmarking); use those for a validation study,
    after ``bcftools norm -f reference.fa -m -any``. This tool is a fast, dependency-free check and a regression harness.
  * Symbolic ALTs (<DEL> ...), '*' and breakends are skipped and counted. Records whose FILTER is neither PASS nor '.' are
    skipped unless --include-filtered. No-calls and 0/0 genotypes are not variants.

Chromosome naming
  ``chr1`` and ``1`` are never silently equated. If the truth, query and regions disagree on naming, the run is refused unless
  a mapping is given (--query-chrom-map / --regions-chrom-map: ``add_chr``, ``strip_chr`` or a two-column file).

Pure stdlib; importable (``compare_files``, ``compare``, ``to_markdown``); no network.
"""

from __future__ import annotations

import argparse
import bisect
import gzip
import hashlib
import json
import os
import random
import sys
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

TOOL_NAME = "geper vcf_concordance"
TOOL_VERSION = "1.0.0"
SCHEMA = "geper-vcf-concordance/1"
SIZE_BINS: Tuple[Tuple[str, int, Optional[int]], ...] = (
    ("1-5", 1, 5),
    ("6-15", 6, 15),
    ("16-49", 16, 49),
    ("50+", 50, None),
)
CATEGORIES: Tuple[str, ...] = (
    ("SNV", "INDEL", "MNV", "COMPLEX")
    + tuple(f"INS:{b[0]}" for b in SIZE_BINS)
    + tuple(f"DEL:{b[0]}" for b in SIZE_BINS)
)
DISCLAIMER = (
    "Minimal representation normalisation only (multi-allelic split, common prefix/suffix trimming). No left-alignment and "
    "no haplotype-aware matching: this is NOT a replacement for hap.py or vcfeval and must not be used as the sole basis "
    "of an analytical validation."
)

Key = Tuple[str, int, str, str]


class ConcordanceError(ValueError):
    """Input the tool refuses (naming mismatch, malformed VCF/BED). Message says why."""


# ── normalisation and classification ────────────────────────────────────────────────────────────────────────────────────


def trim_alleles(pos: int, ref: str, alt: str) -> Tuple[int, str, str]:
    """Trim the common suffix, then the common prefix (each allele keeps at least one base); POS moves with the prefix."""
    ref, alt = ref.upper(), alt.upper()
    while len(ref) > 1 and len(alt) > 1 and ref[-1] == alt[-1]:
        ref, alt = ref[:-1], alt[:-1]
    while len(ref) > 1 and len(alt) > 1 and ref[0] == alt[0]:
        ref, alt = ref[1:], alt[1:]
        pos += 1
    return pos, ref, alt


def category_of(ref: str, alt: str) -> str:
    """SNV, MNV, COMPLEX, or INS:/DEL: with a size bin, for a trimmed allele pair."""
    if len(ref) == len(alt):
        return "SNV" if len(ref) == 1 else "MNV"
    if len(ref) > 1 and len(alt) > 1:
        return "COMPLEX"
    size = abs(len(alt) - len(ref))
    kind = "INS" if len(alt) > len(ref) else "DEL"
    for label, lo, hi in SIZE_BINS:
        if size >= lo and (hi is None or size <= hi):
            return f"{kind}:{label}"
    raise AssertionError("unreachable")


def _is_indel(category: str) -> bool:
    return category.startswith(("INS:", "DEL:"))


# ── chromosome naming ───────────────────────────────────────────────────────────────────────────────────────────────────


def _style(names: Iterable[str]) -> Optional[str]:
    styles = {"chr" if n.lower().startswith("chr") else "bare" for n in names}
    if len(styles) > 1:
        raise ConcordanceError("chromosome naming is mixed within one file (both 'chr'-prefixed and bare names)")
    return styles.pop() if styles else None


def load_chrom_map(spec: Optional[str]) -> Optional[Any]:
    """``None``, ``"add_chr"``, ``"strip_chr"`` or a path to a two-column (from<TAB>to) file."""
    if spec is None or spec in ("add_chr", "strip_chr"):
        return spec
    mapping: Dict[str, str] = {}
    with open(spec, "r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip() and not line.startswith("#"):
                parts = line.split()
                if len(parts) != 2:
                    raise ConcordanceError(f"chromosome map line is not two columns: {line.strip()!r}")
                mapping[parts[0]] = parts[1]
    return mapping


def _apply_map(name: str, chrom_map: Optional[Any]) -> str:
    if chrom_map is None:
        return name
    if chrom_map == "add_chr":
        return name if name.lower().startswith("chr") else "chr" + name
    if chrom_map == "strip_chr":
        return name[3:] if name.lower().startswith("chr") else name
    return str(chrom_map.get(name, name))


# ── reading ─────────────────────────────────────────────────────────────────────────────────────────────────────────────


@dataclass
class CallSet:
    calls: Dict[Key, int]  # trimmed (chrom, pos, ref, alt) -> ALT dosage in the sample
    sample: str
    stats: Dict[str, int] = field(default_factory=dict)


def _open(path: str) -> Any:
    if path.endswith((".gz", ".bgz")):
        return gzip.open(path, "rt", encoding="utf-8")
    return open(path, "r", encoding="utf-8")


def read_vcf(
    path: str, *, sample: Optional[str] = None, include_filtered: bool = False, chrom_map: Optional[Any] = None
) -> CallSet:
    stats = {
        "records": 0,
        "alleles_compared": 0,
        "filtered": 0,
        "no_call_or_ref": 0,
        "symbolic_or_star": 0,
        "duplicate_after_normalisation": 0,
    }
    calls: Dict[Key, int] = {}
    col: Optional[int] = None
    chosen = ""
    with _open(path) as fh:
        for line_no, line in enumerate(fh, start=1):
            if line.startswith("##"):
                continue
            if line.startswith("#CHROM"):
                header = line.rstrip("\n").split("\t")
                samples = header[9:]
                if not samples:
                    raise ConcordanceError(f"{path}: no sample column")
                if sample is None:
                    if len(samples) != 1:
                        raise ConcordanceError(
                            f"{path}: {len(samples)} samples; name one with --truth-sample/--query-sample"
                        )
                    chosen = samples[0]
                elif sample not in samples:
                    raise ConcordanceError(f"{path}: sample {sample!r} not in header")
                else:
                    chosen = sample
                col = 9 + samples.index(chosen)
                continue
            if not line.strip():
                continue
            if col is None:
                raise ConcordanceError(f"{path}: record before the #CHROM header (line {line_no})")
            cols = line.rstrip("\n").split("\t")
            if len(cols) <= col:
                raise ConcordanceError(f"{path}: line {line_no} has too few columns")
            stats["records"] += 1
            if not include_filtered and cols[6] not in ("PASS", "."):
                stats["filtered"] += 1
                continue
            try:
                pos = int(cols[1])
            except ValueError as exc:
                raise ConcordanceError(f"{path}: line {line_no} POS is not an integer") from exc
            keys = cols[8].split(":")
            if "GT" not in keys:
                raise ConcordanceError(f"{path}: line {line_no} has no GT")
            values = cols[col].split(":")
            gi = keys.index("GT")
            gt = values[gi] if gi < len(values) else "."
            alleles = gt.replace("|", "/").split("/")
            chrom = _apply_map(cols[0], chrom_map)
            for index, alt in enumerate(cols[4].split(","), start=1):
                dosage = sum(1 for a in alleles if a == str(index))
                if alt.startswith("<") or alt in ("*", ".") or "[" in alt or "]" in alt:
                    stats["symbolic_or_star"] += 1
                    continue
                if dosage == 0:
                    stats["no_call_or_ref"] += 1
                    continue
                p, r, a = trim_alleles(pos, cols[3], alt)
                key = (chrom, p, r, a)
                if key in calls:
                    stats["duplicate_after_normalisation"] += 1
                    calls[key] = max(calls[key], dosage)
                    continue
                calls[key] = dosage
                stats["alleles_compared"] += 1
    if col is None:
        raise ConcordanceError(f"{path}: no #CHROM header line")
    return CallSet(calls, chosen, stats)


class Regions:
    """Merged half-open BED intervals per chromosome; a variant is inside when [pos-1, pos-1+len(ref)) lies in ONE interval."""

    def __init__(self, intervals: Mapping[str, List[Tuple[int, int]]]) -> None:
        self._starts: Dict[str, List[int]] = {}
        self._ends: Dict[str, List[int]] = {}
        for chrom, items in intervals.items():
            merged: List[List[int]] = []
            for s, e in sorted(items):
                if merged and s <= merged[-1][1]:
                    merged[-1][1] = max(merged[-1][1], e)
                else:
                    merged.append([s, e])
            self._starts[chrom] = [m[0] for m in merged]
            self._ends[chrom] = [m[1] for m in merged]

    @property
    def chroms(self) -> List[str]:
        return list(self._starts)

    def total_bp(self) -> int:
        return sum(e - s for c in self._starts for s, e in zip(self._starts[c], self._ends[c]))

    def contains(self, chrom: str, pos: int, ref: str) -> bool:
        starts = self._starts.get(chrom)
        if not starts:
            return False
        begin, end = pos - 1, pos - 1 + len(ref)
        i = bisect.bisect_right(starts, begin) - 1
        return i >= 0 and self._ends[chrom][i] >= end


def read_bed(path: str, *, chrom_map: Optional[Any] = None) -> Regions:
    intervals: Dict[str, List[Tuple[int, int]]] = {}
    with _open(path) as fh:
        for line_no, line in enumerate(fh, start=1):
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            cols = line.split("\t")
            try:
                start, end = int(cols[1]), int(cols[2])
            except (IndexError, ValueError) as exc:
                raise ConcordanceError(f"{path}: BED line {line_no} malformed") from exc
            if start < 0 or end <= start:
                raise ConcordanceError(f"{path}: BED line {line_no} has an empty or negative interval")
            intervals.setdefault(_apply_map(cols[0], chrom_map), []).append((start, end))
    return Regions(intervals)


# ── comparison ──────────────────────────────────────────────────────────────────────────────────────────────────────────


def _check_naming(truth: CallSet, query: CallSet, regions: Optional[Regions]) -> None:
    named = {
        "truth": {k[0] for k in truth.calls},
        "query": {k[0] for k in query.calls},
    }
    if regions is not None:
        named["regions"] = set(regions.chroms)
    styles = {label: _style(names) for label, names in named.items()}
    present = {label: s for label, s in styles.items() if s is not None}
    if len(set(present.values())) > 1:
        detail = ", ".join(f"{k}={v}" for k, v in sorted(present.items()))
        raise ConcordanceError(
            f"chromosome naming differs ({detail}); refusing to equate 'chr1' and '1' silently. "
            "Pass --query-chrom-map / --regions-chrom-map (add_chr, strip_chr or a two-column file)."
        )


def _metrics(tp: int, fp: int, fn: int, gt_match: int) -> Dict[str, Any]:
    recall = tp / (tp + fn) if tp + fn else None
    precision = tp / (tp + fp) if tp + fp else None
    if recall is None or precision is None:
        f1: Optional[float] = None
    else:
        f1 = 0.0 if recall + precision == 0 else 2 * recall * precision / (recall + precision)
    return {
        "TP": tp,
        "FP": fp,
        "FN": fn,
        "recall": recall,
        "precision": precision,
        "F1": f1,
        "genotype_concordance": (gt_match / tp) if tp else None,
        "genotype_mismatches": tp - gt_match,
    }


def compare(truth: CallSet, query: CallSet, regions: Optional[Regions] = None) -> Dict[str, Any]:
    _check_naming(truth, query, regions)
    outside = {"truth": 0, "query": 0}

    def inside(calls: Dict[Key, int], label: str) -> Dict[Key, int]:
        if regions is None:
            return calls
        kept = {}
        for k, d in calls.items():
            if regions.contains(k[0], k[1], k[2]):
                kept[k] = d
            else:
                outside[label] += 1
        return kept

    t = inside(truth.calls, "truth")
    q = inside(query.calls, "query")
    counts = {c: {"tp": 0, "fp": 0, "fn": 0, "gt": 0} for c in CATEGORIES}

    def bump(key: Key, field_name: str, gt_ok: bool = False) -> None:
        cat = category_of(key[2], key[3])
        rows = [cat] + (["INDEL"] if _is_indel(cat) else [])
        for row in rows:
            counts[row][field_name] += 1
            if gt_ok:
                counts[row]["gt"] += 1

    for key, dosage in t.items():
        if key in q:
            bump(key, "tp", gt_ok=q[key] == dosage)
        else:
            bump(key, "fn")
    for key in q:
        if key not in t:
            bump(key, "fp")
    per_category = {c: _metrics(v["tp"], v["fp"], v["fn"], v["gt"]) for c, v in counts.items()}
    tot = {f: sum(counts[c][f] for c in ("SNV", "INDEL", "MNV", "COMPLEX")) for f in ("tp", "fp", "fn", "gt")}
    return {
        "schema": SCHEMA,
        "tool": {"name": TOOL_NAME, "version": TOOL_VERSION},
        "normalisation": DISCLAIMER,
        "samples": {"truth": truth.sample, "query": query.sample},
        "record_stats": {"truth": dict(truth.stats), "query": dict(query.stats)},
        "regions": None
        if regions is None
        else {"total_bp": regions.total_bp(), "outside_truth": outside["truth"], "outside_query": outside["query"]},
        "overall": _metrics(tot["tp"], tot["fp"], tot["fn"], tot["gt"]),
        "per_category": per_category,
    }


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def compare_files(
    truth_path: str,
    query_path: str,
    *,
    regions_path: Optional[str] = None,
    truth_sample: Optional[str] = None,
    query_sample: Optional[str] = None,
    include_filtered: bool = False,
    query_chrom_map: Optional[str] = None,
    regions_chrom_map: Optional[str] = None,
) -> Dict[str, Any]:
    truth = read_vcf(truth_path, sample=truth_sample, include_filtered=include_filtered)
    query = read_vcf(
        query_path, sample=query_sample, include_filtered=include_filtered, chrom_map=load_chrom_map(query_chrom_map)
    )
    regions = read_bed(regions_path, chrom_map=load_chrom_map(regions_chrom_map)) if regions_path else None
    report = compare(truth, query, regions)
    report["inputs"] = {
        name: {"path": os.path.basename(p), "sha256": _sha256(p)}
        for name, p in (("truth", truth_path), ("query", query_path), ("regions", regions_path))
        if p
    }
    report["options"] = {
        "include_filtered": include_filtered,
        "query_chrom_map": query_chrom_map,
        "regions_chrom_map": regions_chrom_map,
    }
    return report


# ── output ──────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _fmt(value: Optional[float]) -> str:
    return "n/a" if value is None else f"{value:.4f}"


def to_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# Small-variant concordance",
        "",
        f"> {report['normalisation']}",
        "",
        f"Tool: {report['tool']['name']} {report['tool']['version']}  ",
        f"Samples: truth `{report['samples']['truth']}`, query `{report['samples']['query']}`  ",
    ]
    for name, info in (report.get("inputs") or {}).items():
        lines.append(f"{name}: `{info['path']}` sha256 `{info['sha256']}`  ")
    if report.get("regions"):
        r = report["regions"]
        lines.append(
            f"Confident regions: {r['total_bp']} bp; outside regions: truth {r['outside_truth']}, query {r['outside_query']}  "
        )
    lines += [
        "",
        "| Type | TP | FP | FN | Recall | Precision | F1 | Genotype concordance |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    rows = [("ALL", report["overall"])] + [(c, report["per_category"][c]) for c in CATEGORIES]
    for name, m in rows:
        lines.append(
            f"| {name} | {m['TP']} | {m['FP']} | {m['FN']} | {_fmt(m['recall'])} | {_fmt(m['precision'])} | "
            f"{_fmt(m['F1'])} | {_fmt(m['genotype_concordance'])} |"
        )
    lines += [
        "",
        "Record statistics:",
        "",
        "```",
        json.dumps(report["record_stats"], indent=2, sort_keys=True),
        "```",
        "",
    ]
    return "\n".join(lines)


# ── synthetic benchmark ─────────────────────────────────────────────────────────────────────────────────────────────────


def write_synthetic_pair(directory: str, n: int, seed: int = 7) -> Tuple[str, str]:
    """SYNTHETIC truth/query VCFs with ``n`` variants each (about 2% FN, 2% FP, 1% genotype mismatches). No real data."""
    rng = random.Random(seed)
    bases = "ACGT"
    header = "##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSYNTH\n"
    truth_rows, query_rows = [], []
    pos = 1000
    for _ in range(n):
        pos += rng.randint(20, 200)
        ref = rng.choice(bases)
        r = rng.random()
        if r < 0.85:
            alt = rng.choice([b for b in bases if b != ref])
        elif r < 0.93:
            alt = ref + "".join(rng.choice(bases) for _ in range(rng.randint(1, 20)))
        else:
            ref = ref + "".join(rng.choice(bases) for _ in range(rng.randint(1, 20)))
            alt = ref[0]
        gt = rng.choice(("0/1", "0/1", "1/1"))
        row = f"chr1\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT\t{gt}\n"
        u = rng.random()
        if u >= 0.02:
            truth_rows.append(row)
        if u < 0.02 or u >= 0.04:
            if rng.random() < 0.01:
                row = row.replace("\t0/1\n", "\t1/1\n") if gt == "0/1" else row.replace("\t1/1\n", "\t0/1\n")
            query_rows.append(row)
    truth = os.path.join(directory, "synthetic_truth.vcf")
    query = os.path.join(directory, "synthetic_query.vcf")
    for path, rows in ((truth, truth_rows), (query, query_rows)):
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(header)
            fh.writelines(rows)
    return truth, query


def benchmark(n: int) -> Dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        t0 = time.perf_counter()
        truth, query = write_synthetic_pair(tmp, n)
        t1 = time.perf_counter()
        report = compare_files(truth, query)
        t2 = time.perf_counter()
    return {
        "synthetic": True,
        "variants_per_vcf": n,
        "generate_seconds": round(t1 - t0, 3),
        "compare_seconds": round(t2 - t1, 3),
        "python": sys.version.split()[0],
        "overall": report["overall"],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--truth")
    ap.add_argument("--query")
    ap.add_argument("--regions", help="confident-regions BED (e.g. GIAB *_benchmark.bed)")
    ap.add_argument("--truth-sample")
    ap.add_argument("--query-sample")
    ap.add_argument("--include-filtered", action="store_true")
    ap.add_argument("--query-chrom-map", help="add_chr | strip_chr | two-column file")
    ap.add_argument("--regions-chrom-map", help="add_chr | strip_chr | two-column file")
    ap.add_argument("--json-out")
    ap.add_argument("--md-out")
    ap.add_argument("--benchmark", type=int, metavar="N", help="time a synthetic N-variant comparison and exit")
    args = ap.parse_args(argv)
    if args.benchmark:
        print(json.dumps(benchmark(args.benchmark), indent=2))
        return 0
    if not args.truth or not args.query:
        ap.error("--truth and --query are required")
    try:
        report = compare_files(
            args.truth,
            args.query,
            regions_path=args.regions,
            truth_sample=args.truth_sample,
            query_sample=args.query_sample,
            include_filtered=args.include_filtered,
            query_chrom_map=args.query_chrom_map,
            regions_chrom_map=args.regions_chrom_map,
        )
    except (ConcordanceError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    text = json.dumps(report, indent=2, sort_keys=True)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    if args.md_out:
        with open(args.md_out, "w", encoding="utf-8") as fh:
            fh.write(to_markdown(report))
    if not args.json_out and not args.md_out:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
