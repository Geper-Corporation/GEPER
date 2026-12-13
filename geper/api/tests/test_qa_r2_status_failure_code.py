"""QA round 2: GET /interpretations/{id} says WHY a run failed (its clinical reason code), so the clinical side's sender can tell
a failure the service retries by itself from one that needs a corrected request. Synthetic data only."""

import tempfile
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import api.main as api_main
from api.main import app, get_submission_store
from api.submission_store import SubmissionStore

ORG = uuid.UUID("aaaaaaaa-0000-4000-8000-0000000000a1")
KEY = "qa-r2-key"


@pytest.fixture
def store():
    with tempfile.TemporaryDirectory() as tmp:
        yield SubmissionStore(Path(tmp) / "t.db")


@pytest.fixture
def client(store, monkeypatch):
    monkeypatch.setattr(api_main, "_API_KEYS", {KEY: ORG})
    app.dependency_overrides[get_submission_store] = lambda: store
    yield TestClient(app, headers={"X-Api-Key": KEY})
    app.dependency_overrides.clear()


def _stored(store):
    return store.create_submission(
        org_id=str(ORG),
        submission_key=f"k-{uuid.uuid4()}",
        vcf_path="input.vcf",
        assembly="hg38",
        sample_ref="s-1",
        consent_ref="c-1",
        order_id=str(uuid.uuid4()),
        sample_id=str(uuid.uuid4()),
    )


def test_a_failed_run_reports_its_reason_code(client, store):
    sub = _stored(store)
    store.update_status(sub.id, "failed", error_message="sample column mismatch", failure_code="vcf_sample_mismatch")
    data = client.get(f"/interpretations/{sub.id}").json()
    assert data["status"] == "failed" and data["failure_code"] == "vcf_sample_mismatch"


def test_a_running_submission_has_no_reason_code(client, store):
    sub = _stored(store)
    store.update_status(sub.id, "running")
    assert client.get(f"/interpretations/{sub.id}").json()["failure_code"] is None
