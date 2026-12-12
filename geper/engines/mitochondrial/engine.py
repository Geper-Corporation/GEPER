"""End to end: pileup / counts file -> calls -> evidence -> ``geper-genomic-result/1`` document (analysis_type mitochondrial).

Documents are built ONLY with ``shared.analysis_registry.build_result``; the section state is derived there, never here.

QC: two metrics, mean chrM depth and the fraction of chrM at >= min_depth. Their thresholds come from ``QcConfig`` (with a
recorded source). Without a ``QcConfig`` the metrics are reported with no threshold and verdict ``not_assessed``, so the section
is ``unavailable``: a missing threshold never becomes a pass.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from pipeline.mtdna.population import MtPopulationProvider

from shared.analysis_registry import build_result

from .caller import CallerConfig, CallSet, ConfigError, call_all
from .interpretation import population_evidence
from .pileup import iter_counts_tsv, iter_mpileup
from .reference import RCRS_LENGTH, MtReference

ENGINE_NAME = "geper.engines.mitochondrial"
ENGINE_VERSION = "0.1.0"
RULESET_VERSION = "geper-mt-heteroplasmy/1"
ANALYSIS_TYPE = "mitochondrial"

INPUT_FORMATS = ("mpileup", "counts_tsv")

LIMITATIONS = (
    "Not validated: no analytical or clinical validation study exists for this engine. Synthetic limit-of-detection tests show "
    "the calling rule behaves as written, not that it is correct for patient samples.",
    "Heteroplasmy below the configured minimum (and below each position's reported detection limit) is not assessed.",
    "NUMT (nuclear mitochondrial DNA segment) reads that align to chrM can create false low-level heteroplasmy; the engine "
    "cannot distinguish them from true mtDNA reads.",
    "Heteroplasmy is measured in the tissue sequenced; it can differ in affected tissues (for example m.3243A>G declines in "
    "blood with age).",
    "Haplogroup is not determined (no PhyloTree data in the repository); a haplogroup-defining flag is context only.",
    "Large mtDNA deletions and rearrangements are not detected.",
    "Indels are reported at the pileup anchor position without left-normalisation; homopolymer regions (e.g. m.302-316, "
    "m.16182-16194) are prone to alignment artefacts.",
    "MITOMAP and HelixMTdb are not consulted (blocked; docs/MTDNA_EVIDENCE.md); mtDNA in-silico predictors are not integrated.",
    "Gene / region annotation is not available offline in the repository and is not reported.",
    "Population evidence alone never supports a pathogenic interpretation (owner decision, docs/MTDNA_EVIDENCE.md).",
)


@dataclass(frozen=True)
class QcConfig:
    min_mean_depth: float
    min_fraction_at_min_depth: float
    source: str

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ConfigError("QC thresholds need a recorded source")
        if not 0 < float(self.min_fraction_at_min_depth) <= 1:
            raise ConfigError("min_fraction_at_min_depth must be in (0, 1]")
        if float(self.min_mean_depth) <= 0:
            raise ConfigError("min_mean_depth must be > 0")


def sha256_file(path: "str | os.PathLike[str]") -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _qc(callset: CallSet, qc_config: Optional[QcConfig]) -> Dict[str, Any]:
    mean_depth = round(callset.mean_depth, 3)
    frac = round(callset.fraction_at_min_depth, 6)
    if qc_config is None:
        metrics = [
            {
                "name": "mean_chrM_depth",
                "value": mean_depth,
                "threshold": None,
                "comparison": None,
                "threshold_source": None,
                "verdict": "not_assessed",
            },
            {
                "name": "fraction_chrM_at_min_depth",
                "value": frac,
                "threshold": None,
                "comparison": None,
                "threshold_source": None,
                "verdict": "not_assessed",
                "min_depth": callset.config.min_depth,
            },
        ]
        return {"verdict": "not_assessed", "metrics": metrics}
    m1 = "pass" if mean_depth >= qc_config.min_mean_depth else "fail"
    m2 = "pass" if frac >= qc_config.min_fraction_at_min_depth else "fail"
    metrics = [
        {
            "name": "mean_chrM_depth",
            "value": mean_depth,
            "threshold": qc_config.min_mean_depth,
            "comparison": ">=",
            "threshold_source": qc_config.source,
            "verdict": m1,
        },
        {
            "name": "fraction_chrM_at_min_depth",
            "value": frac,
            "threshold": qc_config.min_fraction_at_min_depth,
            "comparison": ">=",
            "threshold_source": qc_config.source,
            "verdict": m2,
            "min_depth": callset.config.min_depth,
        },
    ]
    return {"verdict": "pass" if m1 == m2 == "pass" else "fail", "metrics": metrics}


def run(
    input_path: "str | os.PathLike[str]",
    *,
    input_format: str,
    sample_id: str,
    run_id: str,
    reference: MtReference,
    caller_config: CallerConfig,
    qc_config: Optional[QcConfig] = None,
    population_provider: Optional[MtPopulationProvider] = None,
    population_unavailable_reason: Optional[str] = None,
    producer: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Analyse one pileup or counts file and return the validated shared document.

    ``population_provider``: an ``MtPopulationProvider``; when None the population source is recorded ``not_consulted`` with
    ``population_unavailable_reason`` (use ``MtPopulationProvider.from_environment()`` to obtain both).
    ``producer``: optional description of how the input was made (e.g. the exact samtools command), copied into the input record.
    Raises ``PileupParseError`` / ``ReferenceError_`` / ``ConfigError`` on any malformed or out-of-scope input.
    """
    if input_format not in INPUT_FORMATS:
        raise ValueError(f"input_format must be one of {INPUT_FORMATS}")
    path = Path(input_path)
    digest = sha256_file(path)
    with open(path, "r", encoding="ascii") as fh:
        positions = iter_mpileup(fh, reference) if input_format == "mpileup" else iter_counts_tsv(fh, reference)
        callset = call_all(positions, caller_config)

    findings: List[Dict[str, Any]] = []
    counts = {"detected": 0, "uncertain": 0}
    for call in callset.calls:
        interpretation, evidence = population_evidence(
            call, population_provider, population_unavailable_reason, RULESET_VERSION
        )
        evidence.insert(
            0,
            {
                "source": "allele counts from the input pileup",
                "status": "hash_only",
                "content_hash": digest,
                "hash_algorithm": "sha256",
                "notes": f"{call.alt_reads}/{call.depth} reads (forward {call.alt_fwd}/{call.depth_fwd}, reverse "
                f"{call.alt_rev}/{call.depth_rev})",
            },
        )
        status = call.call_status
        counts[status] += 1
        reasons = []
        if not call.strand_ok:
            reasons.append(call.strand_note)
        reasons.extend(call.flags)
        findings.append(
            {
                "finding_id": f"chrM:{call.pos}:{call.ref}:{call.alt}",
                "locus": {
                    "chrom": reference.contig,
                    "pos": call.pos,
                    "ref": call.ref,
                    "alt": call.alt,
                    "hgvs": call.hgvs_m,
                    "variant_kind": call.kind,
                    "assembly": "GRCh38",
                },
                "call_status": status,
                "call_status_reasons": reasons,
                "measurement": {
                    "allele_fraction": round(call.allele_fraction, 6),
                    "ci95_wilson": [round(call.ci95[0], 6), round(call.ci95[1], 6)],
                    "alt_reads": call.alt_reads,
                    "alt_forward": call.alt_fwd,
                    "alt_reverse": call.alt_rev,
                    "depth": call.depth,
                    "depth_forward": call.depth_fwd,
                    "depth_reverse": call.depth_rev,
                    "detection_limit_af": round(call.detection_limit, 6),
                    "strand_check": call.strand_note,
                    "flags": list(call.flags),
                    "heteroplasmy": call.heteroplasmy,
                },
                "annotation": {
                    "available": False,
                    "reason": "no offline authoritative rCRS gene table in the repository",
                },
                "interpretation": interpretation,
                "evidence": evidence,
                "raw_record": call.raw,
            }
        )

    cfg = caller_config
    analysed = []
    for start, end in callset.analysed_regions():
        lod = callset.region_detection_limit(start, end)
        analysed.append(
            {
                "kind": "region",
                "id": f"{reference.contig}:{start}-{end}",
                "min_depth": cfg.min_depth,
                "worst_detection_limit_af": round(lod, 6) if lod is not None else None,
            }
        )
    unanalysed = [
        {
            "kind": "region",
            "id": f"{reference.contig}:{start}-{end}",
            "reason": f"depth below threshold ({cfg.min_depth}x; threshold source: {cfg.source})",
        }
        for start, end in callset.unanalysed_regions()
    ]

    provenance: List[Dict[str, Any]] = [
        {
            "source": f"input {input_format}: {path.name}",
            "status": "hash_only",
            "content_hash": digest,
            "hash_algorithm": "sha256",
            "notes": "sha256 of the exact input file analysed",
        },
        {"source": "caller thresholds", "status": "unknown", "notes": f"{cfg.to_dict()}"},
    ]
    if population_provider is not None:
        meta = population_provider.meta
        provenance.append(
            {
                "source": meta.get("source") or "gnomAD v3.1 mitochondrial callset",
                "status": "version_known",
                "version": meta.get("release"),
                "content_hash": meta.get("body_sha256"),
                "hash_algorithm": "sha256",
                "notes": f"source_sha256={meta.get('source_sha256')}",
            }
        )
    else:
        provenance.append(
            {
                "source": "gnomAD v3.1 mitochondrial callset (GRCh38 chrM)",
                "status": "not_consulted",
                "notes": population_unavailable_reason or "no mitochondrial population snapshot configured",
            }
        )
    provenance.extend(
        [
            {
                "source": "rCRS gene / region annotation",
                "status": "not_consulted",
                "notes": "no authoritative offline rCRS gene table in the repository; annotation not reported",
            },
            {
                "source": "PhyloTree haplogroup assignment",
                "status": "not_consulted",
                "notes": "haplogroup not implemented",
            },
            {"source": "MITOMAP / HelixMTdb", "status": "not_consulted", "notes": "blocked (docs/MTDNA_EVIDENCE.md)"},
        ]
    )

    input_record: Dict[str, Any] = {
        "role": "chrM_allele_counts",
        "name": path.name,
        "sha256": digest,
        "size_bytes": path.stat().st_size,
        "format": input_format,
    }
    if producer:
        input_record["producer"] = dict(producer)

    return build_result(
        analysis_type=ANALYSIS_TYPE,
        performed=True,
        sample_id=sample_id,
        run_id=run_id,
        engine={
            "name": ENGINE_NAME,
            "version": ENGINE_VERSION,
            "ruleset_version": RULESET_VERSION,
            "caller_config": cfg.to_dict(),
            "qc_config": asdict(qc_config) if qc_config else None,
        },
        assembly="GRCh38",
        reference=reference.to_document(),
        inputs=[input_record],
        completion={
            "status": "completed",
            "attested_by": f"{ENGINE_NAME} {ENGINE_VERSION}: input parsed to end of file, "
            f"{callset.positions_seen} of {RCRS_LENGTH} positions present",
        },
        qc=_qc(callset, qc_config),
        analysed_scope=analysed,
        unanalysed_scope=unanalysed,
        record_counts=counts,
        findings=findings,
        provenance=provenance,
        limitations=list(LIMITATIONS),
    )
