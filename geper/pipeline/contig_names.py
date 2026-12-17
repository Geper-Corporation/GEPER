"""
One contig-name normaliser for GEPER's resources (QA_REPORT.md QA-F09).

Six helpers each stripped the `chr` prefix and special-cased the mitochondrial contig in their own way, and none upper-cased what was
left: `chrx`, `x`, `chrm` and `m` reached a RefSeq lookup, Ensembl, the offline bundle, UCSC and the AlphaMissense catalogue
unmapped, and the lookups silently returned nothing. They all use these two functions now.

No imports on purpose: modules on both sides of GEPER's import cycles (hgvs_utils, the providers, the models) can use it.
"""

from __future__ import annotations


def canonical_contig(chrom: str) -> str:
    """
    The bare, Ensembl/NCBI-style name: `chr17`/`17` -> `17`; any case of `X`/`Y` -> `X`/`Y`; any case of `M`/`MT` -> `MT`.
    The `chr` prefix is removed in any case. Other contigs (scaffolds, alts) keep their spelling after the prefix.
    """
    bare = chrom.strip()
    if bare[:3].lower() == "chr":
        bare = bare[3:]
    upper = bare.upper()
    if upper in ("M", "MT"):
        return "MT"
    if upper in ("X", "Y"):
        return upper
    return bare


def ucsc_contig(chrom: str) -> str:
    """The UCSC-style name (`chr17`, `chrX`, `chrM`; never `chrMT`), as UCSC and the AlphaMissense catalogue spell contigs."""
    bare = canonical_contig(chrom)
    return "chrM" if bare == "MT" else f"chr{bare}"
