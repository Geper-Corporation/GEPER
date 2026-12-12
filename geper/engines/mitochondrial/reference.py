"""The only reference this engine accepts: the rCRS as GRCh38's chrM (NCBI NC_012920.1, 16,569 bp).

Everything here refuses rather than guesses. A different assembly, a contig of any other length, or a pileup whose reference
column disagrees with the declared FASTA raises ``ReferenceError_`` with a sentence saying why.

rCRS position 3107 is an ``N`` placeholder kept so that the historical Cambridge numbering is preserved (Andrews et al. 1999);
it is a property of the reference itself, and ``test_engine_mitochondrial_reference.py`` checks it against the rCRS FASTA
shipped in the repository (``test_data/rcrs_raw.fasta``, NCBI NC_012920.1).
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional

RCRS_LENGTH = 16569
RCRS_ACCESSION = "NC_012920.1"
SUPPORTED_ASSEMBLY = "GRCh38"
# Contig names under which GRCh38 / RefSeq present the rCRS. Anything else is refused.
ACCEPTED_CONTIG_NAMES = ("chrM", "MT", RCRS_ACCESSION)
# rCRS positions whose reference base is the 'N' placeholder (not a real base).
RCRS_N_PLACEHOLDER_POSITIONS = (3107,)


class ReferenceError_(ValueError):  # trailing underscore: do not shadow the builtin ReferenceError
    """The declared or observed reference is not GRCh38 chrM / rCRS."""


@dataclass(frozen=True)
class MtReference:
    """The declared reference. ``sequence`` is optional; when present every pileup reference base is checked against it."""

    contig: str
    assembly: str
    length: int
    name: str = "rCRS (revised Cambridge Reference Sequence)"
    version: str = RCRS_ACCESSION
    fasta_sha256: Optional[str] = None
    sequence: Optional[str] = None

    def __post_init__(self) -> None:
        if self.assembly != SUPPORTED_ASSEMBLY:
            raise ReferenceError_(
                f"assembly {self.assembly!r} is not supported: the mitochondrial engine accepts only GRCh38 chrM (rCRS)"
            )
        if self.contig not in ACCEPTED_CONTIG_NAMES:
            raise ReferenceError_(
                f"contig {self.contig!r} is not a GRCh38 mitochondrial contig name (accepted: {', '.join(ACCEPTED_CONTIG_NAMES)})"
            )
        if self.length != RCRS_LENGTH:
            raise ReferenceError_(
                f"mitochondrial contig length {self.length} is not the rCRS length {RCRS_LENGTH}; a different mitochondrial "
                "reference (for example the RSRS or the Yoruba sequence in hg19) uses different coordinates and is refused"
            )
        if self.sequence is not None and len(self.sequence) != RCRS_LENGTH:
            raise ReferenceError_(f"reference sequence length {len(self.sequence)} is not {RCRS_LENGTH}")

    def to_document(self) -> Dict[str, object]:
        doc: Dict[str, object] = {
            "name": self.name,
            "version": self.version,
            "assembly": self.assembly,
            "contig": self.contig,
            "length": self.length,
        }
        if self.fasta_sha256 is not None:
            doc["fasta_sha256"] = self.fasta_sha256
        return doc

    def base_at(self, pos: int) -> Optional[str]:
        if self.sequence is None:
            return None
        return self.sequence[pos - 1]


def grch38_chrm(contig: str = "chrM") -> MtReference:
    """The declared GRCh38 chrM reference without a sequence (pileup reference bases are then taken as given)."""
    return MtReference(contig=contig, assembly=SUPPORTED_ASSEMBLY, length=RCRS_LENGTH)


def reference_from_fasta(
    path: "str | os.PathLike[str]", contig: Optional[str] = None, *, pileup_contig: str = "chrM"
) -> MtReference:
    """Read one mitochondrial record from a FASTA, refuse it unless it is 16,569 bp, and record the file's sha256.

    ``contig``: the FASTA record to read (default: the only record, or the first whose name is an accepted contig name).
    ``pileup_contig``: the contig name the pileup will use (``chrM`` for GRCh38 analysis sets).
    """
    raw = Path(path).read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    records: Dict[str, list[str]] = {}
    order: list[str] = []
    current: Optional[str] = None
    for line in raw.decode("ascii").splitlines():
        if line.startswith(">"):
            current = line[1:].split()[0] if line[1:].split() else ""
            records[current] = []
            order.append(current)
        elif current is not None:
            records[current].append(line.strip())
    if not order:
        raise ReferenceError_(f"{path}: no FASTA record found")
    if contig is None:
        named = [n for n in order if n in ACCEPTED_CONTIG_NAMES]
        if len(order) == 1:
            contig = order[0]
        elif len(named) == 1:
            contig = named[0]
        else:
            raise ReferenceError_(
                f"{path}: several records and no single mitochondrial one; name the contig explicitly"
            )
    if contig not in records:
        raise ReferenceError_(f"{path}: record {contig!r} not found")
    if contig not in ACCEPTED_CONTIG_NAMES:
        raise ReferenceError_(f"{path}: record {contig!r} is not a GRCh38 mitochondrial contig name")
    seq = "".join(records[contig]).upper()
    if len(seq) != RCRS_LENGTH:
        raise ReferenceError_(f"{path}: record {contig!r} is {len(seq)} bp, not the rCRS length {RCRS_LENGTH}; refused")
    return MtReference(
        contig=pileup_contig, assembly=SUPPORTED_ASSEMBLY, length=RCRS_LENGTH, fasta_sha256=sha, sequence=seq
    )
