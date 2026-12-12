"""SYNTHETIC trio generator for geper/tests/test_engine_family_*.py. Every genotype here is invented.

Proband CHILD (male), father DAD, mother MOM, GRCh38. ``trio_multi.vcf`` in this directory is ``multi_sample_vcf(SITES)``
(test_engine_family_inputs.py pins the two together; regenerate with ``python synth.py``).

Planted sites (the truth the tests check):
  2:1000   C>T  child 0/1, parents 0/0 high quality           -> possible de novo
  2:2000   G>A  child 0/1, father 0/1                         -> inherited
  2:3000   A>G  child 0/1, father 0/0 at depth 5 / GQ 12      -> de novo pattern FILTERED (low-depth parent)
  2:4000   T>C  child 0/1, father 0/0 with 3 alt reads of 40  -> possible de novo, parental-alt-reads flag
  2:5000   G>C  child 0/1, father ./.                         -> de novo status undetermined
  3:11000/12000 GENEA  paternal + maternal                    -> compound het in trans (transmission)
  3:31000/32000 GENEB  paternal + paternal                    -> in cis
  3:51000/52000 GENEC  both parents het at both               -> phase unknown
  3:71000/72000 GENED  both parents het, child 0|1 / 1|0 PS   -> in trans (read-backed)
  4:1000   A>T  child 1/1, both parents 0/1                   -> recessive homozygous
  5:1000   C>G  child 1/1, father 0/0, mother 0/1             -> Mendelian inconsistent
  X:1000000  PAR1   child 0/1, parents 0/0                    -> possible de novo (diploid PAR)
  X:5000000  nonPAR child 1, mother 0/1                       -> X-linked hemizygous, carrier mother
  X:6000000  nonPAR child 1, mother 0/0                       -> possible de novo (hemizygous)
  X:7000000  nonPAR child 0/1 (diploid het in a male)         -> ploidy anomaly, no de novo
plus N_BACKGROUND Mendelian-consistent high-quality sites on chromosome 1.
"""

from __future__ import annotations

import os
from typing import Dict, List, Optional, Sequence, Tuple

HERE = os.path.dirname(os.path.abspath(__file__))
IDS = ("CHILD", "DAD", "MOM")
N_BACKGROUND = 300
GRCH38_CONTIGS = (("1", 248956422), ("2", 242193529), ("3", 198295559), ("4", 190214555), ("5", 181538259),
                  ("X", 156040895), ("Y", 57227415))  # fmt: skip

# (gt, ad_ref, ad_alt, dp, gq, ps)
Geno = Tuple[str, Optional[int], Optional[int], int, int, Optional[str]]
Site = Tuple[str, int, str, str, Tuple[Geno, Geno, Geno]]


def g(
    gt: str, ref: Optional[int] = None, alt: Optional[int] = None, dp: int = 40, gq: int = 99, ps: Optional[str] = None
) -> Geno:
    if ref is None and alt is None:
        n_alt = sum(1 for a in gt.replace("|", "/").split("/") if a == "1")
        n = len(gt.replace("|", "/").split("/"))
        alt = round(dp * n_alt / n)
        ref = dp - alt
    return (gt, ref, alt, dp, gq, ps)


_BACKGROUND_PATTERNS = (
    ("0/1", "0/1", "0/0"),
    ("0/1", "0/0", "0/1"),
    ("1/1", "1/1", "0/1"),
    ("0/1", "0/1", "0/1"),
    ("1/1", "1/1", "1/1"),
    ("0/1", "1/1", "0/0"),
    ("0/0", "0/1", "0/1"),
    ("0/1", "0/1", "1/1"),
)


def background(n: int = N_BACKGROUND, chrom: str = "1", start: int = 1_000_000, step: int = 1000) -> List[Site]:
    out: List[Site] = []
    for i in range(n):
        c, d, m = _BACKGROUND_PATTERNS[i % len(_BACKGROUND_PATTERNS)]
        out.append((chrom, start + i * step, "A", "G", (g(c), g(d), g(m))))
    return out


PLANTED: List[Site] = [
    ("2", 1000, "C", "T", (g("0/1", 20, 20), g("0/0", 40, 0), g("0/0", 38, 0, dp=38))),
    ("2", 2000, "G", "A", (g("0/1"), g("0/1"), g("0/0"))),
    ("2", 3000, "A", "G", (g("0/1"), g("0/0", 5, 0, dp=5, gq=12), g("0/0"))),
    ("2", 4000, "T", "C", (g("0/1", 19, 21), g("0/0", 37, 3), g("0/0"))),
    ("2", 5000, "G", "C", (g("0/1"), g("./.", 0, 0, dp=0, gq=0), g("0/0"))),
    ("3", 11000, "C", "T", (g("0/1"), g("0/1"), g("0/0"))),
    ("3", 12000, "G", "A", (g("0/1"), g("0/0"), g("0/1"))),
    ("3", 31000, "C", "T", (g("0/1"), g("0/1"), g("0/0"))),
    ("3", 32000, "G", "A", (g("0/1"), g("0/1"), g("0/0"))),
    ("3", 51000, "C", "T", (g("0/1"), g("0/1"), g("0/1"))),
    ("3", 52000, "G", "A", (g("0/1"), g("0/1"), g("0/1"))),
    ("3", 71000, "C", "T", (g("0|1", ps="71000"), g("0/1"), g("0/1"))),
    ("3", 72000, "G", "A", (g("1|0", ps="71000"), g("0/1"), g("0/1"))),
    ("4", 1000, "A", "T", (g("1/1"), g("0/1"), g("0/1"))),
    ("5", 1000, "C", "G", (g("1/1"), g("0/0"), g("0/1"))),
    ("X", 1_000_000, "C", "T", (g("0/1", 20, 20), g("0/0"), g("0/0"))),
    ("X", 5_000_000, "C", "T", (g("1", 0, 30, dp=30), g("0", 30, 0, dp=30), g("0/1"))),
    ("X", 6_000_000, "G", "A", (g("1", 0, 30, dp=30), g("0", 30, 0, dp=30), g("0/0"))),
    ("X", 7_000_000, "T", "C", (g("0/1"), g("0", 30, 0, dp=30), g("0/0"))),
]

SITES: List[Site] = background() + PLANTED

_CHROM_ORDER = {c: i for i, (c, _) in enumerate(GRCH38_CONTIGS)}


def _sorted(sites: Sequence[Site]) -> List[Site]:
    return sorted(sites, key=lambda s: (_CHROM_ORDER[s[0]], s[1]))


def _header(samples: Sequence[str], extra: Sequence[str] = (), prefix: str = "") -> List[str]:
    lines = ["##fileformat=VCFv4.2", "##source=SYNTHETIC geper family engine test data"]
    lines += [f"##contig=<ID={prefix}{c},length={n}>" for c, n in GRCH38_CONTIGS]
    lines += list(extra)
    lines += [
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">',
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">',
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allele depths">',
        '##FORMAT=<ID=PS,Number=1,Type=Integer,Description="Phase set">',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t" + "\t".join(samples),
    ]
    return lines


def _fmt(geno: Geno) -> str:
    gt, ref, alt, dp, gq, ps = geno
    ad = "." if ref is None else f"{ref},{alt}"
    return f"{gt}:{gq}:{dp}:{ad}:{ps if ps else '.'}"


def multi_sample_vcf(sites: Sequence[Site] = SITES, samples: Sequence[str] = IDS, prefix: str = "") -> str:
    lines = _header(samples, prefix=prefix)
    for chrom, pos, ref, alt, genos in _sorted(sites):
        lines.append(
            f"{prefix}{chrom}\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT:GQ:DP:AD:PS\t"
            + "\t".join(_fmt(x) for x in genos)
        )
    return "\n".join(lines) + "\n"


def single_sample_vcf(sites: Sequence[Site], member: int, *, mode: str) -> str:
    """mode: "explicit" (every site written with its ALT, even when hom-ref), "variant_only" (only records where this member
    carries ALT), "gvcf" (non-carrier sites written as reference blocks ``<NON_REF>`` with END)."""
    extra = ['##ALT=<ID=NON_REF,Description="any non-reference allele">'] if mode == "gvcf" else []
    lines = _header([IDS[member]], extra=extra)
    for chrom, pos, ref, alt, genos in _sorted(sites):
        geno = genos[member]
        carries = "1" in geno[0]
        if carries or mode == "explicit":
            lines.append(f"{chrom}\t{pos}\t.\t{ref}\t{alt}\t50\tPASS\t.\tGT:GQ:DP:AD:PS\t{_fmt(geno)}")
        elif mode == "gvcf" and "." not in geno[0]:
            gt, _, _, dp, gq, _ = geno
            lines.append(f"{chrom}\t{pos}\t.\t{ref}\t<NON_REF>\t.\t.\tEND={pos}\tGT:GQ:MIN_DP\t{gt}:{gq}:{dp}")
    return "\n".join(lines) + "\n"


PED_TEXT = "FAM1\tCHILD\tDAD\tMOM\t1\t2\nFAM1\tDAD\t0\t0\t1\t1\nFAM1\tMOM\t0\t0\t2\t1\n"
GENES_BED = (
    "#assembly=GRCh38\n"
    "# SYNTHETIC gene intervals (BED, 0-based start)\n"
    "3\t9999\t20000\tGENEA\n3\t29999\t40000\tGENEB\n3\t49999\t60000\tGENEC\n3\t69999\t80000\tGENED\n"
)

# TEST-ONLY thresholds: not laboratory-approved values.
TEST_SOURCE = "TEST-ONLY synthetic threshold, not laboratory-approved"


def config(**overrides: float) -> Dict[str, Dict[str, object]]:
    values: Dict[str, float] = {
        "de_novo_min_child_gq": 20,
        "de_novo_min_child_dp": 10,
        "de_novo_child_min_ab": 0.3,
        "de_novo_child_max_ab": 0.7,
        "de_novo_hemizygous_min_ab": 0.9,
        "de_novo_min_parent_gq": 20,
        "de_novo_min_parent_dp": 10,
        "de_novo_max_parent_ab": 0.1,
        "mendelian_min_gq": 20,
        "mendelian_min_dp": 10,
        "mendelian_max_error_rate": 0.05,
        "mendelian_min_informative_sites": 100,
        "comphet_max_variants_per_gene": 20,
    }
    values.update(overrides)
    return {k: {"value": v, "source": TEST_SOURCE} for k, v in values.items()}


if __name__ == "__main__":
    with open(os.path.join(HERE, "trio_multi.vcf"), "w", encoding="utf-8") as fh:
        fh.write(multi_sample_vcf())
    with open(os.path.join(HERE, "trio.ped"), "w", encoding="utf-8") as fh:
        fh.write(PED_TEXT)
    with open(os.path.join(HERE, "genes.bed"), "w", encoding="utf-8") as fh:
        fh.write(GENES_BED)
