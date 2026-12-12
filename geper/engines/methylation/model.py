"""Core types, errors, file helpers and assembly facts for the methylation engine.

Coordinates inside the engine are 0-based half-open (BED convention). A CpG site is identified by the 0-based position of the
cytosine of the CpG on the forward strand (``pos0``); a reverse-strand cytosine of the same CpG sits at ``pos0 + 1``.

Pure stdlib, no network.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import os
from dataclasses import dataclass, field
from typing import IO, Dict, Iterator, List, Mapping, Optional, Tuple

ENGINE_NAME = "geper-methylation"
ENGINE_VERSION = "0.1.0"
RULESET_VERSION = "geper-methylation-region-range/1"
INTERPRETATION_SCHEME = "laboratory_reference_range"

ASSEMBLY_GRCH37 = "GRCh37"
ASSEMBLY_GRCH38 = "GRCh38"
SUPPORTED_ASSEMBLIES: Tuple[str, ...] = (ASSEMBLY_GRCH37, ASSEMBLY_GRCH38)

# Assays. The assay decides which QC metrics apply.
ASSAY_BISULFITE = "bisulfite_seq"  # WGBS / RRBS / targeted bisulfite sequencing (Bismark)
ASSAY_EM_SEQ = "em_seq"  # enzymatic conversion (EM-seq), processed with Bismark
ASSAY_NANOPORE = "long_read_native"  # native long-read modified-base calls (modkit pileup); no conversion chemistry
ASSAY_ARRAY = "methylation_array"  # bisulfite-based beta-value array
ASSAYS: Tuple[str, ...] = (ASSAY_BISULFITE, ASSAY_EM_SEQ, ASSAY_NANOPORE, ASSAY_ARRAY)
CONVERSION_ASSAYS: Tuple[str, ...] = (ASSAY_BISULFITE, ASSAY_EM_SEQ, ASSAY_ARRAY)

# Input formats.
FORMAT_BISMARK_COV = "bismark_cov"
FORMAT_BISMARK_CPG_REPORT = "bismark_cpg_report"
FORMAT_MODKIT_BEDMETHYL = "modkit_bedmethyl"
FORMAT_ARRAY_BETA = "array_beta"
FORMATS: Tuple[str, ...] = (FORMAT_BISMARK_COV, FORMAT_BISMARK_CPG_REPORT, FORMAT_MODKIT_BEDMETHYL, FORMAT_ARRAY_BETA)
FORMAT_ASSAYS: Dict[str, Tuple[str, ...]] = {
    FORMAT_BISMARK_COV: (ASSAY_BISULFITE, ASSAY_EM_SEQ),
    FORMAT_BISMARK_CPG_REPORT: (ASSAY_BISULFITE, ASSAY_EM_SEQ),
    FORMAT_MODKIT_BEDMETHYL: (ASSAY_NANOPORE,),
    FORMAT_ARRAY_BETA: (ASSAY_ARRAY,),
}


class MethylationInputError(ValueError):
    """An input is refused as a whole (wrong format, wrong assembly, contradictory declaration). Never repaired."""


# ── primary chromosome lengths ─────────────────────────────────────────────────────────────────────────────────────────────
# Copied (values only) from clinical/genome_analysis/reference.py, which records the source exactly: NCBI assembly reports
# GRCh37.p13 (GCF_000001405.25) and GRCh38.p14 (GCF_000001405.40). Not imported, so the engine does not depend on the clinical
# tree. Used only to check that coordinates fit the declared assembly.
_LENGTHS_GRCH37: Tuple[int, ...] = (
    249250621, 243199373, 198022430, 191154276, 180915260, 171115067, 159138663, 146364022, 141213431, 135534747,
    135006516, 133851895, 115169878, 107349540, 102531392, 90354753, 81195210, 78077248, 59128983, 63025520,
    48129895, 51304566,
)  # fmt: skip
_LENGTHS_GRCH38: Tuple[int, ...] = (
    248956422, 242193529, 198295559, 190214555, 181538259, 170805979, 159345973, 145138636, 138394717, 133797422,
    135086622, 133275309, 114364328, 107043718, 101991189, 90338345, 83257441, 80373285, 58617616, 64444167,
    46709983, 50818468,
)  # fmt: skip


def _table(autosomes: Tuple[int, ...], x: int, y: int) -> Dict[str, int]:
    t = {str(i + 1): n for i, n in enumerate(autosomes)}
    t.update({"X": x, "Y": y, "MT": 16569})
    return t


CHROMOSOME_LENGTHS: Dict[str, Dict[str, int]] = {
    ASSEMBLY_GRCH37: _table(_LENGTHS_GRCH37, 155270560, 59373566),
    ASSEMBLY_GRCH38: _table(_LENGTHS_GRCH38, 156040895, 57227415),
}


def canonical_chrom(name: str) -> str:
    """``chr1``/``1`` -> ``1``; ``chrM``/``M``/``MT`` -> ``MT``. Other names are returned unchanged."""
    n = name[3:] if name[:3].lower() == "chr" else name
    if n.upper() in ("M", "MT"):
        return "MT"
    if n.upper() in ("X", "Y"):
        return n.upper()
    return n


def require_assembly(assembly: object) -> str:
    if assembly not in SUPPORTED_ASSEMBLIES:
        raise MethylationInputError(f"assembly_not_declared_or_unsupported:{assembly!r} (expected GRCh37 or GRCh38)")
    return str(assembly)


def check_contig_lengths(assembly: str, contig_lengths: Mapping[str, int], what: str) -> List[str]:
    """Compare supplied contig lengths (e.g. a FASTA .fai) with the declared assembly. Returns the primary contigs that were
    checked; raises when any primary chromosome length contradicts the declared assembly."""
    table = CHROMOSOME_LENGTHS[assembly]
    checked: List[str] = []
    for raw, length in contig_lengths.items():
        c = canonical_chrom(raw)
        if c in table:
            if table[c] != length:
                raise MethylationInputError(
                    f"assembly_mismatch:{what}:contig {raw} length {length} != {assembly} length {table[c]}"
                )
            checked.append(raw)
    return sorted(checked)


def check_position(assembly: str, chrom: str, end0: int, what: str) -> None:
    """Refuse a coordinate that lies beyond the end of a primary chromosome of the declared assembly."""
    length = CHROMOSOME_LENGTHS[assembly].get(canonical_chrom(chrom))
    if length is not None and end0 > length:
        raise MethylationInputError(
            f"assembly_mismatch:{what}:{chrom}:{end0} beyond {assembly} chromosome length {length}"
        )


# ── files ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class FileIdentity:
    role: str
    name: str
    sha256: str
    size_bytes: int
    format: str

    def to_input(self) -> Dict[str, object]:
        return {
            "role": self.role,
            "name": self.name,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "format": self.format,
        }


def file_identity(path: str, role: str, fmt: str) -> FileIdentity:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return FileIdentity(role, os.path.basename(path), h.hexdigest(), os.path.getsize(path), fmt)


def open_text(path: str) -> IO[str]:
    """Open plain or gzip text, detected by magic bytes (never by extension)."""
    with open(path, "rb") as fh:
        magic = fh.read(2)
    if magic == b"\x1f\x8b":
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8", newline=None)
    return open(path, encoding="utf-8", newline=None)


def iter_lines(path: str) -> Iterator[Tuple[int, str]]:
    """(1-based line number, line without trailing newline)."""
    with open_text(path) as fh:
        for i, line in enumerate(fh, start=1):
            yield i, line.rstrip("\r\n")


def read_header_directives(path: str) -> Dict[str, str]:
    """``#key=value`` lines at the top of a laboratory-supplied file."""
    out: Dict[str, str] = {}
    for _, line in iter_lines(path):
        if not line.startswith("#"):
            break
        body = line[1:].strip()
        if "=" in body:
            k, v = body.split("=", 1)
            out[k.strip()] = v.strip()
    return out


# ── parse results ──────────────────────────────────────────────────────────────────────────────────────────────────────────
@dataclass
class CpGSite:
    """One CpG observation. Sequencing assays carry counts; arrays carry a beta value and no counts."""

    chrom: str
    pos0: int
    strand: str  # "+", "-" or "." (strands combined)
    methylated: int = 0
    unmethylated: int = 0
    beta: Optional[float] = None

    @property
    def depth(self) -> int:
        return self.methylated + self.unmethylated


@dataclass
class ParseStats:
    format: str
    lines_total: int = 0
    records_valid: int = 0
    records_invalid: int = 0
    records_skipped: int = 0  # comments, headers, non-CpG contexts, other modification codes: not data errors
    invalid_examples: List[str] = field(default_factory=list)
    skipped_reasons: Dict[str, int] = field(default_factory=dict)
    max_end_by_contig: Dict[str, int] = field(default_factory=dict)

    def invalid(self, lineno: int, reason: str) -> None:
        self.records_invalid += 1
        if len(self.invalid_examples) < 20:
            self.invalid_examples.append(f"line {lineno}: {reason}")

    def skipped(self, reason: str) -> None:
        self.records_skipped += 1
        self.skipped_reasons[reason] = self.skipped_reasons.get(reason, 0) + 1

    def seen(self, chrom: str, end0: int) -> None:
        if end0 > self.max_end_by_contig.get(chrom, -1):
            self.max_end_by_contig[chrom] = end0

    def to_dict(self) -> Dict[str, object]:
        return {
            "format": self.format,
            "lines_total": self.lines_total,
            "records_valid": self.records_valid,
            "records_invalid": self.records_invalid,
            "records_skipped": self.records_skipped,
            "skipped_reasons": dict(sorted(self.skipped_reasons.items())),
            "invalid_examples": list(self.invalid_examples),
        }
