"""
pipeline/variant_calling/stage.py
────────────────────────────────────
VariantCallingStage — BAM + reference genome → variants.vcf (raw
FreeBayes calls) + filtered_variants.vcf (PASS-only).

Same naming convention as `pipeline/alignment/stage.py:AlignmentStage`
and the other sibling `<Name>Stage` classes in this package.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

from shared import caller_manifest as _manifest
from geper.pipeline.fastq.pipeline import FastqPipelineError, _run

from shared.process_control import spawn_tracked, kill_process_tree_now

from . import freebayes_runner
from .vcf_conform import conform_gq_to_integer
from .filtering import FilterThresholds, apply_pass_filter
from .tool_versions import stamp_tool_versions
from .vcf_validation import read_fai_lengths, validate_caller_vcf

logger = logging.getLogger("geper.pipeline.variant_calling.stage")


@dataclass
class VariantCallingResult:
    sample_id: str = ""
    caller: str = "freebayes"
    bam_path: str = ""
    reference_fasta: str = ""
    raw_vcf_path: str = ""
    filtered_vcf_path: str = ""
    total_variants: int = 0
    pass_variants: int = 0
    snvs_pass: int = 0
    indels_pass: int = 0
    filter_thresholds: Dict = field(default_factory=dict)
    elapsed_seconds: float = 0.0
    caller_manifest_path: str = ""
    run_id: str = ""

    def to_dict(self) -> Dict:
        return {
            "sample_id": self.sample_id,
            "caller": self.caller,
            "bam_path": self.bam_path,
            "reference_fasta": self.reference_fasta,
            "raw_vcf_path": self.raw_vcf_path,
            "filtered_vcf_path": self.filtered_vcf_path,
            "total_variants": self.total_variants,
            "pass_variants": self.pass_variants,
            "snvs_pass": self.snvs_pass,
            "indels_pass": self.indels_pass,
            "filter_thresholds": self.filter_thresholds,
            "elapsed_seconds": self.elapsed_seconds,
            "caller_manifest_path": self.caller_manifest_path,
            "run_id": self.run_id,
        }


class VariantCallingStage:
    """
    Args (config, under cfg["variant_calling"]):
        threads               int    (default 1)
        min_base_quality      int    (default 20)
        min_mapping_quality   int    (default 20)
        min_alternate_fraction float (default 0.2)
        min_alternate_count   int    (default 2)
        filter_min_qual       float  (default 20.0)
        filter_min_depth      int    (default 10)
    """

    def __init__(self, cfg: Optional[Dict] = None):
        self._cfg = (cfg or {}).get("variant_calling", {}) or {}

    def _write_caller_manifest(
        self,
        *,
        run_id: str,
        sample_id: str,
        bam_path: str,
        reference_fasta: str,
        vcf_path: str,
        output_dir: Path,
        started_at: str,
        finished_at: str,
        thresholds: FilterThresholds,
        threads: int,
    ) -> str:
        """Write the versioned caller manifest (shared/caller_manifest.py) next to the final VCF, AFTER every step that
        changes that file (normalisation, filtering, tool-version stamp), so its checksum is of the file that is handed on. The
        manifest is validated against the files before the stage returns; a manifest that does not validate is a stage failure,
        never a file left on disk for a later step to trust."""
        samtools = shutil.which("samtools")
        header = ""
        if samtools:
            header = _run(
                [samtools, "view", "-H", bam_path], stage="variant_calling.manifest"
            ).stdout
        argv = (
            ["freebayes"]
            + freebayes_runner.freebayes_args(
                reference_fasta,
                min_base_quality=int(self._cfg.get("min_base_quality", 20)),
                min_mapping_quality=int(self._cfg.get("min_mapping_quality", 20)),
                min_alternate_fraction=float(self._cfg.get("min_alternate_fraction", 0.2)),
                min_alternate_count=int(self._cfg.get("min_alternate_count", 2)),
            )
            + ["-b", bam_path]
        )
        manifest = _manifest.build_manifest(
            run_id=run_id,
            sample_id=sample_id,
            caller_name="freebayes",
            caller_version=freebayes_runner.installed_version(),
            caller_binary_path=shutil.which("freebayes"),
            reference_fasta=reference_fasta,
            alignment_path=bam_path,
            alignment_header_sha256=hashlib.sha256(header.encode("utf-8")).hexdigest(),
            command=argv
            + [
                f"# filter_min_qual={thresholds.min_qual}",
                f"# filter_min_depth={thresholds.min_depth}",
                f"# threads={threads}",
            ],
            started_at=started_at,
            finished_at=finished_at,
            exit_code=0,
            vcf_path=vcf_path,
        )
        verdict = _manifest.validate_manifest(
            manifest,
            vcf_path=vcf_path,
            expected_sample_id=sample_id,
            expected_run_id=run_id,
            reference_fasta=reference_fasta,
        )
        if not verdict.valid:
            raise FastqPipelineError(
                f"the caller manifest this stage just wrote does not validate: {', '.join(verdict.reasons)}",
                stage="variant_calling.manifest",
            )
        return _manifest.write_manifest(manifest, str(output_dir / _manifest.MANIFEST_FILENAME))

    def run(
        self,
        bam_path: str,
        reference_fasta: str,
        output_dir: str,
        sample_id: str = "SAMPLE",
        threads: Optional[int] = None,
        thresholds: Optional[FilterThresholds] = None,
        run_id: Optional[str] = None,
    ) -> VariantCallingResult:
        t0 = time.time()
        started_at = _manifest._utc_now()
        run_id = run_id or uuid.uuid4().hex

        if not freebayes_runner.is_available():
            raise FastqPipelineError(
                "FreeBayes is not installed. Install it (e.g. "
                "'conda install -c bioconda freebayes' or build from "
                "https://github.com/freebayes/freebayes) before running "
                "the variant_calling stage — no other caller is "
                "substituted automatically.",
                stage="variant_calling",
                tool="freebayes",
            )

        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        raw_vcf_path = str(out / "variants.vcf")
        filtered_vcf_path = str(out / "filtered_variants.vcf")

        threads = threads if threads is not None else int(self._cfg.get("threads", 1))
        thresholds = thresholds or FilterThresholds(
            min_qual=float(self._cfg.get("filter_min_qual", 20.0)),
            min_depth=int(self._cfg.get("filter_min_depth", 10)),
        )

        logger.info(
            "[%s] VariantCallingStage: caller=freebayes threads=%d bam=%s",
            sample_id,
            threads,
            bam_path,
        )

        freebayes_runner.run_freebayes(
            bam_path,
            reference_fasta,
            raw_vcf_path,
            sample_id=sample_id,
            threads=threads,
            min_base_quality=int(self._cfg.get("min_base_quality", 20)),
            min_mapping_quality=int(self._cfg.get("min_mapping_quality", 20)),
            min_alternate_fraction=float(self._cfg.get("min_alternate_fraction", 0.2)),
            min_alternate_count=int(self._cfg.get("min_alternate_count", 2)),
        )

        # The caller must have written a structurally valid, single-sample VCF for THIS sample against THIS reference. A zero-record
        # VCF is valid; a missing/truncated/foreign-sample file raises here and the stage never reports completion.
        contigs = read_fai_lengths(reference_fasta)
        validate_caller_vcf(raw_vcf_path, sample_id, contigs, stage="variant_calling.freebayes")
        # QA-F14: FreeBayes declares GQ as Float; the VCF spec reserves it as Integer. Fixed once here, so every file derived from
        # the raw calls (normalised, filtered, stamped) is valid for strict consumers.
        if conform_gq_to_integer(raw_vcf_path):
            logger.info(
                "[%s] FORMAT/GQ retyped Float -> Integer (values rounded) in %s",
                sample_id,
                raw_vcf_path,
            )

        # FIX 2: bcftools norm — left-align and right-trim indels before annotation.
        # This ensures canonical indel representation so ClinVar, gnomAD, and PGx
        # matching work correctly on indels. Requires bcftools ≥ 1.10.
        normalised_vcf_path = str(out / "variants.norm.vcf")
        _norm_performed = False
        try:
            _bcftools_check = spawn_tracked(
                ["bcftools", "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            try:
                _bcftools_check.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                kill_process_tree_now(_bcftools_check)
                # Version check timed out; skip normalization
                logger.warning(
                    "[%s] bcftools version check timed out — skipping normalisation",
                    sample_id,
                )
            else:
                if _bcftools_check.returncode == 0:
                    _norm_cmd = [
                        "bcftools",
                        "norm",
                        "--fasta-ref",
                        reference_fasta,  # left-align against reference
                        "--multiallelics",
                        "-",  # split multi-allelic records
                        "--output-type",
                        "v",  # uncompressed VCF output
                        "--output",
                        normalised_vcf_path,
                        raw_vcf_path,
                    ]
                    _norm_result = spawn_tracked(
                        _norm_cmd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    try:
                        _stdout, _stderr = _norm_result.communicate(timeout=300)
                    except subprocess.TimeoutExpired:
                        kill_process_tree_now(_norm_result)
                        logger.warning(
                            "[%s] bcftools norm timed out after 300s",
                            sample_id,
                        )
                    else:
                        if _norm_result.returncode == 0:
                            logger.info(
                                "[%s] bcftools norm complete: left-aligned and trimmed indels -> %s",
                                sample_id,
                                normalised_vcf_path,
                            )
                            _norm_performed = True
                        else:
                            logger.warning(
                                "[%s] bcftools norm failed (rc=%d): %s — using raw VCF",
                                sample_id,
                                _norm_result.returncode,
                                _stderr[:200] if _stderr else "(no stderr)",
                            )
        except (FileNotFoundError, Exception) as _norm_exc:
            logger.warning(
                "[%s] bcftools norm unavailable (%s) — skipping normalisation",
                sample_id,
                _norm_exc,
            )

        # Use normalised VCF if available, else fall back to raw FreeBayes output
        vcf_for_filtering = normalised_vcf_path if _norm_performed else raw_vcf_path

        filter_summary = apply_pass_filter(vcf_for_filtering, filtered_vcf_path, thresholds)
        validate_caller_vcf(filtered_vcf_path, sample_id, contigs, stage="variant_calling.filter")

        # Versions of the tools that produced this VCF, into its own header
        # (the human's ruling, 2026-09-11) -- see tool_versions.py. A failure
        # to stamp leaves the file untouched and unstamped, which GEPER then
        # reports as "not declared"; it does not fail the run.
        try:
            stamp_tool_versions(filtered_vcf_path, bam_path)
        except Exception as _stamp_exc:  # noqa: BLE001
            logger.warning("[%s] tool-version stamp not written (%s)", sample_id, _stamp_exc)

        finished_at = _manifest._utc_now()
        manifest_path = self._write_caller_manifest(
            run_id=run_id,
            sample_id=sample_id,
            bam_path=bam_path,
            reference_fasta=reference_fasta,
            vcf_path=filtered_vcf_path,
            output_dir=out,
            started_at=started_at,
            finished_at=finished_at,
            thresholds=thresholds,
            threads=threads,
        )

        result = VariantCallingResult(
            sample_id=sample_id,
            caller="freebayes",
            bam_path=bam_path,
            reference_fasta=reference_fasta,
            raw_vcf_path=raw_vcf_path,
            filtered_vcf_path=filtered_vcf_path,
            total_variants=filter_summary.total_input,
            pass_variants=filter_summary.total_pass,
            snvs_pass=filter_summary.snvs_pass,
            indels_pass=filter_summary.indels_pass,
            filter_thresholds=filter_summary.thresholds_used,
            elapsed_seconds=round(time.time() - t0, 3),
            caller_manifest_path=manifest_path,
            run_id=run_id,
        )

        logger.info(
            "[%s] Variant calling complete: %d/%d PASS (%d SNVs, %d indels) in %.2fs",
            sample_id,
            result.pass_variants,
            result.total_variants,
            result.snvs_pass,
            result.indels_pass,
            result.elapsed_seconds,
        )
        return result
