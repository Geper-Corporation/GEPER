"""
The run status names the filtered VCF once a run is complete (`vcf_path`), so GEPER Clinical's pipeline starter
(geper/api/pipeline_run_starter.py) can hand it on for interpretation without guessing the pipeline's folder layout.
A store created before the column existed gains it on open.
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    from fastapi.testclient import TestClient

    from api.main import _RUNS, app
    from api.run_store import RunStore

    _API_AVAILABLE = True
except ModuleNotFoundError as _exc:
    if (_exc.name or "").split(".")[0] not in {"fastapi", "httpx", "starlette", "anyio"}:
        raise
    _API_AVAILABLE = False

pytestmark = pytest.mark.skipif(not _API_AVAILABLE, reason="FastAPI / httpx not installed")


@pytest.fixture(autouse=True)
def clear_runs():
    _RUNS.clear()
    yield
    _RUNS.clear()


def _run(run_id, status, vcf_path=None):
    return {
        "run_id": run_id, "sample_id": "S01", "status": status, "stage": "reporting", "progress_pct": 100.0,
        "stages_completed": [], "stages_failed": [], "started_at": None, "finished_at": None, "elapsed_seconds": 1.0,
        "error": None, "report_json_path": None, "report_html_path": None, "vcf_path": vcf_path,
    }  # fmt: skip


def test_a_completed_run_names_its_vcf():
    _RUNS["r1"] = _run("r1", "completed", "/data/out/S01/variant_calling/filtered_variants.vcf")
    body = TestClient(app).get("/api/v1/pipeline/r1/status").json()
    assert body["status"] == "completed"
    assert body["vcf_path"] == "/data/out/S01/variant_calling/filtered_variants.vcf"


def test_a_run_without_a_vcf_says_none():
    _RUNS["r2"] = _run("r2", "running")
    assert TestClient(app).get("/api/v1/pipeline/r2/status").json()["vcf_path"] is None


def test_an_old_store_gains_the_column_and_keeps_its_rows(tmp_path):
    db = tmp_path / "runs.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, sample_id TEXT, status TEXT, stage TEXT, progress_pct REAL, "
                 "stages_completed TEXT, stages_failed TEXT, started_at TEXT, finished_at TEXT, elapsed_seconds REAL, error TEXT, "
                 "report_json_path TEXT, report_html_path TEXT, log_path TEXT, fastq_r1 TEXT, fastq_r2 TEXT, "
                 "reference_fasta TEXT, created_at TEXT)")
    conn.execute("INSERT INTO runs (run_id, status) VALUES ('old', 'completed')")
    conn.commit()
    conn.close()
    store = RunStore(str(db))
    assert store.get("old")["vcf_path"] is None
    store.update("old", vcf_path="/x/filtered_variants.vcf")
    assert store.get("old")["vcf_path"] == "/x/filtered_variants.vcf"
    RunStore(str(db))  # opening again is a no-op, not a second ALTER
