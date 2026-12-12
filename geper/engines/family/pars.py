"""Pseudoautosomal regions (PARs) of the human X and Y chromosomes, 1-based inclusive coordinates.

Source: Genome Reference Consortium, "Human Genome Overview" (https://www.ncbi.nlm.nih.gov/grc/human), section
"Pseudoautosomal regions" for GRCh38.p14 and GRCh37, read 2026-12-08. Within a PAR, X and Y behave like an autosome pair
(diploid in both sexes); outside them a male is hemizygous for X.
"""

from __future__ import annotations

from typing import Dict, Tuple

PAR_SOURCE = (
    "Genome Reference Consortium, Human Genome Overview, pseudoautosomal regions table "
    "(https://www.ncbi.nlm.nih.gov/grc/human), GRCh38.p14 and GRCh37, accessed 2026-12-08"
)

# assembly -> chrom -> ((name, start, end), ...)
PARS: Dict[str, Dict[str, Tuple[Tuple[str, int, int], ...]]] = {
    "GRCh38": {
        "X": (("PAR1", 10_001, 2_781_479), ("PAR2", 155_701_383, 156_030_895)),
        "Y": (("PAR1", 10_001, 2_781_479), ("PAR2", 56_887_903, 57_217_415)),
    },
    "GRCh37": {
        "X": (("PAR1", 60_001, 2_699_520), ("PAR2", 154_931_044, 155_260_560)),
        "Y": (("PAR1", 10_001, 2_649_520), ("PAR2", 59_034_050, 59_363_566)),
    },
}


def par_name(assembly: str, chrom: str, pos: int) -> str | None:
    """The PAR (``PAR1``/``PAR2``) containing ``chrom:pos`` (canonical chrom name), or None."""
    for name, start, end in PARS[assembly].get(chrom, ()):
        if start <= pos <= end:
            return name
    return None
