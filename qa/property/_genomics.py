"""Independent ground truth for the audit's property tests: synthetic references, exact allele application, brute-force
enumeration of equivalent indel placements, and an HGVS 3'-rule oracle.

Nothing here imports GEPER, on purpose. The tests compare GEPER's answers with answers computed from first principles,
so a shared bug cannot make both sides agree.

Coordinates: positions are 1-based and inclusive (VCF and HGVS g.). A reference `ref_seq` is a Python string whose
index 0 is position 1.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

from hypothesis import strategies as st

BASES = "ACGT"
_COMPLEMENT = {"A": "T", "C": "G", "G": "C", "T": "A", "N": "N"}


def revcomp(seq: str) -> str:
    return "".join(_COMPLEMENT[b] for b in reversed(seq.upper()))


@st.composite
def references(draw, min_size: int = 30, max_size: int = 140) -> str:
    """A random reference built from random blocks and tandem repeats (homopolymers and 2-4 bp units): repeats are where
    left-alignment, trimming and the HGVS 3' rule actually differ, so they are over-represented on purpose."""
    parts: List[str] = []
    length = 0
    target = draw(st.integers(min_size, max_size))
    while length < target:
        kind = draw(st.sampled_from(["random", "repeat", "repeat"]))
        if kind == "random":
            block = "".join(draw(st.lists(st.sampled_from(BASES), min_size=2, max_size=10)))
        else:
            unit = "".join(draw(st.lists(st.sampled_from(BASES), min_size=1, max_size=4)))
            block = unit * draw(st.integers(2, 6))
        parts.append(block)
        length += len(block)
    return "".join(parts)[:target]


def apply_vcf(ref_seq: str, pos: int, ref: str, alt: str) -> str:
    """The haplotype produced by one VCF-style record. Raises if REF does not match the reference there."""
    start = pos - 1
    if ref_seq[start : start + len(ref)] != ref:
        raise ValueError(f"REF {ref!r} does not match reference at {pos}")
    return ref_seq[:start] + alt + ref_seq[start + len(ref) :]


@dataclass(frozen=True)
class Indel:
    """A clean indel as an event on the reference: delete `length` bases after position `after`, or insert `inserted`
    after position `after` (0 <= after <= len(ref))."""

    kind: str  # "del" | "ins"
    after: int
    length: int = 0
    inserted: str = ""

    def haplotype(self, ref_seq: str) -> str:
        if self.kind == "del":
            return ref_seq[: self.after] + ref_seq[self.after + self.length :]
        return ref_seq[: self.after] + self.inserted + ref_seq[self.after :]


def vcf_placements(ref_seq: str, haplotype: str, kind: str, size: int) -> List[Tuple[int, str, str]]:
    """Every anchored (left-anchor) VCF record of a clean indel of `size` bases that turns `ref_seq` into `haplotype`,
    left to right. Positions start at 2 so the anchor base always exists to the left."""
    out = []
    for pos in range(1, len(ref_seq) + 1):
        if kind == "del":
            if pos + size > len(ref_seq):
                break
            ref, alt = ref_seq[pos - 1 : pos + size], ref_seq[pos - 1]
        else:
            anchor = ref_seq[pos - 1]
            inserted = haplotype[pos : pos + size]
            ref, alt = anchor, anchor + inserted
        if apply_vcf(ref_seq, pos, ref, alt) == haplotype:
            out.append((pos, ref, alt))
    return out


def padded(ref_seq: str, pos: int, ref: str, alt: str, left: int, right: int) -> Optional[Tuple[int, str, str]]:
    """The same record with `left`/`right` extra reference bases on both alleles (a valid but non-parsimonious VCF
    representation, as some callers and merges emit). None if the padding would leave the reference."""
    start = pos - left
    end = pos + len(ref) - 1 + right
    if start < 1 or end > len(ref_seq):
        return None
    lpad, rpad = ref_seq[start - 1 : pos - 1], ref_seq[pos - 1 + len(ref) : end]
    return start, lpad + ref + rpad, lpad + alt + rpad


def hgvs_g_expected(ref_seq: str, haplotype: str, kind: str, size: int) -> str:
    """The HGVS g. description an expert would write: shifted to the most 3' position (HGVS 3' rule), and an insertion
    that copies the bases immediately 5' of it written as a duplication (HGVS prefers dup over ins)."""
    if kind == "del":
        starts = [
            s for s in range(1, len(ref_seq) - size + 2) if ref_seq[: s - 1] + ref_seq[s - 1 + size :] == haplotype
        ]
        s = max(starts)
        return f"{s}del" if size == 1 else f"{s}_{s + size - 1}del"
    points = [i for i in range(0, len(ref_seq) + 1) if ref_seq[:i] + haplotype[i : i + size] + ref_seq[i:] == haplotype]
    i = max(points)
    inserted = haplotype[i : i + size]
    if i >= size and ref_seq[i - size : i] == inserted:
        return f"{i}dup" if size == 1 else f"{i - size + 1}_{i}dup"
    return f"{i}_{i + 1}ins{inserted}"


_G_DESC = re.compile(
    r"^(?P<s>\d+)(?:_(?P<e>\d+))?(?:(?P<sub>[ACGT])>(?P<alt>[ACGT])|(?P<op>del|dup|delins|ins)(?P<seq>[ACGT]*))$"
)


def apply_hgvs_g(ref_seq: str, description: str) -> str:
    """Apply one HGVS g. description (sub, del, dup, ins, delins; no offsets) to `ref_seq`. An independent reading of
    the notation, used to check that a description GEPER writes means the variant it was written for."""
    m = _G_DESC.match(description)
    if not m:
        raise ValueError(f"unsupported HGVS g. description {description!r}")
    s = int(m.group("s"))
    e = int(m.group("e") or s)
    if m.group("sub"):
        if ref_seq[s - 1] != m.group("sub"):
            raise ValueError("substitution REF does not match the reference")
        return ref_seq[: s - 1] + m.group("alt") + ref_seq[s:]
    op, seq = m.group("op"), m.group("seq")
    if op == "del":
        return ref_seq[: s - 1] + ref_seq[e:]
    if op == "dup":
        return ref_seq[:e] + ref_seq[s - 1 : e] + ref_seq[e:]
    if op == "ins":
        if e != s + 1:
            raise ValueError("an insertion must be between two adjacent positions")
        return ref_seq[:s] + seq + ref_seq[s:]
    return ref_seq[: s - 1] + seq + ref_seq[e:]  # delins
