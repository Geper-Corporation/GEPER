"""
Checkpoint input integrity (BACKEND_FINAL_ACCEPTANCE 4.4 follow-up).

A checkpoint records the SHA-256 and size of R1, R2 and the reference, the pipeline version and a fingerprint of the
configuration. A resume that reuses completed stages is REFUSED (RuntimeError, CLI exit 1) if any of them changed, if the
pair is swapped or mis-paired, or if the checkpoint is a legacy one without a manifest. Deterministic tiny fixtures.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.fastq.validator import FastqValidationError  # noqa: E402
from pipeline.fastq.validator import FastqValidator  # noqa: E402
from pipeline.orchestration import runner as runner_module  # noqa: E402
from pipeline.orchestration.runner import (  # noqa: E402
    NO_KILL_TRACKING,
    PipelineRunner,
    _build_input_manifest,
    _hash_inputs,
    _save_checkpoint,
    _verify_input_manifest,
)

DONE = {"fastq_validation", "alignment"}
CFG = {"qc": {"min_depth": 30}}


def _write_pair(d: Path, n: int = 6, tag: str = "A") -> tuple[str, str]:
    r1, r2 = d / "r1.fastq", d / "r2.fastq"
    with open(r1, "w") as f1, open(r2, "w") as f2:
        for i in range(n):
            f1.write(f"@pair{tag}.{i:03d}/1\nACGTACGTAC\n+\nIIIIIIIIII\n")
            f2.write(f"@pair{tag}.{i:03d}/2\nTTGCATTGCA\n+\nIIIIIIIIII\n")
    return str(r1), str(r2)


def _ref(d: Path, seq: str = "ACGTACGTACGTACGT") -> str:
    p = d / "ref.fasta"
    p.write_text(f">chrT\n{seq}\n")
    return str(p)


def _manifest(r1, r2, ref, cfg=CFG, mode="full"):
    return _build_input_manifest(r1, r2, ref, cfg, mode, _hash_inputs(r1, r2))


def _check(saved_manifest, current_manifest, completed=DONE, resume=True):
    _verify_input_manifest(
        {"input_manifest": saved_manifest}, current_manifest, completed, resume, "S01"
    )


def test_manifest_records_hashes_sizes_version_config_and_mode(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    m = _manifest(r1, r2, _ref(tmp_path))
    for k in ("fastq_r1_sha256", "fastq_r2_sha256", "reference_sha256", "config_sha256"):
        assert len(m[k]) == 64
    assert m["fastq_r1_size"] == Path(r1).stat().st_size and m["reference_size"] > 0
    assert m["pipeline_version"] and m["mode"] == "full"


def test_unchanged_inputs_resume_ok(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    _check(_manifest(r1, r2, ref), _manifest(r1, r2, ref))  # no exception


def test_mode_change_alone_is_allowed_vcf_only_then_full(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    _check(_manifest(r1, r2, ref, mode="vcf_only"), _manifest(r1, r2, ref, mode="full"))


def test_one_modified_read_is_refused(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _manifest(r1, r2, ref)
    Path(r1).write_text(Path(r1).read_text().replace("ACGTACGTAC", "ACGTACGTAA", 1))  # same size
    with pytest.raises(RuntimeError, match="fastq_r1_sha256"):
        _check(saved, _manifest(r1, r2, ref))


def test_replaced_file_of_identical_size_is_refused(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _manifest(r1, r2, ref)
    other = tmp_path / "other"
    other.mkdir()
    o1, _ = _write_pair(other, tag="X")  # same record count and length, different names
    assert Path(o1).stat().st_size == Path(r1).stat().st_size
    Path(r1).write_bytes(Path(o1).read_bytes())
    with pytest.raises(RuntimeError) as exc:
        _check(saved, _manifest(r1, r2, ref))
    assert "fastq_r1_sha256" in str(exc.value) and "fastq_r1_size" not in str(exc.value)


def test_truncated_file_reports_size_change(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _manifest(r1, r2, ref)
    Path(r2).write_text(Path(r2).read_text()[:-40])
    with pytest.raises(RuntimeError, match="fastq_r2_size"):
        _check(saved, _manifest(r1, r2, ref))


def test_swapped_pair_is_refused_on_resume(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _manifest(r1, r2, ref)
    with pytest.raises(RuntimeError, match="fastq_r1_sha256"):
        _check(saved, _manifest(r2, r1, ref))


def test_swapped_pair_is_refused_by_validation_even_on_a_fresh_run(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    with pytest.raises(FastqValidationError, match="SWAPPED"):
        FastqValidator().validate_paired(r2, r1)
    FastqValidator().validate_paired(r1, r2)  # correct order is fine


def test_mismatched_read_name_pairing_is_refused_beyond_the_first_1000_records(tmp_path):
    r1, r2 = _write_pair(tmp_path, n=1105)
    lines = Path(r2).read_text().splitlines()
    lines[4 * 1100] = "@pair.WRONG/2"  # record 1101, past the old 1000-record spot check
    Path(r2).write_text("\n".join(lines) + "\n")
    with pytest.raises(FastqValidationError, match="name mismatch"):
        FastqValidator().validate_paired(r1, r2)


def test_changed_reference_is_refused_even_with_same_size_and_mtime(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _manifest(r1, r2, ref)
    st = Path(ref).stat()
    Path(ref).write_text(">chrT\nACGTACGTACGTACGA\n")  # one base, same size
    os.utime(ref, (st.st_atime, st.st_mtime))  # the mtime-based reference_versions stamp cannot see this
    with pytest.raises(RuntimeError, match="reference_sha256"):
        _check(saved, _manifest(r1, r2, ref))


def test_changed_configuration_is_refused(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _manifest(r1, r2, ref, cfg=CFG)
    with pytest.raises(RuntimeError, match="config_sha256"):
        _check(saved, _manifest(r1, r2, ref, cfg={"qc": {"min_depth": 10}}))


def test_changed_pipeline_version_is_refused(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _manifest(r1, r2, ref)
    saved["pipeline_version"] = "older v7 (7.0.0)"
    with pytest.raises(RuntimeError, match="pipeline_version"):
        _check(saved, _manifest(r1, r2, ref))


def test_legacy_checkpoint_without_manifest_is_refused_even_with_fastq_hashes(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    cur = _manifest(r1, r2, _ref(tmp_path))
    legacy_checkpoints = (
        {"completed_stages": sorted(DONE)},
        {"completed_stages": sorted(DONE), "input_hashes": _hash_inputs(r1, r2)},
    )
    for legacy in legacy_checkpoints:
        with pytest.raises(RuntimeError, match="no input manifest"):
            _verify_input_manifest(legacy, cur, DONE, True, "S01")


def test_nothing_is_refused_when_nothing_is_reused(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    cur = _manifest(r1, r2, _ref(tmp_path))
    _verify_input_manifest({}, cur, set(), True, "S01")
    _verify_input_manifest({}, cur, DONE, False, "S01")


def _seed(tmp_path, **extra):
    work = tmp_path / "out" / "S01"
    work.mkdir(parents=True)
    _save_checkpoint(work, {"completed_stages": sorted(DONE), **extra})
    return work


def _run(tmp_path, r1, r2, ref, cfg):
    runner = PipelineRunner(cfg=cfg, resume=True)
    runner.register_kill_callback(NO_KILL_TRACKING)
    return runner.run(
        fastq_r1=r1,
        fastq_r2=r2,
        reference_fasta=ref,
        output_dir=str(tmp_path / "out"),
        sample_id="S01",
    )


def test_run_refuses_legacy_checkpoint_before_any_stage_and_leaves_it_untouched(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    work = _seed(tmp_path, input_hashes=_hash_inputs(r1, r2))
    with pytest.raises(RuntimeError, match="no input manifest"):
        _run(tmp_path, r1, r2, ref, CFG)
    assert "input_manifest" not in runner_module._load_checkpoint(work)  # not silently trusted


def test_run_refuses_changed_config_and_changed_reads(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    work = _seed(
        tmp_path, input_hashes=_hash_inputs(r1, r2), input_manifest=_manifest(r1, r2, ref)
    )
    with pytest.raises(RuntimeError, match="config_sha256"):
        _run(tmp_path, r1, r2, ref, {"qc": {"min_depth": 5}})
    Path(r1).write_text(Path(r1).read_text().replace("ACGTACGTAC", "ACGTACGTAA", 1))
    with pytest.raises(RuntimeError, match="fastq_r1"):
        _run(tmp_path, r1, r2, ref, CFG)
    assert runner_module._load_checkpoint(work)["completed_stages"] == sorted(DONE)


def test_cli_exits_nonzero_with_a_clear_message_on_unverifiable_checkpoint(
    tmp_path, monkeypatch, capsys
):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    _seed(tmp_path, input_hashes=_hash_inputs(r1, r2))  # legacy
    monkeypatch.setattr(
        sys,
        "argv",
        ["runner", "--r1", r1, "--r2", r2, "--ref", ref, "--output-dir", str(tmp_path / "out"),
         "--sample-id", "S01"],
    )
    with pytest.raises(SystemExit) as exc:
        runner_module.main()
    assert exc.value.code == 1
    assert "Cannot resume" in capsys.readouterr().err


# ── explicit compatibility: a checkpoint made before the genomic_extensions config section existed ──

EXT = {"enabled": True, "mpileup": True, "mpileup_min_base_quality": 20}


def _legacy_manifest(r1, r2, ref, cfg):
    """What a pre-genomic_extensions run recorded: the fingerprint of the config WITHOUT the section, and no extra key."""
    manifest = _manifest(r1, r2, ref, cfg=cfg)
    manifest.pop("config_sha256_without_genomic_extensions")
    return manifest


def test_a_pre_extensions_checkpoint_resumes_when_the_new_section_is_the_only_difference(tmp_path, caplog):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _legacy_manifest(r1, r2, ref, CFG)
    current = _manifest(r1, r2, ref, cfg={**CFG, "genomic_extensions": EXT})
    assert saved["config_sha256"] != current["config_sha256"]
    with caplog.at_level("WARNING"):
        _check(saved, current)
    assert "genomic_extensions" in caplog.text


def test_the_compatibility_does_not_hide_any_other_configuration_change(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _legacy_manifest(r1, r2, ref, CFG)
    current = _manifest(r1, r2, ref, cfg={"qc": {"min_depth": 10}, "genomic_extensions": EXT})
    with pytest.raises(RuntimeError, match="config_sha256"):
        _check(saved, current)


def test_the_compatibility_does_not_hide_a_changed_read_or_reference(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _legacy_manifest(r1, r2, ref, CFG)
    changed_ref = _ref(tmp_path, seq="TTTTACGTACGTACGT")
    current = _manifest(r1, r2, changed_ref, cfg={**CFG, "genomic_extensions": EXT})
    with pytest.raises(RuntimeError, match="reference_sha256"):
        _check(saved, current)


def test_changing_only_the_extensions_values_still_refuses_a_checkpoint_that_had_them(tmp_path):
    r1, r2 = _write_pair(tmp_path)
    ref = _ref(tmp_path)
    saved = _manifest(r1, r2, ref, cfg={**CFG, "genomic_extensions": EXT})
    current = _manifest(r1, r2, ref, cfg={**CFG, "genomic_extensions": {**EXT, "mpileup_min_base_quality": 30}})
    with pytest.raises(RuntimeError, match="config_sha256"):
        _check(saved, current)
