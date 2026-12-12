"""Metric records and the variant-statistics metrics (Ti/Tv, het/hom-alt ratio, SNV and indel counts).

Every metric is a record ``{name, value, threshold, comparison, threshold_source, required, verdict, reasons, method,
detail}``. ``verdict`` is ``pass`` / ``fail`` / ``not_assessed``. A metric without a configured threshold, or without enough
data, is ``not_assessed``; it never becomes a pass.

Ti/Tv and het/hom-alt are computed over PASS (per the configured filter policy), biallelic SNVs on the autosomes where the
sample carries the alternate allele (het or hom-alt). SNV and indel counts are over PASS biallelic records on autosomes, X and
Y where the sample carries the alternate allele; they are not assessed when no record passed the filter policy (an empty
or wholly filtered VCF never passes a count check).
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from .config import MetricConfig
from .vcf import (
    AUTOSOME,
    CHR_X,
    CHR_Y,
    HAPLOID,
    HET,
    HOM_ALT,
    INDEL,
    MISSING,
    MULTIALLELIC,
    OTHER,
    SNV,
    UNPARSEABLE,
    Record,
)

PASS = "pass"
FAIL = "fail"
NOT_ASSESSED = "not_assessed"
VERDICTS = (PASS, FAIL, NOT_ASSESSED)


def metric_record(
    *,
    name: str,
    value: Any,
    verdict: str,
    method: str,
    threshold: Any = None,
    comparison: Optional[str] = None,
    config: Optional[MetricConfig] = None,
    reasons: Optional[List[str]] = None,
    detail: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if verdict not in VERDICTS:
        raise ValueError(f"verdict {verdict!r}")
    return {
        "name": name,
        "value": value,
        "threshold": threshold,
        "comparison": comparison,
        "threshold_source": config.threshold_source if config is not None else None,
        "required": bool(config.required) if config is not None else False,
        "verdict": verdict,
        "reasons": list(reasons or []),
        "method": method,
        "detail": dict(detail or {}),
    }


def range_metric(
    *,
    name: str,
    value: Optional[float],
    n_sites: int,
    config: Optional[MetricConfig],
    method: str,
    detail: Dict[str, Any],
    default_min_sites: int = 1,
) -> Dict[str, Any]:
    """Evaluate ``value`` against the configured ``min``/``max``. No config, no threshold, too few sites or an undefined
    value -> not_assessed."""
    lo = config.get("min") if config is not None else None
    hi = config.get("max") if config is not None else None
    threshold = {"min": lo, "max": hi} if (lo is not None or hi is not None) else None
    comparison = "min <= value <= max (absent bound not applied)" if threshold else None
    min_sites = config.get("min_sites") if config is not None else None
    min_sites = default_min_sites if min_sites is None else int(min_sites)
    detail = {**detail, "n_sites": n_sites, "min_sites": min_sites}
    reasons: List[str] = []
    if config is None:
        reasons.append("metric_not_configured")
    elif threshold is None:
        reasons.append("no_threshold_configured")
    if n_sites < min_sites:
        reasons.append(f"too_few_sites:{n_sites}<{min_sites}")
    if value is None:
        reasons.append("value_undefined")
    if reasons:
        return metric_record(
            name=name,
            value=value,
            verdict=NOT_ASSESSED,
            method=method,
            threshold=threshold,
            comparison=comparison,
            config=config,
            reasons=reasons,
            detail=detail,
        )
    assert value is not None
    fails = []
    if lo is not None and value < lo:
        fails.append(f"{name}_below_min:{value}<{lo}")
    if hi is not None and value > hi:
        fails.append(f"{name}_above_max:{value}>{hi}")
    return metric_record(
        name=name,
        value=value,
        verdict=FAIL if fails else PASS,
        method=method,
        threshold=threshold,
        comparison=comparison,
        config=config,
        reasons=fails,
        detail=detail,
    )


class VariantStats:
    """Consumer: counts for Ti/Tv, het/hom-alt and SNV/indel numbers for one sample (``sample_index`` in the record)."""

    def __init__(self, sample_index: int = 0) -> None:
        self.idx = sample_index
        self.transitions = 0
        self.transversions = 0
        self.het = 0
        self.hom_alt = 0
        self.snv = 0
        self.indel = 0
        self.other_type = 0
        self.multiallelic_records = 0
        self.filtered_records = 0
        self.records_considered = 0  # primary-chromosome records passing the filter policy (any genotype)
        self.gt_missing = 0
        self.gt_haploid = 0
        self.gt_other = 0
        self.gt_unparseable = 0

    def consume(self, rec: Record) -> None:
        if rec.chrom_class not in (AUTOSOME, CHR_X, CHR_Y):
            return
        if not rec.filter_ok:
            self.filtered_records += 1
            return
        self.records_considered += 1
        if rec.vtype == MULTIALLELIC:
            self.multiallelic_records += 1
            return
        kind = rec.calls[self.idx].kind
        if kind == HET or kind == HOM_ALT:
            if rec.vtype == SNV:
                self.snv += 1
                if rec.chrom_class == AUTOSOME:
                    if rec.is_transition:
                        self.transitions += 1
                    else:
                        self.transversions += 1
                    if kind == HET:
                        self.het += 1
                    else:
                        self.hom_alt += 1
            elif rec.vtype == INDEL:
                self.indel += 1
            else:
                self.other_type += 1
        elif kind == MISSING:
            self.gt_missing += 1
        elif kind == HAPLOID:
            self.gt_haploid += 1
        elif kind == OTHER:
            self.gt_other += 1
        elif kind == UNPARSEABLE:
            self.gt_unparseable += 1

    def exclusions(self) -> Dict[str, int]:
        return {
            "records_failing_filter_policy": self.filtered_records,
            "multiallelic_records": self.multiallelic_records,
            "gt_missing": self.gt_missing,
            "gt_haploid": self.gt_haploid,
            "gt_other_ploidy_or_allele": self.gt_other,
            "gt_unparseable": self.gt_unparseable,
        }


def titv_metric(stats: VariantStats, config: Optional[MetricConfig]) -> Dict[str, Any]:
    n = stats.transitions + stats.transversions
    value = round(stats.transitions / stats.transversions, 4) if stats.transversions else None
    return range_metric(
        name="titv_ratio",
        value=value,
        n_sites=n,
        config=config,
        method="transitions / transversions over PASS biallelic autosomal SNVs carried by the sample",
        detail={"transitions": stats.transitions, "transversions": stats.transversions, "excluded": stats.exclusions()},
    )


def het_hom_metric(stats: VariantStats, config: Optional[MetricConfig]) -> Dict[str, Any]:
    n = stats.het + stats.hom_alt
    value = round(stats.het / stats.hom_alt, 4) if stats.hom_alt else None
    return range_metric(
        name="het_hom_alt_ratio",
        value=value,
        n_sites=n,
        config=config,
        method="heterozygous / homozygous-alternate genotypes over PASS biallelic autosomal SNVs",
        detail={"het": stats.het, "hom_alt": stats.hom_alt, "excluded": stats.exclusions()},
    )


def count_metric(name: str, count: int, stats: VariantStats, config: Optional[MetricConfig]) -> Dict[str, Any]:
    return range_metric(
        name=name,
        value=count,
        n_sites=stats.records_considered,
        config=config,
        method=f"number of PASS biallelic {'SNV' if name == 'snv_count' else 'indel'} records on autosomes, X and Y "
        "where the sample carries the alternate allele",
        detail={
            "other_variant_types": stats.other_type,
            "records_considered": stats.records_considered,
            "excluded": stats.exclusions(),
        },
    )
