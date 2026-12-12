"""Within-species DNA contamination ESTIMATE from a single-sample VCF (allele balance at homozygous-alternate sites).

Method: CHARR, "Contamination from Homozygous Alternate Reference Reads" (Lu W, Gauthier LD, Poterba T, et al. CHARR
efficiently estimates contamination from DNA sequencing data. Am J Hum Genet 2023;110(12):2068-2076,
doi:10.1016/j.ajhg.2023.10.011, PMID 38000370). At a true homozygous-alternate site an uncontaminated sample has no
reference reads. With contamination fraction c from a contaminant drawn from a population with reference-allele frequency
p, the expected reference allele balance is E[RR / (RR + AR)] = c * p. CHARR is the per-site mean of RR / (p * (RR + AR)).
Lu et al. select autosomal biallelic SNVs with GQ >= 20 and 20 <= DP <= 100; here the depth / GQ bounds are CONFIGURED.

* With a population allele-frequency INFO field (``af_info_field``: alternate-allele frequency, p = 1 - AF) the CHARR
  estimate is reported, plus the pooled form sum(RR) / sum(p * (RR + AR)) (the paper's approximate MLE).
* Without one, only the UNCORRECTED hom-alt reference allele balance sum(RR) / sum(RR + AR) can be computed. It estimates
  c * mean(p), i.e. it UNDER-estimates c. It is reported but only judged against the threshold when the laboratory sets
  ``allow_uncorrected: true``; otherwise the metric is not_assessed.

Not a replacement for VerifyBamID2 (read-level, ancestry-aware likelihood). Known weaknesses (also in the paper): estimates
deflate at high contamination (contaminated hom-alt sites become het calls and drop out), sequencing errors and mapping
artefacts add reference reads, the AF source must match the contaminant's ancestry, and loss-of-heterozygosity / mosaic
regions bias it. Thresholds come only from configuration.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from .config import MetricConfig
from .metrics import FAIL, NOT_ASSESSED, PASS, metric_record
from .vcf import AUTOSOME, HOM_ALT, SNV, Record, info_value

METHOD_CHARR = "CHARR (Lu et al. 2023, AJHG 110:2068): mean over hom-alt SNVs of RR / (p_ref * (RR + AR))"
METHOD_UNCORRECTED = "uncorrected allele-balance heuristic: sum(RR) / sum(RR + AR) at hom-alt SNVs; estimates c * mean(p_ref), an UNDER-estimate"
CITATION = "Lu W et al. Am J Hum Genet 2023;110(12):2068-2076. doi:10.1016/j.ajhg.2023.10.011. PMID 38000370"


class HomAltAlleleBalance:
    """Consumer: reference/alternate read counts at hom-alt autosomal PASS biallelic SNVs passing the configured depth/GQ."""

    def __init__(self, config: Optional[MetricConfig], sample_index: int = 0) -> None:
        self.idx = sample_index
        self.active = config is not None
        self.min_depth = (
            int(config.get("min_depth")) if config is not None and config.get("min_depth") is not None else 0
        )
        max_depth = config.get("max_depth") if config is not None else None
        self.max_depth: Optional[int] = None if max_depth is None else int(max_depth)
        min_gq = config.get("min_gq") if config is not None else None
        self.min_gq: Optional[int] = None if min_gq is None else int(min_gq)
        self.af_field: Optional[str] = config.get("af_info_field") if config is not None else None
        self.n_sites = 0
        self.sum_rr = 0
        self.sum_dp = 0
        self.n_af_sites = 0
        self.sum_ratio = 0.0
        self.sum_rr_af = 0
        self.sum_p_dp = 0.0
        self.excluded: Dict[str, int] = {
            "ad_missing_or_invalid": 0,
            "depth_out_of_range": 0,
            "gq_missing": 0,
            "gq_below_min": 0,
            "af_missing_or_invalid": 0,
            "af_ref_frequency_zero": 0,
        }

    def consume(self, rec: Record) -> None:
        if not self.active or rec.chrom_class != AUTOSOME or rec.vtype != SNV or not rec.filter_ok:
            return
        call = rec.calls[self.idx]
        if call.kind != HOM_ALT:
            return
        ad = call.ad()
        if ad is None or len(ad) != 2:
            self.excluded["ad_missing_or_invalid"] += 1
            return
        rr, ar = ad
        dp = rr + ar
        if dp < self.min_depth or (self.max_depth is not None and dp > self.max_depth) or dp == 0:
            self.excluded["depth_out_of_range"] += 1
            return
        if self.min_gq is not None:
            gq = call.number("GQ")
            if gq is None:
                self.excluded["gq_missing"] += 1
                return
            if gq < self.min_gq:
                self.excluded["gq_below_min"] += 1
                return
        self.n_sites += 1
        self.sum_rr += rr
        self.sum_dp += dp
        if self.af_field is None:
            return
        raw = info_value(rec.info, self.af_field)
        af: Optional[float] = None
        if raw is not None and raw not in ("", "."):
            try:
                af = float(raw)
            except ValueError:
                af = None
        if af is None or not 0.0 <= af <= 1.0:
            self.excluded["af_missing_or_invalid"] += 1
            return
        p = 1.0 - af
        if p <= 0.0:
            self.excluded["af_ref_frequency_zero"] += 1
            return
        self.n_af_sites += 1
        self.sum_ratio += rr / (p * dp)
        self.sum_rr_af += rr
        self.sum_p_dp += p * dp


def contamination_metric(acc: HomAltAlleleBalance, config: Optional[MetricConfig]) -> Dict[str, Any]:
    uncorrected = round(acc.sum_rr / acc.sum_dp, 6) if acc.sum_dp else None
    charr = round(acc.sum_ratio / acc.n_af_sites, 6) if acc.n_af_sites else None
    pooled = round(acc.sum_rr_af / acc.sum_p_dp, 6) if acc.sum_p_dp else None
    detail: Dict[str, Any] = {
        "hom_alt_sites_used": acc.n_sites,
        "hom_alt_sites_with_af": acc.n_af_sites,
        "uncorrected_ref_allele_balance": uncorrected,
        "charr": charr,
        "charr_pooled": pooled,
        "excluded": dict(acc.excluded),
        "af_info_field": acc.af_field,
        "citation": CITATION,
        "not_a_replacement_for": "VerifyBamID2 (read-level contamination estimation)",
    }
    if config is None:
        return metric_record(
            name="contamination",
            value=None,
            verdict=NOT_ASSESSED,
            method=METHOD_CHARR,
            reasons=["metric_not_configured"],
            detail=detail,
        )
    min_sites = int(config.get("min_sites"))
    threshold = config.get("max")
    reasons = []
    if acc.af_field is not None:
        method, value, n = METHOD_CHARR, charr, acc.n_af_sites
    else:
        method, value, n = METHOD_UNCORRECTED, uncorrected, acc.n_sites
        if not config.get("allow_uncorrected"):
            reasons.append("no_population_af_field:uncorrected_estimate_underestimates:not_judged")
    detail["min_sites"] = min_sites
    if threshold is None:
        reasons.append("no_threshold_configured")
    if n < min_sites:
        reasons.append(f"too_few_sites:{n}<{min_sites}")
    if value is None:
        reasons.append("value_undefined")
    if reasons:
        verdict = NOT_ASSESSED
    elif value is not None and threshold is not None and value > threshold:
        verdict = FAIL
        reasons.append(f"contamination_estimate_above_max:{value}>{threshold}")
    else:
        verdict = PASS
    return metric_record(
        name="contamination",
        value=value,
        verdict=verdict,
        method=method,
        threshold=threshold,
        comparison="value <= max",
        config=config,
        reasons=reasons,
        detail=detail,
    )
