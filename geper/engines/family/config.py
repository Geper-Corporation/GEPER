"""Configuration of the family analysis: every threshold is supplied by the caller WITH its source. There are no defaults.

``config`` is a mapping ``{name: {"value": <number>, "source": <non-empty text>}}`` holding exactly the keys in ``REQUIRED``.
A missing or unknown key, a missing source, a non-numeric value or a value outside its range is refused (``ConfigRefusal``):
choosing de novo or Mendelian-error thresholds is a laboratory decision this engine does not make.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Sequence, Tuple

# name -> (kind, minimum, maximum). kind "int" or "fraction" (a float within [0, 1]).
REQUIRED: Dict[str, Tuple[str, float, float]] = {
    # de novo candidates (child het, both parents hom-ref)
    "de_novo_min_child_gq": ("int", 0, 1e9),
    "de_novo_min_child_dp": ("int", 0, 1e9),
    "de_novo_child_min_ab": ("fraction", 0.0, 1.0),
    "de_novo_child_max_ab": ("fraction", 0.0, 1.0),
    "de_novo_hemizygous_min_ab": ("fraction", 0.0, 1.0),
    "de_novo_min_parent_gq": ("int", 0, 1e9),
    "de_novo_min_parent_dp": ("int", 0, 1e9),
    "de_novo_max_parent_ab": ("fraction", 0.0, 1.0),
    # Mendelian consistency / trio QC, and the quality bar for inherited-pattern and compound-het observations
    "mendelian_min_gq": ("int", 0, 1e9),
    "mendelian_min_dp": ("int", 0, 1e9),
    "mendelian_max_error_rate": ("fraction", 0.0, 1.0),
    "mendelian_min_informative_sites": ("int", 1, 1e12),
    # compound heterozygosity
    "comphet_max_variants_per_gene": ("int", 2, 1e6),
}


class ConfigRefusal(ValueError):
    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("config refused: " + ", ".join(self.reasons))


@dataclass(frozen=True)
class FamilyConfig:
    values: Dict[str, float]
    sources: Dict[str, str]

    def __getitem__(self, name: str) -> float:
        return self.values[name]

    def to_dict(self) -> Dict[str, Dict[str, Any]]:
        return {k: {"value": self.values[k], "source": self.sources[k]} for k in REQUIRED}


def load_config(config: Mapping[str, Any]) -> FamilyConfig:
    if not isinstance(config, Mapping):
        raise ConfigRefusal(["config_not_a_mapping"])
    reasons = [f"config_missing:{k}" for k in REQUIRED if k not in config]
    reasons += [f"config_unknown_key:{k}" for k in config if k not in REQUIRED]
    values: Dict[str, float] = {}
    sources: Dict[str, str] = {}
    for name, (kind, lo, hi) in REQUIRED.items():
        entry = config.get(name)
        if entry is None:
            continue
        if not isinstance(entry, Mapping):
            reasons.append(f"config_entry_not_a_mapping:{name}")
            continue
        source = entry.get("source")
        if not isinstance(source, str) or not source.strip():
            reasons.append(f"config_source_missing:{name}")
        value = entry.get("value")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            reasons.append(f"config_value_not_numeric:{name}")
            continue
        if kind == "int" and not float(value).is_integer():
            reasons.append(f"config_value_not_integer:{name}")
            continue
        if not lo <= value <= hi:
            reasons.append(f"config_value_out_of_range:{name}")
            continue
        values[name] = float(value) if kind == "fraction" else int(value)
        if isinstance(source, str):
            sources[name] = source
    if not reasons and values["de_novo_child_min_ab"] > values["de_novo_child_max_ab"]:
        reasons.append("config_child_ab_range_inverted")
    if reasons:
        raise ConfigRefusal(reasons)
    return FamilyConfig(values=values, sources=sources)
