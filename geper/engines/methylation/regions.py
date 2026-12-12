"""Laboratory-supplied region sets and reference ranges. Nothing here contains clinical coordinates or ranges.

Both files are configuration from the laboratory. A malformed line refuses the whole file (a partially read configuration
would silently drop a region), and the declared assembly must equal the run's assembly.

Region set (BED-like, tab-separated)::

    #assembly=GRCh38            required
    #region_set_id=...          optional, recorded as provenance
    #version=...                optional, recorded as provenance
    chrom  start(0-based)  end  region_id  [expected_cpgs]

``expected_cpgs`` is the number of CpGs the laboratory expects in the region on the reference (it is not derivable from
the call file). When it is absent for a sequencing assay, the target-coverage QC metric cannot be computed.

Reference ranges (tab-separated, header row required)::

    #assembly=GRCh38            required
    #range_set_id=... #version=... #assay=...    optional (assay, when given, must match the run)
    region_id lower upper source n_controls validated hypo_classification hypo_category hyper_classification hyper_category

``lower``/``upper`` are methylation fractions in [0, 1], inclusive bounds. ``validated`` is ``yes`` or ``no``. Only a
``yes`` row may carry classifications; its categories must be one of positive / uncertain / benign / unclassified.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Dict, List, Optional, Tuple

from .model import (
    MethylationInputError,
    canonical_chrom,
    check_position,
    iter_lines,
    read_header_directives,
)

CATEGORIES: Tuple[str, ...] = ("positive", "uncertain", "benign", "unclassified")

RANGE_COLUMNS: Tuple[str, ...] = (
    "region_id",
    "lower",
    "upper",
    "source",
    "n_controls",
    "validated",
    "hypo_classification",
    "hypo_category",
    "hyper_classification",
    "hyper_category",
)


@dataclass(frozen=True)
class Region:
    region_id: str
    chrom: str
    start0: int
    end0: int
    expected_cpgs: Optional[int]

    @property
    def key_chrom(self) -> str:
        return canonical_chrom(self.chrom)


@dataclass(frozen=True)
class RegionSet:
    regions: Tuple[Region, ...]
    assembly: str
    directives: Dict[str, str]


@dataclass(frozen=True)
class ReferenceRange:
    region_id: str
    lower: Fraction
    upper: Fraction
    lower_text: str
    upper_text: str
    source: str
    n_controls: int
    validated: bool
    hypo_classification: Optional[str]
    hypo_category: Optional[str]
    hyper_classification: Optional[str]
    hyper_category: Optional[str]


@dataclass(frozen=True)
class RangeSet:
    ranges: Dict[str, ReferenceRange]
    assembly: str
    directives: Dict[str, str]


def _declared_assembly(path: str, directives: Dict[str, str], run_assembly: str, what: str) -> str:
    declared = directives.get("assembly")
    if declared is None:
        raise MethylationInputError(f"{what}_assembly_not_declared: add a '#assembly=GRCh37|GRCh38' header line")
    if declared != run_assembly:
        raise MethylationInputError(f"assembly_mismatch:{what} declares {declared}, run declares {run_assembly}")
    return declared


def parse_region_set(path: str, run_assembly: str) -> RegionSet:
    directives = read_header_directives(path)
    assembly = _declared_assembly(path, directives, run_assembly, "region_set")
    regions: List[Region] = []
    ids: set[str] = set()
    for lineno, line in iter_lines(path):
        if line == "" or line.startswith("#") or line.startswith("track ") or line.startswith("browser "):
            continue
        f = line.split("\t")
        if len(f) not in (4, 5):
            raise MethylationInputError(f"region_set_malformed:line {lineno}: expected 4 or 5 columns, found {len(f)}")
        chrom, rid = f[0].strip(), f[3].strip()
        try:
            start0, end0 = int(f[1]), int(f[2])
            expected = int(f[4]) if len(f) == 5 and f[4].strip() not in ("", ".") else None
        except ValueError:
            raise MethylationInputError(f"region_set_malformed:line {lineno}: non-integer coordinate") from None
        if chrom == "" or rid == "" or start0 < 0 or end0 <= start0 or (expected is not None and expected < 1):
            raise MethylationInputError(f"region_set_malformed:line {lineno}: empty name or invalid interval")
        if rid in ids:
            raise MethylationInputError(f"region_set_malformed:line {lineno}: duplicate region_id {rid}")
        check_position(assembly, chrom, end0, f"region {rid}")
        ids.add(rid)
        regions.append(Region(rid, chrom, start0, end0, expected))
    if not regions:
        raise MethylationInputError("region_set_empty")
    return RegionSet(tuple(regions), assembly, directives)


def _fraction(text: str, lineno: int, name: str) -> Fraction:
    try:
        d = Decimal(text)
    except InvalidOperation:
        raise MethylationInputError(f"reference_ranges_malformed:line {lineno}: {name} not a number") from None
    if not d.is_finite() or d < 0 or d > 1:
        raise MethylationInputError(f"reference_ranges_malformed:line {lineno}: {name} not in [0, 1]")
    return Fraction(d)


def _opt(text: str) -> Optional[str]:
    t = text.strip()
    return None if t in ("", ".") else t


def parse_reference_ranges(path: str, run_assembly: str, assay: str) -> RangeSet:
    directives = read_header_directives(path)
    assembly = _declared_assembly(path, directives, run_assembly, "reference_ranges")
    if "assay" in directives and directives["assay"] != assay:
        raise MethylationInputError(
            f"reference_ranges_assay_mismatch: file is for {directives['assay']}, run is {assay}"
        )
    ranges: Dict[str, ReferenceRange] = {}
    header_seen = False
    for lineno, line in iter_lines(path):
        if line == "" or line.startswith("#"):
            continue
        f = line.split("\t")
        if not header_seen:
            if tuple(c.strip() for c in f) != RANGE_COLUMNS:
                raise MethylationInputError(
                    "reference_ranges_malformed: header row must be " + "\t".join(RANGE_COLUMNS)
                )
            header_seen = True
            continue
        if len(f) != len(RANGE_COLUMNS):
            raise MethylationInputError(
                f"reference_ranges_malformed:line {lineno}: expected {len(RANGE_COLUMNS)} columns, found {len(f)}"
            )
        rid, source = f[0].strip(), f[3].strip()
        lower, upper = _fraction(f[1].strip(), lineno, "lower"), _fraction(f[2].strip(), lineno, "upper")
        try:
            n_controls = int(f[4])
        except ValueError:
            raise MethylationInputError(
                f"reference_ranges_malformed:line {lineno}: n_controls not an integer"
            ) from None
        validated_text = f[5].strip().lower()
        if rid == "" or source == "" or n_controls < 1 or lower > upper or validated_text not in ("yes", "no"):
            raise MethylationInputError(
                f"reference_ranges_malformed:line {lineno}: empty region_id/source, n_controls < 1, lower > upper, "
                "or validated not yes/no"
            )
        if rid in ranges:
            raise MethylationInputError(f"reference_ranges_malformed:line {lineno}: duplicate region_id {rid}")
        hypo_c, hypo_k, hyper_c, hyper_k = _opt(f[6]), _opt(f[7]), _opt(f[8]), _opt(f[9])
        validated = validated_text == "yes"
        if validated:
            if None in (hypo_c, hypo_k, hyper_c, hyper_k) or hypo_k not in CATEGORIES or hyper_k not in CATEGORIES:
                raise MethylationInputError(
                    f"reference_ranges_malformed:line {lineno}: a validated range needs hypo/hyper classifications and "
                    f"categories in {CATEGORIES}"
                )
        elif any(x is not None for x in (hypo_c, hypo_k, hyper_c, hyper_k)):
            raise MethylationInputError(
                f"reference_ranges_malformed:line {lineno}: an unvalidated range may not carry a clinical classification"
            )
        ranges[rid] = ReferenceRange(
            rid,
            lower,
            upper,
            f[1].strip(),
            f[2].strip(),
            source,
            n_controls,
            validated,
            hypo_c,
            hypo_k,
            hyper_c,
            hyper_k,
        )
    if not header_seen:
        raise MethylationInputError("reference_ranges_malformed: no header row")
    return RangeSet(ranges, assembly, directives)
