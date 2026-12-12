"""Possible-mosaicism FLAG from the allele fractions already in ``geper_results.json``.

What it reads
  ``variants[].variant.variant_allele_fractions[sample]`` as ``geper/pipeline/vcf_parser.py`` recorded it (FORMAT/AD-derived
  value, ``alt_depth``, ``depth``). Nothing is recomputed from reads.

What it flags (an OBSERVATION: "possible mosaicism or artefact", category unclassified)
  A NUCLEAR call with a measured VAF at depth >= ``min_depth`` whose VAF lies outside the configured germline-heterozygous
  window [``het_vaf_min``, ``het_vaf_max``] and below ``hom_vaf_min`` (calls at or above ``hom_vaf_min`` are read as
  homozygous and not flagged). ``geper_results.json`` does not carry the GT field, so "heterozygous" means "not in the
  homozygous VAF range"; that reading is stated on every flag.

What it cannot do
  * The caller's detection floor bounds everything: FreeBayes runs with ``--min-alternate-fraction`` (read from
    kim_pipeline/config/default.yaml, ``variant_calling.min_alternate_fraction``), so mosaic variants below that fraction are
    never called and cannot be flagged. The floor is recorded as a limitation, read from the file each time.
  * Mitochondrial calls are excluded: heteroplasmy is the mitochondrial layer's question (geper/pipeline/mtdna).
  * A skewed VAF has technical causes (mapping, strand or PCR bias, copy-number change, paralogous sequence); a flag is not a
    call of mosaicism. Confirm by an orthogonal method (deep amplicon sequencing, ddPCR) and, where relevant, another tissue.
  * FORMAT/AF-derived fractions without a depth denominator are not assessable.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import common

KIM_CONFIG_DEFAULT = Path(__file__).resolve().parents[3] / "kim_pipeline" / "config" / "default.yaml"
MITO_CONTIGS = frozenset({"M", "MT", "CHRM", "CHRMT"})

LIMITATIONS = (
    "GT is not recorded in geper_results.json: heterozygosity is read from the VAF (below the homozygous VAF minimum).",
    "Mitochondrial calls are excluded (heteroplasmy belongs to the mitochondrial layer).",
    "A skewed VAF has technical causes; a flag is not a mosaicism call. Confirm by an orthogonal method.",
    "Synthetic-data engineering tests only; the limit of detection has not been established by a dilution series.",
    common.REGISTRY_NOTE,
)


@dataclass(frozen=True)
class MosaicismConfig:
    """Every field is required; ``threshold_source`` names who set them. The engine supplies no window."""

    het_vaf_min: float
    het_vaf_max: float
    hom_vaf_min: float
    min_depth: int
    threshold_source: str

    def __post_init__(self) -> None:
        if not 0.0 < self.het_vaf_min < self.het_vaf_max < self.hom_vaf_min <= 1.0:
            raise ValueError("0 < het_vaf_min < het_vaf_max < hom_vaf_min <= 1 is required")
        if self.min_depth < 1:
            raise ValueError("min_depth >= 1 is required")
        if not self.threshold_source.strip():
            raise ValueError("threshold_source must name where the window comes from")


def read_caller_detection_floor(config_path: Optional[str] = None) -> Tuple[Optional[float], str]:
    """``(min_alternate_fraction, source)`` from the kim_pipeline YAML (``variant_calling.min_alternate_fraction``), or
    ``(None, reason)`` when it cannot be read. A tiny line scanner (stdlib only): top-level ``variant_calling:`` block, then
    the indented key."""
    path = str(config_path or KIM_CONFIG_DEFAULT)
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"caller configuration unreadable ({path}): {type(exc).__name__}"
    in_block = False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not raw[:1].isspace():
            in_block = line.strip() == "variant_calling:"
            continue
        if in_block and line.strip().startswith("min_alternate_fraction:"):
            value = line.split(":", 1)[1].strip()
            shown = "kim_pipeline/config/default.yaml" if path == str(KIM_CONFIG_DEFAULT) else os.path.basename(path)
            try:
                return float(value), f"{shown}: variant_calling.min_alternate_fraction"
            except ValueError:
                return None, f"variant_calling.min_alternate_fraction in {path} is not a number: {value!r}"
    return None, f"variant_calling.min_alternate_fraction not found in {path}"


@dataclass
class MosaicismResult:
    config: Dict[str, Any]
    sample: Optional[str]
    detection_floor: Optional[float]
    detection_floor_source: str
    flagged: List[Dict[str, Any]]
    assessed: int
    not_assessable: Dict[str, int]
    limitations: List[str] = field(default_factory=list)

    def to_findings(self) -> List[Dict[str, Any]]:
        return [
            common.observation_finding(
                finding_id=f"mosaicism_flag:{f['finding_id']}",
                locus={k: f[k] for k in ("chrom", "pos", "ref", "alt")},
                classification="possible mosaicism or artefact",
                category="unclassified",
                scheme="VAF outside the configured germline-heterozygous window (geper/engines/genome_wide/mosaicism.py)",
                raw_record=dict(f),
                confirm_with="orthogonal method (deep amplicon sequencing or ddPCR); consider a second tissue",
            )
            for f in self.flagged
        ]

    def to_section(self) -> Dict[str, Any]:
        return {
            "analysis": "mosaicism_flag",
            "engine": {"name": common.ENGINE_NAME, "version": common.ENGINE_VERSION, "module": "mosaicism"},
            "registry_status": common.REGISTRY_STATUS,
            "parameters": self.config,
            "caller_detection_floor": {
                "min_alternate_fraction": self.detection_floor,
                "source": self.detection_floor_source,
            },
            "summary": {"assessed": self.assessed, "flagged": len(self.flagged), "not_assessable": self.not_assessable},
            "findings": self.to_findings(),
            "limitations": list(self.limitations),
        }


def _floor_limitation(floor: Optional[float], source: str) -> str:
    if floor is None:
        return f"The caller's detection floor is UNKNOWN ({source}); the lowest detectable mosaic fraction is not established."
    return (
        f"Detection floor: the in-house caller (FreeBayes) runs with --min-alternate-fraction {floor} ({source}); mosaic "
        f"variants below a VAF of {floor} are not called and cannot be flagged. A VCF from another caller has its own floor."
    )


def screen_results(
    results: Mapping[str, Any],
    *,
    config: MosaicismConfig,
    sample: Optional[str] = None,
    caller_config_path: Optional[str] = None,
) -> MosaicismResult:
    """Flag possible mosaic calls in a ``geper_results.json`` document."""
    from ..small_variant.adapter import finding_id_for  # same finding ids as the small-variant document

    variants = results.get("variants") if isinstance(results, Mapping) else None
    if not isinstance(variants, list):
        raise common.GenomeWideRefusal(["variants_missing_or_not_a_list"])
    samples = [s for s in (results.get("vcf_samples") or []) if isinstance(s, str)]
    if sample is None:
        if len(samples) > 1:
            raise common.GenomeWideRefusal(["multi_sample_results_require_sample"])
        sample = samples[0] if samples else None
    elif samples and sample not in samples:
        raise common.GenomeWideRefusal(["sample_not_in_results"])

    floor, floor_source = read_caller_detection_floor(caller_config_path)
    not_assessable = {"mitochondrial": 0, "no_measured_vaf": 0, "no_depth_denominator": 0, "depth_below_minimum": 0}
    flagged: List[Dict[str, Any]] = []
    assessed = 0
    for v in variants:
        vd = v.get("variant") if isinstance(v, Mapping) else None
        if not isinstance(vd, Mapping):
            raise common.GenomeWideRefusal(["variant_result_malformed"])
        if str(vd.get("chrom", "")).upper() in MITO_CONTIGS:
            not_assessable["mitochondrial"] += 1
            continue
        fractions = vd.get("variant_allele_fractions") or {}
        state = fractions.get(sample) if isinstance(fractions, Mapping) and sample is not None else None
        if (
            not isinstance(state, Mapping)
            or state.get("status") != "found"
            or not isinstance(state.get("value"), (int, float))
        ):
            not_assessable["no_measured_vaf"] += 1
            continue
        depth = state.get("depth")
        if not isinstance(depth, int) or isinstance(depth, bool):
            not_assessable["no_depth_denominator"] += 1
            continue
        if depth < config.min_depth:
            not_assessable["depth_below_minimum"] += 1
            continue
        assessed += 1
        vaf = float(state["value"])
        if vaf >= config.hom_vaf_min or config.het_vaf_min <= vaf <= config.het_vaf_max:
            continue
        flagged.append(
            {
                "finding_id": finding_id_for(vd),
                "chrom": vd.get("chrom"),
                "pos": vd.get("pos"),
                "ref": vd.get("ref"),
                "alt": vd.get("alt"),
                "vaf": round(vaf, 4),
                "alt_depth": state.get("alt_depth"),
                "depth": depth,
                "side": "below_het_window" if vaf < config.het_vaf_min else "above_het_window",
                "zygosity_basis": "VAF below the homozygous minimum; GT not recorded in geper_results.json",
            }
        )
    return MosaicismResult(
        config=asdict(config),
        sample=sample,
        detection_floor=floor,
        detection_floor_source=floor_source,
        flagged=flagged,
        assessed=assessed,
        not_assessable=not_assessable,
        limitations=[_floor_limitation(floor, floor_source)] + list(LIMITATIONS),
    )
