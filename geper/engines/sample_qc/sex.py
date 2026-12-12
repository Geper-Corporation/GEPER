"""Genetic sex CHECK: karyotypic sex category consistent with the data, compared with the declared sex.

Outputs one of ``XX-consistent``, ``XY-consistent``, ``ambiguous`` or ``not_assessed``. This is a sample-identity QC signal;
it never infers gender and never assigns a sex to a person. Missing data never yields a category.

Evidence
  1. chrX heterozygosity from the VCF: het / (het + hom-alt) over PASS biallelic SNVs on chrX OUTSIDE the pseudoautosomal
     regions (PAR table below). Haploid chrX calls (a caller that already assumed a ploidy) are counted and NOT used.
  2. Optional ``samtools idxstats``: chrX and chrY read density (mapped reads / chromosome length) divided by the pooled
     autosomal read density (sum of mapped autosomal reads / sum of autosomal lengths). Two X copies give about 1.0 for X;
     one X about 0.5. chrY density is reduced by its low mappability, so its thresholds must come from the laboratory's own
     known-sex samples.
Each available evidence is called XX or XY against the CONFIGURED thresholds (none are built in) or ambiguous in between.
All available evidence agreeing gives that category; any disagreement gives ``ambiguous`` (e.g. 47,XXY, 45,X, mosaicism,
contamination, or a technical problem).

Verdict
  * category not_assessed -> not_assessed;
  * no declared sex (or declared "unknown") -> not_assessed (nothing to compare);
  * ambiguous -> not_assessed with a review reason (not labelled a swap: sex-chromosome aneuploidy is biology);
  * declared female/XX vs XY-consistent, or declared male/XY vs XX-consistent -> FAIL (possible sample swap; a mismatch can
    also have a biological or record-keeping explanation, which a reviewer resolves);
  * otherwise pass.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Tuple

from ..genome_wide import aneuploidy as gw_aneuploidy
from ..genome_wide import common as gw
from .config import MetricConfig
from .metrics import FAIL, NOT_ASSESSED, PASS, metric_record
from .vcf import CHR_X, HAPLOID, HET, HOM_ALT, SNV, Record, SampleQcRefusal

XX = "XX-consistent"
XY = "XY-consistent"
AMBIGUOUS = "ambiguous"
CATEGORY_NOT_ASSESSED = "not_assessed"
CATEGORIES = (XX, XY, AMBIGUOUS, CATEGORY_NOT_ASSESSED)

# Pseudoautosomal regions, 1-based inclusive, as published by the Genome Reference Consortium.
PAR_REGIONS: Dict[str, Dict[str, Tuple[Tuple[int, int], ...]]] = {
    "GRCh37": {
        "X": ((60001, 2699520), (154931044, 155260560)),
        "Y": ((10001, 2649520), (59034050, 59363566)),
    },
    "GRCh38": {
        "X": ((10001, 2781479), (155701383, 156030895)),
        "Y": ((10001, 2781479), (56887903, 57217415)),
    },
}
PAR_SOURCE = (
    "Genome Reference Consortium, 'Human Genome Overview' assembly data, Pseudoautosomal regions tables for GRCh38.p14 and "
    "GRCh37.p13 (https://www.ncbi.nlm.nih.gov/grc/human), accessed 2026-12-08; coordinates 1-based inclusive"
)

# Declared sex vocabulary -> the karyotypic category it predicts. Anything else (e.g. "unknown") is not compared.
DECLARED_EXPECTATION: Dict[str, str] = {"female": XX, "xx": XX, "male": XY, "xy": XY}
DECLARED_UNKNOWN = ("unknown", "not_recorded", "")


def in_par(assembly: str, chrom: str, pos: int) -> bool:
    for start, end in PAR_REGIONS[assembly].get(chrom, ()):
        if start <= pos <= end:
            return True
    return False


class XHeterozygosity:
    """Consumer: chrX non-PAR het / hom-alt counts for one sample."""

    def __init__(self, assembly: str, sample_index: int = 0) -> None:
        gw.check_assembly(assembly)
        self.assembly = assembly
        self.idx = sample_index
        self.het = 0
        self.hom_alt = 0
        self.haploid = 0
        self.par_sites = 0
        self.filtered = 0
        self.other_excluded = 0

    def consume(self, rec: Record) -> None:
        if rec.chrom_class != CHR_X or rec.vtype != SNV:
            return
        if not rec.filter_ok:
            self.filtered += 1
            return
        if in_par(self.assembly, CHR_X, rec.pos):
            self.par_sites += 1
            return
        kind = rec.calls[self.idx].kind
        if kind == HET:
            self.het += 1
        elif kind == HOM_ALT:
            self.hom_alt += 1
        elif kind == HAPLOID:
            self.haploid += 1
        else:
            self.other_excluded += 1

    def ratio(self) -> Optional[float]:
        n = self.het + self.hom_alt
        return self.het / n if n else None

    def to_dict(self) -> Dict[str, Any]:
        r = self.ratio()
        return {
            "x_nonpar_het": self.het,
            "x_nonpar_hom_alt": self.hom_alt,
            "x_het_fraction": None if r is None else round(r, 4),
            "x_haploid_calls_not_used": self.haploid,
            "x_par_sites_excluded": self.par_sites,
            "x_records_failing_filter_policy": self.filtered,
            "x_other_genotypes_excluded": self.other_excluded,
        }


def idxstats_ratios(idxstats_text: str, assembly: str) -> Dict[str, Any]:
    """chrX / chrY read density normalised to the pooled autosomal density, from ``samtools idxstats`` output. Refuses a
    malformed file, mixed naming, missing autosomes or lengths that contradict the assembly. Reuses the genome-wide parser."""
    gw.check_assembly(assembly)
    try:
        rows = gw_aneuploidy.parse_idxstats(idxstats_text)
        gw.naming_style([r.name for r in rows if r.name != "*"])
    except gw.GenomeWideRefusal as exc:
        raise SampleQcRefusal(exc.reasons) from exc
    lengths = {**gw.AUTOSOME_LENGTHS[assembly], **gw.SEX_CHROMOSOME_LENGTHS[assembly]}
    found: Dict[str, gw_aneuploidy.IdxstatsRow] = {}
    problems: List[str] = []
    for r in rows:
        c = gw.canonical_chrom(r.name)
        if c in lengths:
            if r.length != lengths[c]:
                problems.append(f"chromosome_length_contradicts_{assembly}:{r.name}={r.length}")
            if c in found:
                problems.append(f"chromosome_listed_twice:{r.name}")
            found[c] = r
    missing = [c for c in gw.AUTOSOMES + gw.SEX_CHROMOSOMES if c not in found]
    if missing:
        problems.append("chromosomes_missing:" + ",".join(missing))
    if problems:
        raise SampleQcRefusal(problems)
    auto_reads = sum(found[c].mapped for c in gw.AUTOSOMES)
    auto_len = sum(found[c].length for c in gw.AUTOSOMES)
    auto_density = auto_reads / auto_len
    out: Dict[str, Any] = {"autosomal_mapped_reads": auto_reads, "x_ratio": None, "y_ratio": None}
    if auto_reads > 0:
        out["x_ratio"] = round((found["X"].mapped / found["X"].length) / auto_density, 4)
        out["y_ratio"] = round((found["Y"].mapped / found["Y"].length) / auto_density, 4)
    out["x_mapped_reads"] = found["X"].mapped
    out["y_mapped_reads"] = found["Y"].mapped
    return out


def _call(value: Optional[float], xx_side: Optional[float], xy_side: Optional[float], xx_high: bool) -> Optional[str]:
    """XX / XY / ambiguous for one evidence; None when not configured or no value. ``xx_high``: XX lies above the band."""
    if value is None or xx_side is None or xy_side is None:
        return None
    if xx_high:
        if value >= xx_side:
            return XX
        if value <= xy_side:
            return XY
    else:
        if value <= xx_side:
            return XX
        if value >= xy_side:
            return XY
    return AMBIGUOUS


def infer_sex_category(
    x_het: XHeterozygosity, idx: Optional[Mapping[str, Any]], config: Optional[MetricConfig]
) -> Tuple[str, Dict[str, Any], List[str]]:
    """(category, per-evidence calls, reasons). Pure: depends only on the counts, ratios and configured thresholds."""
    reasons: List[str] = []
    calls: Dict[str, Any] = {}
    if config is None:
        return CATEGORY_NOT_ASSESSED, calls, ["metric_not_configured"]
    n_x = x_het.het + x_het.hom_alt
    if config.get("x_het_min_xx") is not None:
        min_sites = int(config.get("min_x_sites"))
        if n_x < min_sites:
            reasons.append(f"too_few_chrX_nonpar_sites:{n_x}<{min_sites}")
        else:
            calls["x_heterozygosity"] = _call(
                x_het.ratio(), config.get("x_het_min_xx"), config.get("x_het_max_xy"), True
            )
    else:
        reasons.append("x_heterozygosity_thresholds_not_configured")
    if idx is None:
        reasons.append("idxstats_not_supplied")
    else:
        min_reads = config.get("min_autosomal_reads")
        if min_reads is None:
            reasons.append("depth_ratio_thresholds_not_configured")
        elif int(idx["autosomal_mapped_reads"]) < int(min_reads):
            reasons.append(f"too_few_autosomal_reads:{idx['autosomal_mapped_reads']}<{min_reads}")
        else:
            y = _call(idx.get("y_ratio"), config.get("y_ratio_max_xx"), config.get("y_ratio_min_xy"), False)
            x = _call(idx.get("x_ratio"), config.get("x_ratio_min_xx"), config.get("x_ratio_max_xy"), True)
            if y is not None:
                calls["y_depth_ratio"] = y
            if x is not None:
                calls["x_depth_ratio"] = x
    made = {v for v in calls.values() if v is not None}
    if not made:
        reasons.append("no_usable_sex_evidence")
        return CATEGORY_NOT_ASSESSED, calls, reasons
    if len(made) == 1:
        return made.pop(), calls, reasons
    return AMBIGUOUS, calls, reasons


def sex_metric(
    x_het: XHeterozygosity,
    idx: Optional[Mapping[str, Any]],
    config: Optional[MetricConfig],
    declared_sex: Optional[str],
) -> Dict[str, Any]:
    category, calls, reasons = infer_sex_category(x_het, idx, config)
    declared_norm = None if declared_sex is None else declared_sex.strip().lower()
    expected = DECLARED_EXPECTATION.get(declared_norm or "")
    if declared_norm is not None and expected is None and declared_norm not in DECLARED_UNKNOWN:
        raise SampleQcRefusal([f"declared_sex_unrecognised:{declared_sex}"])
    detail: Dict[str, Any] = {
        **x_het.to_dict(),
        "idxstats": dict(idx) if idx is not None else None,
        "evidence_calls": calls,
        "declared_sex": declared_sex,
        "declared_expectation": expected,
        "par_source": PAR_SOURCE,
        "par_regions": {c: [list(r) for r in regs] for c, regs in PAR_REGIONS[x_het.assembly].items()},
    }
    threshold = None
    if config is not None:
        threshold = {k: config.get(k) for k in sorted(config.params)}
    verdict = NOT_ASSESSED
    out_reasons = list(reasons)
    if category == CATEGORY_NOT_ASSESSED:
        pass
    elif expected is None:
        out_reasons.append("declared_sex_not_supplied:nothing_to_compare")
    elif category == AMBIGUOUS:
        out_reasons.append(
            "inferred_sex_ambiguous:review_required(sex-chromosome aneuploidy, mosaicism, contamination?)"
        )
    elif category != expected:
        verdict = FAIL
        out_reasons.append(
            f"sex_mismatch:declared={declared_sex}:inferred={category}:possible_sample_swap(or a biological/record "
            "explanation; review required)"
        )
    else:
        verdict = PASS
    return metric_record(
        name="genetic_sex",
        value=category,
        verdict=verdict,
        method="chrX non-PAR heterozygosity (VCF) and chrX/chrY normalised read-depth ratios (samtools idxstats)",
        threshold=threshold,
        comparison="inferred category == category expected from declared sex",
        config=config,
        reasons=out_reasons,
        detail=detail,
    )
