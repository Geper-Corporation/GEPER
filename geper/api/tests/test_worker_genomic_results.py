"""
geper/api/tests/test_worker_genomic_results.py
──────────────────────────────────────────────
The worker's migration-0026 hook (InterpretationWorker._store_genomic_results), against the FakeClinical of
test_submission_worker.py. The directory contract:

  * after the run is recorded (record_pipeline_result), if `<output_dir>/genomic_results/` exists, every `<analysis_type>.json`
    in it is read and the batch is handed to DataAccess.record_genomic_result_documents for the sequencing run just recorded;
  * no directory: nothing happens (every run before the runner existed);
  * any failure (a badly named / unreadable / mismatched file, a refusal by the data layer) stores NOTHING, records a
    `bij_ai_error_other` order exception, and does not change the submission's outcome: it still completes;
  * a `genomic_results/` left by an EARLIER attempt is set aside before the engine runs, like every other stale output.

The data layer's own refusals (digest, binding, duplicates, tenancy) are proved against PostgreSQL in
clinical/tests/test_genomic_result_storage.py.
"""

import json
import os
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from api.submission_worker import GENOMIC_RESULTS_DIRNAME, InterpretationWorker
from api.tests.test_submission_worker import (  # noqa: F401  (fixtures are used by name)
    ORDER,
    ORG,
    SAMPLE,
    FakeClinical,
    _ok_spawn,
    _write_results_file,
    db_path,
    output_root,
    store,
    vcf_file,
)
from clinical.data_access import GenomicResultDocumentError
from shared import genomic_result as gr

# ruff: noqa: F811


class GenomicFakeClinical(FakeClinical):
    def __init__(self, refuse_with=None):
        super().__init__()
        self.genomic_batches = []
        self.refuse_with = refuse_with

    def record_genomic_result_documents(self, session, sequencing_run_id, documents):
        if self.refuse_with is not None:
            raise self.refuse_with
        self.genomic_batches.append((sequencing_run_id, list(documents)))
        return {
            "documents": [
                {"id": uuid.uuid4(), "analysis_type": d["analysis_type"], "supersedes_id": None, "digest_sha256": d["digest_sha256"]}
                for d in documents
            ],
            "sample_binding": "platform_sample_id",
        }


def _document(layer):
    return gr.not_tested_document(
        layer,
        sample_id=SAMPLE,
        run_id="geper-run-1",
        reason="not ordered",
        validation_status={"implementation_state": gr.PARTIALLY_IMPLEMENTED, "validation_state": gr.TECHNICALLY_TESTED},
    )


def _run(store, output_root, vcf_file, clinical, monkeypatch, layer_files=None, workflow=False):
    """Process one submission whose engine run writes the results file and, if `layer_files` is given (name -> bytes or dict),
    a genomic_results/ directory DURING the run."""
    monkeypatch.setenv("GEPER_SUBMISSION_OUTPUT_ROOT", output_root)
    # These tests plant the genomic_results/ directory themselves (the storage contract). The worker's own analysis-workflow step
    # is switched off here so it does not write beside the planted files; it is covered by test_worker_analysis_workflow.py.
    monkeypatch.setenv("GEPER_ANALYSIS_WORKFLOW_ENABLED", "1" if workflow else "0")
    worker = InterpretationWorker(store, clinical)
    sub = store.create_submission(
        org_id=ORG,
        order_id=ORDER,
        sample_id=SAMPLE,
        submission_key=f"key-{uuid.uuid4().hex[:8]}",
        vcf_path=vcf_file,
        assembly="GRCh38",
        sample_ref="s",
        consent_ref="c",
    )
    proc = _ok_spawn()

    def engine(cmd, **kwargs):
        _write_results_file(output_root, sub.id, sub.vcf_path)
        if layer_files is not None:
            directory = Path(output_root) / sub.id / GENOMIC_RESULTS_DIRNAME
            directory.mkdir()
            if callable(layer_files):
                layer_files(directory)
                return proc
            for name, content in layer_files.items():
                data = content if isinstance(content, bytes) else json.dumps(content).encode()
                (directory / name).write_bytes(data)
        return proc

    with patch("api.submission_worker.spawn_tracked", side_effect=engine):
        worker.process_queued_submission(sub)
    return sub, store.get_submission(sub.id)


def test_no_directory_is_a_no_op(store, output_root, vcf_file, monkeypatch):
    clinical = GenomicFakeClinical()
    _, updated = _run(store, output_root, vcf_file, clinical, monkeypatch)
    assert updated.status == "complete"
    assert clinical.genomic_batches == [] and clinical.exceptions == []


def test_the_layer_documents_are_stored_for_the_run_just_recorded(store, output_root, vcf_file, monkeypatch):
    clinical = GenomicFakeClinical()
    cnv, rna = _document(gr.COPY_NUMBER_VARIANT), _document(gr.RNA)
    _, updated = _run(
        store,
        output_root,
        vcf_file,
        clinical,
        monkeypatch,
        {"rna.json": rna, "copy_number_variant.json": cnv, "README.txt": b"ignored"},
    )
    assert updated.status == "complete"
    ((run_id, documents),) = clinical.genomic_batches
    assert run_id == clinical.recorded[0].sequencing_run_id
    assert documents == [cnv, rna], "sorted by file name, read back unchanged"
    assert clinical.exceptions == []


def test_an_empty_directory_stores_nothing_and_raises_nothing(store, output_root, vcf_file, monkeypatch):
    clinical = GenomicFakeClinical()
    _, updated = _run(store, output_root, vcf_file, clinical, monkeypatch, {})
    assert updated.status == "complete"
    assert clinical.genomic_batches == [] and clinical.exceptions == []


@pytest.mark.parametrize(
    "files",
    [
        {"karyotype.json": {"analysis_type": "karyotype"}},
        {"rna.json": b"{not json"},
        {"rna.json": [1, 2]},
        {"rna.json": "MISMATCH"},  # an rna.json holding another layer's document
    ],
)
def test_an_unreadable_or_misnamed_file_stores_nothing_and_raises_an_order_exception(
    store, output_root, vcf_file, monkeypatch, files
):
    files = {k: (_document(gr.METHYLATION) if v == "MISMATCH" else v) for k, v in files.items()}
    files["copy_number_variant.json"] = _document(gr.COPY_NUMBER_VARIANT)  # a good file in the same batch is not stored either
    clinical = GenomicFakeClinical()
    _, updated = _run(store, output_root, vcf_file, clinical, monkeypatch, files)
    assert updated.status == "complete", "the recorded small-variant run stands"
    assert clinical.genomic_batches == []
    assert clinical.exceptions == ["bij_ai_error_other"]


def test_a_symlinked_file_is_not_followed(store, output_root, vcf_file, monkeypatch, tmp_path):
    outside = tmp_path / "elsewhere.json"
    outside.write_text(json.dumps(_document(gr.RNA)))
    clinical = GenomicFakeClinical()
    _, updated = _run(
        store, output_root, vcf_file, clinical, monkeypatch, lambda directory: os.symlink(outside, directory / "rna.json")
    )
    assert updated.status == "complete"
    assert clinical.genomic_batches == [] and clinical.exceptions == ["bij_ai_error_other"]


def test_a_refusal_by_the_data_layer_raises_an_order_exception_and_the_run_still_completes(
    store, output_root, vcf_file, monkeypatch
):
    clinical = GenomicFakeClinical(
        refuse_with=GenomicResultDocumentError("refused", ["documents[0]:digest_mismatch"])
    )
    _, updated = _run(store, output_root, vcf_file, clinical, monkeypatch, {"rna.json": _document(gr.RNA)})
    assert updated.status == "complete"
    assert clinical.exceptions == ["bij_ai_error_other"]


def test_a_database_failure_is_contained_too(store, output_root, vcf_file, monkeypatch):
    clinical = GenomicFakeClinical(refuse_with=RuntimeError("connection lost"))
    _, updated = _run(store, output_root, vcf_file, clinical, monkeypatch, {"rna.json": _document(gr.RNA)})
    assert updated.status == "complete"
    assert clinical.exceptions == ["bij_ai_error_other"]


def test_a_previous_attempts_directory_is_set_aside_not_stored(store, output_root, vcf_file, monkeypatch):
    """Documents the engine did not write in THIS run are not this run's: the stale-output rule covers genomic_results/."""
    clinical = GenomicFakeClinical()
    monkeypatch.setenv("GEPER_SUBMISSION_OUTPUT_ROOT", output_root)
    monkeypatch.setenv("GEPER_ANALYSIS_WORKFLOW_ENABLED", "0")  # this test is about the stale directory, not the workflow step
    worker = InterpretationWorker(store, clinical)
    sub = store.create_submission(
        org_id=ORG,
        order_id=ORDER,
        sample_id=SAMPLE,
        submission_key="key-stale",
        vcf_path=vcf_file,
        assembly="GRCh38",
        sample_ref="s",
        consent_ref="c",
    )
    stale = Path(output_root) / sub.id / GENOMIC_RESULTS_DIRNAME
    stale.mkdir(parents=True)
    (stale / "rna.json").write_text(json.dumps(_document(gr.RNA)))

    def engine(cmd, **kwargs):
        _write_results_file(output_root, sub.id, sub.vcf_path)
        return _ok_spawn()

    with patch("api.submission_worker.spawn_tracked", side_effect=engine):
        worker.process_queued_submission(sub)
    assert store.get_submission(sub.id).status == "complete"
    assert clinical.genomic_batches == [] and clinical.exceptions == []
    assert not (Path(output_root) / sub.id / GENOMIC_RESULTS_DIRNAME).exists()


def test_the_real_workflow_bundle_is_readable_by_the_worker(tmp_path):
    """Directory contract with engines/workflow.write_bundle: the layer documents are stored, the bundle's own files
    (unified report, bundle manifest, sample-QC gate) are skipped, and the batch is NOT refused because of them."""
    import json as _json

    from engines import workflow as wf

    fix = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "engine_small_variant"
    for src, name in (
        ("synthetic_geper_results.json", "results.json"),
        ("synthetic_calls.vcf", "calls.vcf"),
    ):
        (tmp_path / name).write_bytes((fix / src).read_bytes())
    (tmp_path / "qc_cfg.json").write_text(
        _json.dumps({"metrics": {"snv_count": {"min": 1, "threshold_source": "SYNTHETIC test threshold"}}})
    )
    manifest = {
        "schema_version": wf.MANIFEST_SCHEMA,
        "sample_id": "SYNTH_S1",
        "run_id": "R",
        "assembly": "GRCh38",
        "reference": {"name": "r", "version": "GRCh38"},
        "ordered_layers": ["small_variant"],
        "layers": {"small_variant": {"results": "results.json", "vcf": "calls.vcf"}},
        "sample_qc": {"config": "qc_cfg.json"},
    }
    (tmp_path / "m.json").write_text(_json.dumps(manifest))
    out = tmp_path / "genomic_results"
    assert wf.main(["--manifest", str(tmp_path / "m.json"), "--out", str(out)]) == 0
    assert {"unified_report.json", "bundle_manifest.json", "sample_qc.json"} <= {p.name for p in out.iterdir()}
    documents, problems = InterpretationWorker._read_genomic_result_documents(str(out))
    assert problems == []
    assert sorted(d["analysis_type"] for d in documents) == sorted(gr.ANALYSIS_TYPES)
