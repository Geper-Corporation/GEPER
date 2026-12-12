"""
geper/api/analysis_workflow_step.py
───────────────────────────────────
The web submission worker's analysis-workflow step.

After the small-variant engine has run for a submission, this step builds an analysis manifest for ``engines.workflow``
(``bridge/genomic_analysis.py``: the same builder the bridge uses, so the two paths cannot drift), runs the workflow in a child
process and leaves the layer documents in ``<output>/genomic_results/`` for ``InterpretationWorker._store_genomic_results``.

What decides what runs:
  * the laboratory configuration (``$GEPER_LAB_ANALYSIS_CONFIG``, ``geper-lab-analysis-config/1``): every engine threshold and
    reference. Absent, only the small-variant layer is ordered and nothing else can run.
  * the submission's ``analysis_inputs``: which layers were ordered for THIS sample, its declared sex and its per-case files,
    each resolved INSIDE the submitting organisation's directory (``api/vcf_paths.resolve_org_input``).

Failure never becomes a negative result. A refused file, a refused engine or a crashed child leaves the affected layer
``unavailable`` in its document, or (if the child produced nothing) leaves no document and the caller records an order exception.
The small-variant record, already committed by the worker, is never touched by this step.
"""

from __future__ import annotations

import json
import logging
import os
import gzip
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from bridge import genomic_analysis as ga

from .vcf_paths import VcfPathError, resolve_org_input

logger = logging.getLogger(__name__)

LAB_CONFIG_ENV = "GEPER_LAB_ANALYSIS_CONFIG"
TIMEOUT_ENV = "GEPER_ANALYSIS_WORKFLOW_TIMEOUT_SECONDS"
ENABLED_ENV = "GEPER_ANALYSIS_WORKFLOW_ENABLED"  # on unless set to 0 / false / no / off (an operator's switch, not a per-case option)
DEFAULT_TIMEOUT_SECONDS = 1800
GENOMIC_RESULTS_DIRNAME = ga.GENOMIC_RESULTS_DIRNAME


def validate_inputs_shape(raw: Any) -> Dict[str, Any]:
    """The request's ``analysis_inputs`` checked for shape only (keys, layer names, file-name suffixes). No filesystem access."""
    return ga.normalize_case_inputs(raw, ga.shape_only_resolver)


def resolve_inputs(raw: Any, org_id: str) -> Dict[str, Any]:
    """``analysis_inputs`` with every file resolved inside the organisation's directory; ``CaseInputError`` if any is refused."""

    def resolver(value: str, suffixes: Tuple[str, ...]) -> str:
        try:
            return str(resolve_org_input(value, org_id, suffixes))
        except VcfPathError as exc:
            raise ga.CaseInputError(exc.code) from None

    return ga.normalize_case_inputs(raw, resolver)


@dataclass
class StepResult:
    results_dir: Optional[str] = None
    problems: List[str] = field(default_factory=list)
    error: Optional[str] = (
        None  # set when the step could not produce its documents; the caller opens an order exception
    )


def _read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def run_step(
    *,
    submission: Any,
    output_dir: str,
    results_path: str,
    geper_root: str,
    python_bin: Optional[str] = None,
) -> StepResult:
    """Build the manifest for one submission and run the workflow. Never raises."""
    result = StepResult()
    if (os.environ.get(ENABLED_ENV) or "1").strip().lower() in ("0", "false", "no", "off"):
        return result
    try:
        lab_path = (os.environ.get(LAB_CONFIG_ENV) or "").strip() or None
        lab = ga.load_lab_config(lab_path) if lab_path else None
        case = None
        if getattr(submission, "analysis_inputs", None):
            case = resolve_inputs(submission.analysis_inputs, str(submission.org_id))
        caller_manifest = _caller_manifest_sidecar(submission, output_dir)
        sample_id = _sample_id(submission, results_path)
        run_id = _run_id(submission, caller_manifest)
        qc_sidecar = os.path.join(output_dir, "qc_metrics.json")
        manifest, problems = ga.build_analysis_manifest(
            sample_id=sample_id,
            run_id=run_id,
            assembly=submission.assembly,
            reference={"name": submission.assembly, "version": submission.assembly},
            geper_results_json=results_path,
            geper_vcf=submission.vcf_path,
            qc_metrics_json=qc_sidecar if os.path.isfile(qc_sidecar) else None,
            caller_manifest=caller_manifest,
            kim_work_dir=None,
            lab_config=lab,
            case_inputs=case,
        )
        result.problems = problems
        manifest_path = os.path.join(output_dir, "analysis_manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, indent=2, sort_keys=True)
            fh.write("\n")
        out_dir = os.path.join(output_dir, GENOMIC_RESULTS_DIRNAME)
        env = dict(os.environ)
        # `engines` lives beside this package, `shared` one level up: both come from where THIS code is installed, whatever
        # directory the engine was started in (a deployment may run the engine from a copy of the tree).
        own_root = str(Path(__file__).resolve().parents[1])
        repo_root = str(Path(own_root).parent)
        env["PYTHONPATH"] = os.pathsep.join(x for x in (own_root, repo_root, env.get("PYTHONPATH", "")) if x)
        timeout = int(os.environ.get(TIMEOUT_ENV) or DEFAULT_TIMEOUT_SECONDS)
        proc = subprocess.run(
            ga.workflow_command(python_bin or sys.executable, manifest_path, out_dir),
            cwd=geper_root,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
            raise RuntimeError(f"analysis workflow exited with code {proc.returncode}: {' | '.join(tail)}")
        result.results_dir = out_dir
    except (ga.LabConfigError, ga.CaseInputError, OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        result.error = f"{type(exc).__name__}: {exc}"
        logger.error("analysis workflow step failed; the small-variant record is unaffected: %s", result.error)
    return result


def _caller_manifest_sidecar(submission: Any, output_dir: str) -> Optional[str]:
    """The submitted caller manifest as a file for the workflow, when it validates against this VCF. The workflow re-validates it
    (completion attestation); a manifest that does not validate is not passed, so the layer is not attested, with no negative claim."""
    manifest = getattr(submission, "caller_manifest", None)
    if not isinstance(manifest, dict):
        return None
    from shared import caller_manifest as cm

    verdict = cm.validate_manifest(
        manifest,
        vcf_path=submission.vcf_path,
        expected_sample_id=submission.sample_ref,
        expected_assembly=submission.assembly,
    )
    if not verdict.valid:
        return None
    path = os.path.join(output_dir, "analysis_caller_manifest.json")
    cm.write_manifest(manifest, path)
    return path


def _sample_id(submission: Any, results_path: str) -> str:
    """The sample the engine analysed: the VCF's own sample column as the engine recorded it, else the submission's sample_ref."""
    samples = _read_json(results_path).get("vcf_samples")
    if isinstance(samples, list) and len(samples) == 1 and isinstance(samples[0], str) and samples[0]:
        return samples[0]
    header = _vcf_header_samples(getattr(submission, "vcf_path", None))
    if len(header) == 1:
        return header[0]
    return str(submission.sample_ref)


def _vcf_header_samples(vcf_path: Optional[str]) -> list:
    """The sample columns of the VCF's #CHROM line (plain or gzip); empty when unreadable. Only a fallback for a results file
    that did not record `vcf_samples`."""
    if not vcf_path:
        return []
    try:
        opener = gzip.open if str(vcf_path).endswith(".gz") else open
        with opener(vcf_path, "rt", encoding="utf-8") as fh:  # type: ignore[operator]
            for line in fh:
                if line.startswith("#CHROM"):
                    return [c for c in line.rstrip("\r\n").split("\t")[9:] if c]
                if not line.startswith("#"):
                    break
    except (OSError, ValueError, EOFError):
        return []
    return []


def _run_id(submission: Any, caller_manifest_path: Optional[str]) -> str:
    """The caller manifest's run id when it names one (the adapter refuses a conflicting id), else the submission's id."""
    if caller_manifest_path:
        run_id = _read_json(caller_manifest_path).get("run_id")
        if isinstance(run_id, str) and run_id:
            return run_id
    return str(submission.id)
