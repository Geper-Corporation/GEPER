"""
pipeline/genomic_extensions/stage.py
────────────────────────────────────
Stage "genomic_extensions": three read-only by-products of the aligned BAM and the filtered VCF that the GEPER genomic
engines need and that kim did not produce before (docs/engines/KIM_GENOMIC_EXTENSIONS.md):

  chrM.mpileup        ``samtools mpileup -r <chrM|MT|NC_012920.1> -a -B -Q <minBQ> -q <minMQ> -d 0 -f <ref> <bam>``
                      (geper/engines/mitochondrial; the command recommended in docs/engines/MITOCHONDRIAL_ENGINE.md).
                      Only when the BAM header declares a mitochondrial contig; otherwise ``not_produced``.
  idxstats.tsv        ``samtools idxstats <bam>`` (geper/engines/genome_wide/aneuploidy.py).
  bcftools_stats.txt  ``bcftools stats <filtered vcf>`` (sample-QC engine).

Plus ``extensions_manifest.json`` (schema ``kim-genomic-extensions/1``), sealed with a SHA-256 digest over the same canonical
JSON as ``shared/caller_manifest.py``.

Fail-safe by construction: nothing here writes to the BAM, the VCF or anything outside ``<work_dir>/genomic_extensions/``.
A tool that fails, is missing or times out is recorded as ``status: failed`` with its reason; the caller (the runner)
continues the pipeline unchanged. The one exception is cancellation: a tool killed by SIGTERM/SIGINT (what
``DELETE /api/v1/pipeline/{run_id}`` sends) raises ``GenomicExtensionsCancelled`` so a cancelled run stops here exactly as
it would in any other stage.

Every subprocess goes through ``shared.process_control.spawn_tracked`` (cancellable). Outputs are streamed to a
``.partial`` file and renamed on success, so a large ``-d 0`` chrM pileup is never held in memory and a failed run never
leaves a truncated artefact under its final name.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import signal
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from shared.caller_manifest import _canonical as _canonical_json
from shared.process_control import kill_process_tree_now, spawn_tracked

logger = logging.getLogger("geper.pipeline.genomic_extensions")

SCHEMA = "kim-genomic-extensions/1"
STAGE_NAME = "genomic_extensions"
OUTPUT_DIRNAME = "genomic_extensions"
MANIFEST_NAME = "extensions_manifest.json"

# The contig names geper/engines/mitochondrial accepts for GRCh38 chrM / rCRS, in order of preference.
MITO_CONTIG_NAMES = ("chrM", "MT", "NC_012920.1")

ROLE_CHRM_MPILEUP = "chrm_mpileup"
ROLE_IDXSTATS = "idxstats"
ROLE_BCFTOOLS_STATS = "bcftools_stats"
ROLES = (ROLE_CHRM_MPILEUP, ROLE_IDXSTATS, ROLE_BCFTOOLS_STATS)
ARTIFACT_FILES = {
    ROLE_CHRM_MPILEUP: "chrM.mpileup",
    ROLE_IDXSTATS: "idxstats.tsv",
    ROLE_BCFTOOLS_STATS: "bcftools_stats.txt",
}
_ROLE_SWITCH = {
    ROLE_CHRM_MPILEUP: "mpileup",
    ROLE_IDXSTATS: "idxstats",
    ROLE_BCFTOOLS_STATS: "bcftools_stats",
}
_ROLE_TOOL = {
    ROLE_CHRM_MPILEUP: "samtools",
    ROLE_IDXSTATS: "samtools",
    ROLE_BCFTOOLS_STATS: "bcftools",
}

PRODUCED = "produced"
NOT_PRODUCED = "not_produced"
FAILED = "failed"

# A section that is ABSENT from the configuration means "disabled" (callers that build their own cfg dict, and every test
# that does, are unaffected); config/default.yaml enables it explicitly.
_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "mpileup": True,
    "idxstats": True,
    "bcftools_stats": True,
    "mpileup_min_base_quality": 20,
    "mpileup_min_mapping_quality": 20,
    "timeout_seconds": 3600,
}

# Exit statuses that mean "someone cancelled this run" (DELETE sends SIGTERM to the process group), not "the tool failed".
_CANCEL_RETURNCODES = frozenset({-int(signal.SIGTERM), -int(signal.SIGINT)})


class GenomicExtensionsCancelled(RuntimeError):
    """A tool of this stage was terminated by SIGTERM/SIGINT: the run is being cancelled, so this must propagate."""


def settings_from_config(cfg: dict | None) -> dict[str, Any]:
    """The effective ``genomic_extensions`` settings: the section from *cfg* over the defaults (absent section: disabled)."""
    section = (cfg or {}).get("genomic_extensions")
    merged = dict(_DEFAULTS)
    if isinstance(section, dict):
        merged.update({k: section[k] for k in _DEFAULTS if k in section})
    return merged


def manifest_digest(manifest: dict[str, Any]) -> str:
    """SHA-256 of the canonical JSON of the manifest body (everything except ``integrity``), exactly as
    ``shared.caller_manifest.seal`` computes ``integrity.digest_sha256``."""
    body = {k: v for k, v in manifest.items() if k != "integrity"}
    return hashlib.sha256(_canonical_json(body)).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _file_block(path: str | Path, sha256: str | None = None) -> dict[str, Any]:
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError:
        size = None
    if sha256 is None and size is not None:
        sha256 = _sha256_file(p)
    return {"name": p.name, "sha256": sha256, "size": size}


def parse_sq_lines(header_text: str) -> list[tuple[str, int | None]]:
    """(SN, LN) of every ``@SQ`` line of a SAM header, in header order."""
    contigs: list[tuple[str, int | None]] = []
    for line in header_text.splitlines():
        if not line.startswith("@SQ"):
            continue
        fields = dict(f.split(":", 1) for f in line.split("\t")[1:] if ":" in f)
        if "SN" not in fields:
            continue
        try:
            length: int | None = int(fields["LN"])
        except (KeyError, ValueError):
            length = None
        contigs.append((fields["SN"], length))
    return contigs


def find_mito_contig(contigs: list[tuple[str, int | None]]) -> tuple[str, int | None] | None:
    """The mitochondrial contig declared in the header, by preference chrM, then MT, then NC_012920.1; None if absent."""
    by_name = dict(contigs)
    for name in MITO_CONTIG_NAMES:
        if name in by_name:
            return name, by_name[name]
    return None


def _parse_version(name: str, stdout: str) -> str:
    """``1.16.1+htslib-1.16`` from ``<tool> --version`` (the format of variant_calling.tool_versions), or ``NOT READ: ...``."""
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    if not lines or not lines[0].startswith(f"{name} "):
        return f"NOT READ: `{name} --version` printed {lines[0] if lines else 'nothing'!r}"
    version = lines[0][len(name) + 1 :].strip()
    htslib = next(
        (ln[len("Using htslib ") :].strip() for ln in lines if ln.startswith("Using htslib ")), None
    )
    return f"{version}+htslib-{htslib}" if htslib else version


def which(tool: str) -> str | None:
    """Tool resolution (module-level so tests can substitute it without touching the global ``shutil``)."""
    return shutil.which(tool)


class _ToolFailure(Exception):
    def __init__(self, reason: str, exit_code: int | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.exit_code = exit_code


class GenomicExtensionsStage:
    """Produce the genomic-extension artefacts and their manifest. See the module docstring."""

    def __init__(self, cfg: dict | None = None) -> None:
        self.settings = settings_from_config(cfg)
        self._timeout = float(self.settings["timeout_seconds"])
        self._samtools = which("samtools")
        self._bcftools = which("bcftools")
        self._versions: dict[str, str] | None = None

    # ── subprocess plumbing (every call goes through spawn_tracked) ──────────

    def _exec(self, argv: list[str], stdout_path: Path | None = None) -> tuple[int, bytes, str]:
        """Run *argv*. stdout goes to *stdout_path* (streamed, never buffered) when given, else is returned.

        Raises ``_ToolFailure`` for a spawn error or a timeout, ``GenomicExtensionsCancelled`` for SIGTERM/SIGINT.
        """
        out_fh = open(stdout_path, "wb") if stdout_path is not None else None
        try:
            try:
                proc = spawn_tracked(
                    argv,
                    stdout=out_fh if out_fh is not None else subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL,
                )
            except OSError as exc:
                raise _ToolFailure(f"could not start {argv[0]!r}: {exc}") from exc
            try:
                stdout, stderr = proc.communicate(timeout=self._timeout)
            except subprocess.TimeoutExpired as exc:
                kill_process_tree_now(proc)
                try:
                    proc.communicate(timeout=1)
                except Exception:
                    pass
                raise _ToolFailure(f"timed out after {self._timeout:.0f}s and was killed") from exc
        finally:
            if out_fh is not None:
                out_fh.close()
        rc = proc.returncode
        err = (stderr or b"").decode("utf-8", errors="replace")
        if rc in _CANCEL_RETURNCODES:
            raise GenomicExtensionsCancelled(
                f"{' '.join(argv[:2])!r} was terminated by signal {-rc} (run cancelled)"
            )
        return rc, stdout or b"", err

    def tool_versions(self) -> dict[str, str]:
        """``samtools`` and ``bcftools`` versions as reported by ``--version`` (read once per stage instance)."""
        if self._versions is None:
            versions: dict[str, str] = {}
            for name, binary in (("samtools", self._samtools), ("bcftools", self._bcftools)):
                if not binary:
                    versions[name] = f"NOT READ: {name} not found on PATH"
                    continue
                try:
                    rc, out, _ = self._exec([binary, "--version"])
                except _ToolFailure as exc:
                    versions[name] = f"NOT READ: {exc.reason}"
                    continue
                text = out.decode("utf-8", errors="replace")
                versions[name] = (
                    _parse_version(name, text)
                    if rc == 0
                    else f"NOT READ: `{name} --version` exited {rc}"
                )
            self._versions = versions
        return self._versions

    # ── artefacts ────────────────────────────────────────────────────────────

    def _entry(self, role: str) -> dict[str, Any]:
        tool = _ROLE_TOOL[role]
        return {
            "role": role,
            "path": ARTIFACT_FILES[role],
            "status": NOT_PRODUCED,
            "reason": None,
            "sha256": None,
            "size_bytes": None,
            "command": None,
            "tool": {"name": tool, "version": self.tool_versions()[tool]},
            "started_at": None,
            "finished_at": None,
            "exit_code": None,
        }

    def _produce(self, entry: dict[str, Any], argv: list[str], out_dir: Path) -> None:
        """Run *argv* with stdout streamed to the artefact; fill *entry* with the outcome (never raises but on cancel)."""
        final = out_dir / entry["path"]
        partial = final.with_name(final.name + ".partial")
        entry["command"] = list(argv)
        entry["started_at"] = _now()
        try:
            rc, _, err = self._exec(argv, stdout_path=partial)
        except _ToolFailure as exc:
            entry.update(
                status=FAILED, reason=exc.reason, exit_code=exc.exit_code, finished_at=_now()
            )
            partial.unlink(missing_ok=True)
            return
        except GenomicExtensionsCancelled:
            partial.unlink(missing_ok=True)
            raise
        entry["finished_at"] = _now()
        entry["exit_code"] = rc
        if rc != 0:
            partial.unlink(missing_ok=True)
            entry.update(status=FAILED, reason=f"exited {rc}: {err.strip()[:1000]}")
            return
        os.replace(partial, final)
        entry.update(status=PRODUCED, sha256=_sha256_file(final), size_bytes=final.stat().st_size)

    def _bam_header(self, bam_path: str) -> str:
        if not self._samtools:
            raise _ToolFailure("samtools not found on PATH")
        rc, out, err = self._exec([self._samtools, "view", "-H", bam_path])
        if rc != 0:
            raise _ToolFailure(
                f"`samtools view -H` exited {rc}: {err.strip()[:1000]}", exit_code=rc
            )
        return out.decode("utf-8", errors="replace")

    def run(
        self,
        *,
        bam_path: str,
        vcf_path: str,
        reference_fasta: str,
        output_dir: str,
        sample_id: str,
        run_id: str,
        detected_build: Any = None,
        bam_sha256: str | None = None,
        vcf_sha256: str | None = None,
        reference_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Produce the artefacts and write the sealed manifest. Returns a summary for the checkpoint.

        ``*_sha256``: digests the runner already computed (the checkpoint's artifact digests and input manifest); a
        missing one is computed here. Only reads *bam_path*, *vcf_path* and *reference_fasta*.
        """
        out_dir = Path(output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        s = self.settings
        entries = {role: self._entry(role) for role in ROLES}
        mito: dict[str, Any] | None = None

        # chrM pileup
        e = entries[ROLE_CHRM_MPILEUP]
        if not s["mpileup"]:
            e["reason"] = "disabled by configuration (genomic_extensions.mpileup=false)"
        else:
            try:
                contig = find_mito_contig(parse_sq_lines(self._bam_header(bam_path)))
            except _ToolFailure as exc:
                e.update(
                    status=FAILED,
                    reason=f"BAM header not read: {exc.reason}",
                    exit_code=exc.exit_code,
                )
                contig = None
            else:
                if contig is None:
                    e["reason"] = (
                        "no mitochondrial contig in the BAM header (looked for "
                        + ", ".join(MITO_CONTIG_NAMES)
                        + ")"
                    )
            if contig is not None:
                mito = {"name": contig[0], "length": contig[1]}
                argv = [
                    self._samtools or "samtools",
                    "mpileup",
                    "-r",
                    contig[0],
                    "-a",
                    "-B",
                    "-Q",
                    str(int(s["mpileup_min_base_quality"])),
                    "-q",
                    str(int(s["mpileup_min_mapping_quality"])),
                    "-d",
                    "0",
                    "-f",
                    reference_fasta,
                    bam_path,
                ]
                self._produce(e, argv, out_dir)

        # idxstats
        e = entries[ROLE_IDXSTATS]
        if not s["idxstats"]:
            e["reason"] = "disabled by configuration (genomic_extensions.idxstats=false)"
        elif not self._samtools:
            e.update(status=FAILED, reason="samtools not found on PATH")
        else:
            self._produce(e, [self._samtools, "idxstats", bam_path], out_dir)

        # bcftools stats
        e = entries[ROLE_BCFTOOLS_STATS]
        if not s["bcftools_stats"]:
            e["reason"] = "disabled by configuration (genomic_extensions.bcftools_stats=false)"
        elif not self._bcftools:
            e.update(status=FAILED, reason="bcftools not found on PATH")
        else:
            self._produce(e, [self._bcftools, "stats", vcf_path], out_dir)

        # a stale artefact from an earlier attempt must not sit next to a manifest that says it was not produced
        for role, entry in entries.items():
            if entry["status"] != PRODUCED:
                (out_dir / ARTIFACT_FILES[role]).unlink(missing_ok=True)

        body: dict[str, Any] = {
            "schema": SCHEMA,
            "stage": STAGE_NAME,
            "run_id": run_id,
            "sample_id": sample_id,
            "created_at": _now(),
            "bam": _file_block(bam_path, bam_sha256),
            "vcf": _file_block(vcf_path, vcf_sha256),
            "reference": {
                "fasta_name": Path(reference_fasta).name,
                "fasta_sha256": reference_sha256
                if reference_sha256 is not None
                else _file_block(reference_fasta)["sha256"],
            },
            "detected_build": detected_build,
            "mitochondrial_contig": mito,
            "settings": {k: s[k] for k in sorted(s) if k != "enabled"},
            "artifacts": [entries[role] for role in ROLES],
        }
        manifest = {**body, "integrity": {"digest_sha256": manifest_digest(body)}}
        manifest_path = out_dir / MANIFEST_NAME
        tmp = manifest_path.with_name(MANIFEST_NAME + ".partial")
        tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, manifest_path)

        failed = [r for r in ROLES if entries[r]["status"] == FAILED]
        for role in failed:
            logger.warning(
                "[%s] genomic_extensions: %s failed: %s", sample_id, role, entries[role]["reason"]
            )
        return {
            "status": "completed_with_failures" if failed else "completed",
            "manifest_path": str(manifest_path),
            "manifest_sha256": _sha256_file(manifest_path),
            "manifest_digest": manifest["integrity"]["digest_sha256"],
            "artifacts": {r: entries[r]["status"] for r in ROLES},
        }

    # ── resume ───────────────────────────────────────────────────────────────

    def reuse_problem(
        self,
        recorded: dict[str, Any] | None,
        *,
        run_id: str,
        bam_sha256: str | None,
        vcf_sha256: str | None,
        reference_sha256: str | None,
    ) -> str | None:
        """None when a checkpointed result can be reused unchanged; otherwise why it must be recomputed.

        Reused only if: the manifest file is byte-identical to the one checkpointed, its seal verifies, it was made from
        this run's BAM, VCF and reference, with these settings and these tool versions, and every produced artefact still
        has its recorded size and SHA-256.
        """
        if not recorded or not recorded.get("manifest_path"):
            return "no recorded manifest"
        path = Path(recorded["manifest_path"])
        if not path.is_file():
            return f"manifest missing: {path}"
        if _sha256_file(path) != recorded.get("manifest_sha256"):
            return "manifest file changed since it was checkpointed"
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return f"manifest unreadable: {exc}"
        if (manifest.get("integrity") or {}).get("digest_sha256") != manifest_digest(manifest):
            return "manifest digest does not verify"
        if manifest.get("schema") != SCHEMA:
            return f"manifest schema {manifest.get('schema')!r} is not {SCHEMA!r}"
        expected = {
            "run_id": (manifest.get("run_id"), run_id),
            "bam.sha256": ((manifest.get("bam") or {}).get("sha256"), bam_sha256),
            "vcf.sha256": ((manifest.get("vcf") or {}).get("sha256"), vcf_sha256),
            "reference.fasta_sha256": (
                (manifest.get("reference") or {}).get("fasta_sha256"),
                reference_sha256,
            ),
            "settings": (
                manifest.get("settings"),
                {k: self.settings[k] for k in sorted(self.settings) if k != "enabled"},
            ),
        }
        changed = sorted(k for k, (old, new) in expected.items() if old != new)
        if changed:
            return "inputs or settings changed: " + ", ".join(changed)
        versions = self.tool_versions()
        for art in manifest.get("artifacts") or []:
            tool = art.get("tool") or {}
            if tool.get("version") != versions.get(tool.get("name")):
                return f"{tool.get('name')} version changed"
            if art.get("status") == FAILED:
                return f"{art.get('role')} had failed"
            if art.get("status") == PRODUCED:
                f = path.parent / art.get("path", "")
                if not f.is_file():
                    return f"{art.get('role')} output missing"
                if f.stat().st_size != art.get("size_bytes") or _sha256_file(f) != art.get(
                    "sha256"
                ):
                    return f"{art.get('role')} output changed"
        return None
