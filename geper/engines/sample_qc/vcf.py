"""Streaming VCF reading for sample QC: plain or gzip/bgzip text, one pass, no third-party libraries.

Reuses the genome-wide engine's header reader, file opener, chromosome naming and header-assembly check
(``geper/engines/genome_wide/common.py``); only the per-record parsing needed by QC (GT, AD, DP, GQ, INFO fields) lives here.

Fail-closed rules
  * A structurally malformed record (fewer than 8 columns, missing sample columns, a non-integer or non-positive POS, an
    empty or non-nucleotide REF, an empty ALT) REFUSES the whole file with the line number: nothing is skipped silently.
  * A genotype that cannot be parsed (e.g. ``A/B``) does not refuse the file; it is COUNTED (``gt_unparseable``) and every
    metric reports the counts of what it excluded.
  * Mixed ``chr``/bare chromosome naming, ``##contig`` lengths contradicting the declared assembly, a gzip file without a
    ``.gz``/``.bgz`` suffix and truncated gzip are refused.
"""

from __future__ import annotations

import functools
import os
import re
import zlib
from typing import Any, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple

from ..genome_wide import common as gw

FILTER_PASS_ONLY = "pass_only"
FILTER_PASS_OR_MISSING = "pass_or_missing"
FILTER_POLICIES: Tuple[str, ...] = (FILTER_PASS_ONLY, FILTER_PASS_OR_MISSING)

# Genotype kinds (biallelic records only carry HOM_REF / HET / HOM_ALT; anything else is reported, never guessed).
HOM_REF = "hom_ref"
HET = "het"
HOM_ALT = "hom_alt"
MISSING = "missing"
HAPLOID = "haploid"
OTHER = "other"  # polyploid, or an allele index > 1
UNPARSEABLE = "unparseable"

DOSAGE = {HOM_REF: 0, HET: 1, HOM_ALT: 2}

# Chromosome classes.
AUTOSOME = "autosome"
CHR_X = "X"
CHR_Y = "Y"
CHR_MT = "MT"
CHR_OTHER = "other"

# Variant types.
SNV = "snv"
INDEL = "indel"
MULTIALLELIC = "multiallelic"
NO_ALT = "no_alt"
OTHER_TYPE = "other"

TRANSITIONS = frozenset({("A", "G"), ("G", "A"), ("C", "T"), ("T", "C")})
_BASES = frozenset("ACGT")
_REF_RE = re.compile(r"^[ACGTNacgtn]+$")
_AUTOSOMES = frozenset(gw.AUTOSOMES)


class SampleQcRefusal(ValueError):
    """The input cannot be used (malformed file, contradiction with the declared assembly, unknown sample). ``reasons`` are
    machine codes. Nothing is repaired or defaulted."""

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("refused: " + ", ".join(self.reasons))


@functools.lru_cache(maxsize=4096)
def classify_gt(gt: str) -> str:
    """Kind of a GT string for a BIALLELIC record: hom_ref / het / hom_alt / missing / haploid / other / unparseable."""
    if gt in ("", ".", "./.", ".|."):
        return MISSING
    parts = gt.replace("|", "/").split("/")
    if len(parts) == 1:
        return HAPLOID if parts[0].isdigit() else UNPARSEABLE
    if len(parts) != 2:
        return OTHER if all(p.isdigit() or p == "." for p in parts) else UNPARSEABLE
    a, b = parts
    if a == "." or b == ".":
        return MISSING if (a == "." or a.isdigit()) and (b == "." or b.isdigit()) else UNPARSEABLE
    if not (a.isdigit() and b.isdigit()):
        return UNPARSEABLE
    if a not in ("0", "1") or b not in ("0", "1"):
        return OTHER
    if a == b:
        return HOM_REF if a == "0" else HOM_ALT
    return HET


def chrom_class(canonical: str) -> str:
    if canonical in _AUTOSOMES:
        return AUTOSOME
    if canonical in (CHR_X, CHR_Y, CHR_MT):
        return canonical
    return CHR_OTHER


def variant_type(ref: str, alt: str) -> str:
    if alt in (".", "*"):
        return NO_ALT
    if "," in alt:
        return MULTIALLELIC
    if "<" in alt or "[" in alt or "]" in alt or alt == "*":
        return OTHER_TYPE
    r, a = ref.upper(), alt.upper()
    if len(r) == 1 and len(a) == 1:
        return SNV if r in _BASES and a in _BASES and r != a else OTHER_TYPE
    if len(r) != len(a):
        return INDEL
    return OTHER_TYPE


def info_value(info: str, key: str) -> Optional[str]:
    """Value of an INFO key (``None`` when absent; ``""`` for a flag)."""
    if info in ("", "."):
        return None
    for item in info.split(";"):
        k, sep, v = item.partition("=")
        if k == key:
            return v if sep else ""
    return None


class Call:
    """One sample's FORMAT values in one record. Fields are parsed on demand."""

    __slots__ = ("kind", "_values", "_index")

    def __init__(self, values: List[str], index: Dict[str, int]) -> None:
        self._values = values
        self._index = index
        gi = index.get("GT")
        gt = values[gi] if gi is not None and gi < len(values) else ""
        self.kind = classify_gt(gt)

    def raw(self, key: str) -> Optional[str]:
        i = self._index.get(key)
        if i is None or i >= len(self._values):
            return None
        v = self._values[i]
        return None if v in ("", ".") else v

    def number(self, key: str) -> Optional[float]:
        v = self.raw(key)
        if v is None:
            return None
        try:
            return float(v)
        except ValueError:
            return None

    def ad(self) -> Optional[Tuple[int, ...]]:
        v = self.raw("AD")
        if v is None:
            return None
        try:
            out = tuple(int(x) for x in v.split(","))
        except ValueError:
            return None
        return out if all(x >= 0 for x in out) else None

    @property
    def dosage(self) -> Optional[int]:
        return DOSAGE.get(self.kind)


class Record:
    __slots__ = (
        "line_no",
        "raw_chrom",
        "chrom",
        "chrom_class",
        "pos",
        "ref",
        "alt",
        "vtype",
        "filter_ok",
        "info",
        "calls",
    )

    def __init__(
        self,
        line_no: int,
        raw_chrom: str,
        chrom: str,
        pos: int,
        ref: str,
        alt: str,
        filter_ok: bool,
        info: str,
        calls: List[Call],
    ) -> None:
        self.line_no = line_no
        self.raw_chrom = raw_chrom
        self.chrom = chrom
        self.chrom_class = chrom_class(chrom)
        self.pos = pos
        self.ref = ref.upper()
        self.alt = alt.upper()
        self.vtype = variant_type(ref, alt)
        self.filter_ok = filter_ok
        self.info = info
        self.calls = calls

    @property
    def is_transition(self) -> bool:
        return (self.ref, self.alt) in TRANSITIONS

    @property
    def site_key(self) -> Tuple[str, int, str, str]:
        return (self.chrom, self.pos, self.ref, self.alt)


class Consumer(Protocol):
    def consume(self, rec: Record) -> None: ...


def _check_openable(path: str) -> None:
    if not os.path.isfile(path):
        raise SampleQcRefusal([f"file_not_found:{os.path.basename(path)}"])
    with open(path, "rb") as fh:
        magic = fh.read(2)
    if magic == b"\x1f\x8b" and not path.endswith((".gz", ".bgz")):
        raise SampleQcRefusal([f"gzip_file_without_gz_suffix:{os.path.basename(path)}"])


def read_header(path: str, assembly: str) -> Tuple[List[str], List[str]]:
    """(meta lines, sample names); refuses a missing header or a header contradicting the assembly."""
    _check_openable(path)
    try:
        meta, samples = gw.read_vcf_header(path)
    except gw.GenomeWideRefusal as exc:
        raise SampleQcRefusal(exc.reasons) from exc
    except (OSError, EOFError, UnicodeDecodeError) as exc:
        raise SampleQcRefusal([f"vcf_unreadable:{type(exc).__name__}"]) from exc
    problems = gw.check_header_assembly(meta, assembly)
    if problems:
        raise SampleQcRefusal(problems)
    contigs = list(gw.contig_lengths_from_header(meta))
    try:
        gw.naming_style(contigs)
    except gw.GenomeWideRefusal as exc:
        raise SampleQcRefusal(exc.reasons) from exc
    return meta, [s.rstrip("\r") for s in samples]


class ScanSummary:
    def __init__(self, path: str, samples: List[str]) -> None:
        self.path = path
        self.samples = samples
        self.records = 0
        self.records_filter_ok = 0
        self.records_other_contigs = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "file": os.path.basename(self.path),
            "samples": list(self.samples),
            "records": self.records,
            "records_passing_filter_policy": self.records_filter_ok,
            "records_on_non_primary_contigs": self.records_other_contigs,
        }


def scan(
    path: str,
    *,
    assembly: str,
    filter_policy: str,
    consumers: Iterable[Consumer],
    samples: Optional[Sequence[str]] = None,
) -> ScanSummary:
    """Stream ``path`` once, feeding each record (with Calls for ``samples``, default all columns) to every consumer."""
    gw.check_assembly(assembly)
    if filter_policy not in FILTER_POLICIES:
        raise SampleQcRefusal([f"filter_policy_unknown:{filter_policy}"])
    _, header_samples = read_header(path, assembly)
    wanted = list(header_samples) if samples is None else list(samples)
    for s in wanted:
        if s not in header_samples:
            raise SampleQcRefusal([f"sample_not_in_vcf:{s}"])
    cols_idx = [9 + header_samples.index(s) for s in wanted]
    min_cols = 8 if not header_samples else 9 + len(header_samples)
    accept_dot = filter_policy == FILTER_PASS_OR_MISSING
    cons = list(consumers)
    summary = ScanSummary(path, wanted)
    fmt_cache: Dict[str, Dict[str, int]] = {}
    styles: set[str] = set()
    name = os.path.basename(path)
    try:
        with gw._open_text(path) as fh:
            for line_no, line in enumerate(fh, start=1):
                if line.startswith("#"):
                    continue
                line = line.rstrip("\n").rstrip("\r")
                if not line.strip():
                    continue
                cols = line.split("\t")
                if len(cols) < min_cols:
                    raise SampleQcRefusal([f"vcf_record_malformed:{name}:line{line_no}:columns={len(cols)}<{min_cols}"])
                try:
                    pos = int(cols[1])
                except ValueError:
                    raise SampleQcRefusal([f"vcf_position_invalid:{name}:line{line_no}"]) from None
                if pos < 1:
                    raise SampleQcRefusal([f"vcf_position_invalid:{name}:line{line_no}"])
                ref, alt = cols[3], cols[4]
                if not _REF_RE.match(ref):
                    raise SampleQcRefusal([f"vcf_ref_invalid:{name}:line{line_no}"])
                if not alt:
                    raise SampleQcRefusal([f"vcf_alt_empty:{name}:line{line_no}"])
                raw_chrom = cols[0]
                canonical = gw.canonical_chrom(raw_chrom)
                if chrom_class(canonical) == CHR_OTHER:
                    summary.records_other_contigs += 1
                else:
                    styles.add("chr" if raw_chrom.lower().startswith("chr") else "bare")
                    if len(styles) > 1:
                        raise SampleQcRefusal([f"chromosome_naming_mixed:chr_and_bare:{name}:line{line_no}"])
                filt = cols[6]
                filter_ok = filt == "PASS" or (accept_dot and filt == ".")
                calls: List[Call] = []
                if cols_idx:
                    fmt = cols[8]
                    index = fmt_cache.get(fmt)
                    if index is None:
                        index = {k: i for i, k in enumerate(fmt.split(":"))}
                        fmt_cache[fmt] = index
                    calls = [Call(cols[i].split(":"), index) for i in cols_idx]
                rec = Record(line_no, raw_chrom, canonical, pos, ref, alt, filter_ok, cols[7], calls)
                summary.records += 1
                if filter_ok:
                    summary.records_filter_ok += 1
                for c in cons:
                    c.consume(rec)
    except (EOFError, OSError, UnicodeDecodeError, zlib.error) as exc:
        raise SampleQcRefusal([f"vcf_unreadable:{name}:{type(exc).__name__}"]) from exc
    return summary


def header_samples(path: str, assembly: str) -> List[str]:
    return read_header(path, assembly)[1]
