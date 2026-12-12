"""
Stage 3c "genomic_extensions" (pipeline/genomic_extensions, docs/engines/KIM_GENOMIC_EXTENSIONS.md).

Every external tool is replaced by a fake ``spawn_tracked`` that answers by argv, so these tests need no samtools/bcftools,
assert the exact argv each tool receives, and can make any one tool fail. The runner-level tests mock the upstream stages
the same way tests/test_vcf_only_mode.py does.
"""

from __future__ import annotations

import hashlib
import json
import signal
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.config_validator import ConfigValidationError, validate_config  # noqa: E402
from pipeline.genomic_extensions import stage as ge  # noqa: E402
from pipeline.orchestration import runner as runner_module  # noqa: E402
from pipeline.orchestration.runner import NO_KILL_TRACKING, PipelineRunner  # noqa: E402
from shared import caller_manifest  # noqa: E402

SAMTOOLS = "/opt/bin/samtools"
BCFTOOLS = "/opt/bin/bcftools"

HEADER_CHRM = (
    "@HD\tVN:1.6\tSO:coordinate\n"
    "@SQ\tSN:chr1\tLN:248956422\n"
    "@SQ\tSN:chrM\tLN:16569\n"
    "@PG\tID:bwa\tPN:bwa\tVN:0.7.17\n"
)
HEADER_MT = "@HD\tVN:1.6\n@SQ\tSN:1\tLN:248956422\n@SQ\tSN:MT\tLN:16569\n"
HEADER_NO_MITO = "@HD\tVN:1.6\n@SQ\tSN:chr1\tLN:248956422\n@SQ\tSN:chr2\tLN:242193529\n"

PILEUP = b"chrM\t1\tG\t2\t.,\tII\nchrM\t2\tA\t2\t.,\tII\n"
IDXSTATS = b"chr1\t248956422\t1000\t0\nchrM\t16569\t50\t0\n*\t0\t0\t3\n"
BCFSTATS = b"# This file was produced by bcftools stats\nSN\t0\tnumber of samples:\t1\n"


class FakeTools:
    """A stand-in for spawn_tracked: answers by argv, records every call, and can fail any subcommand."""

    def __init__(self, header: str = HEADER_CHRM):
        self.header = header
        self.calls: list[list[str]] = []
        self.fail: dict[str, tuple[int, bytes]] = {}  # subcommand -> (returncode, stderr)

    def subcommands(self) -> list[str]:
        return [c[1] for c in self.calls if c[1] != "--version"]

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        tool = Path(argv[0]).name
        sub = argv[1]
        if sub == "--version":
            out = f"{tool} 1.16{'.1' if tool == 'samtools' else ''}\nUsing htslib 1.16\n".encode()
        elif sub == "view":
            out = self.header.encode()
        elif sub == "mpileup":
            out = PILEUP
        elif sub == "idxstats":
            out = IDXSTATS
        elif sub == "stats":
            out = BCFSTATS
        else:
            raise AssertionError(f"unexpected argv {argv}")
        rc, err = self.fail.get(sub, (0, b""))
        if rc != 0:
            out = b"partial-garbage"
        proc = MagicMock()
        proc.returncode = rc
        stdout_target = kwargs.get("stdout")
        if hasattr(stdout_target, "write"):  # streamed to a file
            stdout_target.write(out)
            proc.communicate.return_value = (None, err)
        else:
            proc.communicate.return_value = (out, err)
        return proc


@pytest.fixture
def tools(monkeypatch):
    fake = FakeTools()
    monkeypatch.setattr(ge, "spawn_tracked", fake)
    monkeypatch.setattr(ge, "which", {"samtools": SAMTOOLS, "bcftools": BCFTOOLS}.get)
    return fake


def _inputs(tmp_path: Path):
    bam = tmp_path / "aligned.markdup.bam"
    bam.write_bytes(b"BAM\x01" + b"\x00" * 100)
    vcf = tmp_path / "filtered_variants.vcf"
    vcf.write_text("##fileformat=VCFv4.2\n#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\n")
    ref = tmp_path / "GRCh38.fa"
    ref.write_text(">chrM\nGATC\n")
    return bam, vcf, ref


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _run_stage(tmp_path: Path, cfg=None, **kw):
    bam, vcf, ref = _inputs(tmp_path)
    cfg = cfg if cfg is not None else {"genomic_extensions": {"enabled": True}}
    out = tmp_path / "work" / "genomic_extensions"
    summary = ge.GenomicExtensionsStage(cfg).run(
        bam_path=str(bam),
        vcf_path=str(vcf),
        reference_fasta=str(ref),
        output_dir=str(out),
        sample_id="S01",
        run_id="r" * 32,
        detected_build={"build": "GRCh38", "confidence": "high", "source": "contig"},
        **kw,
    )
    manifest = json.loads((out / ge.MANIFEST_NAME).read_text())
    return summary, manifest, out, (bam, vcf, ref)


def _art(manifest, role):
    return next(a for a in manifest["artifacts"] if a["role"] == role)


# ─── stage unit tests ─────────────────────────────────────────────────────────


def test_all_artifacts_produced_with_a_sealed_manifest(tools, tmp_path):
    summary, m, out, (bam, vcf, ref) = _run_stage(tmp_path)
    assert summary["status"] == "completed"
    assert summary["artifacts"] == {
        "chrm_mpileup": "produced",
        "idxstats": "produced",
        "bcftools_stats": "produced",
    }
    assert (out / "chrM.mpileup").read_bytes() == PILEUP
    assert (out / "idxstats.tsv").read_bytes() == IDXSTATS
    assert (out / "bcftools_stats.txt").read_bytes() == BCFSTATS
    assert not list(out.glob("*.partial"))

    assert m["schema"] == "kim-genomic-extensions/1"
    assert m["run_id"] == "r" * 32 and m["sample_id"] == "S01"
    assert m["bam"] == {"name": bam.name, "sha256": _sha(bam), "size": bam.stat().st_size}
    assert m["vcf"] == {"name": vcf.name, "sha256": _sha(vcf), "size": vcf.stat().st_size}
    assert m["reference"] == {"fasta_name": "GRCh38.fa", "fasta_sha256": _sha(ref)}
    assert m["detected_build"]["build"] == "GRCh38"
    assert m["mitochondrial_contig"] == {"name": "chrM", "length": 16569}
    for role, fname in ge.ARTIFACT_FILES.items():
        a = _art(m, role)
        assert a["path"] == fname  # relative to the manifest
        assert a["status"] == "produced" and a["reason"] is None and a["exit_code"] == 0
        assert a["sha256"] == _sha(out / fname)
        assert a["size_bytes"] == (out / fname).stat().st_size
        assert a["started_at"] and a["finished_at"]
    assert _art(m, "chrm_mpileup")["tool"] == {"name": "samtools", "version": "1.16.1+htslib-1.16"}
    assert _art(m, "bcftools_stats")["tool"] == {"name": "bcftools", "version": "1.16+htslib-1.16"}

    assert m["integrity"]["digest_sha256"] == ge.manifest_digest(m)
    assert summary["manifest_digest"] == m["integrity"]["digest_sha256"]
    assert summary["manifest_sha256"] == _sha(out / ge.MANIFEST_NAME)


def test_exact_argv(tools, tmp_path):
    _, m, _, (bam, vcf, ref) = _run_stage(tmp_path)
    expected_mpileup = [
        SAMTOOLS, "mpileup", "-r", "chrM", "-a", "-B", "-Q", "20", "-q", "20", "-d", "0",
        "-f", str(ref), str(bam),
    ]  # fmt: skip
    assert _art(m, "chrm_mpileup")["command"] == expected_mpileup
    assert _art(m, "idxstats")["command"] == [SAMTOOLS, "idxstats", str(bam)]
    assert _art(m, "bcftools_stats")["command"] == [BCFTOOLS, "stats", str(vcf)]
    # the commands recorded are the commands run, and nothing else was run
    assert [SAMTOOLS, "view", "-H", str(bam)] in tools.calls
    assert expected_mpileup in tools.calls
    assert tools.subcommands() == ["view", "mpileup", "idxstats", "stats"]


def test_mpileup_quality_thresholds_come_from_config(tools, tmp_path):
    cfg = {
        "genomic_extensions": {
            "enabled": True,
            "mpileup_min_base_quality": 13,
            "mpileup_min_mapping_quality": 0,
        }
    }
    _, m, _, _ = _run_stage(tmp_path, cfg=cfg)
    cmd = _art(m, "chrm_mpileup")["command"]
    assert cmd[cmd.index("-Q") + 1] == "13" and cmd[cmd.index("-q") + 1] == "0"
    assert m["settings"]["mpileup_min_base_quality"] == 13


def test_mt_contig_naming_is_read_from_the_bam_header(tools, tmp_path):
    tools.header = HEADER_MT
    _, m, _, _ = _run_stage(tmp_path)
    cmd = _art(m, "chrm_mpileup")["command"]
    assert cmd[cmd.index("-r") + 1] == "MT"
    assert m["mitochondrial_contig"] == {"name": "MT", "length": 16569}
    assert _art(m, "chrm_mpileup")["path"] == "chrM.mpileup"


def test_no_mitochondrial_contig_means_not_produced(tools, tmp_path):
    tools.header = HEADER_NO_MITO
    summary, m, out, _ = _run_stage(tmp_path)
    a = _art(m, "chrm_mpileup")
    assert a["status"] == "not_produced"
    assert a["reason"].startswith("no mitochondrial contig")
    assert a["command"] is None and a["sha256"] is None
    assert not (out / "chrM.mpileup").exists()
    assert "mpileup" not in tools.subcommands()
    assert m["mitochondrial_contig"] is None
    assert summary["status"] == "completed"  # not producing is not a failure
    assert _art(m, "idxstats")["status"] == "produced"


def test_contig_preference_and_header_parsing():
    contigs = ge.parse_sq_lines("@SQ\tSN:NC_012920.1\tLN:16569\n@SQ\tSN:MT\tLN:16569\n@CO\tx\n")
    assert contigs == [("NC_012920.1", 16569), ("MT", 16569)]
    assert ge.find_mito_contig(contigs) == ("MT", 16569)
    assert ge.find_mito_contig([("chrMT", 1)]) is None


@pytest.mark.parametrize(
    "sub,role", [("mpileup", "chrm_mpileup"), ("idxstats", "idxstats"), ("stats", "bcftools_stats")]
)
def test_a_tool_failure_is_recorded_and_nothing_partial_is_left(tools, tmp_path, sub, role):
    tools.fail[sub] = (1, b"[E::boom] cannot open file")
    summary, m, out, (bam, vcf, _) = _run_stage(tmp_path)
    a = _art(m, role)
    assert a["status"] == "failed" and a["exit_code"] == 1
    assert "cannot open file" in a["reason"]
    assert a["sha256"] is None and a["size_bytes"] is None
    assert not (out / ge.ARTIFACT_FILES[role]).exists()
    assert not list(out.glob("*.partial"))
    assert summary["status"] == "completed_with_failures"
    others = [r for r in ge.ROLES if r != role]
    assert all(_art(m, r)["status"] == "produced" for r in others)


def test_missing_tools_are_failed_not_raised(tools, tmp_path, monkeypatch):
    monkeypatch.setattr(ge, "which", lambda _t: None)
    summary, m, _, _ = _run_stage(tmp_path)
    assert summary["status"] == "completed_with_failures"
    assert {a["status"] for a in m["artifacts"]} == {"failed"}
    assert _art(m, "chrm_mpileup")["tool"]["version"].startswith("NOT READ")
    assert tools.calls == []


def test_a_bam_header_that_cannot_be_read_fails_only_the_pileup(tools, tmp_path):
    tools.fail["view"] = (1, b"truncated file")
    _, m, _, _ = _run_stage(tmp_path)
    assert _art(m, "chrm_mpileup")["status"] == "failed"
    assert "BAM header not read" in _art(m, "chrm_mpileup")["reason"]
    assert _art(m, "idxstats")["status"] == "produced"


def test_sigterm_is_cancellation_and_propagates(tools, tmp_path):
    tools.fail["idxstats"] = (-int(signal.SIGTERM), b"")
    with pytest.raises(ge.GenomicExtensionsCancelled):
        _run_stage(tmp_path)
    assert not list((tmp_path / "work" / "genomic_extensions").glob("*.partial"))


def test_individual_artifacts_can_be_disabled(tools, tmp_path):
    cfg = {"genomic_extensions": {"enabled": True, "mpileup": False, "bcftools_stats": False}}
    summary, m, _, _ = _run_stage(tmp_path, cfg=cfg)
    assert _art(m, "chrm_mpileup")["status"] == "not_produced"
    assert "disabled by configuration" in _art(m, "chrm_mpileup")["reason"]
    assert _art(m, "bcftools_stats")["status"] == "not_produced"
    assert tools.subcommands() == ["idxstats"]
    assert summary["status"] == "completed"


def test_inputs_are_never_modified(tools, tmp_path):
    bam, vcf, ref = _inputs(tmp_path)
    before = [_sha(p) for p in (bam, vcf, ref)]
    _run_stage(tmp_path)
    assert [_sha(p) for p in (bam, vcf, ref)] == before


def test_digest_matches_shared_seal_and_is_key_order_independent(tools, tmp_path, monkeypatch):
    monkeypatch.delenv(caller_manifest.ENV_HMAC_KEY, raising=False)
    _, m, out, _ = _run_stage(tmp_path)
    body = {k: v for k, v in m.items() if k != "integrity"}
    assert (
        caller_manifest.seal(body)["integrity"]["digest_sha256"] == m["integrity"]["digest_sha256"]
    )
    reordered = dict(reversed(list(m.items())))
    assert ge.manifest_digest(reordered) == m["integrity"]["digest_sha256"]
    reloaded = json.loads((out / ge.MANIFEST_NAME).read_text())
    assert ge.manifest_digest(reloaded) == m["integrity"]["digest_sha256"]
    tampered = json.loads(json.dumps(m))
    _art(tampered, "idxstats")["sha256"] = "0" * 64
    assert ge.manifest_digest(tampered) != m["integrity"]["digest_sha256"]


def test_settings_default_to_disabled_when_section_absent():
    assert ge.settings_from_config({})["enabled"] is False
    assert ge.settings_from_config({"genomic_extensions": {"enabled": True}})["mpileup"] is True


def test_default_yaml_enables_the_stage_and_validates():
    import yaml

    cfg_path = Path(__file__).resolve().parents[1] / "config" / "default.yaml"
    cfg = yaml.safe_load(cfg_path.read_text())
    assert cfg["genomic_extensions"] == {
        "enabled": True,
        "mpileup": True,
        "idxstats": True,
        "bcftools_stats": True,
        "mpileup_min_base_quality": 20,
        "mpileup_min_mapping_quality": 20,
        "timeout_seconds": 3600,
    }
    validate_config(cfg)


def test_invalid_genomic_extensions_config_is_refused():
    with pytest.raises(ConfigValidationError, match="genomic_extensions.enabled"):
        validate_config({"genomic_extensions": {"enabled": "yes"}})
    with pytest.raises(ConfigValidationError, match="mpileup_min_base_quality"):
        validate_config({"genomic_extensions": {"mpileup_min_base_quality": -1}})


# ─── runner integration ───────────────────────────────────────────────────────


def _make_fastq(path: Path) -> None:
    path.write_text("".join(f"@read.{i}\nACGTACGT\n+\nIIIIIIII\n" for i in range(5)))


def _run_pipeline(tmp_path: Path, cfg: dict, *, resume: bool, mode: str = "vcf_only"):
    """A run whose upstream stages are mocked (as in test_vcf_only_mode.py); the BAM/VCF are real files."""
    r1 = tmp_path / "r1.fastq"
    if not r1.exists():
        _make_fastq(r1)
    bam = tmp_path / "aligned.markdup.bam"
    vcf = tmp_path / "filtered_variants.vcf"
    ref = tmp_path / "GRCh38.fa"
    if not bam.exists():  # a resume reuses the first run's files
        _inputs(tmp_path)

    validator = MagicMock()
    validator.validate_single.return_value = MagicMock(to_dict=lambda: {"reads": 5})
    qc_result = MagicMock()
    qc_result.metrics_r1.to_dict.return_value = {"reads": 5}
    qc_result.metrics_r2 = None
    qc_result.qc_passed = True
    qc_result.report_json_path = str(tmp_path / "qc.json")
    qc_result.report_html_path = str(tmp_path / "qc.html")
    align_result = MagicMock()
    align_result.to_dict.return_value = {"sorted_bam_path": str(bam)}
    vc_result = MagicMock()
    vc_result.to_dict.return_value = {"filtered_vcf_path": str(vcf)}

    with (
        patch("pipeline.orchestration.runner.FastqValidator", return_value=validator),
        patch("pipeline.orchestration.runner.QCStage") as qc,
        patch("pipeline.orchestration.runner.AlignmentStage") as align,
        patch("pipeline.orchestration.runner.VariantCallingStage") as vc,
        patch("pipeline.orchestration.runner._tool_versions", return_value={"samtools": "x"}),
    ):
        qc.return_value.run.return_value = qc_result
        align.return_value.run.return_value = align_result
        vc.return_value.run.return_value = vc_result
        runner = PipelineRunner(cfg=cfg, resume=resume)
        runner.register_kill_callback(NO_KILL_TRACKING)
        result = runner.run(
            fastq_r1=str(r1),
            reference_fasta=str(ref),
            output_dir=str(tmp_path / "out"),
            sample_id="S01",
            mode=mode,
        )
    return result, bam, vcf, tmp_path / "out" / "S01"


ENABLED = {"genomic_extensions": {"enabled": True}}


def test_runner_runs_the_stage_in_vcf_only_mode_and_checkpoints_it(tools, tmp_path):
    result, bam, vcf, work = _run_pipeline(tmp_path, ENABLED, resume=False)
    assert result.success and result.stopped_after == "variant_calling"
    assert result.genomic_extensions["status"] == "completed"
    assert "genomic_extensions" in result.stages_completed
    manifest = work / "genomic_extensions" / "extensions_manifest.json"
    assert manifest.is_file()
    assert (work / "genomic_extensions" / "idxstats.tsv").is_file()
    cp = json.loads((work / "checkpoint.json").read_text())
    assert "genomic_extensions" in cp["completed_stages"]
    assert cp["genomic_extensions"]["manifest_path"] == str(manifest)
    m = json.loads(manifest.read_text())
    assert m["run_id"] == cp["run_id"]
    # the BAM/VCF digests in the manifest are the ones the checkpoint bound the run to
    assert m["bam"]["sha256"] == cp["artifact_digests"]["alignment"]["sha256"]
    assert m["vcf"]["sha256"] == cp["artifact_digests"]["variant_calling"]["sha256"]
    assert m["reference"]["fasta_sha256"] == cp["input_manifest"]["reference_sha256"]
    assert "genomic_extensions" in runner_module._STAGES_IN_ORDER


def test_runner_disabled_config_runs_nothing(tools, tmp_path):
    result, _, _, work = _run_pipeline(tmp_path, {}, resume=False)
    assert result.success
    assert result.genomic_extensions == {"status": "disabled"}
    assert tools.calls == []
    assert not (work / "genomic_extensions").exists()
    other = tmp_path / "explicitly_off"
    other.mkdir()
    off = {"genomic_extensions": {"enabled": False, "mpileup": True}}
    result, _, _, work = _run_pipeline(other, off, resume=False)
    assert result.genomic_extensions == {"status": "disabled"}
    assert "genomic_extensions" not in result.stages_completed
    assert tools.calls == []
    assert not (work / "genomic_extensions").exists()


def test_runner_tool_failure_does_not_fail_or_alter_the_pipeline(tools, tmp_path):
    tools.fail["mpileup"] = (1, b"boom")
    tools.fail["stats"] = (2, b"boom")
    result, bam, vcf, work = _run_pipeline(tmp_path, ENABLED, resume=False)
    assert result.success is True and result.error is None
    assert result.stopped_after == "variant_calling"
    assert result.variant_calling == {"filtered_vcf_path": str(vcf)}
    assert result.genomic_extensions["status"] == "completed_with_failures"
    assert "genomic_extensions" not in result.stages_completed
    cp = json.loads((work / "checkpoint.json").read_text())
    assert "genomic_extensions" not in cp["completed_stages"]
    # the VCF/BAM the pipeline hands on are byte-identical to what variant calling bound in the checkpoint
    assert _sha(bam) == cp["artifact_digests"]["alignment"]["sha256"]
    assert _sha(vcf) == cp["artifact_digests"]["variant_calling"]["sha256"]


def test_runner_unexpected_stage_exception_is_contained(tools, tmp_path, monkeypatch):
    def boom(self, **kw):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(ge.GenomicExtensionsStage, "run", boom)
    result, _, _, _ = _run_pipeline(tmp_path, ENABLED, resume=False)
    assert result.success is True
    assert result.genomic_extensions == {"status": "failed", "reason": "RuntimeError: disk on fire"}


def test_runner_cancellation_still_stops_the_run(tools, tmp_path):
    tools.fail["mpileup"] = (-int(signal.SIGTERM), b"")
    with pytest.raises(ge.GenomicExtensionsCancelled):
        _run_pipeline(tmp_path, ENABLED, resume=False)


def test_full_mode_runs_the_stage_before_the_downstream_stages(tools, tmp_path):
    seen_at_vep: dict = {}

    def vep_run(**kw):
        cp = json.loads((tmp_path / "out" / "S01" / "checkpoint.json").read_text())
        seen_at_vep["completed"] = set(cp["completed_stages"])
        raise RuntimeError("stop the run here")

    with (
        patch("pipeline.orchestration.runner.VEPAnnotationStage") as vep,
        patch("pipeline.orchestration.runner.AnnotationStage") as ann,
    ):
        vep.return_value.run.side_effect = vep_run
        ann.return_value.run.side_effect = RuntimeError("stop the run here")
        with pytest.raises(Exception, match="stop the run here"):
            _run_pipeline(tmp_path, ENABLED, resume=False, mode="full")
    assert "genomic_extensions" in seen_at_vep["completed"]


def test_resume_reuses_verified_extensions(tools, tmp_path):
    _run_pipeline(tmp_path, ENABLED, resume=False)
    first = json.loads(
        (tmp_path / "out" / "S01" / "genomic_extensions" / ge.MANIFEST_NAME).read_text()
    )
    tools.calls.clear()
    result, _, _, work = _run_pipeline(tmp_path, ENABLED, resume=True)
    assert "genomic_extensions" in result.stages_skipped
    assert tools.subcommands() == []  # only `--version` reads, nothing recomputed
    again = json.loads((work / "genomic_extensions" / ge.MANIFEST_NAME).read_text())
    assert again == first


def test_resume_recomputes_when_an_artifact_changed(tools, tmp_path):
    _run_pipeline(tmp_path, ENABLED, resume=False)
    idx = tmp_path / "out" / "S01" / "genomic_extensions" / "idxstats.tsv"
    idx.write_bytes(b"tampered\n")
    tools.calls.clear()
    result, _, _, work = _run_pipeline(tmp_path, ENABLED, resume=True)
    assert "genomic_extensions" in result.stages_completed
    assert tools.subcommands() == ["view", "mpileup", "idxstats", "stats"]
    assert idx.read_bytes() == IDXSTATS
    cp = json.loads((work / "checkpoint.json").read_text())
    m = json.loads((work / "genomic_extensions" / ge.MANIFEST_NAME).read_text())
    assert cp["genomic_extensions"]["manifest_digest"] == m["integrity"]["digest_sha256"]


def test_resume_recomputes_when_the_manifest_was_edited(tools, tmp_path):
    _run_pipeline(tmp_path, ENABLED, resume=False)
    mpath = tmp_path / "out" / "S01" / "genomic_extensions" / ge.MANIFEST_NAME
    m = json.loads(mpath.read_text())
    m["detected_build"] = "hand-edited"
    mpath.write_text(json.dumps(m))
    tools.calls.clear()
    _run_pipeline(tmp_path, ENABLED, resume=True)
    assert "idxstats" in tools.subcommands()
    assert json.loads(mpath.read_text())["detected_build"] != "hand-edited"


def test_resume_recomputes_when_a_tool_version_changed(tools, tmp_path, monkeypatch):
    _run_pipeline(tmp_path, ENABLED, resume=False)
    original = FakeTools.__call__

    def newer_bcftools(self, argv, **kw):
        proc = original(self, argv, **kw)
        if argv[1] == "--version" and argv[0] == BCFTOOLS:
            proc.communicate.return_value = (b"bcftools 1.17\nUsing htslib 1.17\n", b"")
        return proc

    monkeypatch.setattr(FakeTools, "__call__", newer_bcftools)
    tools.calls.clear()
    _run_pipeline(tmp_path, ENABLED, resume=True)
    assert "stats" in tools.subcommands()
    m = json.loads((tmp_path / "out" / "S01" / "genomic_extensions" / ge.MANIFEST_NAME).read_text())
    assert _art(m, "bcftools_stats")["tool"]["version"] == "1.17+htslib-1.17"


def test_resume_retries_a_previously_failed_stage(tools, tmp_path):
    tools.fail["idxstats"] = (1, b"boom")
    _run_pipeline(tmp_path, ENABLED, resume=False)
    tools.fail.clear()
    tools.calls.clear()
    result, _, _, _ = _run_pipeline(tmp_path, ENABLED, resume=True)
    assert "idxstats" in tools.subcommands()
    assert result.genomic_extensions["status"] == "completed"


def test_reuse_problem_reports_changed_inputs(tools, tmp_path):
    summary, m, _, (bam, vcf, ref) = _run_stage(tmp_path)
    stage = ge.GenomicExtensionsStage({"genomic_extensions": {"enabled": True}})
    same = {
        "run_id": "r" * 32,
        "bam_sha256": _sha(bam),
        "vcf_sha256": _sha(vcf),
        "reference_sha256": _sha(ref),
    }
    assert stage.reuse_problem(summary, **same) is None
    assert "bam.sha256" in stage.reuse_problem(summary, **{**same, "bam_sha256": "0" * 64})
    assert "run_id" in stage.reuse_problem(summary, **{**same, "run_id": "other"})
    other_settings = ge.GenomicExtensionsStage(
        {"genomic_extensions": {"enabled": True, "mpileup_min_mapping_quality": 30}}
    )
    assert "settings" in other_settings.reuse_problem(summary, **same)
    assert stage.reuse_problem(None, **same) == "no recorded manifest"
