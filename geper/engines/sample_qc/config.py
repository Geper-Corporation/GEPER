"""Laboratory configuration for the sample-QC gate. The engine supplies NO acceptance thresholds.

Shape (``SampleQcConfig.from_mapping``)::

    {
      "config_id": "LAB-SOP-QC-012 v3",            # optional label
      "vcf": {"filter_policy": "pass_only"},        # optional; "pass_only" (default) or "pass_or_missing"
      "metrics": {
        "titv_ratio":        {"min": .., "max": .., "min_sites": .., "required": true, "threshold_source": "..."},
        "het_hom_alt_ratio": {"min": .., "max": .., "min_sites": .., ...},
        "snv_count":         {"min": .., "max": .., ...},
        "indel_count":       {"min": .., "max": .., ...},
        "genetic_sex":       {"min_x_sites": .., "x_het_min_xx": .., "x_het_max_xy": ..,
                              "y_ratio_min_xy": .., "y_ratio_max_xx": .., "x_ratio_min_xx": .., "x_ratio_max_xy": ..,
                              "min_autosomal_reads": .., ...},
        "contamination":     {"max": .., "min_sites": .., "min_depth": .., "max_depth": .., "min_gq": ..,
                              "af_info_field": "AF", "allow_uncorrected": false, ...},
        "fingerprint":       {"min_sites": .., "min_concordance": .., "absent_site_policy": "missing", ...},
        "relatedness":       {"min_sites": .., "absent_site_policy": "missing", ...}
      }
    }

Every metric entry needs ``threshold_source`` (who set the numbers, e.g. a laboratory SOP and its version). ``required``
defaults to false. Unknown keys anywhere are refused. A metric missing from the config is still reported, as not_assessed.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Tuple

from .vcf import FILTER_PASS_ONLY, FILTER_POLICIES

ABSENT_MISSING = "missing"
ABSENT_HOM_REF = "hom_ref"
ABSENT_SITE_POLICIES: Tuple[str, ...] = (ABSENT_MISSING, ABSENT_HOM_REF)

METRIC_NAMES: Tuple[str, ...] = (
    "titv_ratio",
    "het_hom_alt_ratio",
    "snv_count",
    "indel_count",
    "genetic_sex",
    "contamination",
    "fingerprint",
    "relatedness",
)

_FRACTION = "fraction"  # float in [0, 1]
_POS_FLOAT = "nonneg_float"
_INT = "nonneg_int"
_STR = "str"
_BOOL = "bool"
_POLICY = "absent_policy"

_PARAMS: Dict[str, Dict[str, str]] = {
    "titv_ratio": {"min": _POS_FLOAT, "max": _POS_FLOAT, "min_sites": _INT},
    "het_hom_alt_ratio": {"min": _POS_FLOAT, "max": _POS_FLOAT, "min_sites": _INT},
    "snv_count": {"min": _INT, "max": _INT},
    "indel_count": {"min": _INT, "max": _INT},
    "genetic_sex": {
        "min_x_sites": _INT,
        "x_het_min_xx": _FRACTION,
        "x_het_max_xy": _FRACTION,
        "y_ratio_min_xy": _POS_FLOAT,
        "y_ratio_max_xx": _POS_FLOAT,
        "x_ratio_min_xx": _POS_FLOAT,
        "x_ratio_max_xy": _POS_FLOAT,
        "min_autosomal_reads": _INT,
    },
    "contamination": {
        "max": _FRACTION,
        "min_sites": _INT,
        "min_depth": _INT,
        "max_depth": _INT,
        "min_gq": _INT,
        "af_info_field": _STR,
        "allow_uncorrected": _BOOL,
    },
    "fingerprint": {"min_sites": _INT, "min_concordance": _FRACTION, "absent_site_policy": _POLICY},
    "relatedness": {"min_sites": _INT, "absent_site_policy": _POLICY},
}
_MANDATORY: Dict[str, Tuple[str, ...]] = {
    "contamination": ("min_sites",),
    "fingerprint": ("min_sites",),
    "relatedness": ("min_sites",),
}
# Pairs (low, high) that must both be present or both absent, with low < high.
_PAIRS: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "genetic_sex": (
        ("x_het_max_xy", "x_het_min_xx"),
        ("y_ratio_max_xx", "y_ratio_min_xy"),
        ("x_ratio_max_xy", "x_ratio_min_xx"),
    ),
}
_COMMON_KEYS = ("required", "threshold_source")
_TOP_KEYS = ("config_id", "vcf", "metrics")
_VCF_KEYS = ("filter_policy",)


class ConfigError(ValueError):
    pass


def _check_value(metric: str, key: str, kind: str, value: Any) -> Any:
    where = f"metrics.{metric}.{key}"
    if kind == _BOOL:
        if not isinstance(value, bool):
            raise ConfigError(f"{where} must be true or false")
        return value
    if kind == _STR:
        if not isinstance(value, str) or not value.strip():
            raise ConfigError(f"{where} must be a non-empty string")
        return value
    if kind == _POLICY:
        if value not in ABSENT_SITE_POLICIES:
            raise ConfigError(f"{where} must be one of {ABSENT_SITE_POLICIES}")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where} must be a number")
    if not math.isfinite(float(value)) or value < 0:
        raise ConfigError(f"{where} must be a finite number >= 0")
    if kind == _INT:
        if not isinstance(value, int) and not float(value).is_integer():
            raise ConfigError(f"{where} must be an integer")
        return int(value)
    if kind == _FRACTION and not 0.0 <= float(value) <= 1.0:
        raise ConfigError(f"{where} must be within [0, 1]")
    return float(value)


@dataclass(frozen=True)
class MetricConfig:
    name: str
    threshold_source: str
    required: bool = False
    params: Dict[str, Any] = field(default_factory=dict)

    def get(self, key: str) -> Any:
        return self.params.get(key)

    def to_mapping(self) -> Dict[str, Any]:
        return {**self.params, "required": self.required, "threshold_source": self.threshold_source}

    @classmethod
    def from_mapping(cls, name: str, raw: Any) -> "MetricConfig":
        if name not in _PARAMS:
            raise ConfigError(f"metrics.{name}: unknown metric (known: {', '.join(METRIC_NAMES)})")
        if not isinstance(raw, Mapping):
            raise ConfigError(f"metrics.{name} must be a mapping")
        allowed = set(_PARAMS[name]) | set(_COMMON_KEYS)
        unknown = sorted(set(raw) - allowed)
        if unknown:
            raise ConfigError(f"metrics.{name}: unknown keys {unknown}")
        source = raw.get("threshold_source")
        if not isinstance(source, str) or not source.strip():
            raise ConfigError(f"metrics.{name}.threshold_source must name where the thresholds come from")
        required = raw.get("required", False)
        if not isinstance(required, bool):
            raise ConfigError(f"metrics.{name}.required must be true or false")
        params = {k: _check_value(name, k, _PARAMS[name][k], v) for k, v in raw.items() if k not in _COMMON_KEYS}
        for k in _MANDATORY.get(name, ()):
            if k not in params:
                raise ConfigError(f"metrics.{name}.{k} is required (the engine has no default)")
        for low, high in _PAIRS.get(name, ()):
            if (low in params) != (high in params):
                raise ConfigError(f"metrics.{name}: {low} and {high} must be configured together")
            if low in params and not params[low] < params[high]:
                raise ConfigError(f"metrics.{name}: {low} must be < {high}")
        if "min" in params and "max" in params and params["min"] > params["max"]:
            raise ConfigError(f"metrics.{name}: min must be <= max")
        if "min_depth" in params and "max_depth" in params and params["min_depth"] > params["max_depth"]:
            raise ConfigError(f"metrics.{name}: min_depth must be <= max_depth")
        if name == "genetic_sex":
            if "x_het_min_xx" in params and "min_x_sites" not in params:
                raise ConfigError("metrics.genetic_sex.min_x_sites is required with the chrX heterozygosity thresholds")
            idx = "y_ratio_min_xy" in params or "x_ratio_min_xx" in params
            if idx and "min_autosomal_reads" not in params:
                raise ConfigError("metrics.genetic_sex.min_autosomal_reads is required with the depth-ratio thresholds")
        return cls(name=name, threshold_source=source, required=required, params=params)


@dataclass(frozen=True)
class SampleQcConfig:
    metrics: Dict[str, MetricConfig]
    filter_policy: str = FILTER_PASS_ONLY
    config_id: Optional[str] = None

    def metric(self, name: str) -> Optional[MetricConfig]:
        if name not in METRIC_NAMES:
            raise KeyError(name)
        return self.metrics.get(name)

    def to_mapping(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "vcf": {"filter_policy": self.filter_policy},
            "metrics": {n: self.metrics[n].to_mapping() for n in METRIC_NAMES if n in self.metrics},
        }
        if self.config_id is not None:
            out["config_id"] = self.config_id
        return out

    @classmethod
    def from_mapping(cls, raw: Any) -> "SampleQcConfig":
        if not isinstance(raw, Mapping):
            raise ConfigError("config must be a mapping")
        unknown = sorted(set(raw) - set(_TOP_KEYS))
        if unknown:
            raise ConfigError(f"unknown top-level config keys {unknown}")
        config_id = raw.get("config_id")
        if config_id is not None and (not isinstance(config_id, str) or not config_id.strip()):
            raise ConfigError("config_id must be a non-empty string when given")
        vcf = raw.get("vcf", {})
        if not isinstance(vcf, Mapping):
            raise ConfigError("vcf must be a mapping")
        unknown = sorted(set(vcf) - set(_VCF_KEYS))
        if unknown:
            raise ConfigError(f"vcf: unknown keys {unknown}")
        policy = vcf.get("filter_policy", FILTER_PASS_ONLY)
        if policy not in FILTER_POLICIES:
            raise ConfigError(f"vcf.filter_policy must be one of {FILTER_POLICIES}")
        metrics_raw = raw.get("metrics")
        if not isinstance(metrics_raw, Mapping):
            raise ConfigError("metrics must be a mapping (it may be empty)")
        metrics = {str(n): MetricConfig.from_mapping(str(n), m) for n, m in metrics_raw.items()}
        return cls(metrics=metrics, filter_policy=str(policy), config_id=config_id)
