"""Per-position, per-strand allele counts on chrM, from ``samtools mpileup`` text or from a simple counts TSV.

samtools mpileup base column (one sample; https://www.htslib.org/doc/samtools-mpileup.html):
  ``.`` / ``,``      match to the reference on the forward / reverse strand
  ``ACGTN``/``acgtn`` mismatch on the forward / reverse strand (a letter equal to the reference base counts as a match)
  ``^`` + one char   start of a read; the char is the read's mapping quality (any printable char, including ``+ - . $``)
  ``$``              end of a read
  ``+N<seq>``        insertion of N bases after this position; upper case = forward strand, lower case = reverse
  ``-N<seq>``        deletion of the N reference bases after this position; same case rule
  ``*`` / ``#``      this base is deleted in the read (``#``: reverse strand, samtools >= 1.10 with --reverse-del)
  ``>`` / ``<``      reference skip (spliced reads; forward / reverse); not coverage of the base

The base-quality and mapping-quality filters are those samtools applied (``-Q`` / ``-q``); this module does not re-filter. It
checks that the quality column has one character per base symbol, which catches truncated or hand-edited lines.

Every malformed line is an error (``PileupParseError`` with the line number). Nothing is skipped silently.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, Iterator, List, Optional, Tuple

from .reference import RCRS_LENGTH, MtReference

BASES = ("A", "C", "G", "T")
_REVERSE = {"a": "A", "c": "C", "g": "G", "t": "T", "n": "N"}
_READ_START = re.compile(r"\^.", re.DOTALL)
_INDEL = re.compile(r"[+-](\d+)")
_COUNTED_SYMBOLS = ".,ACGTNacgtn*#><"


class PileupParseError(ValueError):
    """A line of the pileup or counts file is malformed or inconsistent."""


@dataclass
class PositionCounts:
    """Allele observations at one chrM position. ``fwd``/``rev`` hold A, C, G, T, N and DEL (a deleted-base placeholder)."""

    pos: int
    ref: str
    fwd: Dict[str, int] = field(default_factory=lambda: {b: 0 for b in ("A", "C", "G", "T", "N", "DEL")})
    rev: Dict[str, int] = field(default_factory=lambda: {b: 0 for b in ("A", "C", "G", "T", "N", "DEL")})
    # (kind "ins"/"del", upper-case sequence) -> [forward, reverse] read counts for an indel anchored at this position
    indels: Dict[Tuple[str, str], List[int]] = field(default_factory=dict)
    ref_skips: int = 0
    reported_depth: Optional[int] = None  # column 4 of the pileup, kept for the raw record

    @property
    def depth(self) -> int:
        """Reads informative at this base: A/C/G/T observations plus deleted-base placeholders (N and ref skips excluded)."""
        return self.depth_fwd + self.depth_rev

    @property
    def depth_fwd(self) -> int:
        return sum(self.fwd[b] for b in BASES) + self.fwd["DEL"]

    @property
    def depth_rev(self) -> int:
        return sum(self.rev[b] for b in BASES) + self.rev["DEL"]

    def to_raw(self) -> Dict[str, object]:
        return {
            "pos": self.pos,
            "ref": self.ref,
            "forward": dict(self.fwd),
            "reverse": dict(self.rev),
            "indels": [
                {"kind": k, "sequence": s, "forward": c[0], "reverse": c[1]}
                for (k, s), c in sorted(self.indels.items())
            ],
            "ref_skips": self.ref_skips,
            "reported_depth": self.reported_depth,
        }


def parse_bases(pos: int, ref: str, bases: str, quals: Optional[str] = None, *, line_no: int = 0) -> PositionCounts:
    """Parse one pileup base column into counts. ``ref`` is the reference base at ``pos`` (upper-cased here)."""
    ref = ref.upper()
    pc = PositionCounts(pos=pos, ref=ref)
    s = _READ_START.sub("", bases)
    if s.endswith("^"):
        raise PileupParseError(f"line {line_no}: read-start '^' without its mapping-quality character")
    # Indels: pull each +N<seq>/-N<seq> out by its declared length (the sequence may contain any of the base letters).
    if "+" in s or "-" in s:
        pieces: List[str] = []
        i = 0
        while True:
            m = _INDEL.search(s, i)
            if m is None:
                pieces.append(s[i:])
                break
            pieces.append(s[i : m.start()])
            n = int(m.group(1))
            seq = s[m.end() : m.end() + n]
            if n == 0 or len(seq) != n or not re.fullmatch(r"[ACGTNacgtn*#]+", seq):
                raise PileupParseError(f"line {line_no}: malformed indel {s[m.start() : m.end() + n]!r} at chrM:{pos}")
            kind = "ins" if s[m.start()] == "+" else "del"
            reverse = seq.islower()
            if not reverse and not seq.isupper() and any(c.isalpha() for c in seq):
                raise PileupParseError(f"line {line_no}: indel sequence {seq!r} mixes strands at chrM:{pos}")
            key = (kind, seq.upper())
            counts = pc.indels.setdefault(key, [0, 0])
            counts[1 if reverse else 0] += 1
            i = m.end() + n
        s = "".join(pieces)
    s = s.replace("$", "")
    if "+" in s or "-" in s or "^" in s:
        raise PileupParseError(f"line {line_no}: unparsed indel or read-start marker at chrM:{pos}")
    tally = {c: s.count(c) for c in _COUNTED_SYMBOLS}
    if sum(tally.values()) != len(s):
        bad = sorted({c for c in s if c not in _COUNTED_SYMBOLS})
        raise PileupParseError(f"line {line_no}: unknown base symbol(s) {bad!r} at chrM:{pos}")
    if quals is not None and len(quals) != len(s):
        raise PileupParseError(
            f"line {line_no}: {len(s)} base symbols but {len(quals)} quality characters at chrM:{pos} (truncated line?)"
        )
    ref_key = ref if ref in BASES else None
    for c in "ACGTN":
        pc.fwd[c] += tally[c]
        pc.rev[c] += tally[c.lower()]
    if ref_key is not None:
        pc.fwd[ref_key] += tally["."]
        pc.rev[ref_key] += tally[","]
    elif tally["."] or tally[","]:
        raise PileupParseError(f"line {line_no}: match symbols '.'/',' against a non-ACGT reference base {ref!r}")
    pc.fwd["DEL"] += tally["*"]
    pc.rev["DEL"] += tally["#"]
    pc.ref_skips = tally[">"] + tally["<"]
    return pc


def iter_mpileup(lines: Iterable[str], reference: MtReference) -> Iterator[PositionCounts]:
    """Parse single-sample ``samtools mpileup`` lines (6 tab-separated columns) for the declared chrM contig."""
    last = 0
    for line_no, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r\n")
        if not line:
            continue
        cols = line.split("\t")
        if len(cols) != 6:
            raise PileupParseError(
                f"line {line_no}: expected 6 tab-separated columns (single-sample mpileup without -s/-O/--output-extra), "
                f"got {len(cols)}"
            )
        chrom, pos_s, ref, depth_s, bases, quals = cols
        if chrom != reference.contig:
            raise PileupParseError(
                f"line {line_no}: contig {chrom!r} is not the declared mitochondrial contig {reference.contig!r}; "
                "produce the pileup with -r restricted to chrM"
            )
        try:
            pos = int(pos_s)
            depth = int(depth_s)
        except ValueError as exc:
            raise PileupParseError(f"line {line_no}: position or depth is not an integer") from exc
        if not 1 <= pos <= RCRS_LENGTH:
            raise PileupParseError(f"line {line_no}: position {pos} is outside chrM 1-{RCRS_LENGTH}")
        if pos <= last:
            raise PileupParseError(f"line {line_no}: position {pos} is not after the previous position {last}")
        last = pos
        if len(ref) != 1 or ref.upper() not in "ACGTN":
            raise PileupParseError(f"line {line_no}: reference base {ref!r} is not one of ACGTN")
        expected = reference.base_at(pos)
        if expected is not None and expected != ref.upper():
            raise PileupParseError(
                f"line {line_no}: pileup reference base {ref!r} at chrM:{pos} differs from the declared rCRS FASTA "
                f"({expected!r}); the pileup was made against a different reference"
            )
        if depth < 0:
            raise PileupParseError(f"line {line_no}: negative depth")
        if depth == 0:
            pc = PositionCounts(pos=pos, ref=ref.upper())
        else:
            pc = parse_bases(pos, ref, bases, quals, line_no=line_no)
        pc.reported_depth = depth
        yield pc


TSV_COLUMNS = ("pos", "ref", "A_fwd", "A_rev", "C_fwd", "C_rev", "G_fwd", "G_rev", "T_fwd", "T_rev")
TSV_OPTIONAL = ("DEL_fwd", "DEL_rev")


def iter_counts_tsv(lines: Iterable[str], reference: MtReference) -> Iterator[PositionCounts]:
    """Parse a counts TSV: a header ``pos ref A_fwd A_rev C_fwd C_rev G_fwd G_rev T_fwd T_rev [DEL_fwd DEL_rev]``, then one
    row per position. ``#`` lines are comments. Indels cannot be expressed in this format."""
    header: Optional[List[str]] = None
    last = 0
    for line_no, raw in enumerate(lines, start=1):
        line = raw.rstrip("\r\n")
        if not line or line.startswith("#"):
            continue
        cols = line.split("\t")
        if header is None:
            if tuple(cols[: len(TSV_COLUMNS)]) != TSV_COLUMNS or tuple(cols[len(TSV_COLUMNS) :]) not in (
                (),
                TSV_OPTIONAL,
            ):
                raise PileupParseError(
                    f"line {line_no}: counts TSV header must be {' '.join(TSV_COLUMNS)} [DEL_fwd DEL_rev]"
                )
            header = cols
            continue
        if len(cols) != len(header):
            raise PileupParseError(f"line {line_no}: expected {len(header)} columns, got {len(cols)}")
        row = dict(zip(header, cols, strict=True))
        try:
            pos = int(row["pos"])
            nums = {k: int(v) for k, v in row.items() if k not in ("pos", "ref")}
        except ValueError as exc:
            raise PileupParseError(f"line {line_no}: non-integer count") from exc
        if any(v < 0 for v in nums.values()):
            raise PileupParseError(f"line {line_no}: negative count")
        if not 1 <= pos <= RCRS_LENGTH:
            raise PileupParseError(f"line {line_no}: position {pos} is outside chrM 1-{RCRS_LENGTH}")
        if pos <= last:
            raise PileupParseError(f"line {line_no}: position {pos} is not after the previous position {last}")
        last = pos
        ref = row["ref"].upper()
        if ref not in ("A", "C", "G", "T", "N"):
            raise PileupParseError(f"line {line_no}: reference base {row['ref']!r} is not one of ACGTN")
        expected = reference.base_at(pos)
        if expected is not None and expected != ref:
            raise PileupParseError(
                f"line {line_no}: reference base {ref!r} at chrM:{pos} differs from the declared rCRS FASTA ({expected!r})"
            )
        pc = PositionCounts(pos=pos, ref=ref)
        for b in BASES:
            pc.fwd[b] = nums[f"{b}_fwd"]
            pc.rev[b] = nums[f"{b}_rev"]
        pc.fwd["DEL"] = nums.get("DEL_fwd", 0)
        pc.rev["DEL"] = nums.get("DEL_rev", 0)
        yield pc
    if header is None:
        raise PileupParseError("counts TSV has no header line")
