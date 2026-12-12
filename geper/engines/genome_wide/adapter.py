"""Adapter from the genome-wide observation results (ROH, aneuploidy) to ``geper-genomic-result/1`` registry layers.

Both layers are RESEARCH ONLY: the registry rows say technically tested, not validated, so the clinician report shows them under
the research banner and the patient report never shows them. The adapter adds no interpretation: findings are the engines' own
observations (call status ``uncertain``, never detected, never benign).

Fail closed. The document's section state is DERIVED (``shared.genomic_result.derive_section_state``): a negative needs the QC
metrics with their threshold sources, an attested completion, recorded inputs, an analysed scope and no unanalysed record. A
result the engine could not analyse is ``unavailable``, never negative; this adapter never sets a state itself.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional, Sequence

from engines.genome_wide import common
from shared import analysis_registry as ar
from shared import genomic_result as gr


ENGINEERING_DEFAULT_MARKER = "engineering default"


def _metric(name: str, value: Any, threshold: Any, comparison: str, source: str) -> Dict[str, Any]:
    """A QC metric row. A threshold whose source is the engine's own engineering default is NOT a laboratory-configured
    threshold: its source is left empty, so the derived section state is ``unavailable`` (``qc_threshold_not_configured``)."""
    if ENGINEERING_DEFAULT_MARKER in (source or "").lower():
        source = ""
    if comparison == ">=":
        ok = value >= threshold
    else:
        ok = value <= threshold
    return {
        "name": name,
        "value": value,
        "threshold": threshold,
        "comparison": comparison,
        "threshold_source": source,
        "verdict": gr.QC_PASS if ok else gr.QC_FAIL,
    }


def _qc(metrics: List[Dict[str, Any]], engine_verdict: str) -> Dict[str, Any]:
    failed = engine_verdict != "pass" or any(m["verdict"] == gr.QC_FAIL for m in metrics)
    return {"verdict": gr.QC_FAIL if failed else gr.QC_PASS, "metrics": metrics}


def _unanalysed_scope(items: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [{"kind": "chromosome", "id": str(u.get("chrom")), "reason": str(u.get("reason"))} for u in items]


def _inputs(files: Sequence[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [dict(f) for f in files]


def file_input(path: str, role: str, fmt: str) -> Dict[str, Any]:
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return {"role": role, "name": os.path.basename(path), "sha256": digest.hexdigest(), "size_bytes": os.path.getsize(path), "format": fmt}


def _completion(attested_by: Optional[str]) -> Dict[str, Any]:
    return {"status": gr.COMPLETION_COMPLETED, "attested_by": attested_by} if attested_by else {"status": gr.COMPLETION_NOT_ATTESTED}


def roh_document(
    result: Any,
    *,
    sample_id: str,
    run_id: str,
    reference: Mapping[str, Any],
    inputs: Sequence[Mapping[str, Any]],
    threshold_source: str,
    min_autosomal_snvs: int,
    max_missing_fraction: float,
    completion_attested_by: Optional[str] = None,
) -> Dict[str, Any]:
    m = result.qc_metrics
    metrics = [
        _metric("autosomal_biallelic_snvs", m["autosomal_biallelic_snvs"]["value"], min_autosomal_snvs, ">=", threshold_source),
        _metric("genotype_missing_fraction", m["genotype_missing_fraction"]["value"], max_missing_fraction, "<=", threshold_source),
    ]
    findings = result.to_findings()
    analysed = [{"kind": "chromosome", "id": c} for c in sorted(result.per_chromosome)]
    return ar.build_result(
        analysis_type=gr.ROH,
        performed=True,
        sample_id=sample_id,
        run_id=run_id,
        engine={"name": common.ENGINE_NAME, "version": common.ENGINE_VERSION, "ruleset_version": "roh"},
        assembly=result.assembly,
        reference=dict(reference, assembly=result.assembly),
        inputs=_inputs(inputs),
        completion=_completion(completion_attested_by),
        qc=_qc(metrics, result.qc_verdict),
        analysed_scope=analysed,
        unanalysed_scope=_unanalysed_scope(result.unanalysed),
        record_counts={"uncertain": len(findings)},
        findings=findings,
        provenance=[
            {
                "source": "geper.engines.genome_wide.roh configuration",
                "status": "version_known",
                "version": common.ENGINE_VERSION,
                "notes": f"assay_type={result.assay_type}; thresholds source: {threshold_source}",
            }
        ],
        limitations=result.limitations,
    )


def aneuploidy_document(
    result: Any,
    *,
    sample_id: str,
    run_id: str,
    reference: Mapping[str, Any],
    inputs: Sequence[Mapping[str, Any]],
    threshold_source: str,
    min_autosomal_mapped_reads: int,
    completion_attested_by: Optional[str] = None,
) -> Dict[str, Any]:
    metrics = [_metric("autosomal_mapped_reads", result.autosomal_mapped_reads, min_autosomal_mapped_reads, ">=", threshold_source)]
    findings = result.to_findings()
    analysed = [{"kind": "chromosome", "id": c} for c in sorted(result.ratios)]
    return ar.build_result(
        analysis_type=gr.ANEUPLOIDY,
        performed=True,
        sample_id=sample_id,
        run_id=run_id,
        engine={"name": common.ENGINE_NAME, "version": common.ENGINE_VERSION, "ruleset_version": "aneuploidy"},
        assembly=result.assembly,
        reference=dict(reference, assembly=result.assembly),
        inputs=_inputs(inputs),
        completion=_completion(completion_attested_by),
        qc=_qc(metrics, result.qc_verdict),
        analysed_scope=analysed,
        unanalysed_scope=_unanalysed_scope(result.unanalysed),
        record_counts={"uncertain": len(findings)},
        findings=findings,
        provenance=[
            {
                "source": "geper.engines.genome_wide.aneuploidy configuration",
                "status": "version_known",
                "version": common.ENGINE_VERSION,
                "notes": f"assay_type={result.assay_type}; baseline_used={result.baseline_used}; thresholds source: {threshold_source}",
            }
        ],
        limitations=result.limitations,
    )
