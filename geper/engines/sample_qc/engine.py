"""Sample-level QC gate: one VCF (+ optional idxstats, fingerprint, PED, other samples' VCFs) -> ``geper-sample-qc/1``.

This is a QC GATE, not an analysis layer. The document carries metrics and a verdict, never findings and never a section
state: a ``pass`` here means "no QC problem was detected by the configured checks", not that any test result is negative.

Verdict rule: any metric FAIL -> ``fail``; otherwise any REQUIRED metric not_assessed -> ``not_assessed``; otherwise, if no
metric was assessed at all -> ``not_assessed``; otherwise ``pass``.

The main VCF is read once (streaming); every per-sample metric consumes the same pass.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from shared.genomic_result import document_digest

from ..genome_wide import common as gw
from . import ped as ped_mod
from .config import ABSENT_MISSING, METRIC_NAMES, SampleQcConfig
from .contamination import HomAltAlleleBalance, contamination_metric
from .fingerprint import Fingerprint, PanelGenotyper, fingerprint_metric, parse_fingerprint, parse_panel
from .metrics import FAIL, NOT_ASSESSED, PASS, VERDICTS, VariantStats, count_metric, het_hom_metric, titv_metric
from .relatedness import GenotypeTable, InFilePairs, cross_file_counts, pair_result, relatedness_metric
from .sex import XHeterozygosity, idxstats_ratios, sex_metric
from .vcf import Consumer, SampleQcRefusal, header_samples, scan

SCHEMA_VERSION = "geper-sample-qc/1"
ENGINE_NAME = "geper.engines.sample_qc"
ENGINE_VERSION = "0.1.0"

INPUT_ROLES = ("vcf", "idxstats", "fingerprint_panel", "expected_fingerprint", "ped", "related_vcf")

LIMITATIONS: Tuple[str, ...] = (
    "QC gate only: no findings are produced and a pass is never a negative test result.",
    "Not validated: synthetic-data engineering tests only. No study against GIAB reference samples, contamination "
    "titrations or known pedigrees exists (docs/engines/SAMPLE_QC_ENGINE.md lists what validation needs).",
    "No acceptance threshold is built in: every threshold comes from the laboratory configuration and its named source.",
    "Genetic sex check reports a karyotypic sex CATEGORY consistent with the data; it never infers gender. Sex-chromosome "
    "aneuploidy, mosaicism and contamination can give 'ambiguous'.",
    "Contamination is an allele-balance estimate from variant calls (CHARR method); it is NOT a replacement for VerifyBamID2 "
    "and deflates at high contamination.",
    "Relatedness classes beyond third degree are reported as unrelated; parent-offspring and full siblings are not separated.",
    "Exome/panel data give few chrX and fingerprint sites; metrics with too few sites are not assessed rather than passed.",
)

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def _sha256_file(path: str) -> Tuple[str, int]:
    h = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
            size += len(chunk)
    return h.hexdigest(), size


def _input(role: str, path: str) -> Dict[str, Any]:
    if not os.path.isfile(path):
        raise SampleQcRefusal([f"input_not_found:{role}:{os.path.basename(path)}"])
    digest, size = _sha256_file(path)
    return {"role": role, "name": os.path.basename(path), "sha256": digest, "size_bytes": size}


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return fh.read()
    except UnicodeDecodeError as exc:
        raise SampleQcRefusal([f"text_input_not_utf8:{os.path.basename(path)}"]) from exc


def overall_verdict(metrics: Sequence[Mapping[str, Any]]) -> Tuple[str, List[str]]:
    blocking: List[str] = []
    failed = [m for m in metrics if m["verdict"] == FAIL]
    if failed:
        for m in failed:
            blocking.extend(f"{m['name']}:{r}" for r in (m["reasons"] or ["fail"]))
        return FAIL, blocking
    req = [m for m in metrics if m["required"] and m["verdict"] == NOT_ASSESSED]
    if req:
        for m in req:
            blocking.append(f"required_metric_not_assessed:{m['name']}:{';'.join(m['reasons']) or 'no_reason'}")
        return NOT_ASSESSED, blocking
    if not any(m["verdict"] == PASS for m in metrics):
        return NOT_ASSESSED, ["no_metric_assessed"]
    return PASS, []


def _relatedness_pairs(
    *,
    main_path: str,
    main_samples: List[str],
    related_vcf_paths: Sequence[str],
    assembly: str,
    filter_policy: str,
    main_in_file: Optional[InFilePairs],
    main_tables: List[GenotypeTable],
    pedigree: Optional[ped_mod.Pedigree],
    min_sites: Optional[int],
    absent_policy: str,
) -> Tuple[List[Dict[str, Any]], List[str], List[Dict[str, Any]]]:
    files: List[Tuple[str, List[GenotypeTable], Optional[InFilePairs]]] = [(main_path, main_tables, main_in_file)]
    scans: List[Dict[str, Any]] = []
    all_samples = list(main_samples)
    for path in related_vcf_paths:
        samples = header_samples(path, assembly)
        if not samples:
            raise SampleQcRefusal([f"related_vcf_has_no_sample_columns:{os.path.basename(path)}"])
        dup = [s for s in samples if s in all_samples]
        if dup:
            raise SampleQcRefusal([f"sample_name_in_more_than_one_vcf:{','.join(dup)}"])
        all_samples.extend(samples)
        tables = [GenotypeTable(s, i) for i, s in enumerate(samples)]
        in_file = InFilePairs(samples) if len(samples) > 1 else None
        consumers: List[Consumer] = list(tables) + ([in_file] if in_file is not None else [])
        summary = scan(path, assembly=assembly, filter_policy=filter_policy, consumers=consumers)
        scans.append(summary.to_dict())
        files.append((path, tables, in_file))
    pairs: List[Dict[str, Any]] = []
    for _, _, in_file in files:
        if in_file is not None:
            for (a, b), pc in in_file.named().items():
                pairs.append(pair_result(a, b, pc, pedigree, min_sites))
    for fi in range(len(files)):
        for fj in range(fi + 1, len(files)):
            for ta in files[fi][1]:
                for tb in files[fj][1]:
                    pc, reasons = cross_file_counts(ta, tb, absent_policy)
                    pairs.append(pair_result(ta.sample, tb.sample, pc, pedigree, min_sites, reasons))
    return pairs, all_samples, scans


def run_sample_qc(
    *,
    sample_id: str,
    run_id: str,
    assembly: str,
    reference: str,
    vcf_path: str,
    idxstats_path: Optional[str] = None,
    config: Union[SampleQcConfig, Mapping[str, Any]],
    declared_sex: Optional[str] = None,
    fingerprint_panel_path: Optional[str] = None,
    expected_fingerprint_path: Optional[str] = None,
    ped_path: Optional[str] = None,
    related_vcf_paths: Sequence[str] = (),
) -> Dict[str, Any]:
    """Run every sample-QC metric and return the ``geper-sample-qc/1`` document.

    Raises ``SampleQcRefusal`` for unusable input (malformed files, assembly contradictions, unknown sample, unrecognised
    declared sex) and ``ConfigError`` for an invalid configuration. Missing OPTIONAL inputs never raise: the metrics that
    need them are not_assessed."""
    for label, v in (("sample_id", sample_id), ("run_id", run_id), ("reference", reference)):
        if not isinstance(v, str) or not v.strip():
            raise SampleQcRefusal([f"{label}_missing"])
    if assembly not in gw.ASSEMBLIES:
        raise SampleQcRefusal([f"assembly_unsupported:{assembly}"])
    cfg = config if isinstance(config, SampleQcConfig) else SampleQcConfig.from_mapping(config)

    inputs = [_input("vcf", vcf_path)]
    if idxstats_path is not None:
        inputs.append(_input("idxstats", idxstats_path))
    if fingerprint_panel_path is not None:
        inputs.append(_input("fingerprint_panel", fingerprint_panel_path))
    if expected_fingerprint_path is not None:
        inputs.append(_input("expected_fingerprint", expected_fingerprint_path))
    if ped_path is not None:
        inputs.append(_input("ped", ped_path))
    for p in related_vcf_paths:
        inputs.append(_input("related_vcf", p))

    samples = header_samples(vcf_path, assembly)
    if not samples:
        raise SampleQcRefusal(["vcf_has_no_sample_columns"])
    if sample_id in samples:
        idx = samples.index(sample_id)
    elif len(samples) == 1:
        idx = 0
    else:
        raise SampleQcRefusal([f"sample_not_in_multi_sample_vcf:{sample_id}"])

    panel = parse_panel(_read_text(fingerprint_panel_path)) if fingerprint_panel_path is not None else None
    if panel is not None and panel.assembly != assembly:
        raise SampleQcRefusal([f"panel_assembly_mismatch:{panel.assembly}!={assembly}"])
    expected_fp = parse_fingerprint(_read_text(expected_fingerprint_path)) if expected_fingerprint_path else None
    if expected_fp is not None and expected_fp.assembly != assembly:
        raise SampleQcRefusal([f"expected_fingerprint_assembly_mismatch:{expected_fp.assembly}!={assembly}"])
    pedigree = ped_mod.parse_ped(_read_text(ped_path)) if ped_path is not None else None
    idx_ratios = idxstats_ratios(_read_text(idxstats_path), assembly) if idxstats_path is not None else None

    fp_cfg = cfg.metric("fingerprint")
    rel_cfg = cfg.metric("relatedness")
    absent_fp = (fp_cfg.get("absent_site_policy") if fp_cfg else None) or ABSENT_MISSING
    absent_rel = (rel_cfg.get("absent_site_policy") if rel_cfg else None) or ABSENT_MISSING

    stats = VariantStats(idx)
    xhet = XHeterozygosity(assembly, idx)
    contam = HomAltAlleleBalance(cfg.metric("contamination"), idx)
    consumers: List[Consumer] = [stats, xhet, contam]
    genotyper = PanelGenotyper(panel, absent_fp, idx) if panel is not None else None
    if genotyper is not None:
        consumers.append(genotyper)
    in_file = InFilePairs(samples) if len(samples) > 1 else None
    if in_file is not None:
        consumers.append(in_file)
    main_tables = [GenotypeTable(s, i) for i, s in enumerate(samples)] if related_vcf_paths else []
    consumers.extend(main_tables)
    summary = scan(vcf_path, assembly=assembly, filter_policy=cfg.filter_policy, consumers=consumers)
    scans = [summary.to_dict()]

    observed_fp: Optional[Fingerprint] = genotyper.fingerprint(sample_id) if genotyper is not None else None
    min_sites_rel = int(rel_cfg.get("min_sites")) if rel_cfg is not None else None
    if in_file is None and not related_vcf_paths:
        pairs: List[Dict[str, Any]] = []
        genotyped = list(samples)
    else:
        pairs, genotyped, more = _relatedness_pairs(
            main_path=vcf_path,
            main_samples=list(samples),
            related_vcf_paths=related_vcf_paths,
            assembly=assembly,
            filter_policy=cfg.filter_policy,
            main_in_file=in_file,
            main_tables=main_tables,
            pedigree=pedigree,
            min_sites=min_sites_rel,
            absent_policy=absent_rel,
        )
        scans.extend(more)

    metrics = [
        titv_metric(stats, cfg.metric("titv_ratio")),
        het_hom_metric(stats, cfg.metric("het_hom_alt_ratio")),
        count_metric("snv_count", stats.snv, stats, cfg.metric("snv_count")),
        count_metric("indel_count", stats.indel, stats, cfg.metric("indel_count")),
        sex_metric(xhet, idx_ratios, cfg.metric("genetic_sex"), declared_sex),
        contamination_metric(contam, cfg.metric("contamination")),
        fingerprint_metric(observed_fp, expected_fp, fp_cfg),
        relatedness_metric(pairs, pedigree, rel_cfg, genotyped_samples=genotyped),
    ]
    verdict, blocking = overall_verdict(metrics)
    doc: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "kind": "sample_qc_gate",
        "engine": {"name": ENGINE_NAME, "version": ENGINE_VERSION},
        "sample_id": sample_id,
        "vcf_sample_column": samples[idx],
        "run_id": run_id,
        "assembly": assembly,
        "reference": reference,
        "declared_sex": declared_sex,
        "inputs": inputs,
        "config": cfg.to_mapping(),
        "vcf_scans": scans,
        "metrics": metrics,
        "verdict": verdict,
        "blocking_reasons": blocking,
        "limitations": list(LIMITATIONS),
    }
    doc["digest_sha256"] = document_digest(doc)
    return doc


_REQUIRED_TOP = (
    "schema_version",
    "sample_id",
    "run_id",
    "assembly",
    "reference",
    "inputs",
    "metrics",
    "verdict",
    "blocking_reasons",
    "limitations",
    "digest_sha256",
)
_METRIC_KEYS = ("name", "value", "threshold", "comparison", "threshold_source", "required", "verdict", "reasons")
_FORBIDDEN_TOP = ("findings", "section_state", "analysis_type", "call_status")


def validate_sample_qc(doc: Any) -> List[str]:
    """Problems with a ``geper-sample-qc/1`` document (empty list = valid). Checks structure, that the verdict follows from
    the metrics, that it carries no findings or section state, and the digest."""
    if not isinstance(doc, Mapping):
        return ["document_not_a_mapping"]
    errs: List[str] = [f"missing:{k}" for k in _REQUIRED_TOP if k not in doc]
    if errs:
        return errs
    if doc["schema_version"] != SCHEMA_VERSION:
        errs.append("schema_version_invalid")
    for k in ("sample_id", "run_id", "reference"):
        if not isinstance(doc[k], str) or not doc[k].strip():
            errs.append(f"{k}_invalid")
    if doc["assembly"] not in gw.ASSEMBLIES:
        errs.append("assembly_invalid")
    errs.extend(f"forbidden_key:{k}" for k in _FORBIDDEN_TOP if k in doc)
    inputs = doc["inputs"]
    if not isinstance(inputs, list) or not inputs:
        errs.append("inputs_invalid")
    else:
        for i, inp in enumerate(inputs):
            if not isinstance(inp, Mapping):
                errs.append(f"inputs[{i}]:not_a_mapping")
                continue
            if inp.get("role") not in INPUT_ROLES:
                errs.append(f"inputs[{i}]:role_invalid")
            if not isinstance(inp.get("name"), str) or not inp.get("name"):
                errs.append(f"inputs[{i}]:name_invalid")
            if not isinstance(inp.get("sha256"), str) or not _SHA_RE.match(inp["sha256"]):
                errs.append(f"inputs[{i}]:sha256_invalid")
            size = inp.get("size_bytes")
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                errs.append(f"inputs[{i}]:size_bytes_invalid")
        if not any(isinstance(i, Mapping) and i.get("role") == "vcf" for i in inputs):
            errs.append("inputs:vcf_missing")
    metrics = doc["metrics"]
    if not isinstance(metrics, list):
        errs.append("metrics_invalid")
        metrics = []
    names: List[str] = []
    good: List[Mapping[str, Any]] = []
    for i, m in enumerate(metrics):
        if not isinstance(m, Mapping):
            errs.append(f"metrics[{i}]:not_a_mapping")
            continue
        missing = [k for k in _METRIC_KEYS if k not in m]
        if missing:
            errs.append(f"metrics[{i}]:missing:{','.join(missing)}")
            continue
        if m["verdict"] not in VERDICTS:
            errs.append(f"metrics[{i}]:verdict_invalid")
            continue
        if not isinstance(m["required"], bool) or not isinstance(m["reasons"], list):
            errs.append(f"metrics[{i}]:required_or_reasons_invalid")
            continue
        if m["verdict"] != NOT_ASSESSED and not m["threshold_source"]:
            errs.append(f"metrics[{i}]:assessed_without_threshold_source")
        if m["verdict"] == FAIL and not m["reasons"]:
            errs.append(f"metrics[{i}]:fail_without_reason")
        names.append(str(m["name"]))
        good.append(m)
    if sorted(names) != sorted(METRIC_NAMES):
        errs.append("metrics:names_must_be_exactly:" + ",".join(METRIC_NAMES))
    if doc["verdict"] not in VERDICTS:
        errs.append("verdict_invalid")
    elif len(good) == len(metrics):
        expected, blocking = overall_verdict(good)
        if doc["verdict"] != expected:
            errs.append(f"verdict_inconsistent_with_metrics:{doc['verdict']}!={expected}")
        if doc["blocking_reasons"] != blocking:
            errs.append("blocking_reasons_inconsistent_with_metrics")
    if not isinstance(doc["limitations"], list) or not doc["limitations"]:
        errs.append("limitations_missing")
    if doc["digest_sha256"] != document_digest(doc):
        errs.append("digest_mismatch")
    return errs


__all__ = [
    "ENGINE_NAME",
    "ENGINE_VERSION",
    "LIMITATIONS",
    "SCHEMA_VERSION",
    "overall_verdict",
    "run_sample_qc",
    "validate_sample_qc",
]
