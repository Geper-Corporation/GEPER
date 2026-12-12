"""Synthetic chrM pileups for engineering tests and the limit-of-detection benchmark. NOT patient data, NOT truth material.

Writes text in the ``samtools mpileup`` single-sample format (including ``^``+mapq, ``$`` and indel tokens) from declared counts,
so tests exercise the real parser. Everything is deterministic: random draws use ``random.Random(seed)``.

The sensitivity it measures is that of the calling RULE under an idealised binomial read-sampling model with uniform
sequencing error. Real data add NUMTs, alignment artefacts, PCR/library bias and strand-specific errors; this model has none,
so the numbers are an upper bound for the rule, not an analytical sensitivity.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .caller import CallerConfig, call_position
from .pileup import BASES, PositionCounts, parse_bases
from .reference import RCRS_LENGTH


@dataclass
class SiteSpec:
    """Read composition at one position. ``alleles``: base -> (forward, reverse) reads, ref included."""

    alleles: Dict[str, Tuple[int, int]] = field(default_factory=dict)
    deleted: Tuple[int, int] = (0, 0)  # reads showing '*' / '#'
    indels: Dict[Tuple[str, str], Tuple[int, int]] = field(default_factory=dict)  # (ins|del, SEQ) -> (fwd, rev)


def render_line(contig: str, pos: int, ref: str, site: SiteSpec) -> str:
    """One mpileup line. Indel tokens are attached to reference-matching reads of the same strand."""
    ref = ref.upper()
    fwd_syms: List[str] = []
    rev_syms: List[str] = []
    for b, (f, r) in sorted(site.alleles.items()):
        if b == ref:
            fwd_syms.extend("." * f)
            rev_syms.extend("," * r)
        else:
            fwd_syms.extend(b.upper() * f)
            rev_syms.extend(b.lower() * r)
    fwd_syms.extend("*" * site.deleted[0])
    rev_syms.extend("#" * site.deleted[1])
    for (kind, seq), (f, r) in sorted(site.indels.items()):
        sign = "+" if kind == "ins" else "-"
        for syms, n, s in ((fwd_syms, f, seq.upper()), (rev_syms, r, seq.lower())):
            ref_char = "." if syms is fwd_syms else ","
            idx = [i for i, c in enumerate(syms) if c == ref_char]
            if len(idx) < n:
                raise ValueError(f"not enough reference reads at {pos} to carry {n} indel tokens")
            for i in idx[:n]:
                syms[i] = syms[i] + f"{sign}{len(s)}{s}"
    syms = fwd_syms + rev_syms
    if not syms:
        return f"{contig}\t{pos}\t{ref}\t0\t*\t*"
    syms[0] = "^]" + syms[0]  # a read starting here (mapq ']' = 60)
    syms[-1] = syms[-1] + "$"  # a read ending here
    bases = "".join(syms)
    return f"{contig}\t{pos}\t{ref}\t{len(syms)}\t{bases}\t{'I' * len(syms)}"


def split_strands(n: int) -> Tuple[int, int]:
    return n // 2, n - n // 2


def uniform_site(ref: str, depth: int) -> SiteSpec:
    if ref.upper() not in BASES:  # rCRS 'N' placeholder: reads carry a deletion there
        return SiteSpec(deleted=split_strands(depth))
    return SiteSpec(alleles={ref.upper(): split_strands(depth)})


def het_site(ref: str, alt: str, depth: int, alt_reads: int, strands: Optional[Tuple[int, int]] = None) -> SiteSpec:
    alt_split = strands if strands is not None else split_strands(alt_reads)
    ref_split = split_strands(depth - sum(alt_split))
    alleles = {ref.upper(): ref_split, alt.upper(): alt_split} if ref_split != (0, 0) else {alt.upper(): alt_split}
    return SiteSpec(alleles=alleles)


def write_pileup(
    path: str,
    sequence: str,
    *,
    contig: str = "chrM",
    depth: int,
    sites: Optional[Mapping[int, SiteSpec]] = None,
    depth_overrides: Optional[Iterable[Tuple[int, int, int]]] = None,
    omit: Iterable[Tuple[int, int]] = (),
    error_rate: float = 0.0,
    seed: int = 0,
) -> None:
    """Write a whole-chrM pileup. ``depth_overrides``: (start, end, depth) runs; ``omit``: (start, end) runs absent from the
    file (as samtools omits zero-coverage positions without -a); ``error_rate``: per-read probability of a uniformly chosen
    wrong base (forward/reverse at random)."""
    assert len(sequence) == RCRS_LENGTH
    sites = dict(sites or {})
    over: Dict[int, int] = {}
    for start, end, d in depth_overrides or ():
        for p in range(start, end + 1):
            over[p] = d
    skip = {p for start, end in omit for p in range(start, end + 1)}
    rng = random.Random(seed)
    with open(path, "w", encoding="ascii") as fh:
        for pos in range(1, RCRS_LENGTH + 1):
            if pos in skip:
                continue
            ref = sequence[pos - 1]
            if pos in sites:
                site = sites[pos]
            else:
                d = over.get(pos, depth)
                site = uniform_site(ref, d)
                if error_rate and ref in BASES and d:
                    site = _with_errors(ref, d, error_rate, rng)
            fh.write(render_line(contig, pos, ref, site) + "\n")


def _with_errors(ref: str, depth: int, error_rate: float, rng: random.Random) -> SiteSpec:
    n_err = rng.binomialvariate(depth, error_rate)
    alleles: Dict[str, List[int]] = {b: [0, 0] for b in BASES}
    others = [b for b in BASES if b != ref]
    for _ in range(n_err):
        alleles[rng.choice(others)][rng.randrange(2)] += 1
    rf, rr = split_strands(depth - n_err)
    alleles[ref][0] += rf
    alleles[ref][1] += rr
    return SiteSpec(alleles={b: (v[0], v[1]) for b, v in alleles.items() if v != [0, 0]})


def sampled_site_calls(
    true_af: float, depth: int, config: CallerConfig, rng: random.Random, *, error_rate: float = 0.0
) -> bool:
    """One synthetic replicate at an A>G site: draw alt reads ~ Binomial(depth, true_af), strands ~ Binomial(alt, 0.5), add
    uniform error; return whether the rule calls the G allele."""
    alt = rng.binomialvariate(depth, true_af)
    errors = rng.binomialvariate(depth - alt, error_rate) if error_rate else 0
    alt_from_error = sum(1 for _ in range(errors) if rng.randrange(3) == 0)
    alt_total = alt + alt_from_error
    fwd = rng.binomialvariate(alt_total, 0.5) if alt_total else 0
    pc = PositionCounts(pos=1000, ref="A")
    pc.fwd["G"], pc.rev["G"] = fwd, alt_total - fwd
    rf, rr = split_strands(depth - alt_total)
    pc.fwd["A"], pc.rev["A"] = rf, rr
    return any(c.alt == "G" for c in call_position(pc, config))


def sensitivity_table(
    afs: Sequence[float],
    depths: Sequence[int],
    config: CallerConfig,
    *,
    replicates: int,
    seed: int,
    error_rate: float = 0.0,
) -> Dict[Tuple[float, int], float]:
    rng = random.Random(seed)
    out: Dict[Tuple[float, int], float] = {}
    for af in afs:
        for d in depths:
            hits = sum(sampled_site_calls(af, d, config, rng, error_rate=error_rate) for _ in range(replicates))
            out[(af, d)] = hits / replicates
    return out


def parse_rendered(line: str) -> PositionCounts:
    """Parse one rendered line back (test convenience)."""
    _c, pos, ref, _d, bases, quals = line.split("\t")
    return parse_bases(int(pos), ref, bases, quals)
