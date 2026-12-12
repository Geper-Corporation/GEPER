"""Bridge step 3: every analysis layer for one sample, after GEPER's small-variant interpretation.

Kim's ``genomic_extensions`` stage (kim_pipeline/pipeline/genomic_extensions) leaves the inputs that the new engines need
(``chrM.mpileup``, ``idxstats.tsv``, ``bcftools_stats.txt``) with a sealed manifest. GEPER leaves ``geper_results.json``.
This module joins them with a **laboratory analysis configuration** into a ``geper-analysis-manifest/1`` and runs
``geper/engines/workflow.py``, which writes ``<geper_output_dir>/genomic_results/`` (one document per layer, the unified
report and a checksummed bundle manifest). The clinical submission worker stores that directory when present.

What the laboratory configuration decides (``geper-lab-analysis-config/1``; paths relative to the file)::

    {
      "schema_version": "geper-lab-analysis-config/1",
      "ordered_layers": ["small_variant", "mitochondrial"],
      "layers": {"mitochondrial": {"caller_config": "mt_caller.json", "qc_config": "mt_qc.json", "rcrs_fasta": "rcrs.fa"}},
      "supplementary": {"aneuploidy": {"config": "aneu.json", "assay_type": "wgs", "baseline": "baseline.json"},
                        "roh": {"assay_type": "wgs"}, "mosaicism": {"config": "mosaic.json"}},
      "sample_qc": {"config": "sample_qc.json", "fingerprint_panel": "panel.tsv"}   # or {"document": "..."}
    }

With ``sample_qc.config`` the workflow computes the sample-QC gate (engines/sample_qc) from GEPER's VCF and, when Kim's
idxstats artefact verifies, the read-count sex evidence. Per-case inputs (declared sex, expected fingerprint, PED) are not
carried by the laboratory configuration; metrics that need them are reported not assessed.

No thresholds are invented here: every engine threshold comes from the laboratory files. Without a laboratory configuration only
the small-variant layer is ordered, which reproduces today's behaviour in the shared format.

Fail-safe: this step never changes Kim's or GEPER's outputs, and its failure does not fail the run; it is recorded on the result
(``genomic_results_error``) so the operator sees it. An extension artefact whose checksum no longer matches Kim's sealed
manifest is not used (the layer then reports unavailable, never negative).
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

logger = logging.getLogger(__name__)

LAB_CONFIG_SCHEMA = "geper-lab-analysis-config/1"
ANALYSIS_MANIFEST_SCHEMA = "geper-analysis-manifest/1"
EXTENSIONS_SCHEMA = "kim-genomic-extensions/1"
GENOMIC_RESULTS_DIRNAME = "genomic_results"

_LAB_LAYER_KEYS = {
    "mitochondrial": ("caller_config", "qc_config", "rcrs_fasta"),
}
_LAB_SUPPLEMENTARY_KEYS = {
    "aneuploidy": ("config", "assay_type", "baseline"),
    "roh": ("config", "assay_type"),
    "mosaicism": ("config", "caller_config"),
    # Thresholds for the family engine come from the laboratory; the pedigree and the parents' files are per case.
    "family": ("config", "gene_intervals"),
}


class LabConfigError(ValueError):
    pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _abs_from(base: Path, value: Any, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise LabConfigError(f"{what} must be a path")
    p = Path(value)
    return str(p if p.is_absolute() else (base / p).resolve())


def load_lab_config(path: str) -> Dict[str, Any]:
    """Read and check a laboratory configuration; every path is returned absolute."""
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise LabConfigError(f"cannot read laboratory analysis configuration {p}: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != LAB_CONFIG_SCHEMA:
        raise LabConfigError(f"schema_version must be {LAB_CONFIG_SCHEMA!r}")
    unknown = sorted(set(raw) - {"schema_version", "ordered_layers", "layers", "supplementary", "sample_qc"})
    if unknown:
        raise LabConfigError(f"unknown keys {unknown}")
    base = p.resolve().parent
    ordered = raw.get("ordered_layers", ["small_variant"])
    if not isinstance(ordered, list) or not all(isinstance(x, str) for x in ordered):
        raise LabConfigError("ordered_layers must be a list of layer names")
    layers: Dict[str, Dict[str, Any]] = {}
    for name, block in (raw.get("layers") or {}).items():
        if name not in _LAB_LAYER_KEYS or not isinstance(block, dict):
            raise LabConfigError(
                f"layers.{name}: not configurable from the bridge (supply it in the analysis manifest)"
            )
        bad = sorted(set(block) - set(_LAB_LAYER_KEYS[name]))
        if bad:
            raise LabConfigError(f"layers.{name}: unknown keys {bad}")
        layers[name] = {k: _abs_from(base, v, f"layers.{name}.{k}") for k, v in block.items()}
    supplementary: Dict[str, Dict[str, Any]] = {}
    for name, block in (raw.get("supplementary") or {}).items():
        if name not in _LAB_SUPPLEMENTARY_KEYS or not isinstance(block, dict):
            raise LabConfigError(f"supplementary.{name}: unknown analysis")
        bad = sorted(set(block) - set(_LAB_SUPPLEMENTARY_KEYS[name]))
        if bad:
            raise LabConfigError(f"supplementary.{name}: unknown keys {bad}")
        supplementary[name] = {
            k: (v if k == "assay_type" else _abs_from(base, v, f"supplementary.{name}.{k}")) for k, v in block.items()
        }
    sample_qc = raw.get("sample_qc")
    if sample_qc is not None:
        if not isinstance(sample_qc, dict) or set(sample_qc) not in (
            {"document"},
            {"config"},
            {"config", "fingerprint_panel"},
        ):
            raise LabConfigError(
                "sample_qc must be {'document': path} or {'config': path[, 'fingerprint_panel': path]}"
            )
        sample_qc = {k: _abs_from(base, v, f"sample_qc.{k}") for k, v in sample_qc.items()}
    return {"ordered_layers": list(ordered), "layers": layers, "supplementary": supplementary, "sample_qc": sample_qc}


# ── per-case inputs ──────────────────────────────────────────────────────────────────────────────────────────────────────

CASE_ORDERABLE_LAYERS = (
    "small_variant",
    "copy_number_variant",
    "structural_variant",
    "mitochondrial",
    "repeat_expansion",
    "rna",
    "methylation",
)
# role -> accepted file suffixes. Everything else about a case (thresholds, references, callers) is the laboratory's.
CASE_FILE_SUFFIXES: Dict[str, Tuple[str, ...]] = {
    "chrm_mpileup": (".mpileup", ".pileup", ".txt"),
    "idxstats": (".idxstats", ".tsv", ".txt"),
    "ped": (".ped",),
    "family_vcf": (".vcf", ".vcf.gz"),
    "expected_fingerprint": (".json", ".tsv", ".txt"),
}
CASE_VCF_SUFFIXES = (".vcf", ".vcf.gz")
CASE_DECLARED_SEX = ("female", "male", "unknown")
_CASE_KEYS = {"ordered_layers", "declared_sex", "files", "parent_vcfs"}
MAX_PARENT_VCFS = 16


class CaseInputError(ValueError):
    """A per-case input that is malformed or names a file the resolver refuses. The submission is not accepted with it."""


def normalize_case_inputs(raw: Any, resolve: Callable[[str, Tuple[str, ...]], str]) -> Dict[str, Any]:
    """Check one case's analysis inputs and resolve every file through ``resolve(path, allowed_suffixes) -> absolute path``.

    ``raw``::

        {"ordered_layers": ["small_variant", "mitochondrial"],      # optional; absent = the laboratory's default
         "declared_sex": "female" | "male" | "unknown",             # optional; "unknown" and absent both mean not recorded
         "files": {"chrm_mpileup": "...", "idxstats": "...", "ped": "...", "family_vcf": "...", "expected_fingerprint": "..."},
         "parent_vcfs": {"<PED individual id>": "..."}}

    The resolver decides where files may live (the web API: inside the organisation's directory; the bridge CLI: relative to the
    case file). Nothing is read here. Unknown keys, unknown layers or roles and a refused path raise ``CaseInputError``.
    """
    if not isinstance(raw, dict):
        raise CaseInputError("analysis_inputs must be an object")
    unknown = sorted(set(raw) - _CASE_KEYS)
    if unknown:
        raise CaseInputError(f"analysis_inputs: unknown keys {unknown}")
    out: Dict[str, Any] = {"ordered_layers": None, "declared_sex": None, "files": {}, "parent_vcfs": {}}
    layers = raw.get("ordered_layers")
    if layers is not None:
        if not isinstance(layers, list) or not layers or not all(isinstance(x, str) for x in layers):
            raise CaseInputError("ordered_layers must be a non-empty list of layer names")
        bad = sorted({x for x in layers if x not in CASE_ORDERABLE_LAYERS})
        if bad:
            raise CaseInputError(f"ordered_layers: not an orderable layer {bad}")
        out["ordered_layers"] = list(dict.fromkeys(layers))
    sex = raw.get("declared_sex")
    if sex is not None:
        if sex not in CASE_DECLARED_SEX:
            raise CaseInputError(f"declared_sex must be one of {list(CASE_DECLARED_SEX)}")
        out["declared_sex"] = None if sex == "unknown" else sex
    files = raw.get("files") or {}
    if not isinstance(files, dict):
        raise CaseInputError("files must be an object")
    bad = sorted(set(files) - set(CASE_FILE_SUFFIXES))
    if bad:
        raise CaseInputError(f"files: unknown roles {bad}")
    for role, value in files.items():
        out["files"][role] = _resolve_case_file(resolve, role, value, CASE_FILE_SUFFIXES[role])
    parents = raw.get("parent_vcfs") or {}
    if not isinstance(parents, dict) or len(parents) > MAX_PARENT_VCFS:
        raise CaseInputError(f"parent_vcfs must be an object with at most {MAX_PARENT_VCFS} entries")
    for pid, value in parents.items():
        if not isinstance(pid, str) or not pid.strip() or any(c.isspace() for c in pid):
            raise CaseInputError("parent_vcfs: keys are PED individual ids without whitespace")
        out["parent_vcfs"][pid] = _resolve_case_file(resolve, f"parent_vcfs.{pid}", value, CASE_VCF_SUFFIXES)
    if out["parent_vcfs"] and "family_vcf" in out["files"]:
        raise CaseInputError("give either files.family_vcf (one joint VCF) or parent_vcfs, not both")
    return out


def _resolve_case_file(
    resolve: Callable[[str, Tuple[str, ...]], str], label: str, value: Any, suffixes: Tuple[str, ...]
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CaseInputError(f"{label} must be a path")
    try:
        return str(resolve(value, suffixes))
    except CaseInputError:
        raise
    except Exception as exc:  # noqa: BLE001 -- the resolver's own refusal type varies (the API raises VcfPathError)
        raise CaseInputError(f"{label}: {getattr(exc, 'code', type(exc).__name__)}") from exc


def shape_only_resolver(value: str, suffixes: Tuple[str, ...]) -> str:
    """A resolver that checks the file NAME (suffix, length) but touches no filesystem: for validating a request's shape."""
    if not value.lower().endswith(tuple(suffixes)) or len(value) > 4096 or "\x00" in value:
        raise CaseInputError(f"path must end with one of {list(suffixes)}")
    return value


def file_resolver(base: Path) -> Callable[[str, Tuple[str, ...]], str]:
    """The bridge CLI's resolver: relative paths are read from ``base``; the file must exist and have an accepted suffix."""

    def resolve(value: str, suffixes: Tuple[str, ...]) -> str:
        p = Path(value)
        p = p if p.is_absolute() else (base / p)
        p = p.resolve()
        if not p.is_file():
            raise CaseInputError(f"{value}: file not found")
        if not p.name.lower().endswith(tuple(suffixes)):
            raise CaseInputError(f"{value}: expected one of {list(suffixes)}")
        return str(p)

    return resolve


def load_case_inputs(path: str) -> Dict[str, Any]:
    """Read a case-inputs JSON file (bridge CLI ``--case-inputs``); relative paths are relative to that file."""
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CaseInputError(f"cannot read case inputs {p}: {exc}") from exc
    return normalize_case_inputs(raw, file_resolver(p.resolve().parent))


def verified_extension_artifacts(kim_work_dir: str) -> Tuple[Dict[str, str], List[str]]:
    """``{role: absolute path}`` of Kim's extension artefacts that were produced and still match their recorded sha256.
    Problems (missing manifest, failed artefact, checksum mismatch) are returned, never raised."""
    root = Path(kim_work_dir) / "genomic_extensions"
    manifest_path = root / "extensions_manifest.json"
    if not manifest_path.is_file():
        return {}, ["genomic_extensions_manifest_missing"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {}, [f"genomic_extensions_manifest_unreadable:{exc}"]
    if not isinstance(manifest, dict) or manifest.get("schema") != EXTENSIONS_SCHEMA:
        return {}, ["genomic_extensions_manifest_schema_unknown"]
    found: Dict[str, str] = {}
    problems: List[str] = []
    for art in manifest.get("artifacts") or []:
        if not isinstance(art, dict):
            continue
        role = str(art.get("role"))
        if art.get("status") != "produced":
            problems.append(f"{role}:{art.get('status')}:{art.get('reason')}")
            continue
        path = (root / str(art.get("path"))).resolve()
        if root.resolve() not in path.parents or not path.is_file():
            problems.append(f"{role}:artifact_missing")
            continue
        if _sha256_file(path) != art.get("sha256"):
            problems.append(f"{role}:sha256_mismatch")
            continue
        found[role] = str(path)
    return found, problems


def build_analysis_manifest(
    *,
    sample_id: str,
    run_id: str,
    assembly: str,
    reference: Mapping[str, Any],
    geper_results_json: str,
    geper_vcf: Optional[str],
    qc_metrics_json: Optional[str],
    caller_manifest: Optional[str],
    kim_work_dir: Optional[str],
    lab_config: Optional[Mapping[str, Any]],
    case_inputs: Optional[Mapping[str, Any]] = None,
) -> Tuple[Dict[str, Any], List[str]]:
    """The analysis manifest for ``engines.workflow`` (absolute paths) and the problems found while assembling it.

    Sources, in order of trust: Kim's sealed extension artefacts (checksum re-verified) win over the same role supplied with the
    case; the laboratory configuration supplies every engine setting; the case supplies what was ordered for THIS sample and the
    per-case files. A layer that is ordered but cannot be assembled stays ordered, so the workflow reports it unavailable."""
    lab = lab_config or {"ordered_layers": ["small_variant"], "layers": {}, "supplementary": {}, "sample_qc": None}
    case = case_inputs or {"ordered_layers": None, "declared_sex": None, "files": {}, "parent_vcfs": {}}
    if kim_work_dir:
        artifacts, problems = verified_extension_artifacts(kim_work_dir)
    else:
        artifacts, problems = {}, []
    for role in ("chrm_mpileup", "idxstats"):
        if role not in artifacts and role in case["files"]:
            artifacts[role] = case["files"][role]
    ordered = list(case["ordered_layers"] or lab["ordered_layers"])
    small_variant: Dict[str, Any] = {"results": geper_results_json}
    for key, value in (("vcf", geper_vcf), ("qc_metrics", qc_metrics_json), ("caller_manifest", caller_manifest)):
        if value and Path(value).is_file():
            small_variant[key] = value
    layers: Dict[str, Any] = {"small_variant": small_variant}
    mt = lab["layers"].get("mitochondrial")
    if mt is not None and "chrm_mpileup" in artifacts:
        layers["mitochondrial"] = dict(mt, input=artifacts["chrm_mpileup"], input_format="mpileup")
    for name in ordered:
        if name not in layers and name in (
            "copy_number_variant",
            "structural_variant",
            "repeat_expansion",
            "rna",
            "methylation",
        ):
            problems.append(f"{name}:no_production_input_source")  # ordered; the workflow reports it unavailable
    supplementary: Dict[str, Any] = {}
    for name, block in lab["supplementary"].items():
        entry = dict(block)
        if name in ("aneuploidy", "roh"):
            # ROH and aneuploidy are registry layers (research only): they are ordered and reported like any other layer. The
            # laboratory configuration may keep declaring them in its "supplementary" block.
            if name == "aneuploidy":
                if "idxstats" not in artifacts:
                    problems.append("aneuploidy:idxstats_not_available")
                    continue
                entry["idxstats"] = artifacts["idxstats"]
            else:
                if not geper_vcf:
                    problems.append("roh:vcf_not_available")
                    continue
                entry["vcf"] = geper_vcf
            layers[name] = entry
            continue
        if name == "family":
            ped = case["files"].get("ped")
            if not ped:
                problems.append("family:ped_not_supplied")
                continue
            if "family_vcf" in case["files"]:
                entry["vcf"] = case["files"]["family_vcf"]
            elif case["parent_vcfs"] and geper_vcf:
                entry["vcfs"] = {sample_id: geper_vcf, **case["parent_vcfs"]}
            else:
                problems.append("family:no_parental_or_joint_vcf")
                continue
            entry["ped"] = ped
        supplementary[name] = entry
    manifest: Dict[str, Any] = {
        "schema_version": ANALYSIS_MANIFEST_SCHEMA,
        "sample_id": sample_id,
        "run_id": run_id,
        "assembly": assembly,
        "reference": {k: v for k, v in reference.items() if k in ("name", "version", "fasta_sha256") and v},
        "ordered_layers": ordered,
        "layers": layers,
        "supplementary": supplementary,
    }
    if lab.get("sample_qc"):
        sample_qc = dict(lab["sample_qc"])
        if "config" in sample_qc:
            if not geper_vcf:
                problems.append("sample_qc:vcf_not_available")  # the workflow then reports the gate as failed
            else:
                sample_qc["vcf"] = geper_vcf
            if "idxstats" in artifacts:
                sample_qc["idxstats"] = artifacts["idxstats"]
            if case["declared_sex"]:
                sample_qc["declared_sex"] = case["declared_sex"]
            for role, key in (("ped", "ped"), ("expected_fingerprint", "expected_fingerprint")):
                if role in case["files"]:
                    sample_qc[key] = case["files"][role]
        manifest["sample_qc"] = sample_qc
    return manifest, problems


def workflow_command(python_bin: str, manifest_path: str, out_dir: str) -> List[str]:
    return [python_bin, "-m", "engines.workflow", "--manifest", manifest_path, "--out", out_dir]
