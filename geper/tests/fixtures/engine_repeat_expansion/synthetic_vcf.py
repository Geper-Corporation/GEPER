"""SYNTHETIC ExpansionHunter-style VCF builder for the repeat-expansion engine tests. NO PATIENT DATA.

Every record is invented. Contigs are named ``synthetic_contig_N`` and positions are placeholders: they are NOT real
GRCh37/GRCh38 coordinates of any locus. The layout mirrors ExpansionHunter v3-v5 output (INFO END/REF/RL/RU/VARID/REPID,
FORMAT GT:SO:REPCN:REPCI:ADSP:ADFL:ADIR:LC, ALT ``<STRn>``).

``python synthetic_vcf.py`` rewrites the committed golden VCFs in this directory from ``GOLDEN_CASES``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

HERE = Path(__file__).resolve().parent

# locus -> (caller id, repeat unit as ExpansionHunter reports it, reference repeat count, contig index)
LOCI: Dict[str, Tuple[str, str, int, int]] = {
    "HTT": ("HTT", "CAG", 19, 1),
    "FMR1": ("FMR1", "CGG", 20, 2),
    "DMPK": ("DMPK", "CAG", 5, 3),  # ExpansionHunter reports DMPK's CTG on the reference plus strand as CAG
    "FXN": ("FXN", "GAA", 6, 4),
    "ATXN3": ("ATXN3", "CTG", 14, 5),  # reverse-complement orientation: exercises motif equivalence
    "C9orf72": ("C9ORF72", "GGCCCC", 2, 6),
}

HEADER = [
    "##fileformat=VCFv4.1",
    "##comment=SYNTHETIC TEST FIXTURE for geper repeat-expansion engine tests. No patient data. Coordinates are placeholders.",
    '##INFO=<ID=SVTYPE,Number=1,Type=String,Description="Type of structural variant">',
    '##INFO=<ID=END,Number=1,Type=Integer,Description="End position of the variant">',
    '##INFO=<ID=REF,Number=1,Type=Integer,Description="Reference copy number">',
    '##INFO=<ID=RL,Number=1,Type=Integer,Description="Reference length in bp">',
    '##INFO=<ID=RU,Number=1,Type=String,Description="Repeat unit in the reference orientation">',
    '##INFO=<ID=REPID,Number=1,Type=String,Description="Repeat identifier as specified in the variant catalog">',
    '##INFO=<ID=VARID,Number=1,Type=String,Description="Variant identifier as specified in the variant catalog">',
    '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
    '##FORMAT=<ID=SO,Number=1,Type=String,Description="Type of reads that support the allele">',
    '##FORMAT=<ID=REPCN,Number=1,Type=String,Description="Number of repeat units spanned by the allele">',
    '##FORMAT=<ID=REPCI,Number=1,Type=String,Description="Confidence interval for REPCN">',
    '##FORMAT=<ID=ADSP,Number=1,Type=String,Description="Number of spanning reads consistent with the allele">',
    '##FORMAT=<ID=ADFL,Number=1,Type=String,Description="Number of flanking reads consistent with the allele">',
    '##FORMAT=<ID=ADIR,Number=1,Type=String,Description="Number of in-repeat reads consistent with the allele">',
    '##FORMAT=<ID=LC,Number=1,Type=Float,Description="Locus coverage">',
]
CHROM_LINE = "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSYNTHETIC_SAMPLE"

Allele = Tuple[int, int, int, str]  # (estimate, ci_low, ci_high, support)


def record(
    locus: str,
    alleles: Sequence[Allele],
    lc: float = 40.0,
    *,
    caller_id: Optional[str] = None,
    repid: Optional[str] = None,
    ru: Optional[str] = None,
    ref_units: Optional[int] = None,
    contig: Optional[str] = None,
    pos: Optional[int] = None,
) -> str:
    cid, default_ru, default_ref, idx = LOCI.get(locus, (locus, "CAG", 10, 9))
    cid = caller_id or cid
    ru = ru or default_ru
    ref = default_ref if ref_units is None else ref_units
    pos = pos if pos is not None else idx * 1000
    contig = contig or f"synthetic_contig_{idx}"
    rl = ref * len(ru)
    alts = sorted({a[0] for a in alleles if a[0] != ref})
    gt = "/".join("0" if a[0] == ref else str(alts.index(a[0]) + 1) for a in alleles)
    alt = ",".join(f"<STR{n}>" for n in alts) or "."
    so = "/".join(a[3] for a in alleles)
    repcn = "/".join(str(a[0]) for a in alleles)
    repci = "/".join(f"{a[1]}-{a[2]}" for a in alleles)
    adsp = "/".join("10" if a[3] == "SPANNING" else "0" for a in alleles)
    adfl = "/".join("3" for _ in alleles)
    adir = "/".join("12" if a[3] == "INREPEAT" else "0" for a in alleles)
    info = f"END={pos + rl};REF={ref};RL={rl};RU={ru};VARID={cid};REPID={repid or cid}"
    sample = f"{gt}:{so}:{repcn}:{repci}:{adsp}:{adfl}:{adir}:{lc}"
    return "\t".join(
        [contig, str(pos), ".", "C", alt, ".", "PASS", info, "GT:SO:REPCN:REPCI:ADSP:ADFL:ADIR:LC", sample]
    )


def vcf(records: Sequence[str], extra_header: Sequence[str] = ()) -> str:
    return "\n".join([*HEADER, *extra_header, CHROM_LINE, *records]) + "\n"


def S(n: int, lo: Optional[int] = None, hi: Optional[int] = None) -> Allele:
    """A spanning-read allele with a CI (default: exact)."""
    return (n, n if lo is None else lo, n if hi is None else hi, "SPANNING")


NORMAL: Dict[str, List[Allele]] = {
    "HTT": [S(17), S(19)],
    "FMR1": [S(20), S(30, 29, 31)],
    "DMPK": [S(5), S(12)],
    "FXN": [S(6), S(9)],
    "ATXN3": [S(14), S(23, 22, 24)],
    "C9orf72": [S(2), S(8)],
}


def golden_case(overrides: Dict[str, Optional[List[Allele]]], lc: Optional[Dict[str, float]] = None) -> str:
    recs = []
    for locus, alleles in NORMAL.items():
        a = overrides.get(locus, alleles)
        if a is None:  # locus omitted from the file
            continue
        recs.append(record(locus, a, (lc or {}).get(locus, 40.0)))
    return vcf(recs)


GOLDEN_CASES: Dict[str, str] = {
    "normal": golden_case({}),
    "intermediate": golden_case({"HTT": [S(17), S(30, 29, 31)]}),
    "premutation": golden_case({"DMPK": [S(5), S(40, 38, 42)]}),
    "full": golden_case({"FMR1": [S(20), (250, 220, 400, "INREPEAT")]}),
    "hd_40_42": golden_case({"HTT": [S(40), S(42, 41, 43)]}),
    "missing_locus": golden_case({"ATXN3": None}),
    "low_coverage": golden_case({}, lc={"FXN": 8.0}),
}


def write_golden() -> None:
    for name, text in GOLDEN_CASES.items():
        (HERE / f"synthetic_{name}.vcf").write_text(text, encoding="utf-8")


if __name__ == "__main__":
    write_golden()
