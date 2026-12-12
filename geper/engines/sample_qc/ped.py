"""PED parsing and expected kinship for the sample-QC relatedness check.

The parser, the validation and the kinship recursion live once, in ``engines/pedigree.py`` (shared with the family engine); this
module keeps sample QC's public names and error type (``SampleQcRefusal``). Several families are accepted (individuals in
different families are unrelated), extra trailing PED columns are ignored, and individual ids must be unique across the file
because they are matched to VCF sample names.
"""

from __future__ import annotations

from engines.pedigree import SEX_FEMALE, SEX_MALE, SEX_UNKNOWN, PedIndividual, Pedigree, PedigreeRefusal
from engines.pedigree import parse_ped_lines as _parse_ped_lines
from typing import Optional

from .vcf import SampleQcRefusal

__all__ = [
    "SEX_FEMALE",
    "SEX_MALE",
    "SEX_UNKNOWN",
    "PedIndividual",
    "Pedigree",
    "expected_kinship",
    "parse_ped",
]


def parse_ped(text: str) -> Pedigree:
    try:
        return _parse_ped_lines(text.splitlines(), single_family=False, exact_columns=False)
    except PedigreeRefusal as exc:
        raise SampleQcRefusal(exc.reasons) from exc


def expected_kinship(ped: Pedigree, a: str, b: str) -> Optional[float]:
    """Pedigree kinship of two listed individuals; ``None`` when either is not in the PED."""
    return ped.expected_kinship(a, b)
