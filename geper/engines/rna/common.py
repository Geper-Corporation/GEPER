"""Shared helpers of the RNA engine: errors, input identity, contig naming, line-level parse accounting.

Contig naming is handled EXPLICITLY, never silently: every input's naming style is detected and recorded ("ucsc" =
``chr``-prefixed, "ensembl" = bare), all contigs are compared on a canonical key (``chr1`` and ``1`` -> ``1``;
``chrM``/``MT``/``M`` -> ``MT``), and the adapter writes a limitation whenever two inputs used different styles.
"""

from __future__ import annotations

import gzip
import hashlib
import io
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Dict, Iterator, List, Optional, Tuple

ENGINE_NAME = "geper-rna"
ENGINE_VERSION = "0.1.0"
RULESET_VERSION = "geper-rna-observation/1"

OBSERVATION_SCHEME = "observation; no validated RNA interpretation standard implemented"
FUSION_SCHEME = "observation; germline diagnostic interpretation of fusion transcripts is not implemented"

PRIMARY_CONTIGS: Tuple[str, ...] = tuple([str(i) for i in range(1, 23)] + ["X", "Y", "MT"])


class RnaInputError(ValueError):
    """An input breaks the engine's contract (missing required column, assembly mismatch, missing tissue...).

    The engine refuses: no document is produced from inputs it cannot trust. Line-level problems inside an otherwise
    well-formed file are NOT errors; they are counted as ``invalid`` records."""


@dataclass(frozen=True)
class InputFile:
    role: str
    name: str
    sha256: str
    size_bytes: int

    def to_record(self) -> Dict[str, object]:
        return {"role": self.role, "name": self.name, "sha256": self.sha256, "size_bytes": self.size_bytes}


def file_identity(role: str, path: Path) -> InputFile:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return InputFile(role=role, name=path.name, sha256=h.hexdigest(), size_bytes=size)


def open_text(path: Path) -> IO[str]:
    """Open plain or gzip text by magic bytes (not by file name)."""
    with open(path, "rb") as fh:
        magic = fh.read(2)
    if magic == b"\x1f\x8b":
        return io.TextIOWrapper(gzip.open(path, "rb"), encoding="utf-8")
    return open(path, "r", encoding="utf-8")


def iter_lines(path: Path) -> Iterator[Tuple[int, str]]:
    """(1-based line number, line without trailing newline)."""
    with open_text(path) as fh:
        for n, line in enumerate(fh, start=1):
            yield n, line.rstrip("\n").rstrip("\r")


def canonical_contig(name: str) -> str:
    """Canonical contig key: strip a leading ``chr``; the mitochondrion is ``MT``."""
    base = name[3:] if name.lower().startswith("chr") else name
    if base.upper() in ("M", "MT"):
        return "MT"
    if base.upper() in ("X", "Y"):
        return base.upper()
    return base


def contig_style(name: str) -> str:
    return "ucsc" if name.lower().startswith("chr") else "ensembl"


@dataclass
class ContigStyles:
    """Which naming styles one input used (normally exactly one)."""

    styles: Dict[str, int] = field(default_factory=dict)

    def add(self, name: str) -> None:
        s = contig_style(name)
        self.styles[s] = self.styles.get(s, 0) + 1

    def summary(self) -> str:
        if not self.styles:
            return "none"
        return "+".join(sorted(self.styles))


@dataclass
class ParseIssues:
    """Line-level parse accounting: malformed lines become ``invalid`` records with a reason (first few kept)."""

    invalid: int = 0
    examples: List[str] = field(default_factory=list)
    max_examples: int = 20

    def add(self, line_no: int, reason: str) -> None:
        self.invalid += 1
        if len(self.examples) < self.max_examples:
            self.examples.append(f"line {line_no}: {reason}")


def parse_int(text: str) -> Optional[int]:
    try:
        v = int(text)
    except ValueError:
        return None
    return v


def parse_float(text: str) -> Optional[float]:
    try:
        v = float(text)
    except ValueError:
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return v
