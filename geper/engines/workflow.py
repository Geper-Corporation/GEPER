"""One run of every analysis layer: an analysis manifest in, shared documents plus the unified report out.

This is the integration point between the engines in ``geper/engines`` and the rest of GEPER. It does not analyse anything
itself. For each of the seven layers it decides, from the manifest:

* not ordered                                  -> a ``not_tested`` document (the layer was not requested);
* ordered, engine ran                          -> the engine's own document;
* ordered, inputs missing or the engine refused -> an ``unavailable`` document that records why.

An ordered layer is therefore never silently absent, and nothing that failed or was refused can read as negative. Genome-wide
screens (ROH, aneuploidy, mosaicism; no registry layer) are attached to the small-variant document as
``supplementary_sections`` and are never rendered as findings. An optional sample-QC document gates the whole run: a failed
sample QC makes every performed layer unavailable in the unified report.

Manifest (``geper-analysis-manifest/1``; paths are relative to the manifest file)::

    {
      "schema_version": "geper-analysis-manifest/1",
      "sample_id": "...", "run_id": "...", "assembly": "GRCh38",
      "reference": {"name": "...", "version": "...", "fasta_sha256": "..."},
      "ordered_layers": ["small_variant", "mitochondrial", ...],
      "layers": {"<analysis_type>": {...layer inputs, see LAYER_KEYS...}},
      "supplementary": {"roh": {...}, "aneuploidy": {...}, "mosaicism": {...}},
      "sample_qc": {"document": "path"}            # a gate computed elsewhere, or computed here:
                 | {"config": "...", "vcf": "...", "idxstats": "...", "declared_sex": "female",
                    "fingerprint_panel": "...", "expected_fingerprint": "...", "ped": "...", "related_vcfs": [...]},
      "review": {"status": "draft"}
    }

Command line (run from ``geper/``)::

    python -m engines.workflow --manifest run/analysis_manifest.json --out run/genomic_results

writes ``<out>/<analysis_type>.json`` for every layer, ``<out>/unified_report.json``, ``<out>/clinician_report.md``,
``<out>/patient_report.md`` and ``<out>/bundle_manifest.json`` (every file with its sha256). Exit code 0 whenever the
bundle was written, whatever the section states; 2 for an invalid manifest.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Type

from shared import analysis_registry as ar
from shared import genomic_result as gr

MANIFEST_SCHEMA = "geper-analysis-manifest/1"
BUNDLE_SCHEMA = "geper-genomic-results-bundle/1"
WORKFLOW_ENGINE = {"name": "geper-analysis-workflow", "version": "1"}

#: The keys each layer's manifest block may carry. Unknown keys are refused so that a typo cannot silently drop an input.
LAYER_KEYS: Dict[str, Tuple[str, ...]] = {
    gr.SMALL_VARIANT: ("results", "negative_result", "caller_manifest", "qc_metrics", "vcf"),
    gr.COPY_NUMBER_VARIANT: (
        "vcf",
        "genes_tsv",
        "mane_summary",
        "clingen_dosage_tsv",
        "benign_regions_tsv",
        "exon_structures_json",
        "qc_metrics",
        "analysed_scope",
        "completion_attested_by",
    ),
    gr.MITOCHONDRIAL: ("input", "input_format", "caller_config", "qc_config", "rcrs_fasta", "contig", "producer"),
    gr.REPEAT_EXPANSION: ("vcf", "config"),
    gr.RNA: (
        "config",
        "tissue",
        "gtf",
        "annotation_info",
        "star_log_final",
        "sj_out_tab",
        "counts_matrix",
        "patient_sample",
        "arriba_fusions",
        "star_fusion_predictions",
        "genes_of_interest",
        "tool_versions",
        "completion_attested_by",
    ),
    gr.METHYLATION: (
        "calls",
        "calls_format",
        "assay",
        "regions",
        "ranges",
        "qc_config",
        "conversion_report",
        "conversion_rate",
        "conversion_rate_source",
        "array_manifest",
        "reference_fai",
    ),
}
LAYER_KEYS[gr.STRUCTURAL_VARIANT] = LAYER_KEYS[gr.COPY_NUMBER_VARIANT]
LAYER_KEYS[gr.ROH] = ("vcf", "assay_type", "sample", "config", "completion_attested_by")
LAYER_KEYS[gr.ANEUPLOIDY] = ("idxstats", "assay_type", "config", "baseline", "completion_attested_by")

#: Inputs without which a layer cannot run at all.
REQUIRED_KEYS: Dict[str, Tuple[str, ...]] = {
    gr.SMALL_VARIANT: ("results",),
    gr.COPY_NUMBER_VARIANT: ("vcf",),
    gr.STRUCTURAL_VARIANT: ("vcf",),
    gr.MITOCHONDRIAL: ("input", "input_format", "caller_config"),
    gr.REPEAT_EXPANSION: ("vcf", "config"),
    gr.RNA: ("config", "tissue"),
    gr.METHYLATION: ("calls", "calls_format", "assay", "regions"),
    gr.ROH: ("vcf", "assay_type", "config"),
    gr.ANEUPLOIDY: ("idxstats", "assay_type", "config"),
}

SUPPLEMENTARY_KEYS: Dict[str, Tuple[str, ...]] = {
    "mosaicism": ("config", "sample", "caller_config"),
    # The proband is always this manifest's sample; vcf is one joint VCF, or vcfs maps each PED ID to its own VCF.
    "family": ("ped", "vcf", "vcfs", "config", "gene_intervals"),
}

SAMPLE_QC_FAIL = "fail"
# Inputs for computing the sample-QC gate here (engines/sample_qc). "vcf" defaults to the small-variant layer's VCF.
SAMPLE_QC_KEYS: Tuple[str, ...] = (
    "config",
    "vcf",
    "idxstats",
    "declared_sex",
    "fingerprint_panel",
    "expected_fingerprint",
    "ped",
    "related_vcfs",
    "show_genetic_sex",
)


class ManifestError(ValueError):
    """The analysis manifest itself is unusable; nothing is produced."""


class LayerUnavailable(Exception):
    """An ordered layer could not be analysed. ``reasons`` are recorded in its document."""

    def __init__(self, reasons: Sequence[str]):
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


# ── manifest ───────────────────────────────────────────────────────────────────────────────────────────────────────────


def _require_text(m: Mapping[str, Any], key: str) -> str:
    value = m.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"manifest field {key!r} is required")
    return value


def load_manifest(path: "str | os.PathLike[str]") -> Dict[str, Any]:
    """Read and check a manifest. Paths inside it are resolved against its directory and returned absolute."""
    p = Path(path)
    try:
        manifest = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"cannot read manifest {p}: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != MANIFEST_SCHEMA:
        raise ManifestError(f"manifest schema_version must be {MANIFEST_SCHEMA!r}")
    for key in ("sample_id", "run_id", "assembly"):
        _require_text(manifest, key)
    if manifest["assembly"] not in gr.ASSEMBLIES:
        raise ManifestError(f"assembly must be one of {gr.ASSEMBLIES}")
    reference = manifest.get("reference")
    if not isinstance(reference, dict) or not reference.get("name") or not reference.get("version"):
        raise ManifestError("manifest reference {name, version} is required")
    ordered = manifest.get("ordered_layers", [])
    if (
        not isinstance(ordered, list)
        or any(t not in gr.ANALYSIS_TYPES for t in ordered)
        or len(set(ordered)) != len(ordered)
    ):
        raise ManifestError(f"ordered_layers must be distinct values from {gr.ANALYSIS_TYPES}")
    layers = manifest.get("layers", {})
    if not isinstance(layers, dict):
        raise ManifestError("layers must be an object")
    for layer, block in layers.items():
        if layer not in LAYER_KEYS:
            raise ManifestError(f"unknown layer {layer!r}")
        if not isinstance(block, dict):
            raise ManifestError(f"layers.{layer} must be an object")
        unknown = sorted(set(block) - set(LAYER_KEYS[layer]))
        if unknown:
            raise ManifestError(f"layers.{layer}: unknown keys {unknown}")
    supplementary = manifest.get("supplementary", {})
    if not isinstance(supplementary, dict):
        raise ManifestError("supplementary must be an object")
    for name, block in supplementary.items():
        if name not in SUPPLEMENTARY_KEYS or not isinstance(block, dict):
            raise ManifestError(f"unknown supplementary analysis {name!r}")
        unknown = sorted(set(block) - set(SUPPLEMENTARY_KEYS[name]))
        if unknown:
            raise ManifestError(f"supplementary.{name}: unknown keys {unknown}")
    sample_qc = manifest.get("sample_qc")
    if sample_qc is not None:
        if not isinstance(sample_qc, dict):
            raise ManifestError("sample_qc must be an object")
        if "document" in sample_qc:
            if not set(sample_qc) <= {"document", "show_genetic_sex"}:
                raise ManifestError("sample_qc: 'document' cannot be combined with engine inputs")
        else:
            unknown = sorted(set(sample_qc) - set(SAMPLE_QC_KEYS))
            if unknown:
                raise ManifestError(f"sample_qc: unknown keys {unknown}")
            if "config" not in sample_qc:
                raise ManifestError("sample_qc: 'config' (or 'document') is required")
    review = manifest.get("review")
    if review is not None and not isinstance(review, dict):
        raise ManifestError("review must be an object")
    out = copy.deepcopy(manifest)
    out["_base_dir"] = str(p.resolve().parent)
    return out


def _path(manifest: Mapping[str, Any], value: Any) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise LayerUnavailable([f"input_path_invalid:{value!r}"])
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = Path(manifest["_base_dir"]) / candidate
    if not candidate.is_file():
        raise LayerUnavailable([f"input_missing:{value}"])
    return str(candidate)


def _json(manifest: Mapping[str, Any], value: Any, what: str) -> Any:
    path = _path(manifest, value)
    if path is None:
        return None
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LayerUnavailable([f"{what}_unreadable:{exc}"]) from exc


def _text(manifest: Mapping[str, Any], value: Any) -> Optional[str]:
    path = _path(manifest, value)
    return None if path is None else Path(path).read_text(encoding="utf-8")


# ── per-layer runners ──────────────────────────────────────────────────────────────────────────────────────────────────


def _run_small_variant(m: Mapping[str, Any], block: Mapping[str, Any]) -> Dict[str, Any]:
    from engines.small_variant.adapter import adapt_files

    results = _path(m, block["results"])
    assert results is not None
    return adapt_files(
        results,
        negative_result_path=_path(m, block.get("negative_result")),
        caller_manifest_path=_path(m, block.get("caller_manifest")),
        qc_metrics_path=_path(m, block.get("qc_metrics")),
        vcf_path=_path(m, block.get("vcf")),
        sample_id=m["sample_id"],
        run_id=m["run_id"],
    )


def _cnv_reference_bundle(m: Mapping[str, Any], block: Mapping[str, Any]) -> Any:
    from engines.cnv_sv import reference_data as rd

    assembly = m["assembly"]
    provenance: List[Any] = []
    genes = None
    if block.get("genes_tsv") is not None:
        genes, prov = rd.load_gene_intervals_tsv(_text(m, block["genes_tsv"]) or "", assembly, source="gene intervals")
        provenance.append(prov)
    elif block.get("mane_summary") is not None:
        genes, prov = rd.load_mane_summary(_text(m, block["mane_summary"]) or "", assembly)
        provenance.append(prov)
    dosage = None
    if block.get("clingen_dosage_tsv") is not None:
        dosage, prov, _skipped = rd.load_clingen_dosage_tsv(_text(m, block["clingen_dosage_tsv"]) or "", assembly)
        provenance.append(prov)
    benign = None
    if block.get("benign_regions_tsv") is not None:
        benign, prov = rd.load_benign_regions_tsv(
            _text(m, block["benign_regions_tsv"]) or "", assembly, source="established benign CNV regions"
        )
        provenance.append(prov)
    exons = None
    if block.get("exon_structures_json") is not None:
        exons, prov = rd.load_exon_structures_json(
            _text(m, block["exon_structures_json"]) or "", assembly, source="exon structures"
        )
        provenance.append(prov)
    return rd.ReferenceBundle(
        assembly=assembly,
        genes=genes,
        dosage=dosage,
        benign_regions=benign,
        exon_structures=exons,
        provenance=tuple(provenance),
    )


def _run_cnv_sv(m: Mapping[str, Any], block: Mapping[str, Any], record_class: str) -> Dict[str, Any]:
    from engines.cnv_sv.adapter import analyse_vcf

    vcf = _path(m, block["vcf"])
    assert vcf is not None
    qc = _json(m, block.get("qc_metrics"), "qc_metrics")
    if qc is not None and not isinstance(qc, list):
        raise LayerUnavailable(["qc_metrics_must_be_a_list"])
    scope = _json(m, block.get("analysed_scope"), "analysed_scope")
    if scope is not None and not isinstance(scope, list):
        raise LayerUnavailable(["analysed_scope_must_be_a_list"])
    return analyse_vcf(
        vcf_bytes=Path(vcf).read_bytes(),
        assembly=m["assembly"],
        record_class=record_class,
        reference=_cnv_reference_bundle(m, block),
        sample_id=m["sample_id"],
        run_id=m["run_id"],
        vcf_name=Path(vcf).name,
        reference_genome=dict(m["reference"], assembly=m["assembly"]),
        qc_metrics=qc,
        analysed_scope=scope,
        completion_attested_by=block.get("completion_attested_by"),
    )


def _run_mitochondrial(m: Mapping[str, Any], block: Mapping[str, Any]) -> Dict[str, Any]:
    from engines.mitochondrial import engine as mt
    from engines.mitochondrial.caller import CallerConfig
    from engines.mitochondrial.reference import grch38_chrm, reference_from_fasta
    from pipeline.mtdna.population import MtPopulationProvider

    if m["assembly"] != "GRCh38":
        raise LayerUnavailable([f"assembly_not_supported:{m['assembly']}:mitochondrial_engine_is_grch38_only"])
    caller_cfg = _json(m, block["caller_config"], "caller_config")
    qc_cfg = _json(m, block.get("qc_config"), "qc_config")
    contig = block.get("contig", "chrM")
    fasta = _path(m, block.get("rcrs_fasta"))
    reference = reference_from_fasta(fasta, pileup_contig=contig) if fasta else grch38_chrm(contig)
    provider, unavailable_reason = MtPopulationProvider.from_environment()
    input_path = _path(m, block["input"])
    assert input_path is not None
    return mt.run(
        input_path,
        input_format=block["input_format"],
        sample_id=m["sample_id"],
        run_id=m["run_id"],
        reference=reference,
        caller_config=CallerConfig.from_mapping(caller_cfg),
        qc_config=mt.QcConfig(**qc_cfg) if isinstance(qc_cfg, dict) else None,
        population_provider=provider,
        population_unavailable_reason=unavailable_reason,
        producer=block.get("producer"),
    )


def _run_repeat_expansion(m: Mapping[str, Any], block: Mapping[str, Any]) -> Dict[str, Any]:
    from engines.repeat_expansion.engine import RepeatEngineConfig, analyse_file

    cfg = _json(m, block["config"], "config")
    if not isinstance(cfg, dict):
        raise LayerUnavailable(["config_must_be_an_object"])
    config = RepeatEngineConfig(
        sample_id=m["sample_id"], run_id=m["run_id"], assembly=m["assembly"], reference=dict(m["reference"]), **cfg
    )
    vcf = _path(m, block["vcf"])
    assert vcf is not None
    return analyse_file(vcf, config)


def _run_rna(m: Mapping[str, Any], block: Mapping[str, Any]) -> Dict[str, Any]:
    from engines.rna.adapter import run_rna_analysis
    from engines.rna.config import RnaConfig

    cfg = _json(m, block["config"], "config")
    return run_rna_analysis(
        sample_id=m["sample_id"],
        run_id=m["run_id"],
        tissue=block["tissue"],
        assembly=m["assembly"],
        reference=dict(m["reference"]),
        config=RnaConfig.from_mapping(cfg),
        annotation_gtf=_path(m, block.get("gtf")),
        annotation_info=block.get("annotation_info"),
        star_log_final=_path(m, block.get("star_log_final")),
        sj_out_tab=_path(m, block.get("sj_out_tab")),
        counts_matrix=_path(m, block.get("counts_matrix")),
        patient_sample=block.get("patient_sample"),
        arriba_fusions=_path(m, block.get("arriba_fusions")),
        star_fusion_predictions=_path(m, block.get("star_fusion_predictions")),
        genes_of_interest=block.get("genes_of_interest"),
        tool_versions=block.get("tool_versions"),
        completion_attested_by=block.get("completion_attested_by"),
    )


def _run_methylation(m: Mapping[str, Any], block: Mapping[str, Any]) -> Dict[str, Any]:
    from engines.methylation.engine import run_methylation_analysis

    calls, regions = _path(m, block["calls"]), _path(m, block["regions"])
    assert calls is not None and regions is not None
    return run_methylation_analysis(
        sample_id=m["sample_id"],
        run_id=m["run_id"],
        assembly=m["assembly"],
        reference=dict(m["reference"]),
        calls_path=calls,
        calls_format=block["calls_format"],
        assay=block["assay"],
        regions_path=regions,
        ranges_path=_path(m, block.get("ranges")),
        qc_config_path=_path(m, block.get("qc_config")),
        conversion_report_path=_path(m, block.get("conversion_report")),
        conversion_rate=block.get("conversion_rate"),
        conversion_rate_source=block.get("conversion_rate_source"),
        array_manifest_path=_path(m, block.get("array_manifest")),
        reference_fai_path=_path(m, block.get("reference_fai")),
    )


def _run_roh(m: Mapping[str, Any], block: Mapping[str, Any]) -> Dict[str, Any]:
    from engines.genome_wide import adapter, roh

    cfg = _json(m, block["config"], "config")
    if not isinstance(cfg, dict):
        raise LayerUnavailable(["config_must_be_an_object"])
    vcf = _path(m, block["vcf"])
    assert vcf is not None
    config = roh.RohConfig(**cfg)
    result = roh.detect_roh_vcf(vcf, assembly=m["assembly"], assay_type=block["assay_type"], sample=block.get("sample"), config=config)
    return adapter.roh_document(
        result,
        sample_id=m["sample_id"],
        run_id=m["run_id"],
        reference=dict(m["reference"]),
        inputs=[adapter.file_input(vcf, "genotype_vcf", "vcf")],
        threshold_source=config.qc_and_flag_parameters_source,
        min_autosomal_snvs=config.min_autosomal_snvs,
        max_missing_fraction=config.max_missing_fraction,
        completion_attested_by=block.get("completion_attested_by"),
    )


def _run_aneuploidy(m: Mapping[str, Any], block: Mapping[str, Any]) -> Dict[str, Any]:
    from engines.genome_wide import adapter, aneuploidy

    cfg = _json(m, block["config"], "config")
    if not isinstance(cfg, dict):
        raise LayerUnavailable(["config_must_be_an_object"])
    idxstats = _path(m, block["idxstats"])
    assert idxstats is not None
    config = aneuploidy.AneuploidyConfig(**cfg)
    result = aneuploidy.screen(
        Path(idxstats).read_text(encoding="utf-8"),
        assembly=m["assembly"],
        assay_type=block["assay_type"],
        config=config,
        baseline=_json(m, block.get("baseline"), "baseline"),
    )
    return adapter.aneuploidy_document(
        result,
        sample_id=m["sample_id"],
        run_id=m["run_id"],
        reference=dict(m["reference"]),
        inputs=[adapter.file_input(idxstats, "idxstats", "samtools_idxstats")],
        threshold_source=config.threshold_source,
        min_autosomal_mapped_reads=config.min_autosomal_mapped_reads,
        completion_attested_by=block.get("completion_attested_by"),
    )


RUNNERS: Dict[str, Callable[[Mapping[str, Any], Mapping[str, Any]], Dict[str, Any]]] = {
    gr.SMALL_VARIANT: _run_small_variant,
    gr.COPY_NUMBER_VARIANT: lambda m, b: _run_cnv_sv(m, b, "cnv"),
    gr.STRUCTURAL_VARIANT: lambda m, b: _run_cnv_sv(m, b, "sv"),
    gr.MITOCHONDRIAL: _run_mitochondrial,
    gr.REPEAT_EXPANSION: _run_repeat_expansion,
    gr.RNA: _run_rna,
    gr.METHYLATION: _run_methylation,
    gr.ROH: _run_roh,
    gr.ANEUPLOIDY: _run_aneuploidy,
}


# ── documents for layers that did not run ──────────────────────────────────────────────────────────────────────────────


def unavailable_document(manifest: Mapping[str, Any], analysis_type: str, reasons: Sequence[str]) -> Dict[str, Any]:
    """An ordered layer that could not be analysed: performed, completion ``failed``, so its state is ``unavailable``."""
    reasons = [str(r) for r in reasons] or ["unknown"]
    return ar.build_result(
        analysis_type=analysis_type,
        performed=True,
        sample_id=manifest["sample_id"],
        run_id=manifest["run_id"],
        engine=dict(WORKFLOW_ENGINE),
        assembly=manifest["assembly"],
        reference=dict(
            {k: v for k, v in manifest["reference"].items() if k in ("name", "version", "fasta_sha256")},
            assembly=manifest["assembly"],
        ),
        completion={"status": gr.COMPLETION_FAILED, "attested_by": WORKFLOW_ENGINE["name"]},
        qc={"verdict": gr.QC_NOT_ASSESSED, "metrics": []},
        unanalysed_scope=[{"kind": "genome", "id": "all", "reason": "; ".join(reasons)}],
        limitations=[
            "This analysis was ordered but could not be performed: " + "; ".join(reasons) + ". "
            "No result is available for this layer; this is not a negative result."
        ],
    )


#: The refusal exceptions the engines raise for unusable input. Anything else is a programming error and propagates.
ENGINE_ERRORS: Tuple[Type[BaseException], ...] = (
    LayerUnavailable,
    ValueError,
    KeyError,
    TypeError,
    OSError,
    UnicodeDecodeError,
)


def run_layer(manifest: Mapping[str, Any], analysis_type: str) -> Dict[str, Any]:
    if analysis_type not in manifest.get("ordered_layers", []):
        return ar.not_tested_result(
            analysis_type,
            sample_id=manifest["sample_id"],
            run_id=manifest["run_id"],
            reason="not ordered for this sample",
        )
    block = manifest.get("layers", {}).get(analysis_type)
    if block is None:
        return unavailable_document(manifest, analysis_type, ["ordered_but_no_inputs_supplied"])
    missing = [k for k in REQUIRED_KEYS[analysis_type] if block.get(k) in (None, "")]
    if missing:
        return unavailable_document(manifest, analysis_type, [f"required_input_missing:{k}" for k in missing])
    try:
        document = RUNNERS[analysis_type](manifest, block)
    except LayerUnavailable as exc:
        return unavailable_document(manifest, analysis_type, exc.reasons)
    except ENGINE_ERRORS as exc:
        return unavailable_document(manifest, analysis_type, [f"engine_refused:{type(exc).__name__}:{exc}"])
    problems = gr.validate_document(document)
    if problems:
        return unavailable_document(manifest, analysis_type, [f"engine_output_invalid:{p}" for p in problems])
    if document.get("sample_id") != manifest["sample_id"] or document.get("analysis_type") != analysis_type:
        return unavailable_document(manifest, analysis_type, ["engine_output_identity_mismatch"])
    return document


# ── supplementary genome-wide sections ─────────────────────────────────────────────────────────────────────────────────


def _supplementary_sections(
    manifest: Mapping[str, Any], small_variant_results: Optional[Mapping[str, Any]]
) -> Tuple[List[Dict[str, Any]], List[str]]:
    from engines.genome_wide import aneuploidy, mosaicism, roh

    sections: List[Dict[str, Any]] = []
    problems: List[str] = []
    for name, block in (manifest.get("supplementary") or {}).items():
        result: Any
        try:
            if name == "roh":
                cfg = _json(manifest, block.get("config"), "config")
                vcf = _path(manifest, block.get("vcf"))
                if vcf is None:
                    raise LayerUnavailable(["vcf_missing"])
                result = roh.detect_roh_vcf(
                    vcf,
                    assembly=manifest["assembly"],
                    assay_type=block.get("assay_type", ""),
                    sample=block.get("sample"),
                    config=roh.RohConfig(**cfg) if isinstance(cfg, dict) else None,
                )
            elif name == "aneuploidy":
                cfg = _json(manifest, block.get("config"), "config")
                if not isinstance(cfg, dict):
                    raise LayerUnavailable(["config_missing"])
                result = aneuploidy.screen(
                    _text(manifest, block.get("idxstats")) or "",
                    assembly=manifest["assembly"],
                    assay_type=block.get("assay_type", ""),
                    config=aneuploidy.AneuploidyConfig(**cfg),
                    baseline=_json(manifest, block.get("baseline"), "baseline"),
                )
            elif name == "family":
                sections.append(_family_section(manifest, block))
                continue
            else:
                cfg = _json(manifest, block.get("config"), "config")
                if not isinstance(cfg, dict):
                    raise LayerUnavailable(["config_missing"])
                if small_variant_results is None:
                    raise LayerUnavailable(["small_variant_results_missing"])
                result = mosaicism.screen_results(
                    small_variant_results,
                    config=mosaicism.MosaicismConfig(**cfg),
                    sample=block.get("sample"),
                    caller_config_path=_path(manifest, block.get("caller_config")),
                )
            sections.append(result.to_section())
        except LayerUnavailable as exc:
            problems.append(f"{name}:" + ";".join(exc.reasons))
        except ENGINE_ERRORS as exc:
            problems.append(f"{name}:engine_refused:{type(exc).__name__}:{exc}")
    return sections, problems


def _family_section(manifest: Mapping[str, Any], block: Mapping[str, Any]) -> Dict[str, Any]:
    """Trio/family observations (engines/family). Observations only: nothing here is applied to ACMG classification."""
    from engines.family import analyse_family

    ped = _path(manifest, block.get("ped"))
    cfg = _json(manifest, block.get("config"), "config")
    if ped is None:
        raise LayerUnavailable(["ped_missing"])
    if not isinstance(cfg, dict):
        raise LayerUnavailable(["config_missing"])
    vcf_paths: Any
    if block.get("vcfs") is not None:
        if block.get("vcf") is not None or not isinstance(block["vcfs"], dict):
            raise LayerUnavailable(["vcf_and_vcfs_are_exclusive_and_vcfs_must_map_ped_ids"])
        vcf_paths = {}
        for pid, rel in block["vcfs"].items():
            resolved = _path(manifest, rel)
            if resolved is None:
                raise LayerUnavailable([f"vcf_missing:{pid}"])
            vcf_paths[str(pid)] = resolved
    else:
        vcf_paths = _path(manifest, block.get("vcf"))
        if vcf_paths is None:
            raise LayerUnavailable(["vcf_missing"])
    sv = (manifest.get("layers") or {}).get("small_variant") or {}
    section: Dict[str, Any] = analyse_family(
        ped_path=ped,
        proband_id=manifest["sample_id"],
        vcf_paths=vcf_paths,
        assembly=manifest["assembly"],
        config=cfg,
        gene_intervals_path=_path(manifest, block.get("gene_intervals")),
        results_json_path=_path(manifest, sv.get("results")),
    )
    return section


# ── the run ────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _computed_sample_qc(manifest: Mapping[str, Any], block: Mapping[str, Any]) -> Dict[str, Any]:
    """Run engines/sample_qc. A configured gate that cannot run is a FAIL, never a pass or a silent omission."""
    from engines.sample_qc import run_sample_qc

    try:
        cfg = _json(manifest, block.get("config"), "config")
        if not isinstance(cfg, dict):
            raise LayerUnavailable(["config_missing"])
        vcf_value = block.get("vcf") or ((manifest.get("layers") or {}).get(gr.SMALL_VARIANT) or {}).get("vcf")
        vcf = _path(manifest, vcf_value)
        if vcf is None:
            raise LayerUnavailable(["vcf_missing"])
        related = block.get("related_vcfs") or []
        if not isinstance(related, list):
            raise LayerUnavailable(["related_vcfs_must_be_a_list"])
        doc: Dict[str, Any] = run_sample_qc(
            sample_id=manifest["sample_id"],
            run_id=manifest["run_id"],
            assembly=manifest["assembly"],
            reference=str((manifest.get("reference") or {}).get("name") or manifest["assembly"]),
            vcf_path=vcf,
            idxstats_path=_path(manifest, block.get("idxstats")),
            config=cfg,
            declared_sex=block.get("declared_sex"),
            fingerprint_panel_path=_path(manifest, block.get("fingerprint_panel")),
            expected_fingerprint_path=_path(manifest, block.get("expected_fingerprint")),
            ped_path=_path(manifest, block.get("ped")),
            related_vcf_paths=[p for p in (_path(manifest, r) for r in related) if p],
        )
    except LayerUnavailable as exc:
        return {"verdict": SAMPLE_QC_FAIL, "blocking_reasons": ["sample_qc_not_run:" + ";".join(exc.reasons)]}
    except ENGINE_ERRORS as exc:
        return {"verdict": SAMPLE_QC_FAIL, "blocking_reasons": [f"sample_qc_refused:{type(exc).__name__}:{exc}"]}
    return doc


GENETIC_SEX_WITHHELD = "genetic_sex:details_withheld_by_default(see the sample-QC document)"


def report_gate(manifest: Mapping[str, Any], sample_qc: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """What the unified report may say about the sample-QC gate. Genetic sex is NOT displayed by default (owner ruling): the
    blocking reasons of the genetic-sex metric name the declared and inferred sex, so they are replaced by a fixed sentence unless
    the manifest's ``sample_qc.show_genetic_sex`` is true. The verdict and every other reason are unchanged, and the full document
    (with the sex metric) is still written to the bundle for the laboratory."""
    if sample_qc is None:
        return None
    gate = dict(sample_qc)
    if (manifest.get("sample_qc") or {}).get("show_genetic_sex") is True:
        return gate
    gate["blocking_reasons"] = [
        GENETIC_SEX_WITHHELD if str(r).startswith("genetic_sex:") or ":genetic_sex:" in str(r) else r
        for r in (sample_qc.get("blocking_reasons") or [])
    ]
    return gate


def _sample_qc(manifest: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    block = manifest.get("sample_qc")
    if not block:
        return None
    if "document" not in block:
        return _computed_sample_qc(manifest, block)
    try:
        doc = _json(manifest, block["document"], "sample_qc")
    except LayerUnavailable as exc:
        # A sample-QC gate that was configured but cannot be read must not be treated as passed.
        return {"verdict": SAMPLE_QC_FAIL, "blocking_reasons": ["sample_qc_unreadable:" + ";".join(exc.reasons)]}
    if not isinstance(doc, dict) or doc.get("verdict") not in ("pass", "fail", "not_assessed"):
        return {"verdict": SAMPLE_QC_FAIL, "blocking_reasons": ["sample_qc_document_invalid"]}
    if doc.get("sample_id") not in (None, manifest["sample_id"]):
        return {"verdict": SAMPLE_QC_FAIL, "blocking_reasons": ["sample_qc_sample_id_mismatch"]}
    return doc


def run_workflow(manifest: Mapping[str, Any]) -> Dict[str, Any]:
    """Every layer's document, the supplementary sections, the sample-QC gate and the unified report, in memory."""
    from report.unified_report import build_unified_report

    documents = {t: run_layer(manifest, t) for t in gr.ANALYSIS_TYPES}
    small_variant_results = None
    sv_block = manifest.get("layers", {}).get(gr.SMALL_VARIANT) or {}
    if sv_block.get("results"):
        try:
            small_variant_results = _json(manifest, sv_block["results"], "results")
        except LayerUnavailable:
            small_variant_results = None
    sections, supplementary_problems = _supplementary_sections(manifest, small_variant_results)
    sv_doc = documents[gr.SMALL_VARIANT]
    if sections and sv_doc.get("performed") and not gr.validate_document(sv_doc):
        from engines.small_variant.adapter import attach_supplementary_sections

        documents[gr.SMALL_VARIANT] = attach_supplementary_sections(sv_doc, sections)
    elif sections:
        supplementary_problems.append("supplementary_sections_not_attached:small_variant_layer_not_performed")
    sample_qc = _sample_qc(manifest)
    report = build_unified_report(
        list(documents.values()),
        sample_id=manifest["sample_id"],
        review=manifest.get("review"),
        sample_qc=report_gate(manifest, sample_qc),
    )
    return {
        "documents": documents,
        "supplementary_problems": supplementary_problems,
        "sample_qc": sample_qc,
        "unified_report": report,
    }


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_bundle(
    result: Mapping[str, Any], out_dir: "str | os.PathLike[str]", manifest: Mapping[str, Any]
) -> Dict[str, Any]:
    """Write every document and the reports; return the bundle manifest (also written, last)."""
    from report.unified_report import render_clinician_markdown, render_patient_markdown

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    files: List[Dict[str, Any]] = []

    def emit(name: str, data: bytes, role: str) -> None:
        (out / name).write_bytes(data)
        files.append({"name": name, "role": role, "sha256": _sha256(data), "size_bytes": len(data)})

    for analysis_type, doc in result["documents"].items():
        emit(
            f"{analysis_type}.json",
            (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            "layer_document",
        )
    sample_qc = result.get("sample_qc")
    if isinstance(sample_qc, dict) and sample_qc.get("schema_version"):
        emit("sample_qc.json", (json.dumps(sample_qc, indent=2, sort_keys=True) + "\n").encode("utf-8"), "sample_qc")
    report = result["unified_report"]
    emit("unified_report.json", (json.dumps(report, indent=2, sort_keys=True) + "\n").encode("utf-8"), "unified_report")
    emit("clinician_report.md", render_clinician_markdown(report).encode("utf-8"), "clinician_report")
    emit("patient_report.md", render_patient_markdown(report).encode("utf-8"), "patient_report")
    bundle = {
        "schema_version": BUNDLE_SCHEMA,
        "sample_id": manifest["sample_id"],
        "run_id": manifest["run_id"],
        "assembly": manifest["assembly"],
        "engine": dict(WORKFLOW_ENGINE),
        "files": files,
        "section_states": {t: d.get("section_state") for t, d in result["documents"].items()},
        "supplementary_problems": list(result["supplementary_problems"]),
        "sample_qc_verdict": (result["sample_qc"] or {}).get("verdict"),
    }
    (out / "bundle_manifest.json").write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return bundle


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m engines.workflow", description=__doc__.split("\n\n")[0])
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
    except ManifestError as exc:
        print(f"invalid analysis manifest: {exc}", file=sys.stderr)
        return 2
    bundle = write_bundle(run_workflow(manifest), args.out, manifest)
    print(json.dumps(bundle["section_states"], sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
