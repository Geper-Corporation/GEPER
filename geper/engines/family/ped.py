"""Standard 6-column PED parsing and validation for ONE family (the family engine's entry point).

The parser, the validation and the kinship recursion live once, in ``engines/pedigree.py`` (shared with the sample-QC engine);
this module keeps the family engine's public names and error type. Everything that is not a well-formed single-family pedigree is
refused (``PedRefusal``, machine-readable ``reasons``): see ``engines/pedigree.py`` for the full list.
"""

from __future__ import annotations

from typing import Sequence

from engines.pedigree import (
    SEX_FEMALE,
    SEX_MALE,
    SEX_UNKNOWN,
    PedIndividual,
    Pedigree,
    PedigreeRefusal,
)
from engines.pedigree import parse_ped_lines as _parse_ped_lines

__all__ = [
    "SEX_FEMALE",
    "SEX_MALE",
    "SEX_UNKNOWN",
    "PedIndividual",
    "PedRefusal",
    "Pedigree",
    "parse_ped",
    "parse_ped_lines",
]


class PedRefusal(ValueError):
    """The PED file is not a valid single-family pedigree. ``reasons`` are machine codes."""

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("PED refused: " + ", ".join(self.reasons))


def parse_ped_lines(lines: Sequence[str]) -> Pedigree:
    try:
        return _parse_ped_lines(lines, single_family=True, exact_columns=True)
    except PedigreeRefusal as exc:
        raise PedRefusal(exc.reasons) from exc


def parse_ped(path: str) -> Pedigree:
    with open(path, "r", encoding="utf-8") as fh:
        return parse_ped_lines(fh.read().splitlines())
