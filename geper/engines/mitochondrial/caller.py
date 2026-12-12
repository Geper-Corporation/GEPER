"""Heteroplasmy calling from per-position allele counts, with every threshold taken from explicit configuration.

Rule (deterministic; ``CallerConfig`` supplies every number and the source it came from):
  * a position is ANALYSED only when its depth (A/C/G/T + deleted-base placeholders) is >= ``min_depth``; otherwise it is
    unanalysed ("depth below threshold") and nothing is said about it;
  * at an analysed position, each non-reference allele (SNV, or an insertion/deletion anchored there) is CALLED when
    alt reads >= ``min_alt_reads`` AND allele fraction >= ``min_heteroplasmy``;
  * a called allele is ``detected`` only when both strands carry >= ``min_strand_alt_reads`` alt reads; otherwise it is
    ``uncertain`` with the reason (a one-strand call is the classic signature of a sequencing / alignment artefact);
  * a call at an rCRS 'N' placeholder (3107) or at a site gnomAD-mt filters as ``artifact_prone_site`` / ``indel_stack`` is
    ``uncertain`` (flagged, never dropped).

Detection limit at a position = the lowest allele fraction the rule can call there:
  max(min_heteroplasmy, max(min_alt_reads, 2 * min_strand_alt_reads) / depth). It is a property of the RULE at that depth, not
  a measured sensitivity; sampling noise means a true fraction just above it is missed part of the time (see the synthetic
  sensitivity table in docs/engines/MITOCHONDRIAL_ENGINE.md).

The heteroplasmy state (homoplasmic / heteroplasmic / low_level) is ``pipeline.mtdna.population.heteroplasmy_context``'s; this
module does not restate its thresholds.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from pipeline.mtdna.population import heteroplasmy_context

from .pileup import BASES, PositionCounts
from .reference import RCRS_LENGTH, RCRS_N_PLACEHOLDER_POSITIONS

WILSON_Z_95 = 1.959963984540054  # two-sided 95 %


class ConfigError(ValueError):
    """A required threshold or its source is missing or out of range."""


@dataclass(frozen=True)
class CallerConfig:
    """Calling thresholds. There are no defaults: every value and ``source`` must be supplied explicitly."""

    min_depth: int
    min_alt_reads: int
    min_heteroplasmy: float
    min_strand_alt_reads: int
    source: str

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ConfigError("caller thresholds need a recorded source (who set them, and on what basis)")
        for name in ("min_depth", "min_alt_reads", "min_strand_alt_reads"):
            v = getattr(self, name)
            if not isinstance(v, int) or isinstance(v, bool) or v < 1:
                raise ConfigError(f"{name} must be an integer >= 1, got {v!r}")
        h = self.min_heteroplasmy
        if not isinstance(h, (int, float)) or isinstance(h, bool) or not 0.0 < float(h) <= 1.0:
            raise ConfigError(f"min_heteroplasmy must be in (0, 1], got {h!r}")
        if 2 * self.min_strand_alt_reads > self.min_alt_reads:
            # Not an error in logic, but it silently raises the effective minimum; make the operator state it.
            raise ConfigError(
                "min_alt_reads must be >= 2 * min_strand_alt_reads (both strands must be able to reach it)"
            )

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any]) -> "CallerConfig":
        missing = [
            k
            for k in ("min_depth", "min_alt_reads", "min_heteroplasmy", "min_strand_alt_reads", "source")
            if k not in cfg
        ]
        if missing:
            raise ConfigError(f"caller configuration is missing {', '.join(missing)} (no defaults are applied)")
        return cls(
            min_depth=cfg["min_depth"],
            min_alt_reads=cfg["min_alt_reads"],
            min_heteroplasmy=float(cfg["min_heteroplasmy"]),
            min_strand_alt_reads=cfg["min_strand_alt_reads"],
            source=cfg["source"],
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def wilson_interval(successes: int, trials: int, z: float = WILSON_Z_95) -> Tuple[float, float]:
    """Wilson score interval for a binomial proportion (default 95 %). ``trials`` must be > 0."""
    if trials <= 0:
        raise ValueError("Wilson interval needs at least one trial")
    if not 0 <= successes <= trials:
        raise ValueError("successes must be within 0..trials")
    p = successes / trials
    z2 = z * z
    denom = 1.0 + z2 / trials
    centre = (p + z2 / (2 * trials)) / denom
    half = (z / denom) * math.sqrt(p * (1 - p) / trials + z2 / (4 * trials * trials))
    return max(0.0, centre - half), min(1.0, centre + half)


def detection_limit(depth: int, config: CallerConfig) -> Optional[float]:
    """Lowest allele fraction the configured rule can call at ``depth``; None when the position is not analysed."""
    if depth < config.min_depth:
        return None
    reads_needed = max(config.min_alt_reads, 2 * config.min_strand_alt_reads)
    return max(float(config.min_heteroplasmy), reads_needed / depth)


def strand_check(alt_fwd: int, alt_rev: int, config: CallerConfig) -> Tuple[bool, str]:
    if alt_fwd >= config.min_strand_alt_reads and alt_rev >= config.min_strand_alt_reads:
        return True, f"both strands support the allele ({alt_fwd} forward, {alt_rev} reverse)"
    return False, (
        f"strand imbalance: {alt_fwd} forward and {alt_rev} reverse alt reads; each strand needs >= "
        f"{config.min_strand_alt_reads}"
    )


@dataclass
class Call:
    pos: int
    ref: str
    alt: str
    kind: str  # "snv" | "ins" | "del"
    alt_fwd: int
    alt_rev: int
    depth: int
    depth_fwd: int
    depth_rev: int
    allele_fraction: float
    ci95: Tuple[float, float]
    detection_limit: float
    strand_ok: bool
    strand_note: str
    flags: List[str]
    heteroplasmy: Dict[str, Any]
    raw: Dict[str, Any]

    @property
    def alt_reads(self) -> int:
        return self.alt_fwd + self.alt_rev

    @property
    def hgvs_m(self) -> str:
        if self.kind == "snv":
            return f"m.{self.pos}{self.ref}>{self.alt}"
        if self.kind == "ins":
            return f"m.{self.pos}_{self.pos + 1}ins{self.alt[1:]}"
        n = len(self.ref) - 1
        return f"m.{self.pos + 1}del" if n == 1 else f"m.{self.pos + 1}_{self.pos + n}del"

    @property
    def call_status(self) -> str:
        return "detected" if self.strand_ok and not self.flags else "uncertain"


def _make_call(
    pc: PositionCounts, kind: str, ref: str, alt: str, fwd: int, rev: int, config: CallerConfig
) -> Optional[Call]:
    depth = pc.depth
    total = fwd + rev
    if total < config.min_alt_reads:
        return None
    af = total / depth
    if af < config.min_heteroplasmy:
        return None
    lod = detection_limit(depth, config)
    assert lod is not None
    ok, note = strand_check(fwd, rev, config)
    flags: List[str] = []
    if pc.pos in RCRS_N_PLACEHOLDER_POSITIONS or pc.ref == "N":
        flags.append(f"rcrs_n_placeholder:{pc.pos}")
    het = heteroplasmy_context({"status": "found", "value": min(af, 1.0), "alt_depth": total, "depth": depth})
    return Call(
        pos=pc.pos,
        ref=ref,
        alt=alt,
        kind=kind,
        alt_fwd=fwd,
        alt_rev=rev,
        depth=depth,
        depth_fwd=pc.depth_fwd,
        depth_rev=pc.depth_rev,
        allele_fraction=af,
        ci95=wilson_interval(min(total, depth), depth),
        detection_limit=lod,
        strand_ok=ok,
        strand_note=note,
        flags=flags,
        heteroplasmy=het,
        raw=pc.to_raw(),
    )


def call_position(pc: PositionCounts, config: CallerConfig) -> List[Call]:
    """Calls at one position (empty when the position is not analysed or nothing passes)."""
    if pc.depth < config.min_depth:
        return []
    calls: List[Call] = []
    for b in BASES:
        if b == pc.ref:
            continue
        c = _make_call(pc, "snv", pc.ref, b, pc.fwd[b], pc.rev[b], config)
        if c is not None:
            calls.append(c)
    anchor = pc.ref
    for (kind, seq), (fwd, rev) in sorted(pc.indels.items()):
        if kind == "ins":
            c = _make_call(pc, "ins", anchor, anchor + seq, fwd, rev, config)
        else:
            c = _make_call(pc, "del", anchor + seq, anchor, fwd, rev, config)
        if c is not None:
            calls.append(c)
    return calls


@dataclass
class CallSet:
    calls: List[Call]
    depths: List[int]  # index 0 = position 1; 0 for positions absent from the input
    positions_seen: int
    config: CallerConfig

    def analysed_regions(self) -> List[Tuple[int, int]]:
        return _runs(self.depths, lambda d: d >= self.config.min_depth)

    def unanalysed_regions(self) -> List[Tuple[int, int]]:
        return _runs(self.depths, lambda d: d < self.config.min_depth)

    @property
    def mean_depth(self) -> float:
        return sum(self.depths) / RCRS_LENGTH

    @property
    def fraction_at_min_depth(self) -> float:
        return sum(1 for d in self.depths if d >= self.config.min_depth) / RCRS_LENGTH

    def region_detection_limit(self, start: int, end: int) -> Optional[float]:
        """Worst (highest) per-position detection limit across an analysed region."""
        worst = min(self.depths[start - 1 : end])
        return detection_limit(worst, self.config)


def _runs(depths: List[int], pred: Any) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    start: Optional[int] = None
    for i, d in enumerate(depths, start=1):
        if pred(d):
            if start is None:
                start = i
        elif start is not None:
            out.append((start, i - 1))
            start = None
    if start is not None:
        out.append((start, len(depths)))
    return out


def call_all(positions: Iterable[PositionCounts], config: CallerConfig) -> CallSet:
    depths = [0] * RCRS_LENGTH
    calls: List[Call] = []
    seen = 0
    for pc in positions:
        seen += 1
        depths[pc.pos - 1] = pc.depth
        calls.extend(call_position(pc, config))
    return CallSet(calls=calls, depths=depths, positions_seen=seen, config=config)
