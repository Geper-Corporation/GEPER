"""SYNTHETIC data generators for the sample-QC engine tests (geper/tests/test_engine_sample_qc_*.py). NO PATIENT DATA.

Every file written here is SYNTHETIC: genotypes are drawn under Hardy-Weinberg equilibrium from uniform allele
frequencies, sites are independent (no linkage disequilibrium), reads are binomial with a small symmetric error rate, and
contigs carry the real primary-assembly lengths so the engine's assembly checks are exercised. Every VCF carries a
``##SYNTHETIC`` header line. Loaded by the tests with importlib (this directory is not a package).
"""

from __future__ import annotations

import gzip
import random
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

AUTOSOME_LENGTHS = {
    "GRCh37": {"1": 249250621, "2": 243199373, "3": 198022430, "4": 191154276, "5": 180915260, "6": 171115067,
               "7": 159138663, "8": 146364022, "9": 141213431, "10": 135534747, "11": 135006516, "12": 133851895,
               "13": 115169878, "14": 107349540, "15": 102531392, "16": 90354753, "17": 81195210, "18": 78077248,
               "19": 59128983, "20": 63025520, "21": 48129895, "22": 51304566},
    "GRCh38": {"1": 248956422, "2": 242193529, "3": 198295559, "4": 190214555, "5": 181538259, "6": 170805979,
               "7": 159345973, "8": 145138636, "9": 138394717, "10": 133797422, "11": 135086622, "12": 133275309,
               "13": 114364328, "14": 107043718, "15": 101991189, "16": 90338345, "17": 83257441, "18": 80373285,
               "19": 58617616, "20": 64444167, "21": 46709983, "22": 50818468},
}  # fmt: skip
SEX_LENGTHS = {"GRCh37": {"X": 155270560, "Y": 59373566}, "GRCh38": {"X": 156040895, "Y": 57227415}}
# A position inside PAR1 of each assembly (GRC tables) and a non-PAR chrX start.
PAR1_X = {"GRCh37": (60001, 2699520), "GRCh38": (10001, 2781479)}
# GRCh37-PAR1-only window: inside GRCh37 PAR1 but OUTSIDE GRCh38 PAR1 is impossible (38 PAR1 is larger), so the
# assembly-specific window used by the tests is [2699521, 2781479]: PAR in GRCh38, non-PAR in GRCh37.
PAR_DIFF_WINDOW = (2699521, 2781479)

TRANSITION = {"A": "G", "G": "A", "C": "T", "T": "C"}
TRANSVERSION = {"A": ("C", "T"), "G": ("C", "T"), "C": ("A", "G"), "T": ("A", "G")}


@dataclass
class Site:
    chrom: str  # bare name
    pos: int
    ref: str
    alt: str
    af: float  # alternate-allele frequency


@dataclass
class Call:
    dosage: Optional[int]  # 0/1/2 or None for no-call
    ad: Optional[Tuple[int, int]] = None
    gq: int = 60
    gt: Optional[str] = None  # override (e.g. haploid "1", or malformed)


@dataclass
class SyntheticVcf:
    samples: List[str]
    sites: List[Site] = field(default_factory=list)
    calls: List[List[Call]] = field(default_factory=list)  # per site, per sample
    filters: List[str] = field(default_factory=list)


def make_sites(
    rng: random.Random, n: int, *, chroms: Sequence[str], start: int = 3_000_000, step: int = 997, titv: float = 2.0
) -> List[Site]:
    """``n`` independent biallelic SNV sites spread round-robin over ``chroms``; ``titv`` sets the expected Ti/Tv."""
    p_ti = titv / (1.0 + titv)
    out = []
    for i in range(n):
        chrom = chroms[i % len(chroms)]
        pos = start + (i // len(chroms)) * step
        ref = rng.choice("ACGT")
        alt = TRANSITION[ref] if rng.random() < p_ti else rng.choice(TRANSVERSION[ref])
        out.append(Site(chrom, pos, ref, alt, rng.uniform(0.05, 0.95)))
    return out


def autosomes() -> List[str]:
    return [str(i) for i in range(1, 23)]


def hwe(rng: random.Random, af: float) -> int:
    return int(rng.random() < af) + int(rng.random() < af)


def haplotypes(rng: random.Random, sites: Sequence[Site]) -> Tuple[List[int], List[int]]:
    return [int(rng.random() < s.af) for s in sites], [int(rng.random() < s.af) for s in sites]


def child_of(rng: random.Random, father: Tuple[List[int], List[int]], mother: Tuple[List[int], List[int]]) -> Tuple[
    List[int], List[int]
]:  # fmt: skip
    n = len(father[0])
    return (
        [father[rng.random() < 0.5][i] for i in range(n)],
        [mother[rng.random() < 0.5][i] for i in range(n)],
    )


def dosages(h: Tuple[List[int], List[int]]) -> List[int]:
    return [a + b for a, b in zip(h[0], h[1])]


def reads_for(rng: random.Random, alt_fraction: float, depth: int, error: float = 0.002) -> Tuple[int, int]:
    p = alt_fraction * (1 - error) + (1 - alt_fraction) * error
    alt = rng.binomialvariate(depth, p)
    return depth - alt, alt


def call_from_reads(ref: int, alt: int) -> Optional[int]:
    d = ref + alt
    if d == 0:
        return None
    f = alt / d
    return 0 if f < 0.15 else 2 if f > 0.85 else 1


def contig_lines(assembly: str, prefix: str) -> List[str]:
    lens = {**AUTOSOME_LENGTHS[assembly], **SEX_LENGTHS[assembly]}
    return [f"##contig=<ID={prefix}{c},length={n}>" for c, n in lens.items()]


def write_vcf(
    path: str,
    vcf: SyntheticVcf,
    *,
    assembly: str = "GRCh38",
    prefix: str = "chr",
    include_hom_ref: bool = True,
    af_info: bool = True,
) -> str:
    """Write a VCF (gzip when ``path`` ends in .gz). Sites where every sample is hom-ref/no-call are dropped when
    ``include_hom_ref`` is False (a variant-only VCF)."""
    lines = [
        "##fileformat=VCFv4.2",
        "##SYNTHETIC=generated by geper/tests/fixtures/engine_sample_qc/synthetic_vcf.py; no patient data",
        f"##reference={assembly}",
        *contig_lines(assembly, prefix),
        '##INFO=<ID=AF,Number=A,Type=Float,Description="SYNTHETIC population alternate allele frequency">',
        '##FILTER=<ID=LowQual,Description="SYNTHETIC">',
        '##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">',
        '##FORMAT=<ID=AD,Number=R,Type=Integer,Description="Allelic depths">',
        '##FORMAT=<ID=DP,Number=1,Type=Integer,Description="Depth">',
        '##FORMAT=<ID=GQ,Number=1,Type=Integer,Description="Genotype quality">',
        "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t" + "\t".join(vcf.samples),
    ]
    gt_text = {0: "0/0", 1: "0/1", 2: "1/1", None: "./."}
    for i, s in enumerate(vcf.sites):
        calls = vcf.calls[i]
        if not include_hom_ref and all(c.dosage in (0, None) and c.gt is None for c in calls):
            continue
        fields = []
        for c in calls:
            gt = c.gt if c.gt is not None else gt_text[c.dosage]
            ad = f"{c.ad[0]},{c.ad[1]}" if c.ad else "."
            dp = str(sum(c.ad)) if c.ad else "."
            fields.append(f"{gt}:{ad}:{dp}:{c.gq}")
        filt = vcf.filters[i] if vcf.filters else "PASS"
        info = f"AF={s.af:.4f}" if af_info else "."
        lines.append(
            f"{prefix}{s.chrom}\t{s.pos}\t.\t{s.ref}\t{s.alt}\t50\t{filt}\t{info}\tGT:AD:DP:GQ\t" + "\t".join(fields)
        )
    text = "\n".join(lines) + "\n"
    if path.endswith(".gz"):
        # mtime=0 keeps the bytes (and so the recorded input sha256) identical across writes.
        with open(path, "wb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz:
            gz.write(text.encode("utf-8"))
    else:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
    return path


def single_sample(
    *,
    sample: str = "S1",
    sex: str = "XX",
    n_auto: int = 4000,
    n_x: int = 400,
    n_par: int = 200,
    assembly: str = "GRCh38",
    seed: int = 1,
    contamination: float = 0.0,
    depth: int = 40,
    titv: float = 2.0,
    x_start: Optional[int] = None,
    error: float = 0.002,
) -> SyntheticVcf:
    """One sample, reads simulated: autosomal sites, chrX non-PAR sites (hemizygous in an XY sample) and chrX PAR1 sites
    (diploid in both). ``contamination`` mixes that fraction of reads from an independent HWE contaminant;
    ``error`` is the symmetric per-read sequencing error rate."""
    rng = random.Random(seed)
    sites = make_sites(rng, n_auto, chroms=autosomes(), titv=titv)
    xs = make_sites(rng, n_x, chroms=["X"], start=x_start or 10_000_000, step=1009, titv=titv)
    par_lo, par_hi = PAR1_X[assembly]
    par = make_sites(
        rng, n_par, chroms=["X"], start=par_lo + 1000, step=max(1, (par_hi - par_lo - 2000) // max(1, n_par))
    )
    vcf = SyntheticVcf(samples=[sample])
    for kind, group in (("auto", sites), ("x", xs), ("par", par)):
        for s in group:
            if kind == "x" and sex == "XY":
                d = 2 * int(rng.random() < s.af)
            else:
                d = hwe(rng, s.af)
            if kind == "x" and sex == "XY":
                c = 2 * int(rng.random() < s.af)
            else:
                c = hwe(rng, s.af)
            frac = (1 - contamination) * d / 2 + contamination * c / 2
            ref, alt = reads_for(rng, frac, depth, error)
            called = call_from_reads(ref, alt)
            vcf.sites.append(s)
            vcf.calls.append([Call(called, (ref, alt))])
    return vcf


def joint(samples: Dict[str, List[int]], sites: List[Site], depth: int = 30) -> SyntheticVcf:
    """A jointly called multi-sample VCF from true dosages (explicit 0/0 calls kept). No read noise in the calls."""
    names = list(samples)
    vcf = SyntheticVcf(samples=names)
    for i, s in enumerate(sites):
        vcf.sites.append(s)
        row = []
        for n in names:
            d = samples[n][i]
            ad = (depth, 0) if d == 0 else (depth // 2, depth - depth // 2) if d == 1 else (0, depth)
            row.append(Call(d, ad))
        vcf.calls.append(row)
    return vcf


def family(seed: int, n_sites: int) -> Tuple[List[Site], Dict[str, List[int]]]:
    """SYNTHETIC family: founders F (father), M (mother), U (unrelated), M2 (second partner of F); children C1, C2 of F x M
    (full siblings), H of F x M2 (half-sib of C1, C2), G child of C1 x U (grandchild of F and M; C2 is its aunt/uncle)."""
    rng = random.Random(seed)
    sites = make_sites(rng, n_sites, chroms=autosomes())
    hf, hm, hu, hm2 = (haplotypes(rng, sites) for _ in range(4))
    hc1 = child_of(rng, hf, hm)
    hc2 = child_of(rng, hf, hm)
    hh = child_of(rng, hf, hm2)
    hg = child_of(rng, hc1, hu)
    return sites, {
        "F": dosages(hf),
        "M": dosages(hm),
        "U": dosages(hu),
        "M2": dosages(hm2),
        "C1": dosages(hc1),
        "C2": dosages(hc2),
        "H": dosages(hh),
        "G": dosages(hg),
    }


FAMILY_PED = (
    "# SYNTHETIC pedigree for geper/tests/test_engine_sample_qc_identity.py\n"
    "FAM1 F 0 0 1 1\n"
    "FAM1 M 0 0 2 1\n"
    "FAM1 M2 0 0 2 1\n"
    "FAM1 U 0 0 1 1\n"
    "FAM1 C1 F M 2 2\n"
    "FAM1 C2 F M 1 1\n"
    "FAM1 H F M2 1 1\n"
    "FAM1 G U C1 2 1\n"
)


def idxstats(
    *,
    assembly: str = "GRCh38",
    sex: str = "XX",
    reads_per_base: float = 0.2,
    y_mappability: float = 0.6,
    xx_y_noise: float = 0.004,
    prefix: str = "chr",
    seed: int = 3,
) -> str:
    """SYNTHETIC ``samtools idxstats`` text. XX: X at autosomal density, Y near zero (mis-mapping noise). XY: X at half
    density, Y at half density times a mappability factor."""
    rng = random.Random(seed)
    rows = []
    for c, n in AUTOSOME_LENGTHS[assembly].items():
        rows.append((f"{prefix}{c}", n, int(n * reads_per_base * rng.uniform(0.98, 1.02))))
    xl, yl = SEX_LENGTHS[assembly]["X"], SEX_LENGTHS[assembly]["Y"]
    x_factor = 1.0 if sex == "XX" else 0.5
    y_factor = xx_y_noise if sex == "XX" else 0.5 * y_mappability
    rows.append((f"{prefix}X", xl, int(xl * reads_per_base * x_factor)))
    rows.append((f"{prefix}Y", yl, int(yl * reads_per_base * y_factor)))
    rows.append((f"{prefix}M", 16569, 50000))
    out = [f"{name}\t{length}\t{mapped}\t{mapped // 100}" for name, length, mapped in rows]
    out.append("*\t0\t0\t12345")
    return "\n".join(out) + "\n"


def panel_text(sites: Iterable[Site], assembly: str, prefix: str = "chr") -> str:
    lines = [f"#assembly={assembly}", "# SYNTHETIC fingerprint panel", "#chrom\tpos\tref\talt"]
    lines += [f"{prefix}{s.chrom}\t{s.pos}\t{s.ref}\t{s.alt}" for s in sites]
    return "\n".join(lines) + "\n"
