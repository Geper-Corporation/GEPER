"""Autosomal aneuploidy SCREEN from per-chromosome read counts (``samtools idxstats``). WGS only.

Method
  For each autosome, read density = mapped reads / chromosome length. Each density is divided by the median density of the
  22 autosomes, giving a normalised dosage ratio (about 1.0 for two copies, 1.5 for a full trisomy, 0.5 for a monosomy).
  When a BASELINE built from the laboratory's own euploid control samples is supplied (``build_baseline``), each ratio is
  further divided by that chromosome's control ratio; this removes the per-chromosome differences in mappable length,
  GC content and alignment that length normalisation alone leaves in place. An autosome whose ratio deviates from 1.0 by more
  than the CONFIGURED threshold is flagged "possible whole-chromosome copy-number change -- confirm by karyotype/microarray"
  (category uncertain; never a diagnosis).

Fail-closed rules
  * Only ``assay_type == "wgs"``: exome and panel read counts reflect capture design, not chromosome dosage (refused).
  * The threshold, the minimum read count and the maximum number of deviating chromosomes have NO defaults: the caller must
    configure them and name their source.
  * Every autosome must be present with the length the declared assembly defines; otherwise the input is refused.
  * Too many deviating chromosomes means a technical problem, not biology: QC fails and nothing is flagged.
  * X and Y are NOT assessed: the platform never infers sex, and without sex a sex-chromosome dosage cannot be read. They are
    reported as unanalysed with that reason. The mitochondrial genome and unplaced contigs are unanalysed too.

What it cannot do: segmental (sub-chromosomal) changes, balanced rearrangements, triploidy (all ratios stay at 1.0), and
low-level mosaic aneuploidy whose ratio change is below the threshold.
"""

from __future__ import annotations

import statistics
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import common

LIMITATIONS = (
    "Screen only: whole-chromosome dosage from read counts; confirm any flag by karyotype or chromosomal microarray.",
    "Sex chromosomes are not assessed: the platform never infers sex.",
    "Not detectable: segmental changes, balanced rearrangements, triploidy, and mosaic aneuploidy below the threshold.",
    "Read counts from samtools idxstats include duplicate and low-mapping-quality reads; GC bias is not corrected.",
    "Requires WGS; exome and panel data are refused.",
    "Synthetic-data engineering tests only; no analytical validation against karyotyped samples exists.",
    common.REGISTRY_NOTE,
)
NO_BASELINE_LIMITATION = (
    "No euploid-control baseline was supplied: ratios are length-normalised only, so per-chromosome mappability and GC "
    "differences remain and can mimic or mask a dosage change."
)


@dataclass(frozen=True)
class AneuploidyConfig:
    """Every field is required. ``threshold_source`` names who set the numbers (e.g. a laboratory SOP); the engine supplies none."""

    deviation_threshold: float
    min_autosomal_mapped_reads: int
    max_deviating_chromosomes: int
    threshold_source: str

    def __post_init__(self) -> None:
        if not 0.0 < self.deviation_threshold < 1.0:
            raise ValueError("deviation_threshold must be within (0, 1)")
        if self.min_autosomal_mapped_reads < 1 or self.max_deviating_chromosomes < 0:
            raise ValueError("min_autosomal_mapped_reads >= 1 and max_deviating_chromosomes >= 0 are required")
        if not self.threshold_source.strip():
            raise ValueError("threshold_source must name where the thresholds come from")


@dataclass(frozen=True)
class IdxstatsRow:
    name: str
    length: int
    mapped: int
    unmapped: int


def parse_idxstats(text: str) -> List[IdxstatsRow]:
    """Rows of ``samtools idxstats`` output (name, length, mapped, unmapped; tab-separated). Raises on any malformed line."""
    rows = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        cols = line.split("\t")
        if len(cols) != 4:
            raise common.GenomeWideRefusal([f"idxstats_malformed:line{line_no}"])
        try:
            length, mapped, unmapped = int(cols[1]), int(cols[2]), int(cols[3])
        except ValueError as exc:
            raise common.GenomeWideRefusal([f"idxstats_not_integer:line{line_no}"]) from exc
        if min(length, mapped, unmapped) < 0:
            raise common.GenomeWideRefusal([f"idxstats_negative:line{line_no}"])
        rows.append(IdxstatsRow(cols[0], length, mapped, unmapped))
    if not rows:
        raise common.GenomeWideRefusal(["idxstats_empty"])
    return rows


def _autosome_rows(rows: Sequence[IdxstatsRow], assembly: str) -> Tuple[Dict[str, IdxstatsRow], List[Dict[str, str]]]:
    common.check_assembly(assembly)
    common.naming_style([r.name for r in rows if r.name != "*"])
    lengths = common.AUTOSOME_LENGTHS[assembly]
    autos: Dict[str, IdxstatsRow] = {}
    unanalysed: List[Dict[str, str]] = []
    problems: List[str] = []
    for r in rows:
        c = common.canonical_chrom(r.name)
        if r.name == "*":
            continue
        if c in common.SEX_CHROMOSOMES:
            unanalysed.append({"chrom": r.name, "reason": "not assessed: the platform never infers sex"})
        elif c in common.MITOCHONDRIAL:
            unanalysed.append(
                {"chrom": r.name, "reason": "not applicable: mitochondrial copy number is not chromosome dosage"}
            )
        elif c in lengths:
            if r.length != lengths[c]:
                problems.append(f"chromosome_length_contradicts_{assembly}:{r.name}={r.length}")
            if c in autos:
                problems.append(f"chromosome_listed_twice:{r.name}")
            autos[c] = r
        else:
            unanalysed.append({"chrom": r.name, "reason": "not a primary chromosome"})
    missing = [c for c in common.AUTOSOMES if c not in autos]
    if missing:
        problems.append("autosomes_missing:" + ",".join(missing))
    if problems:
        raise common.GenomeWideRefusal(problems)
    for sex in common.SEX_CHROMOSOMES:
        if not any(common.canonical_chrom(u["chrom"]) == sex for u in unanalysed):
            unanalysed.append({"chrom": sex, "reason": "not assessed: the platform never infers sex"})
    return autos, unanalysed


def _raw_ratios(autos: Mapping[str, IdxstatsRow]) -> Dict[str, float]:
    dens = {c: r.mapped / r.length for c, r in autos.items()}
    med = statistics.median(dens.values())
    if med <= 0:
        return {}
    return {c: d / med for c, d in dens.items()}


def build_baseline(control_idxstats: Sequence[str], *, assembly: str) -> Dict[str, Any]:
    """Per-autosome mean length-normalised ratio (and SD) across EUPLOID control samples sequenced the same way. The caller
    vouches the controls are euploid; at least 3 are required."""
    if len(control_idxstats) < 3:
        raise common.GenomeWideRefusal(["baseline_needs_at_least_3_controls"])
    per: Dict[str, List[float]] = {c: [] for c in common.AUTOSOMES}
    for text in control_idxstats:
        autos, _ = _autosome_rows(parse_idxstats(text), assembly)
        raw = _raw_ratios(autos)
        if not raw:
            raise common.GenomeWideRefusal(["baseline_control_has_no_reads"])
        for c, ratio in raw.items():
            per[c].append(ratio)
    return {
        "assembly": assembly,
        "n_controls": len(control_idxstats),
        "mean_ratio": {c: statistics.fmean(v) for c, v in per.items()},
        "sd_ratio": {c: statistics.stdev(v) for c, v in per.items()},
    }


@dataclass
class AneuploidyResult:
    assembly: str
    assay_type: str
    config: Dict[str, Any]
    baseline_used: bool
    qc_verdict: str
    qc_reasons: List[str]
    autosomal_mapped_reads: int
    ratios: Dict[str, float]
    flagged: List[Dict[str, Any]]
    deviating_count: int
    unanalysed: List[Dict[str, str]]
    limitations: List[str] = field(default_factory=lambda: list(LIMITATIONS))

    def to_findings(self) -> List[Dict[str, Any]]:
        if self.qc_verdict != "pass":
            return []
        return [
            common.observation_finding(
                finding_id=f"aneuploidy_screen:{f['chrom']}",
                locus={"chrom": f["chrom"], "assembly": self.assembly, "extent": "whole chromosome"},
                classification="possible whole-chromosome copy-number change -- confirm by karyotype/microarray",
                category="uncertain",
                scheme="read-depth dosage screen (geper/engines/genome_wide/aneuploidy.py)",
                raw_record=dict(f),
                confirm_with="karyotype or chromosomal microarray",
            )
            for f in self.flagged
        ]

    def to_section(self) -> Dict[str, Any]:
        return {
            "analysis": "autosomal_aneuploidy_screen",
            "engine": {"name": common.ENGINE_NAME, "version": common.ENGINE_VERSION, "module": "aneuploidy"},
            "registry_status": common.REGISTRY_STATUS,
            "assembly": self.assembly,
            "assay_type": self.assay_type,
            "parameters": self.config,
            "baseline_used": self.baseline_used,
            "qc": {
                "verdict": self.qc_verdict,
                "reasons": self.qc_reasons,
                "autosomal_mapped_reads": self.autosomal_mapped_reads,
            },
            "ratios": self.ratios,
            "findings": self.to_findings(),
            "unanalysed": self.unanalysed,
            "limitations": list(self.limitations),
        }


def screen(
    idxstats_text: str,
    *,
    assembly: str,
    assay_type: str,
    config: AneuploidyConfig,
    baseline: Optional[Mapping[str, Any]] = None,
) -> AneuploidyResult:
    """Screen one sample. Raises ``GenomeWideRefusal`` for a non-WGS assay, an unsupported or contradicted assembly, mixed
    chromosome naming, missing autosomes or a baseline built for another assembly."""
    if assay_type not in common.ASSAY_TYPES:
        raise common.GenomeWideRefusal([f"assay_type_unknown:{assay_type}"])
    if assay_type != common.ASSAY_WGS:
        raise common.GenomeWideRefusal([f"assay_type_not_supported:{assay_type}:aneuploidy_screen_requires_wgs"])
    autos, unanalysed = _autosome_rows(parse_idxstats(idxstats_text), assembly)
    total = sum(r.mapped for r in autos.values())
    qc_reasons: List[str] = []
    if total < config.min_autosomal_mapped_reads:
        qc_reasons.append(f"autosomal_mapped_reads_below_minimum:{total}<{config.min_autosomal_mapped_reads}")
    ratios: Dict[str, float] = {}
    raw = _raw_ratios(autos)
    if not raw:
        qc_reasons.append("median_autosomal_read_density_zero")
    else:
        if baseline is not None:
            if baseline.get("assembly") != assembly:
                raise common.GenomeWideRefusal(["baseline_assembly_mismatch"])
            means = baseline.get("mean_ratio") or {}
            ratios = {c: raw[c] / float(means[c]) for c in common.AUTOSOMES}
        else:
            ratios = dict(raw)
    deviating = [c for c in common.AUTOSOMES if c in ratios and abs(ratios[c] - 1.0) > config.deviation_threshold]
    if len(deviating) > config.max_deviating_chromosomes:
        qc_reasons.append(
            f"too_many_deviating_chromosomes:{len(deviating)}>{config.max_deviating_chromosomes}:likely_technical"
        )
    qc_verdict = "fail" if qc_reasons else "pass"
    flagged = []
    if qc_verdict == "pass":
        for c in deviating:
            flagged.append(
                {
                    "chrom": autos[c].name,
                    "ratio": round(ratios[c], 4),
                    "estimated_copies": round(2.0 * ratios[c], 2),
                    "direction": "gain" if ratios[c] > 1.0 else "loss",
                    "threshold": config.deviation_threshold,
                }
            )
    limitations = list(LIMITATIONS) + ([] if baseline is not None else [NO_BASELINE_LIMITATION])
    return AneuploidyResult(
        assembly=assembly,
        assay_type=assay_type,
        config=asdict(config),
        baseline_used=baseline is not None,
        qc_verdict=qc_verdict,
        qc_reasons=qc_reasons,
        autosomal_mapped_reads=total,
        ratios={autos[c].name: round(v, 6) for c, v in ratios.items()},
        flagged=flagged,
        deviating_count=len(deviating),
        unanalysed=unanalysed,
        limitations=limitations,
    )
