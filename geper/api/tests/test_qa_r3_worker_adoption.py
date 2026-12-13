"""
api/tests/test_qa_r3_worker_adoption.py
───────────────────────────────────────
QA round 3: what the worker may ADOPT when the clinical record already holds an interpretation of the same VCF bytes for the
same sample (`submission_key = <vcf sha256>|<sample id>`), against a REAL PostgreSQL (api/tests/conftest.py::clinical_conn).

Bug 1. A resubmission with CORRECTED inputs (phenotype, QC, ordered layers, ...) but the same VCF and sample used to adopt the
earlier interpretation and be marked complete without the engine ever running: staff saw "complete" over a result that ignored
the correction. It is now refused (`manual_review_required`, with an exception telling staff to re-analyse), while the crash
recovery and re-queue adoption of the SAME work still adopts.

Bug 2. record_pipeline_result commits before the analysis workflow runs and its layer documents are stored. A worker that died
in between left a record without its ordered layers, and reconciliation completed it silently. Adoption now runs the skipped
steps from the submission's own saved output, and opens an exception when the ordered layers still cannot be stored.

Engine and analysis workflow are stand-ins (as in test_worker_clinical_link.py); everything clinical is real.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest

from api.analysis_workflow_step import StepResult
from api.submission_store import SubmissionStore
from api.submission_worker import GENOMIC_RESULTS_DIRNAME, InterpretationWorker
from api.tests.test_worker_clinical_link import (  # noqa: F401  (fixtures are used by name)
    _Engine,
    _exception_codes,
    _rows,
    dao,
    org_a,
    output_root,
    store,
    store_path,
    vcf_path,
    worker,
)
from shared import genomic_result as gr

# ruff: noqa: F811

HPO = {"terms": ["HP:0001250"]}
LAYERS = {"ordered_layers": ["small_variant", "mitochondrial"]}


def _submit(store, org, vcf_path, key, **inputs):
    return store.create_submission(
        org_id=str(org["org_id"]),
        order_id=str(org["order_id"]),
        sample_id=str(org["sample_id"]),
        submission_key=key,
        vcf_path=vcf_path,
        assembly="GRCh38",
        sample_ref="s",
        consent_ref="c",
        **inputs,
    )


def _failure_code(store_path, submission_id):
    with closing(sqlite3.connect(store_path)) as conn:
        return conn.execute("SELECT failure_code FROM submissions WHERE id = ?", (submission_id,)).fetchone()[0]


def _stored_layers(conn, org_id):
    with conn.cursor() as cur:
        cur.execute("SELECT analysis_type FROM genomic_result_documents WHERE org_id = %s ORDER BY analysis_type", (org_id,))
        layers = [r[0] for r in cur.fetchall()]
    conn.commit()
    return layers


class _Workflow:
    """run_step stand-in: writes one valid layer document per ordered layer into <output>/genomic_results/, as the real step does
    (an ordered layer is never absent). Counts its runs."""

    def __init__(self, sample_id):
        self.sample_id = str(sample_id)
        self.runs = 0

    def __call__(self, *, submission, output_dir, results_path, geper_root, python_bin=None):
        self.runs += 1
        directory = Path(output_dir) / GENOMIC_RESULTS_DIRNAME
        directory.mkdir(exist_ok=True)
        for layer in (submission.analysis_inputs or {}).get("ordered_layers") or ():
            document = gr.not_tested_document(
                layer,
                sample_id=self.sample_id,
                run_id=str(submission.id),
                reason="not performed in this test",
                validation_status={"implementation_state": gr.PARTIALLY_IMPLEMENTED, "validation_state": gr.TECHNICALLY_TESTED},
            )
            (directory / f"{layer}.json").write_text(json.dumps(document), encoding="utf-8")
        return StepResult(results_dir=str(directory))


# ── Bug 1: a resubmission with different result-affecting inputs ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "corrected",
    [
        {"hpo_terms": HPO},
        {"qc_metrics": {"mean_coverage_depth": 42.0}},
        {"analysis_inputs": {"ordered_layers": ["small_variant"]}},
    ],
    ids=["hpo_terms", "qc_metrics", "analysis_inputs"],
)
def test_a_resubmission_with_corrected_inputs_is_not_completed_with_the_old_result(
    worker, store, store_path, clinical_conn, org_a, vcf_path, corrected
):
    first = _submit(store, org_a, vcf_path, "key-first")
    engine = _Engine()
    with patch("api.submission_worker.spawn_tracked", engine):
        worker.process_queued_submission(first)
        assert store.get_submission(first.id).status == "complete"

        second = _submit(store, org_a, vcf_path, "key-corrected", **corrected)
        assert worker.process_queued_submission(second) is True

    again = store.get_submission(second.id)
    assert again.status == "failed", "a corrected resubmission must not silently take the earlier interpretation"
    assert again.interpretation_id is None
    assert _failure_code(store_path, second.id) == "manual_review_required"
    assert "re-analysis" in again.error_message and "different analysis inputs" in again.error_message
    assert next(iter(corrected)) in again.error_message
    assert engine.runs == 1
    assert _rows(clinical_conn, "interpretations") == 1
    assert "manual_review_required" in _exception_codes(clinical_conn, org_a["order_id"])


def test_a_resubmission_with_the_same_inputs_still_adopts_the_record(worker, store, clinical_conn, org_a, vcf_path):
    """Control: the same work submitted twice (another key, identical inputs) still completes with the one record."""
    first = _submit(store, org_a, vcf_path, "key-first", hpo_terms=HPO)
    engine = _Engine()
    with patch("api.submission_worker.spawn_tracked", engine):
        worker.process_queued_submission(first)
        second = _submit(store, org_a, vcf_path, "key-same", hpo_terms=HPO)
        worker.process_queued_submission(second)

    assert engine.runs == 1
    assert store.get_submission(second.id).status == "complete"
    assert store.get_submission(second.id).interpretation_id == store.get_submission(first.id).interpretation_id


def test_a_crashed_earlier_submission_with_different_inputs_is_found_by_its_pending_note(
    store_path, store, dao, clinical_conn, org_a, vcf_path
):
    """The earlier submission recorded the run and died before the store said 'complete' (no interpretation_id on its row).
    Its pending-record note identifies it as the producer, so a corrected resubmission is still refused."""
    worker = InterpretationWorker(store, dao)
    first = _submit(store, org_a, vcf_path, "key-first")
    real_update = store.update_status

    def die_on_complete(submission_id, status, **kwargs):
        if status == "complete":
            raise SystemExit("worker killed")
        return real_update(submission_id, status, **kwargs)

    engine = _Engine()
    with patch.object(store, "update_status", die_on_complete), patch("api.submission_worker.spawn_tracked", engine):
        with pytest.raises(SystemExit):
            worker.process_queued_submission(first)

    second = _submit(store, org_a, vcf_path, "key-corrected", hpo_terms=HPO)
    with patch("api.submission_worker.spawn_tracked", engine):
        worker.process_queued_submission(second)
    assert store.get_submission(second.id).status == "failed"
    assert _failure_code(store_path, second.id) == "manual_review_required"
    assert engine.runs == 1

    # ...and the crashed submission itself is still recovered with its own record.
    restarted_store = SubmissionStore(store_path)
    with patch("api.submission_worker.spawn_tracked", engine):
        assert InterpretationWorker(restarted_store, dao).reconcile_interrupted_submissions() == 1
    assert restarted_store.get_submission(first.id).status == "complete"


def test_a_record_no_submission_accounts_for_is_not_adopted(worker, store, store_path, dao, clinical_conn, org_a, vcf_path):
    """An interpretation of these bytes that no submission of this store produced (its inputs cannot be compared) is not taken
    as this submission's result."""
    from clinical.data_access import _sha256_file

    system = dao._create_system_session(org_a["org_id"])
    dao.record_pipeline_result(system, org_a["sample_id"], vcf_path, _sha256_file(vcf_path), {"recorded": "elsewhere"})
    clinical_conn.commit()

    sub = _submit(store, org_a, vcf_path, "key-1")
    engine = _Engine()
    with patch("api.submission_worker.spawn_tracked", engine):
        worker.process_queued_submission(sub)
    updated = store.get_submission(sub.id)
    assert updated.status == "failed" and _failure_code(store_path, sub.id) == "manual_review_required"
    assert updated.interpretation_id is None
    assert engine.runs == 0


# ── Bug 2: a crash between the committed record and the stored layer documents ────────────────────────────────────────────


def _crash_after_the_record(store, dao, org_a, vcf_path, monkeypatch):
    """Process a submission that ordered layers; the worker dies the moment the analysis workflow starts (the clinical record is
    already committed). Returns the submission and the engine."""
    worker = InterpretationWorker(store, dao)
    sub = _submit(store, org_a, vcf_path, "key-1", analysis_inputs=LAYERS)

    def die(*args, **kwargs):
        raise SystemExit("worker killed")

    engine = _Engine()
    with patch("api.submission_worker.spawn_tracked", engine), patch("api.analysis_workflow_step.run_step", die):
        with pytest.raises(SystemExit):
            worker.process_queued_submission(sub)
    return sub, engine


def test_reconciling_a_crash_after_the_record_stores_the_ordered_layers(
    store_path, store, dao, clinical_conn, org_a, vcf_path, output_root, monkeypatch
):
    sub, engine = _crash_after_the_record(store, dao, org_a, vcf_path, monkeypatch)
    assert _rows(clinical_conn, "interpretations") == 1
    assert _stored_layers(clinical_conn, org_a["org_id"]) == []

    restarted_store = SubmissionStore(store_path)
    workflow = _Workflow(org_a["sample_id"])
    with patch("api.submission_worker.spawn_tracked", engine), patch("api.analysis_workflow_step.run_step", workflow):
        assert InterpretationWorker(restarted_store, dao).reconcile_interrupted_submissions() == 1

    assert restarted_store.get_submission(sub.id).status == "complete"
    assert engine.runs == 1, "the engine is not run again"
    assert workflow.runs == 1
    assert _stored_layers(clinical_conn, org_a["org_id"]) == ["mitochondrial", "small_variant"]
    assert "bij_ai_error_other" not in _exception_codes(clinical_conn, org_a["order_id"])


def test_a_retry_after_the_crash_stores_the_ordered_layers_too(
    store, dao, clinical_conn, org_a, vcf_path, output_root, monkeypatch
):
    """The same recovery through the queue (the retry path re-queues the row) instead of startup reconciliation."""
    sub, engine = _crash_after_the_record(store, dao, org_a, vcf_path, monkeypatch)
    store.update_status(sub.id, "queued", force=True)
    workflow = _Workflow(org_a["sample_id"])
    with patch("api.submission_worker.spawn_tracked", engine), patch("api.analysis_workflow_step.run_step", workflow):
        InterpretationWorker(store, dao).process_queued_submission(store.get_submission(sub.id))

    assert store.get_submission(sub.id).status == "complete"
    assert engine.runs == 1
    assert _stored_layers(clinical_conn, org_a["org_id"]) == ["mitochondrial", "small_variant"]


def test_ordered_layers_that_cannot_be_produced_again_open_an_exception_instead_of_a_silent_complete(
    store_path, store, dao, clinical_conn, org_a, vcf_path, output_root, monkeypatch
):
    sub, engine = _crash_after_the_record(store, dao, org_a, vcf_path, monkeypatch)

    def produces_nothing(*, submission, output_dir, results_path, geper_root, python_bin=None):
        return StepResult()  # e.g. the operator switched the step off since

    restarted_store = SubmissionStore(store_path)
    with patch("api.submission_worker.spawn_tracked", engine), patch("api.analysis_workflow_step.run_step", produces_nothing):
        InterpretationWorker(restarted_store, dao).reconcile_interrupted_submissions()

    assert restarted_store.get_submission(sub.id).status == "complete"  # the small-variant record stands
    assert _stored_layers(clinical_conn, org_a["org_id"]) == []
    assert "bij_ai_error_other" in _exception_codes(clinical_conn, org_a["order_id"])
    with clinical_conn.cursor() as cur:
        cur.execute(
            "SELECT error_message FROM exceptions WHERE order_id = %s AND reason_code = 'bij_ai_error_other'",
            (org_a["order_id"],),
        )
        (message,) = cur.fetchone()
    clinical_conn.commit()
    assert "mitochondrial" in message and "small_variant" in message
