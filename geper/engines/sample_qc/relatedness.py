"""Pairwise relatedness with the KING-robust kinship estimator, compared with the relationships a PED file declares.

Estimator (Manichaikul A, Mychaleckyj JC, Rich SS, Daly K, Sale M, Chen WM. Robust relationship inference in genome-wide
association studies. Bioinformatics 2010;26(22):2867-2873, doi:10.1093/bioinformatics/btq559, PMID 20926424), the
between-family ("robust") form, over SNVs genotyped in both individuals::

    phi_ij = (N_AaAa - 2 N_AA,aa) / (2 N_Aa(i)) + 1/2 - 1/4 (N_Aa(i) + N_Aa(j)) / N_Aa(i)

where N_AaAa = sites where both are heterozygous, N_AA,aa = sites with opposite homozygotes, N_Aa(i) = heterozygous sites
of individual i, and i is the individual with FEWER heterozygous sites (the paper uses the smaller heterozygosity to guard
against inflation from excess heterozygosity).

Relationship classes (Manichaikul et al. 2010, Table 1, "derived using powers of 2"; the same ranges are given in the KING
manual): phi > 2^-1.5 (0.354) duplicate / MZ twin; (2^-2.5, 2^-1.5] = (0.177, 0.354] first degree; (2^-3.5, 2^-2.5] =
(0.0884, 0.177] second degree; (2^-4.5, 2^-3.5] = (0.0442, 0.0884] third degree; otherwise unrelated (beyond third degree).
Parent-offspring and full siblings are both first degree; the IBS0 fraction (opposite-homozygote sites / sites) is reported
for a reviewer (it is near zero for parent-offspring) but not used to split the class.

Declared relationship: the pedigree kinship from the PED (``ped.expected_kinship``) mapped through the SAME class ranges. A
declared/inferred class mismatch is a QC FAIL (possible sample swap, mis-attributed parentage, or undisclosed relatedness;
a reviewer resolves which). Inputs: PASS biallelic autosomal SNVs. Pairs with fewer than ``min_sites`` shared genotyped
sites are not assessed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .config import ABSENT_HOM_REF, ABSENT_MISSING, MetricConfig
from .metrics import FAIL, NOT_ASSESSED, PASS, metric_record
from .ped import Pedigree, expected_kinship
from .vcf import AUTOSOME, HOM_REF, SNV, Record

DUPLICATE = "duplicate_or_mz_twin"
FIRST = "first_degree"
SECOND = "second_degree"
THIRD = "third_degree"
UNRELATED = "unrelated"
CLASSES = (DUPLICATE, FIRST, SECOND, THIRD, UNRELATED)

# Lower bounds (exclusive) of each class, Manichaikul et al. 2010 Table 1.
KING_LOWER_BOUNDS: Tuple[Tuple[str, float], ...] = (
    (DUPLICATE, 2**-1.5),
    (FIRST, 2**-2.5),
    (SECOND, 2**-3.5),
    (THIRD, 2**-4.5),
)
KING_CITATION = (
    "Manichaikul A et al. Robust relationship inference in genome-wide association studies. Bioinformatics "
    "2010;26(22):2867-2873. doi:10.1093/bioinformatics/btq559. PMID 20926424 (estimator: KING-robust between-family "
    "form; class ranges: Table 1)"
)

SiteKey = Tuple[str, int, str, str]


def classify_kinship(phi: float) -> str:
    for name, lower in KING_LOWER_BOUNDS:
        if phi > lower:
            return name
    return UNRELATED


@dataclass
class PairCounts:
    n_sites: int = 0
    het_a: int = 0
    het_b: int = 0
    both_het: int = 0
    opposite_hom: int = 0

    def add(self, a: int, b: int) -> None:
        self.n_sites += 1
        if a == 1:
            self.het_a += 1
            if b == 1:
                self.both_het += 1
        if b == 1:
            self.het_b += 1
        if (a == 0 and b == 2) or (a == 2 and b == 0):
            self.opposite_hom += 1


def king_robust(c: PairCounts) -> Optional[float]:
    """KING-robust kinship; ``None`` when the less heterozygous individual has no heterozygous site."""
    n_min = min(c.het_a, c.het_b)
    if n_min == 0:
        return None
    return (c.both_het - 2 * c.opposite_hom) / (2 * n_min) + 0.5 - 0.25 * (c.het_a + c.het_b) / n_min


def _usable(rec: Record) -> bool:
    return rec.chrom_class == AUTOSOME and rec.vtype == SNV and rec.filter_ok


class InFilePairs:
    """Consumer: pairwise counts among all sample columns of ONE (jointly called) VCF; ./. is missing."""

    def __init__(self, samples: Sequence[str]) -> None:
        self.samples = list(samples)
        n = len(self.samples)
        self.pairs: Dict[Tuple[int, int], PairCounts] = {
            (i, j): PairCounts() for i in range(n) for j in range(i + 1, n)
        }

    def consume(self, rec: Record) -> None:
        if not self.pairs or not _usable(rec):
            return
        d = [c.dosage for c in rec.calls]
        for (i, j), pc in self.pairs.items():
            a, b = d[i], d[j]
            if a is not None and b is not None:
                pc.add(a, b)

    def named(self) -> Dict[Tuple[str, str], PairCounts]:
        return {(self.samples[i], self.samples[j]): pc for (i, j), pc in self.pairs.items()}


class GenotypeTable:
    """Consumer: one sample's dosages at usable sites, for comparison ACROSS files. Filtered / non-diploid calls at
    autosomal SNVs are stored as None so that ``hom_ref`` absent-site policy never turns them into hom-ref."""

    def __init__(self, sample: str, sample_index: int = 0) -> None:
        self.sample = sample
        self.idx = sample_index
        self.dosages: Dict[SiteKey, Optional[int]] = {}
        self.explicit_hom_ref = 0

    def consume(self, rec: Record) -> None:
        if rec.chrom_class != AUTOSOME or rec.vtype != SNV:
            return
        call = rec.calls[self.idx]
        d = call.dosage if rec.filter_ok else None
        self.dosages[rec.site_key] = d
        if d is not None and call.kind == HOM_REF:
            self.explicit_hom_ref += 1


def cross_file_counts(a: GenotypeTable, b: GenotypeTable, absent_site_policy: str) -> Tuple[PairCounts, List[str]]:
    """Counts between two samples from DIFFERENT files. With policy ``missing`` only sites present (and called) in both
    are used, and a file without any explicit hom-ref call cannot be used (in a variant-only VCF, absence is not hom-ref and
    the intersection of variant sites biases kinship upward)."""
    reasons: List[str] = []
    pc = PairCounts()
    if absent_site_policy == ABSENT_MISSING:
        for t in (a, b):
            if t.explicit_hom_ref == 0:
                reasons.append(f"no_explicit_hom_ref_calls:{t.sample}:variant_only_vcf_cannot_be_compared")
        if reasons:
            return pc, reasons
        small, large = (a, b) if len(a.dosages) <= len(b.dosages) else (b, a)
        for k, d1 in small.dosages.items():
            d2 = large.dosages.get(k)
            if d1 is None or d2 is None:
                continue
            if small is a:
                pc.add(d1, d2)
            else:
                pc.add(d2, d1)
        return pc, reasons
    if absent_site_policy != ABSENT_HOM_REF:
        raise ValueError(absent_site_policy)
    for k in set(a.dosages) | set(b.dosages):
        d1 = a.dosages[k] if k in a.dosages else 0
        d2 = b.dosages[k] if k in b.dosages else 0
        if d1 is not None and d2 is not None:
            pc.add(d1, d2)
    return pc, reasons


def pair_result(
    a: str, b: str, counts: PairCounts, ped: Optional[Pedigree], min_sites: Optional[int], reasons: Sequence[str] = ()
) -> Dict[str, Any]:
    phi = king_robust(counts)
    out_reasons = list(reasons)
    if min_sites is not None and counts.n_sites < min_sites:
        out_reasons.append(f"too_few_shared_sites:{counts.n_sites}<{min_sites}")
    if phi is None:
        out_reasons.append("no_heterozygous_sites")
    assessed = not out_reasons
    inferred = classify_kinship(phi) if phi is not None and assessed else None
    declared_phi = expected_kinship(ped, a, b) if ped is not None else None
    declared = classify_kinship(declared_phi) if declared_phi is not None else None
    if not assessed:
        status = NOT_ASSESSED
    elif declared is None:
        status = "not_declared"
    elif declared == inferred:
        status = PASS
    else:
        status = FAIL
    return {
        "sample_a": a,
        "sample_b": b,
        "kinship": None if phi is None else round(phi, 4),
        "inferred_class": inferred,
        "declared_kinship": declared_phi,
        "declared_class": declared,
        "status": status,
        "reasons": out_reasons,
        "n_sites": counts.n_sites,
        "het_a": counts.het_a,
        "het_b": counts.het_b,
        "both_het": counts.both_het,
        "opposite_hom": counts.opposite_hom,
        "ibs0_fraction": round(counts.opposite_hom / counts.n_sites, 5) if counts.n_sites else None,
    }


def relatedness_metric(
    pairs: Sequence[Mapping[str, Any]],
    ped: Optional[Pedigree],
    config: Optional[MetricConfig],
    *,
    genotyped_samples: Sequence[str],
) -> Dict[str, Any]:
    reasons: List[str] = []
    if config is None:
        reasons.append("metric_not_configured")
    if len(genotyped_samples) < 2:
        reasons.append("fewer_than_two_genotyped_samples")
    if ped is None:
        reasons.append("ped_not_supplied:no_declared_relationships")
    failed = [p for p in pairs if p["status"] == FAIL]
    declared_unassessed = [p for p in pairs if p["status"] == NOT_ASSESSED and ped is not None and p["sample_a"] in ped
                           and p["sample_b"] in ped]  # fmt: skip
    compared = [p for p in pairs if p["status"] in (PASS, FAIL)]
    undeclared = sorted(s for s in genotyped_samples if ped is not None and s not in ped)
    ped_without_genotypes = sorted(
        i for i in (ped.individuals if ped is not None else {}) if i not in genotyped_samples
    )
    for p in failed:
        reasons.append(
            f"relationship_mismatch:{p['sample_a']}~{p['sample_b']}:declared={p['declared_class']}:"
            f"inferred={p['inferred_class']}:kinship={p['kinship']}"
        )
    if config is not None and failed:
        verdict = FAIL
    elif reasons or declared_unassessed or not compared:
        verdict = NOT_ASSESSED
        if declared_unassessed:
            reasons.append(f"declared_pairs_not_assessed:{len(declared_unassessed)}")
        if not compared and ped is not None and len(genotyped_samples) >= 2:
            reasons.append("no_declared_pair_could_be_compared")
    else:
        verdict = PASS
    return metric_record(
        name="relatedness",
        value={"pairs_compared": len(compared), "pairs_mismatched": len(failed), "pairs_total": len(pairs)},
        verdict=verdict,
        method="KING-robust kinship over PASS biallelic autosomal SNVs genotyped in both samples",
        threshold={name: round(lb, 6) for name, lb in KING_LOWER_BOUNDS},
        comparison="inferred KING class == class of the PED-implied kinship, for every genotyped pair listed in the PED",
        config=config,
        reasons=reasons,
        detail={
            "pairs": list(pairs),
            "classification_source": KING_CITATION,
            "min_sites": config.get("min_sites") if config is not None else None,
            "absent_site_policy": (config.get("absent_site_policy") or ABSENT_MISSING) if config is not None else None,
            "genotyped_samples": list(genotyped_samples),
            "genotyped_samples_not_in_ped": undeclared,
            "ped_individuals_without_genotypes": ped_without_genotypes,
        },
    )
