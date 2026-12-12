"""Explicit configuration of every RNA-engine threshold, each with the source it came from.

No threshold is implicit. ``RnaConfig.from_mapping`` refuses a configuration in which any threshold lacks a value or a
``source``; ``RnaConfig.engineering_defaults()`` is an explicit, named choice whose sources say plainly that the numbers are
engineering placeholders (except where a published recommendation is cited). The source travels into every QC metric
(``threshold_source``) and every finding's ``raw_record``.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Any, Dict, Mapping, Tuple

from .common import PRIMARY_CONTIGS, RnaInputError

ENGINEERING_DEFAULT = "geper-rna engineering default (placeholder; not derived from a validation study)"
OUTRIDER_MIN_COHORT = (
    "Brechtmann et al. 2018, Am J Hum Genet 103:907-917 (OUTRIDER; doi:10.1016/j.ajhg.2018.10.025): "
    "50-60 samples recalled most known pathogenic expression outliers; larger cohorts recommended for subtle outliers"
)


@dataclass(frozen=True)
class Threshold:
    value: float
    source: str

    def to_dict(self) -> Dict[str, Any]:
        return {"value": self.value, "source": self.source}


@dataclass(frozen=True)
class RnaConfig:
    # splice junctions
    junction_min_unique_reads: Threshold
    junction_min_usage: Threshold
    gene_min_junction_reads: Threshold
    junction_min_annotated_read_fraction: Threshold  # QC: annotation/assembly concordance of the junction file
    focus_window_bp: Threshold
    # expression outliers
    expression_min_cohort_size: Threshold
    expression_min_cohort_median_cpm: Threshold
    expression_min_abs_z: Threshold
    expression_min_abs_log2fc: Threshold
    # fusions (STAR-Fusion has no confidence tier of its own)
    star_fusion_min_junction_reads: Threshold
    # QC (STAR Log.final.out)
    qc_min_input_reads: Threshold
    qc_min_uniquely_mapped_pct: Threshold
    qc_max_mismatch_rate_pct: Threshold
    # contigs inside the analysed scope; records elsewhere are out of scope (stated), not silently dropped
    analysed_contigs: Tuple[str, ...] = PRIMARY_CONTIGS

    def threshold_names(self) -> Tuple[str, ...]:
        return tuple(f.name for f in fields(self) if f.name != "analysed_contigs")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "RnaConfig":
        kwargs: Dict[str, Any] = {}
        missing = []
        for f in fields(cls):
            if f.name == "analysed_contigs":
                if "analysed_contigs" in data:
                    contigs = data["analysed_contigs"]
                    if not isinstance(contigs, (list, tuple)) or not contigs:
                        raise RnaInputError("config: analysed_contigs must be a non-empty list")
                    kwargs["analysed_contigs"] = tuple(str(c) for c in contigs)
                continue
            raw = data.get(f.name)
            if not isinstance(raw, Mapping):
                missing.append(f.name)
                continue
            value = raw.get("value")
            source = raw.get("source")
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                missing.append(f"{f.name}.value")
                continue
            if not isinstance(source, str) or not source.strip():
                missing.append(f"{f.name}.source")
                continue
            kwargs[f.name] = Threshold(float(value), source.strip())
        if missing:
            raise RnaInputError("config: thresholds not explicitly configured: " + ", ".join(missing))
        cfg = cls(**kwargs)
        cfg.check()
        return cfg

    def check(self) -> None:
        if not 0.0 < self.junction_min_usage.value <= 1.0:
            raise RnaInputError("config: junction_min_usage must be in (0, 1]")
        if not 0.0 <= self.junction_min_annotated_read_fraction.value <= 1.0:
            raise RnaInputError("config: junction_min_annotated_read_fraction must be in [0, 1]")
        for name in self.threshold_names():
            t: Threshold = getattr(self, name)
            if t.value < 0:
                raise RnaInputError(f"config: {name} must be >= 0")
        if self.expression_min_cohort_size.value < 3:
            raise RnaInputError("config: expression_min_cohort_size below 3 cannot give robust statistics")

    @classmethod
    def engineering_defaults(cls) -> "RnaConfig":
        d = ENGINEERING_DEFAULT
        return cls(
            junction_min_unique_reads=Threshold(5, d),
            junction_min_usage=Threshold(0.10, d),
            gene_min_junction_reads=Threshold(10, d),
            junction_min_annotated_read_fraction=Threshold(0.5, d),
            focus_window_bp=Threshold(250, d),
            expression_min_cohort_size=Threshold(50, OUTRIDER_MIN_COHORT),
            expression_min_cohort_median_cpm=Threshold(1.0, d),
            expression_min_abs_z=Threshold(4.0, d),
            expression_min_abs_log2fc=Threshold(1.0, d),
            star_fusion_min_junction_reads=Threshold(5, d),
            qc_min_input_reads=Threshold(20_000_000, d),
            qc_min_uniquely_mapped_pct=Threshold(70.0, d),
            qc_max_mismatch_rate_pct=Threshold(1.0, d),
        )
