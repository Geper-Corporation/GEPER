"""Methylation engine entry point: files -> ``geper-genomic-result/1`` document (analysis_type ``methylation``).

The document is built ONLY through ``shared.analysis_registry.build_result``, so it carries the registry's validation stamp
and its section state is derived by ``shared.genomic_result`` (a missing fact never yields ``negative``).
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from shared import analysis_registry
from shared import genomic_result as gr

from .analysis import (
    ABOVE,
    BELOW,
    WITHIN,
    RegionIndex,
    RegionMeasurement,
    accumulate,
    compare,
    fraction_text,
    measure_region,
    region_finding,
)
from .model import (
    ASSAYS,
    CONVERSION_ASSAYS,
    ENGINE_NAME,
    ENGINE_VERSION,
    FORMAT_ARRAY_BETA,
    FORMAT_ASSAYS,
    FORMATS,
    RULESET_VERSION,
    FileIdentity,
    MethylationInputError,
    ParseStats,
    check_contig_lengths,
    check_position,
    file_identity,
    iter_lines,
    require_assembly,
)
from .parsers import parse_array_manifest, parse_calls
from .qc import (
    EMPTY_QC_CONFIG,
    QCConfig,
    load_qc_config,
    metric,
    overall_verdict,
    parse_bismark_report_conversion,
    qc_config_from_mapping,
)
from .regions import RangeSet, parse_reference_ranges, parse_region_set

ENGINE_LIMITATIONS: Tuple[str, ...] = (
    "Not validated: no analytical or clinical validation study exists for the methylation engine. Engineering tests on "
    "synthetic data show the code behaves as written, not that its results are correct for patients.",
    "Episignatures are NOT assessed: no open, validated episignature classifier exists (validated classifiers such as "
    "EpiSign are proprietary). A normal result at the analysed regions says nothing about genome-wide episignatures.",
    "Reference ranges and region coordinates are supplied by the laboratory from its own controls; the engine contains "
    "none. A result is only as good as the laboratory's range and the number of controls behind it.",
    "Tissue specificity: methylation measured in the tested tissue (usually blood) may not reflect other tissues.",
    "Mosaic epimutations may give fractions only slightly outside, or inside, a reference range and can be missed.",
    "MS-MLPA remains the established clinical comparator for imprinting disorders; results here have not been compared "
    "with it.",
    "Bisulfite and EM-seq do not distinguish 5mC from 5hmC; both read as methylated.",
    "Copy-number changes and uniparental disomy are not distinguished from epimutations by methylation alone.",
)

_FORMAT_LIMITATIONS: Dict[str, str] = {
    "bismark_cov": "Bismark coverage files carry no strand, so strands of a CpG cannot be merged; the covered-CpG count "
    "is per reported position.",
    "modkit_bedmethyl": "modkit input is assumed to be restricted to CpG (e.g. pileup --cpg); a bare modification code "
    "cannot be verified as CpG from the file. Only the selected modification code counts as methylated.",
    "array_beta": "Array input has no read depth and no detection p-values; a probe with a beta value counts as covered.",
}


def _read_fai(path: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for lineno, line in iter_lines(path):
        if line == "":
            continue
        f = line.split("\t")
        try:
            out[f[0]] = int(f[1])
        except (IndexError, ValueError):
            raise MethylationInputError(f"reference_index_malformed:line {lineno}") from None
    return out


def _provenance(identity: FileIdentity, label: str, directives: Mapping[str, str]) -> Dict[str, Any]:
    version = directives.get("version")
    set_id = directives.get("region_set_id") or directives.get("range_set_id") or directives.get("config_id")
    notes = f"supplied by the laboratory; file {identity.name}"
    if set_id:
        notes += f"; id {set_id}"
    return {
        "source": f"{label}: {identity.name}",
        "status": "version_known" if version else "hash_only",
        "version": version,
        "release_date": None,
        "content_hash": identity.sha256,
        "hash_algorithm": "sha256",
        "notes": notes,
    }


def _check_reference(assembly: str, reference: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if not isinstance(reference, Mapping) or not reference.get("name") or not reference.get("version"):
        raise MethylationInputError("reference_genome_not_declared: reference {name, version} is required")
    ref = dict(reference)
    if ref.get("assembly") is not None and ref["assembly"] != assembly:
        raise MethylationInputError(f"assembly_mismatch:reference declares {ref['assembly']}, run declares {assembly}")
    ref["assembly"] = assembly
    return ref


def run_methylation_analysis(
    *,
    sample_id: str,
    run_id: str,
    assembly: Any,
    reference: Optional[Mapping[str, Any]],
    calls_path: str,
    calls_format: str,
    assay: str,
    regions_path: str,
    ranges_path: Optional[str] = None,
    qc_config_path: Optional[str] = None,
    qc_config: Optional[Mapping[str, Any]] = None,
    conversion_report_path: Optional[str] = None,
    conversion_rate: Optional[float] = None,
    conversion_rate_source: Optional[str] = None,
    array_manifest_path: Optional[str] = None,
    reference_fai_path: Optional[str] = None,
    merge_strands: bool = True,
    modkit_mod_code: str = "m",
) -> Dict[str, Any]:
    """Analyse one sample's methylation calls over a laboratory region set. Raises :class:`MethylationInputError` for any
    refused input; otherwise returns a validated ``geper-genomic-result/1`` document."""
    asm = require_assembly(assembly)
    ref = _check_reference(asm, reference)
    if calls_format not in FORMATS:
        raise MethylationInputError(f"unknown_format:{calls_format}")
    if assay not in ASSAYS:
        raise MethylationInputError(f"unknown_assay:{assay}")
    if assay not in FORMAT_ASSAYS[calls_format]:
        raise MethylationInputError(f"format_assay_mismatch:{calls_format} cannot carry {assay}")
    if qc_config_path is not None and qc_config is not None:
        raise MethylationInputError("qc_config_ambiguous: give a path or a mapping, not both")
    if conversion_report_path is not None and conversion_rate is not None:
        raise MethylationInputError("conversion_rate_ambiguous: give a report or an explicit value, not both")
    if conversion_rate is not None and not conversion_rate_source:
        raise MethylationInputError("conversion_rate_source_missing: an explicit conversion rate needs its source")
    if conversion_rate is not None and not 0.0 <= conversion_rate <= 1.0:
        raise MethylationInputError("conversion_rate_out_of_range")

    inputs: List[FileIdentity] = []
    provenance: List[Dict[str, Any]] = []
    limitations: List[str] = list(ENGINE_LIMITATIONS)
    if calls_format in _FORMAT_LIMITATIONS:
        limitations.append(_FORMAT_LIMITATIONS[calls_format])

    calls_id = file_identity(calls_path, "methylation_calls", calls_format)
    inputs.append(calls_id)

    if reference_fai_path is not None:
        fai_id = file_identity(reference_fai_path, "reference_index", "fasta_fai")
        inputs.append(fai_id)
        checked = check_contig_lengths(asm, _read_fai(reference_fai_path), "reference_index")
        if not checked:
            raise MethylationInputError("reference_index_has_no_primary_chromosomes: cannot confirm the assembly")

    region_id = file_identity(regions_path, "region_set", "bed")
    inputs.append(region_id)
    region_set = parse_region_set(regions_path, asm)
    provenance.append(_provenance(region_id, "laboratory region set", region_set.directives))

    range_set: Optional[RangeSet] = None
    range_evidence: Optional[Dict[str, Any]] = None
    if ranges_path is not None:
        range_fid = file_identity(ranges_path, "reference_ranges", "tsv")
        inputs.append(range_fid)
        range_set = parse_reference_ranges(ranges_path, asm, assay)
        range_evidence = _provenance(range_fid, "laboratory reference ranges", range_set.directives)
        provenance.append(range_evidence)
        unknown = sorted(set(range_set.ranges) - {r.region_id for r in region_set.regions})
        if unknown:
            raise MethylationInputError(f"reference_ranges_for_unknown_regions:{unknown}")
    else:
        limitations.append(
            "No laboratory reference ranges were supplied: every analysed region is an unclassified observation."
        )

    cfg: QCConfig = EMPTY_QC_CONFIG
    if qc_config_path is not None:
        cfg_id = file_identity(qc_config_path, "qc_config", "json")
        inputs.append(cfg_id)
        cfg = load_qc_config(qc_config_path)
        provenance.append(
            _provenance(
                cfg_id,
                "laboratory QC configuration",
                {k: v for k, v in (("version", cfg.version), ("config_id", cfg.config_id)) if v},
            )
        )
    elif qc_config is not None:
        cfg = qc_config_from_mapping(dict(qc_config))

    # conversion rate
    conv_value: Optional[float] = None
    conv_note: Optional[str] = None
    if conversion_report_path is not None:
        conv_fid = file_identity(conversion_report_path, "conversion_report", "bismark_report")
        inputs.append(conv_fid)
        est = parse_bismark_report_conversion(conversion_report_path)
        conv_value = est.conversion_rate
        conv_note = f"1 - CHH methylation ({est.chh_methylation_percent}%) from {conv_fid.name}"
    elif conversion_rate is not None:
        conv_value = float(conversion_rate)
        conv_note = f"supplied value; source: {conversion_rate_source}"
    elif assay in CONVERSION_ASSAYS:
        conv_note = "conversion rate not supplied"

    # array manifest
    manifest: Optional[Dict[str, Tuple[str, int]]] = None
    manifest_stats = ParseStats("array_manifest")
    if calls_format == FORMAT_ARRAY_BETA:
        if array_manifest_path is None:
            raise MethylationInputError(
                "array_manifest_required: beta values need a laboratory-supplied probe manifest"
            )
        man_id = file_identity(array_manifest_path, "array_manifest", "tsv")
        inputs.append(man_id)
        manifest, man_dir = parse_array_manifest(array_manifest_path, manifest_stats)
        if man_dir.get("assembly") is None:
            raise MethylationInputError("array_manifest_assembly_not_declared: add a '#assembly=' header line")
        if man_dir["assembly"] != asm:
            raise MethylationInputError(
                f"assembly_mismatch:array_manifest declares {man_dir['assembly']}, run declares {asm}"
            )
        for chrom, end0 in manifest_stats.max_end_by_contig.items():
            check_position(asm, chrom, end0, "array_manifest")
        provenance.append(_provenance(man_id, "laboratory array probe manifest", man_dir))

    # parse + aggregate (streaming)
    stats = ParseStats(calls_format)
    index = RegionIndex(region_set.regions)
    sites = parse_calls(
        calls_path,
        calls_format,
        stats,
        merge_strands=merge_strands,
        modkit_mod_code=modkit_mod_code,
        array_manifest=manifest,
    )
    accs = accumulate(sites, index)
    for chrom, end0 in stats.max_end_by_contig.items():
        check_position(asm, chrom, end0, "methylation_calls")

    is_array = calls_format == FORMAT_ARRAY_BETA
    measurements: List[RegionMeasurement] = [
        measure_region(
            r,
            a,
            is_array=is_array,
            min_cpg_depth=cfg.min_cpg_depth,
            min_cpgs_per_region=cfg.min_cpgs_per_region,
        )
        for r, a in zip(region_set.regions, accs)
    ]

    # QC
    src = cfg.threshold_source
    metrics: List[Dict[str, Any]] = []
    if assay in CONVERSION_ASSAYS:
        metrics.append(metric("conversion_rate", conv_value, cfg.min_conversion_rate, src, note=conv_note))
    if is_array:
        assert manifest is not None
        expected = sum(len(index.lookup(c, p)) for c, p in manifest.values())
        covered = sum(m.cpgs_covered for m in measurements)
        frac = covered / expected if expected else None
        metrics.append(
            metric(
                "target_cpg_fraction_covered",
                frac,
                cfg.min_target_cpg_fraction_covered,
                src,
                note="probes with a beta value / manifest probes in target regions",
            )
        )
    else:
        all_expected = all(r.expected_cpgs is not None for r in region_set.regions)
        exp_total = sum(r.expected_cpgs or 0 for r in region_set.regions)
        depth_total = sum(m.depth_sum_reported for m in measurements)
        reported = sum(m.cpgs_reported for m in measurements)
        if all_expected and exp_total:
            mean_depth: Optional[float] = depth_total / exp_total
            depth_note = "total depth over target CpGs / expected target CpGs (region set)"
        elif reported:
            mean_depth = depth_total / reported
            depth_note = "total depth / target CpG positions reported in the input (expected_cpgs not supplied)"
        else:
            mean_depth = 0.0
            depth_note = "no target CpG reported in the input"
        metrics.append(metric("mean_target_cpg_depth", mean_depth, cfg.min_mean_cpg_depth, src, note=depth_note))
        covered = sum(m.cpgs_covered for m in measurements) if cfg.min_cpg_depth is not None else 0
        frac_note = f"CpGs at depth >= {cfg.min_cpg_depth} / expected target CpGs"
        cov_frac: Optional[float] = None
        if cfg.min_cpg_depth is None:
            frac_note = "min_cpg_depth not configured"
        elif not all_expected or exp_total == 0:
            frac_note = "expected_cpgs not supplied for every region in the region set"
        elif covered > exp_total:
            frac_note = "covered CpGs exceed expected CpGs: expected_cpgs or strand merging is inconsistent"
        else:
            cov_frac = covered / exp_total
        metrics.append(
            metric("target_cpg_fraction_covered", cov_frac, cfg.min_target_cpg_fraction_covered, src, note=frac_note)
        )
    qc = {"verdict": overall_verdict(metrics), "metrics": metrics}

    # findings and scope
    findings: List[Dict[str, Any]] = []
    analysed: List[Dict[str, Any]] = []
    unanalysed: List[Dict[str, Any]] = []
    for m in measurements:
        r = m.region
        if not m.analysed:
            unanalysed.append(
                {
                    "kind": "region",
                    "id": r.region_id,
                    "reason": str(m.unanalysed_reason),
                    "cpgs_covered": m.cpgs_covered,
                }
            )
            continue
        assert m.fraction is not None
        rng = range_set.ranges.get(r.region_id) if range_set is not None else None
        analysed.append(
            {
                "kind": "region",
                "id": r.region_id,
                "chrom": r.chrom,
                "start": r.start0,
                "end": r.end0,
                "cpgs_covered": m.cpgs_covered,
                "methylation_fraction": fraction_text(m.fraction),
                "comparison": compare(m.fraction, rng) if rng is not None else "no_reference_range",
            }
        )
        f = region_finding(m, rng, assembly=asm, range_evidence=range_evidence)
        if f is not None:
            findings.append(f)

    record_counts = {
        "detected": sum(1 for f in findings if f["call_status"] == "detected"),
        "uncertain": sum(1 for f in findings if f["call_status"] == "uncertain"),
        "unsupported": 0,
        "invalid": stats.records_invalid + manifest_stats.records_invalid,
    }
    if record_counts["invalid"]:
        limitations.append(
            f"{record_counts['invalid']} input record(s) were malformed and not analysed; the result is unavailable."
        )

    input_dicts: List[Dict[str, Any]] = []
    for ident in inputs:
        d = ident.to_input()
        if ident is calls_id:
            d["parse"] = stats.to_dict()
            d["strands_merged"] = bool(merge_strands) and calls_format in ("bismark_cpg_report", "modkit_bedmethyl")
            if calls_format == "modkit_bedmethyl":
                d["modification_code"] = modkit_mod_code
        if is_array and ident.role == "array_manifest":
            d["parse"] = manifest_stats.to_dict()
        input_dicts.append(d)

    return analysis_registry.build_result(
        analysis_type=gr.METHYLATION,
        performed=True,
        sample_id=sample_id,
        run_id=run_id,
        engine={"name": ENGINE_NAME, "version": ENGINE_VERSION, "ruleset_version": RULESET_VERSION, "assay": assay},
        assembly=asm,
        reference=ref,
        inputs=input_dicts,
        completion={
            "status": gr.COMPLETION_COMPLETED,
            "attested_by": f"{ENGINE_NAME} {ENGINE_VERSION}: call file read to end of file and every region of the "
            "region set evaluated",
        },
        qc=qc,
        analysed_scope=analysed,
        unanalysed_scope=unanalysed,
        record_counts=record_counts,
        findings=findings,
        provenance=provenance,
        limitations=limitations,
    )


__all__: Sequence[str] = ("run_methylation_analysis", "ENGINE_LIMITATIONS", "WITHIN", "BELOW", "ABOVE")
