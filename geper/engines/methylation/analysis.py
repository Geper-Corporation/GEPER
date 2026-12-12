"""Region-level methylation: aggregation of CpG observations into laboratory regions, comparison with reference ranges.

Rules (ruleset ``geper-methylation-region-range/1``)
  * A sequencing CpG counts as covered when its depth (methylated + unmethylated, after optional strand merging) is
    >= ``min_cpg_depth``. An array probe counts as covered when it has a beta value.
  * A region is analysed only when it has >= ``min_cpgs_per_region`` covered CpGs; otherwise it is unanalysed with a reason.
    If either parameter is not configured, no region is analysed.
  * Region methylation fraction: sequencing = sum(methylated) / sum(depth) over covered CpGs (coverage-weighted);
    arrays = arithmetic mean of beta over covered probes. Computed exactly (``fractions.Fraction``).
  * Comparison with the laboratory range is inclusive: lower <= fraction <= upper is within range. Below = hypomethylation,
    above = hypermethylation.
  * Outside range -> finding ``detected``; category ``uncertain`` unless the range row is ``validated=yes``, in which case
    the classification and category are copied from that row.
  * Within range -> no finding if the range is validated; otherwise an ``uncertain``/``unclassified`` observation (an
    unvalidated range cannot support a normal result).
  * No range for the region -> an ``uncertain``/``unclassified`` observation. Never benign, never negative.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .model import INTERPRETATION_SCHEME, RULESET_VERSION, CpGSite, canonical_chrom
from .regions import ReferenceRange, Region

ANALYSED = "analysed"
WITHIN = "within_range"
BELOW = "below_range"
ABOVE = "above_range"
NO_RANGE = "no_reference_range"


class RegionIndex:
    """Interval lookup by canonical chromosome. Handles overlapping regions."""

    def __init__(self, regions: Iterable[Region]) -> None:
        self.regions: List[Region] = list(regions)
        by_chrom: Dict[str, List[int]] = {}
        for i, r in enumerate(self.regions):
            by_chrom.setdefault(r.key_chrom, []).append(i)
        self._starts: Dict[str, List[int]] = {}
        self._idx: Dict[str, List[int]] = {}
        self._maxend: Dict[str, List[int]] = {}
        for chrom, idxs in by_chrom.items():
            idxs.sort(key=lambda i: (self.regions[i].start0, self.regions[i].end0))
            self._idx[chrom] = idxs
            self._starts[chrom] = [self.regions[i].start0 for i in idxs]
            running, maxend = -1, []
            for i in idxs:
                running = max(running, self.regions[i].end0)
                maxend.append(running)
            self._maxend[chrom] = maxend
        self._canon_cache: Dict[str, str] = {}

    def canon(self, chrom: str) -> str:
        c = self._canon_cache.get(chrom)
        if c is None:
            c = canonical_chrom(chrom)
            self._canon_cache[chrom] = c
        return c

    def lookup(self, chrom: str, pos0: int) -> List[int]:
        c = self.canon(chrom)
        starts = self._starts.get(c)
        if starts is None:
            return []
        j = bisect_right(starts, pos0) - 1
        out: List[int] = []
        idxs, maxend = self._idx[c], self._maxend[c]
        while j >= 0 and maxend[j] > pos0:
            r = self.regions[idxs[j]]
            if r.start0 <= pos0 < r.end0:
                out.append(idxs[j])
            j -= 1
        return out


@dataclass
class RegionAccumulator:
    counts: Dict[Tuple[int, str], List[int]] = field(
        default_factory=dict
    )  # (pos0, strand) -> [methylated, unmethylated]
    betas: List[Fraction] = field(default_factory=list)


def accumulate(sites: Iterable[CpGSite], index: RegionIndex) -> List[RegionAccumulator]:
    """Assign observations to regions; observations sharing (pos0, strand) within a region are summed (strand merging)."""
    accs = [RegionAccumulator() for _ in index.regions]
    for s in sites:
        hits = index.lookup(s.chrom, s.pos0)
        if not hits:
            continue
        for i in hits:
            a = accs[i]
            if s.beta is not None:
                a.betas.append(Fraction(repr(s.beta)))
                continue
            key = (s.pos0, s.strand)
            cur = a.counts.get(key)
            if cur is None:
                a.counts[key] = [s.methylated, s.unmethylated]
            else:
                cur[0] += s.methylated
                cur[1] += s.unmethylated
    return accs


@dataclass(frozen=True)
class RegionMeasurement:
    region: Region
    is_array: bool
    cpgs_reported: int
    cpgs_covered: int
    reads_methylated: int  # over covered CpGs (0 for arrays)
    reads_total: int  # over covered CpGs (0 for arrays)
    depth_sum_reported: int  # over all reported CpGs (for mean depth)
    fraction: Optional[Fraction]
    unanalysed_reason: Optional[str]

    @property
    def analysed(self) -> bool:
        return self.unanalysed_reason is None


def weighted_fraction(counts: Iterable[Tuple[int, int]]) -> Optional[Fraction]:
    """sum(methylated) / sum(methylated + unmethylated); None when there is no coverage."""
    m = t = 0
    for mm, uu in counts:
        m += mm
        t += mm + uu
    return Fraction(m, t) if t > 0 else None


def measure_region(
    region: Region,
    acc: RegionAccumulator,
    *,
    is_array: bool,
    min_cpg_depth: Optional[int],
    min_cpgs_per_region: Optional[int],
) -> RegionMeasurement:
    if is_array:
        reported = covered = len(acc.betas)
        depth_sum = 0
        m = t = 0
        frac: Optional[Fraction] = sum(acc.betas, Fraction(0)) / covered if covered else None
    else:
        reported = len(acc.counts)
        depth_sum = sum(mm + uu for mm, uu in acc.counts.values())
        if min_cpg_depth is None:
            cov: List[Tuple[int, int]] = []
        else:
            cov = [(mm, uu) for mm, uu in acc.counts.values() if mm + uu >= min_cpg_depth]
        covered = len(cov)
        m = sum(x[0] for x in cov)
        t = sum(x[0] + x[1] for x in cov)
        frac = weighted_fraction(cov)
    reason: Optional[str] = None
    if min_cpgs_per_region is None or (not is_array and min_cpg_depth is None):
        reason = "analysis_parameters_not_configured:min_cpg_depth/min_cpgs_per_region"
    elif covered < min_cpgs_per_region:
        unit = "probes_with_beta" if is_array else f"cpgs_at_depth>={min_cpg_depth}"
        reason = f"insufficient_coverage:{covered}_{unit}<{min_cpgs_per_region}"
    return RegionMeasurement(
        region, is_array, reported, covered, m, t, depth_sum, frac if reason is None else None, reason
    )


def compare(fraction: Fraction, rng: ReferenceRange) -> str:
    if fraction < rng.lower:
        return BELOW
    if fraction > rng.upper:
        return ABOVE
    return WITHIN


def fraction_text(f: Optional[Fraction]) -> Optional[str]:
    return None if f is None else f"{float(f):.6f}"


def measurement_record(m: RegionMeasurement) -> Dict[str, Any]:
    r = m.region
    rec: Dict[str, Any] = {
        "region_id": r.region_id,
        "chrom": r.chrom,
        "start0": r.start0,
        "end0": r.end0,
        "expected_cpgs": r.expected_cpgs,
        "cpgs_reported": m.cpgs_reported,
        "cpgs_covered": m.cpgs_covered,
        "methylation_fraction": fraction_text(m.fraction),
        "methylation_fraction_exact": None
        if m.fraction is None
        else f"{m.fraction.numerator}/{m.fraction.denominator}",
        "fraction_method": "mean_beta" if m.is_array else "coverage_weighted",
    }
    if not m.is_array:
        rec["reads_methylated"] = m.reads_methylated
        rec["reads_total"] = m.reads_total
    return rec


def region_finding(
    m: RegionMeasurement,
    rng: Optional[ReferenceRange],
    *,
    assembly: str,
    range_evidence: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """The finding for an analysed region, or None (within a validated range)."""
    assert m.fraction is not None
    r = m.region
    raw = measurement_record(m)
    locus = {
        "chrom": r.chrom,
        "start": r.start0,
        "end": r.end0,
        "coordinate_system": "0-based half-open",
        "region_id": r.region_id,
        "assembly": assembly,
    }
    if rng is None:
        raw["comparison"] = NO_RANGE
        call_status = "uncertain"
        classification = "methylation observation (no laboratory reference range supplied)"
        category = "unclassified"
        evidence: List[Dict[str, Any]] = []
    else:
        cmp = compare(m.fraction, rng)
        raw.update(
            {
                "comparison": cmp,
                "range_lower": rng.lower_text,
                "range_upper": rng.upper_text,
                "range_source": rng.source,
                "range_n_controls": rng.n_controls,
                "range_validated": rng.validated,
            }
        )
        evidence = [dict(range_evidence)] if range_evidence else []
        if cmp == WITHIN:
            if rng.validated:
                return None
            call_status = "uncertain"
            classification = "methylation within laboratory reference range (range not validated for interpretation)"
            category = "unclassified"
        else:
            call_status = "detected"
            direction = "hypomethylation" if cmp == BELOW else "hypermethylation"
            if rng.validated:
                classification = str(rng.hypo_classification if cmp == BELOW else rng.hyper_classification)
                category = str(rng.hypo_category if cmp == BELOW else rng.hyper_category)
            else:
                classification = f"abnormal methylation ({direction}) outside laboratory reference range"
                category = "uncertain"
    return {
        "finding_id": f"methylation:{r.region_id}",
        "locus": locus,
        "call_status": call_status,
        "interpretation": {
            "scheme": INTERPRETATION_SCHEME,
            "classification": classification,
            "category": category,
            "ruleset": RULESET_VERSION,
        },
        "evidence": evidence,
        "raw_record": raw,
    }
