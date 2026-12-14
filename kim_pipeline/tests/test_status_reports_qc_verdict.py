"""
The run status carries the QC stage's own verdict on the FASTQ files (`qc_passed`, `qc_failures`), so GEPER Clinical's
pipeline starter can compare it with the lab's QC and refuse to interpret a run whose files failed the pipeline's
thresholds. A run the QC stage stopped reports the verdict too, not only the error text.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pipeline.orchestration.runner import _qc_failure_lines  # noqa: E402
from pipeline.qc.stage import QCThresholdError  # noqa: E402

try:
    from fastapi.testclient import TestClient

    import api.main as main
    from api.run_store import RunStore

    _API_AVAILABLE = True
except ModuleNotFoundError as _exc:
    if (_exc.name or "").split(".")[0] not in {"fastapi", "httpx", "starlette", "anyio"}:
        raise
    _API_AVAILABLE = False

needs_api = pytest.mark.skipif(not _API_AVAILABLE, reason="FastAPI / httpx not installed")


def test_failure_lines_name_the_read_and_the_check():
    r1 = {"qc_pass": False, "qc_failures": ["Mean quality 18.2 < 20"]}
    r2 = {"qc_pass": True, "qc_failures": []}
    assert _qc_failure_lines(r1, r2) == ["R1: Mean quality 18.2 < 20"]
    assert _qc_failure_lines(None, None) == []


@pytest.fixture
def runs(tmp_path, monkeypatch):
    if not _API_AVAILABLE:
        pytest.skip("FastAPI / httpx not installed")
    monkeypatch.setattr(main, "_RUN_STORE", RunStore(str(tmp_path / "runs.db")))
    main._RUNS.clear()
    yield main._RUNS
    main._RUNS.clear()


def _start(run_id, tmp_path):
    req = main.PipelineStartRequest(
        fastq_r1_path=str(tmp_path / "r1.fastq.gz"), reference_fasta_path=str(tmp_path / "ref.fa"), sample_id="S01"
    )
    main._RUNS[run_id] = {
        "run_id": run_id, "sample_id": "S01", "status": "pending", "stage": None, "progress_pct": 0.0,
        "stages_completed": [], "stages_failed": [], "started_at": None, "finished_at": None, "elapsed_seconds": None,
        "error": None, "report_json_path": None, "report_html_path": None, "vcf_path": None, "qc_passed": None,
        "qc_failures": [],
    }  # fmt: skip
    main._RUN_STORE.create(run_id, main._RUNS[run_id])
    return req


class _Runner:
    outcome = None

    def __init__(self, cfg):
        pass

    def register_kill_callback(self, cb):
        pass

    def run(self, **kwargs):
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


@needs_api
def test_a_completed_run_reports_a_failed_qc(runs, tmp_path, monkeypatch):
    _Runner.outcome = SimpleNamespace(
        stages_completed=["qc", "alignment", "variant_calling"], log_path="", variant_calling={},
        qc_passed=False, qc_failures=["R1: Mean quality 18.2 < 20"],
    )  # fmt: skip
    monkeypatch.setattr(main, "PipelineRunner", _Runner)
    main._run_pipeline_sync("q1", _start("q1", tmp_path))
    body = TestClient(main.app).get("/api/v1/pipeline/q1/status").json()
    assert body["status"] == "completed"
    assert body["qc_passed"] is False
    assert body["qc_failures"] == ["R1: Mean quality 18.2 < 20"]
    stored = main._RUN_STORE.get("q1")
    assert stored["qc_passed"] in (0, False) and stored["qc_failures"] == ["R1: Mean quality 18.2 < 20"]


@needs_api
def test_a_run_the_qc_stage_stopped_reports_the_verdict(runs, tmp_path, monkeypatch):
    _Runner.outcome = QCThresholdError({"Mean quality": (18.2, 20.0, "min"), "Total reads": (900.0, 1000.0, "min")})
    monkeypatch.setattr(main, "PipelineRunner", _Runner)
    main._run_pipeline_sync("q2", _start("q2", tmp_path))
    body = TestClient(main.app).get("/api/v1/pipeline/q2/status").json()
    assert body["status"] == "failed"
    assert body["qc_passed"] is False
    assert body["qc_failures"] == ["Mean quality", "Total reads"]


@needs_api
def test_a_passing_run_says_so_and_a_new_run_says_nothing_yet(runs, tmp_path, monkeypatch):
    _start("q3", tmp_path)
    assert TestClient(main.app).get("/api/v1/pipeline/q3/status").json()["qc_passed"] is None
    _Runner.outcome = SimpleNamespace(stages_completed=["qc"], log_path="", variant_calling={}, qc_passed=True, qc_failures=[])
    monkeypatch.setattr(main, "PipelineRunner", _Runner)
    main._run_pipeline_sync("q4", _start("q4", tmp_path))
    assert TestClient(main.app).get("/api/v1/pipeline/q4/status").json()["qc_passed"] is True
