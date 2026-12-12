"""Runs of homozygosity (ROH) from one sample's genotypes, and a uniparental-isodisomy PATTERN flag.

Method (a sliding-window scan in the style of PLINK 1.9 ``--homozyg``; the default parameters are PLINK's published defaults)
  1. Per autosome, take biallelic SNV records whose FILTER is accepted, in position order; each genotype is hom, het or
     missing (``common.genotype_class``).
  2. Slide a window of ``window_snps`` SNVs one SNV at a time. A window is homozygous when it holds at most
     ``window_max_het`` heterozygous and at most ``window_max_missing`` missing genotypes.
  3. A SNV is in a candidate run when at least ``window_threshold`` of the windows covering it are homozygous.
  4. Consecutive candidate SNVs form a run, split wherever two neighbouring SNVs are more than ``max_gap_bp`` apart; leading
     and trailing heterozygous SNVs are trimmed. A run is reported when it spans >= ``min_snps`` SNVs and >= ``min_length_bp``
     and its density is at most ``max_kb_per_snp`` kb per SNV.

Uniparental isodisomy PATTERN (an observation, never a diagnosis)
  Flagged when exactly ONE autosome has ROH covering >= ``upid_min_chromosome_fraction`` of its length while the ROH fraction of
  all other autosomes together is <= ``upid_max_background_fraction``. Wording: "pattern compatible with uniparental isodisomy
  -- confirm with trio/microarray". Extensive ROH on several autosomes is reported as a different pattern (shared parental
  ancestry is one explanation) and is not a UPD flag.

What this cannot do (said in every result's limitations)
  * Heterodisomy (two different homologues from one parent) leaves heterozygosity intact and is NOT detectable here.
  * It needs genome-wide, evenly spaced genotypes (WGS or a SNP array). Exome and panel data are sparse and clustered in
    exons; they are refused (``assay_type``). A variant-only VCF (no hom-ref sites) works with lower resolution.
  * X and Y are not analysed: the platform never infers sex, and a hemizygous X is homozygous by construction.
  * Segmental isodisomy shorter than the reporting thresholds, and isodisomy on a chromosome with low SNV density, are missed.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import common

PLINK_SOURCE = "PLINK 1.9 --homozyg default parameters (window 50 SNPs, 1 het, 5 missing, threshold 0.05; 100 SNPs, 1000 kb, 50 kb/SNP, gap 1000 kb)"
ENGINEERING_SOURCE = "engineering default of geper/engines/genome_wide/roh.py; not clinically approved"

LIMITATIONS = (
    "Uniparental heterodisomy is not detectable from runs of homozygosity.",
    "Requires genome-wide, evenly distributed genotypes (WGS or SNP array); exome and panel data are refused as too sparse.",
    "Sex chromosomes are not analysed: the platform never infers sex.",
    "Runs shorter than the reporting thresholds, and isodisomy on low-density chromosomes, are missed.",
    "Synthetic-data engineering tests only; no analytical validation against trio-confirmed UPD cases exists.",
    common.REGISTRY_NOTE,
)


@dataclass(frozen=True)
class RohConfig:
    window_snps: int = 50
    window_max_het: int = 1
    window_max_missing: int = 5
    window_threshold: float = 0.05
    min_snps: int = 100
    min_length_bp: int = 1_000_000
    max_gap_bp: int = 1_000_000
    max_kb_per_snp: float = 50.0
    min_autosomal_snvs: int = 50_000
    max_missing_fraction: float = 0.05
    upid_min_chromosome_fraction: float = 0.5
    upid_max_background_fraction: float = 0.02
    accepted_filters: Tuple[str, ...] = ("PASS", ".")
    scan_parameters_source: str = PLINK_SOURCE
    qc_and_flag_parameters_source: str = ENGINEERING_SOURCE

    def __post_init__(self) -> None:
        if self.window_snps < 2 or self.min_snps < 1 or self.min_length_bp < 1:
            raise ValueError("window_snps >= 2, min_snps >= 1 and min_length_bp >= 1 are required")
        for name in (
            "window_threshold",
            "max_missing_fraction",
            "upid_min_chromosome_fraction",
            "upid_max_background_fraction",
        ):
            value = getattr(self, name)
            if not 0.0 <= value <= 1.0:
                raise ValueError(f"{name} must be within [0, 1]")


@dataclass(frozen=True)
class RohSegment:
    chrom: str
    start: int
    end: int
    n_snps: int
    n_het: int
    n_missing: int

    @property
    def length_bp(self) -> int:
        return self.end - self.start + 1


@dataclass
class RohResult:
    assembly: str
    assay_type: str
    config: Dict[str, Any]
    qc_verdict: str
    qc_reasons: List[str]
    qc_metrics: Dict[str, Any]
    segments: List[RohSegment]
    per_chromosome: Dict[str, Dict[str, Any]]
    total_autosomal_roh_bp: int
    analysed_autosomal_length_bp: int
    upid_flags: List[str]
    multi_chromosome_pattern: bool
    unanalysed: List[Dict[str, str]]
    skipped_records: Dict[str, int]
    limitations: List[str] = field(default_factory=lambda: list(LIMITATIONS))

    def to_findings(self) -> List[Dict[str, Any]]:
        """Observation findings (``geper-genomic-result/1`` finding shape). Empty when QC did not pass: nothing is observed."""
        if self.qc_verdict != "pass":
            return []
        out = []
        for seg in self.segments:
            out.append(
                common.observation_finding(
                    finding_id=f"roh:{seg.chrom}:{seg.start}-{seg.end}",
                    locus={"chrom": seg.chrom, "start": seg.start, "end": seg.end, "assembly": self.assembly},
                    classification="run of homozygosity (observation)",
                    category="unclassified",
                    scheme="runs of homozygosity, sliding window (geper/engines/genome_wide/roh.py)",
                    raw_record=asdict(seg) | {"length_bp": seg.length_bp},
                    confirm_with="not interpreted on its own; see UPD flag and clinical context",
                )
            )
        for chrom in self.upid_flags:
            info = self.per_chromosome[chrom]
            out.append(
                common.observation_finding(
                    finding_id=f"roh_upid_pattern:{chrom}",
                    locus={"chrom": chrom, "assembly": self.assembly},
                    classification="pattern compatible with uniparental isodisomy -- confirm with trio/microarray",
                    category="unclassified",
                    scheme="single-chromosome extensive ROH (geper/engines/genome_wide/roh.py)",
                    raw_record={"roh_fraction": info["roh_fraction"], "roh_bp": info["roh_bp"]},
                    confirm_with="trio genotyping or SNP microarray",
                )
            )
        return out

    def to_section(self) -> Dict[str, Any]:
        return {
            "analysis": "runs_of_homozygosity",
            "engine": {"name": common.ENGINE_NAME, "version": common.ENGINE_VERSION, "module": "roh"},
            "registry_status": common.REGISTRY_STATUS,
            "assembly": self.assembly,
            "assay_type": self.assay_type,
            "parameters": self.config,
            "qc": {"verdict": self.qc_verdict, "reasons": self.qc_reasons, "metrics": self.qc_metrics},
            "summary": {
                "total_autosomal_roh_bp": self.total_autosomal_roh_bp,
                "analysed_autosomal_length_bp": self.analysed_autosomal_length_bp,
                "segment_count": len(self.segments),
                "upid_pattern_chromosomes": list(self.upid_flags),
                "multi_chromosome_roh_pattern": self.multi_chromosome_pattern,
            },
            "per_chromosome": self.per_chromosome,
            "unanalysed": self.unanalysed,
            "skipped_records": self.skipped_records,
            "findings": self.to_findings(),
            "limitations": list(self.limitations),
        }


def _flag_snps(classes: Sequence[str], cfg: RohConfig) -> List[bool]:
    n = len(classes)
    w = cfg.window_snps
    if n < w:
        return [False] * n
    het = [0] * (n + 1)
    miss = [0] * (n + 1)
    for i, c in enumerate(classes):
        het[i + 1] = het[i] + (c == "het")
        miss[i + 1] = miss[i] + (c == "missing")
    nwin = n - w + 1
    hom_prefix = [0] * (nwin + 1)
    for s in range(nwin):
        is_hom = (het[s + w] - het[s]) <= cfg.window_max_het and (miss[s + w] - miss[s]) <= cfg.window_max_missing
        hom_prefix[s + 1] = hom_prefix[s] + is_hom
    flags = []
    for j in range(n):
        lo = max(0, j - w + 1)
        hi = min(j, nwin - 1)
        cover = hi - lo + 1
        flags.append((hom_prefix[hi + 1] - hom_prefix[lo]) / cover >= cfg.window_threshold)
    return flags


def _segments(chrom: str, positions: Sequence[int], classes: Sequence[str], cfg: RohConfig) -> List[RohSegment]:
    flags = _flag_snps(classes, cfg)
    runs: List[Tuple[int, int]] = []
    start: Optional[int] = None
    for j, flagged in enumerate(flags):
        if flagged and start is not None and positions[j] - positions[j - 1] > cfg.max_gap_bp:
            runs.append((start, j - 1))
            start = j
        elif flagged and start is None:
            start = j
        elif not flagged and start is not None:
            runs.append((start, j - 1))
            start = None
    if start is not None:
        runs.append((start, len(flags) - 1))
    out = []
    for a, b in runs:
        while a <= b and classes[a] != "hom":
            a += 1
        while b >= a and classes[b] != "hom":
            b -= 1
        if a > b:
            continue
        n_snps = b - a + 1
        length = positions[b] - positions[a] + 1
        if n_snps < cfg.min_snps or length < cfg.min_length_bp or (length / 1000.0) / n_snps > cfg.max_kb_per_snp:
            continue
        window = classes[a : b + 1]
        out.append(RohSegment(chrom, positions[a], positions[b], n_snps, window.count("het"), window.count("missing")))
    return out


def detect_roh(
    records: Iterable[Tuple[str, int, str, str, str, str]],
    *,
    assembly: str,
    assay_type: str,
    config: Optional[RohConfig] = None,
    header_meta: Sequence[str] = (),
) -> RohResult:
    """ROH from ``(chrom, pos, ref, alt, filter, gt)`` records of ONE sample. Raises ``GenomeWideRefusal`` for an unsupported
    assay or assembly, mixed chromosome naming, a header that contradicts the assembly, unsorted input or a position beyond
    the chromosome end."""
    cfg = config or RohConfig()
    common.check_assembly(assembly)
    if assay_type not in common.ASSAY_TYPES:
        raise common.GenomeWideRefusal([f"assay_type_unknown:{assay_type}"])
    if assay_type not in (common.ASSAY_WGS, common.ASSAY_ARRAY):
        raise common.GenomeWideRefusal(
            [f"assay_type_not_supported:{assay_type}:roh_needs_genome_wide_density_wgs_or_array"]
        )
    header_problems = common.check_header_assembly(header_meta, assembly)
    if header_problems:
        raise common.GenomeWideRefusal(header_problems)
    lengths = common.AUTOSOME_LENGTHS[assembly]

    per_chrom: Dict[str, Tuple[List[int], List[str]]] = {}
    display: Dict[str, str] = {}
    names_seen: Set[str] = set()
    skipped = {
        "not_snv": 0,
        "multiallelic": 0,
        "filtered": 0,
        "sex_chromosome": 0,
        "mitochondrial": 0,
        "other_contig": 0,
    }
    for chrom, pos, ref, alt, filt, gt in records:
        if chrom not in names_seen:
            names_seen.add(chrom)
            common.naming_style(sorted(names_seen))
        c = common.canonical_chrom(chrom)
        if c in common.SEX_CHROMOSOMES:
            skipped["sex_chromosome"] += 1
            continue
        if c in common.MITOCHONDRIAL:
            skipped["mitochondrial"] += 1
            continue
        if c not in lengths:
            skipped["other_contig"] += 1
            continue
        if "," in alt:
            skipped["multiallelic"] += 1
            continue
        if len(ref) != 1 or len(alt) != 1 or alt in (".", "*"):
            skipped["not_snv"] += 1
            continue
        if filt not in cfg.accepted_filters:
            skipped["filtered"] += 1
            continue
        if pos < 1 or pos > lengths[c]:
            raise common.GenomeWideRefusal([f"position_beyond_{assembly}_chromosome_end:{chrom}:{pos}"])
        positions, classes = per_chrom.setdefault(c, ([], []))
        display.setdefault(c, chrom)
        if positions and pos < positions[-1]:
            raise common.GenomeWideRefusal([f"vcf_not_position_sorted:{chrom}:{pos}"])
        if positions and pos == positions[-1]:
            continue  # a second record at the same site adds no genotype information
        positions.append(pos)
        classes.append(common.genotype_class(gt))

    n_snvs = sum(len(p) for p, _ in per_chrom.values())
    n_missing = sum(cl.count("missing") for _, cl in per_chrom.values())
    missing_fraction = (n_missing / n_snvs) if n_snvs else 1.0
    qc_reasons = []
    if n_snvs < cfg.min_autosomal_snvs:
        qc_reasons.append(f"autosomal_biallelic_snvs_below_minimum:{n_snvs}<{cfg.min_autosomal_snvs}")
    if missing_fraction > cfg.max_missing_fraction:
        qc_reasons.append(f"genotype_missingness_above_maximum:{missing_fraction:.4f}>{cfg.max_missing_fraction}")
    qc_verdict = "fail" if qc_reasons else "pass"
    qc_metrics = {
        "autosomal_biallelic_snvs": {"value": n_snvs, "threshold": cfg.min_autosomal_snvs, "comparison": ">="},
        "genotype_missing_fraction": {
            "value": round(missing_fraction, 6),
            "threshold": cfg.max_missing_fraction,
            "comparison": "<=",
        },
        "threshold_source": cfg.qc_and_flag_parameters_source,
    }

    unanalysed = [
        {
            "chrom": "X",
            "reason": "not assessed: the platform never infers sex and a hemizygous X is homozygous by construction",
        },
        {"chrom": "Y", "reason": "not assessed: the platform never infers sex"},
        {"chrom": "MT", "reason": "not applicable: the mitochondrial genome is haploid"},
    ]
    segments: List[RohSegment] = []
    per_chromosome: Dict[str, Dict[str, Any]] = {}
    analysed_length = 0
    for c in common.AUTOSOMES:
        if c not in per_chrom or len(per_chrom[c][0]) < cfg.window_snps:
            unanalysed.append({"chrom": c, "reason": "fewer genotyped biallelic SNVs than one scan window"})
            continue
        positions, classes = per_chrom[c]
        analysed_length += lengths[c]
        segs = [] if qc_verdict != "pass" else _segments(display[c], positions, classes, cfg)
        segments.extend(segs)
        roh_bp = sum(s.length_bp for s in segs)
        per_chromosome[display[c]] = {
            "snvs": len(positions),
            "roh_bp": roh_bp,
            "roh_fraction": round(roh_bp / lengths[c], 6),
            "chromosome_length_bp": lengths[c],
        }
    total = sum(s.length_bp for s in segments)

    upid: List[str] = []
    multi = False
    if qc_verdict == "pass" and per_chromosome:
        heavy = [ch for ch, info in per_chromosome.items() if info["roh_fraction"] >= cfg.upid_min_chromosome_fraction]
        if len(heavy) == 1:
            rest_bp = total - per_chromosome[heavy[0]]["roh_bp"]
            rest_len = analysed_length - per_chromosome[heavy[0]]["chromosome_length_bp"]
            background = rest_bp / rest_len if rest_len else 1.0
            if background <= cfg.upid_max_background_fraction:
                upid = heavy
            else:
                multi = True
        elif len(heavy) > 1:
            multi = True

    return RohResult(
        assembly=assembly,
        assay_type=assay_type,
        config=asdict(cfg),
        qc_verdict=qc_verdict,
        qc_reasons=qc_reasons,
        qc_metrics=qc_metrics,
        segments=segments,
        per_chromosome=per_chromosome,
        total_autosomal_roh_bp=total,
        analysed_autosomal_length_bp=analysed_length,
        upid_flags=upid,
        multi_chromosome_pattern=multi,
        unanalysed=unanalysed,
        skipped_records=skipped,
    )


def detect_roh_vcf(
    path: str, *, assembly: str, assay_type: str, sample: Optional[str] = None, config: Optional[RohConfig] = None
) -> RohResult:
    """``detect_roh`` over a (gzip) VCF; the ``##contig`` lengths in its header must agree with ``assembly``."""
    meta, _ = common.read_vcf_header(path)
    return detect_roh(
        common.iter_genotypes(path, sample),
        assembly=assembly,
        assay_type=assay_type,
        config=config,
        header_meta=meta,
    )
