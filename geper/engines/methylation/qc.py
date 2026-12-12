"""QC configuration, bisulfite/enzymatic conversion rate, and QC metric evaluation.

No threshold has a default. Every threshold comes from a laboratory QC configuration file (JSON) whose ``threshold_source``
is recorded on every metric. A metric whose value or threshold is missing is ``not_assessed``, which makes the document
``unavailable`` (shared/genomic_result.py).

QC configuration (JSON object)::

    {
      "config_id": "...", "version": "...", "threshold_source": "who set these and on what basis",
      "min_cpg_depth": 10,                       # per-CpG depth for a CpG to count as covered (sequencing assays)
      "min_cpgs_per_region": 5,                  # covered CpGs (or valid array probes) needed to analyse a region
      "min_conversion_rate": 0.99,               # bisulfite / EM-seq / array assays
      "min_mean_cpg_depth": 20,                  # sequencing assays, over target CpGs reported in the input
      "min_target_cpg_fraction_covered": 0.8     # covered target CpGs / expected target CpGs
    }
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

from .model import MethylationInputError, iter_lines

QC_PASS = "pass"
QC_FAIL = "fail"
QC_NOT_ASSESSED = "not_assessed"

_NUMERIC_KEYS: Tuple[str, ...] = (
    "min_conversion_rate",
    "min_mean_cpg_depth",
    "min_target_cpg_fraction_covered",
)
_INT_KEYS: Tuple[str, ...] = ("min_cpg_depth", "min_cpgs_per_region")


@dataclass(frozen=True)
class QCConfig:
    config_id: Optional[str]
    version: Optional[str]
    threshold_source: Optional[str]
    min_cpg_depth: Optional[int]
    min_cpgs_per_region: Optional[int]
    min_conversion_rate: Optional[float]
    min_mean_cpg_depth: Optional[float]
    min_target_cpg_fraction_covered: Optional[float]


EMPTY_QC_CONFIG = QCConfig(None, None, None, None, None, None, None, None)


def qc_config_from_mapping(data: Any) -> QCConfig:
    if not isinstance(data, dict):
        raise MethylationInputError("qc_config_malformed: expected a JSON object")
    known = set(_NUMERIC_KEYS) | set(_INT_KEYS) | {"config_id", "version", "threshold_source"}
    unknown = sorted(set(data) - known)
    if unknown:
        raise MethylationInputError(f"qc_config_malformed: unknown keys {unknown}")
    for k in _INT_KEYS:
        v = data.get(k)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 1):
            raise MethylationInputError(f"qc_config_malformed: {k} must be an integer >= 1")
    for k in _NUMERIC_KEYS:
        v = data.get(k)
        if v is not None and (not isinstance(v, (int, float)) or isinstance(v, bool) or v < 0):
            raise MethylationInputError(f"qc_config_malformed: {k} must be a number >= 0")
    for k in ("min_conversion_rate", "min_target_cpg_fraction_covered"):
        v = data.get(k)
        if v is not None and v > 1:
            raise MethylationInputError(f"qc_config_malformed: {k} must be <= 1")
    src = data.get("threshold_source")
    if src is not None and (not isinstance(src, str) or src.strip() == ""):
        raise MethylationInputError("qc_config_malformed: threshold_source must be a non-empty string")
    return QCConfig(
        config_id=data.get("config_id"),
        version=data.get("version"),
        threshold_source=src,
        min_cpg_depth=data.get("min_cpg_depth"),
        min_cpgs_per_region=data.get("min_cpgs_per_region"),
        min_conversion_rate=data.get("min_conversion_rate"),
        min_mean_cpg_depth=data.get("min_mean_cpg_depth"),
        min_target_cpg_fraction_covered=data.get("min_target_cpg_fraction_covered"),
    )


def load_qc_config(path: str) -> QCConfig:
    with open(path, encoding="utf-8") as fh:
        try:
            data = json.load(fh)
        except json.JSONDecodeError as exc:
            raise MethylationInputError(f"qc_config_malformed: {exc.msg}") from None
    return qc_config_from_mapping(data)


# ── conversion rate ────────────────────────────────────────────────────────────────────────────────────────────────────────
_CONTEXT_LINE = re.compile(r"^C methylated in (CpG|CHG|CHH|Unknown \(CN or CHN\)) context:\s*([0-9.]+)%\s*$")


def conversion_from_chh(chh_methylation_fraction: float) -> float:
    """Conversion rate approximated as 1 - (fraction of CHH cytosines reported methylated). CHH methylation is near zero in
    most human somatic tissues, so residual CHH 'methylation' is mostly unconverted cytosine. This is an approximation
    (a spike-in such as unmethylated lambda DNA measures it directly)."""
    if not 0.0 <= chh_methylation_fraction <= 1.0:
        raise ValueError("CHH methylation fraction must be in [0, 1]")
    return 1.0 - chh_methylation_fraction


@dataclass(frozen=True)
class ConversionEstimate:
    conversion_rate: float
    chh_methylation_percent: float
    source_line: str


def parse_bismark_report_conversion(path: str) -> ConversionEstimate:
    """Read ``C methylated in CHH context: x%`` from a Bismark alignment report (``*_report.txt``) or methylation-extractor
    splitting report (``*_splitting_report.txt``). Refuses a file without the line or with conflicting values."""
    found: Dict[str, Tuple[float, str]] = {}
    for _, line in iter_lines(path):
        m = _CONTEXT_LINE.match(line.strip())
        if m is None:
            continue
        ctx, pct = m.group(1), float(m.group(2))
        if not 0.0 <= pct <= 100.0:
            raise MethylationInputError(f"conversion_report_malformed: {ctx} percentage {pct} out of range")
        if ctx in found and found[ctx][0] != pct:
            raise MethylationInputError(f"conversion_report_malformed: conflicting {ctx} values")
        found[ctx] = (pct, line.strip())
    if "CHH" not in found:
        raise MethylationInputError("conversion_report_malformed: no 'C methylated in CHH context' line")
    pct, text = found["CHH"]
    return ConversionEstimate(conversion_from_chh(pct / 100.0), pct, text)


# ── metrics ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
def metric(
    name: str,
    value: Optional[float],
    threshold: Optional[float],
    source: Optional[str],
    *,
    comparison: str = ">=",
    note: Optional[str] = None,
) -> Dict[str, Any]:
    """One QC metric. ``not_assessed`` when the value, the threshold or its source is missing."""
    if value is None or threshold is None or source is None:
        verdict = QC_NOT_ASSESSED
    elif comparison == ">=":
        verdict = QC_PASS if value >= threshold else QC_FAIL
    else:
        verdict = QC_PASS if value <= threshold else QC_FAIL
    m: Dict[str, Any] = {
        "name": name,
        "value": None if value is None else round(value, 6),
        "threshold": threshold,
        "comparison": comparison,
        "threshold_source": source,
        "verdict": verdict,
    }
    if note is not None:
        m["note"] = note
    return m


def overall_verdict(metrics: Any) -> str:
    verdicts = [m["verdict"] for m in metrics]
    if not verdicts:
        return QC_NOT_ASSESSED
    if QC_FAIL in verdicts:
        return QC_FAIL
    if all(v == QC_PASS for v in verdicts):
        return QC_PASS
    return QC_NOT_ASSESSED
