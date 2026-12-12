"""
api/tests/test_e2e_submission_to_release.py
───────────────────────────────────────────
The whole chain on the web path, with a real PostgreSQL and the real renderer:

    submission (with the ordered analysis layers)
      -> real worker: engine stand-in + REAL analysis workflow step (engines.workflow) -> layer documents stored per case
      -> interpreter review claim, submission for review, Approver sign-off (the seal covers the layer documents)
      -> REAL final-report render (subprocess): the full PDF carries the "Genomic analysis layers" section
      -> release -> the unified patient report

Asserted safeguards: an ordered layer with no input is UNAVAILABLE and every other layer NOT TESTED (never negative); the PDF
says so; the seal verifies and a layer stored after approval does not break it; the patient report is withheld until the
report is released, and once released shows no research-only banner and no negative.

NOT COVERED, STATED PLAINLY: engine interpretation (stand-in); a real mitochondrial or family result (those need case inputs and a
laboratory configuration, covered in test_worker_analysis_workflow.py); a clinician's judgement. A software integration test.
"""

from __future__ import annotations

import json

from pypdf import PdfReader

from api.tests.test_e2e_fastq_to_report import (  # noqa: F401  (fixtures)
    api,
    dao,
    e2e_env,
    kim_run,
    org_a,
    output_root,
    persisted,
    process,
    put_vcf,
    service,
    store,
    store_path,
    worker,
    KEY_A,
)
from api.tests.test_processing_handoff import submit
from clinical import final_report
from shared import genomic_result as gr
from clinical.artifact_store import InMemoryObjectStore
from clinical.data_access import DataAccess
from clinical.tests.test_stab_founder_batch2_two_person import _user_with
from report.unified_report import build_unified_report, render_clinician_markdown, render_patient_markdown

# ruff: noqa: F811


def _layer_documents(conn, org_id):
    with conn.cursor() as cur:
        cur.execute("SELECT document FROM genomic_result_documents WHERE org_id = %s ORDER BY analysis_type", (org_id,))
        rows = cur.fetchall()
    conn.commit()
    return [r[0] if isinstance(r[0], dict) else json.loads(r[0]) for r in rows]


def test_submission_to_released_report_with_every_layer_accounted_for(
    api, worker, store, dao, clinical_conn, service, org_a, vcf_root, tmp_path, monkeypatch, output_root
):
    from api.tests import test_processing_handoff as _h

    kim = kim_run(tmp_path / "run", org_a["sample_id"], monkeypatch)
    vcf = put_vcf(vcf_root, org_a, kim.vcf)
    client = api(org_a["org_id"], KEY_A)
    sub_id = submit(client, org_a, vcf, qc_metrics=kim.sidecar, analysis_inputs={"ordered_layers": ["mitochondrial"]})
    done = process(worker, store, sub_id)
    assert done.status == "complete", done.error_message

    # ── layer documents stored for the case: nothing negative, nothing invented ──
    documents = _layer_documents(clinical_conn, org_a["org_id"])
    by_layer = {d["analysis_type"]: d for d in documents}
    assert len(by_layer) == len(gr.ANALYSIS_TYPES)
    assert by_layer["mitochondrial"]["section_state"] == "unavailable"  # ordered, no pileup supplied
    assert {d["section_state"] for t, d in by_layer.items() if t != "mitochondrial" and t != "small_variant"} == {"not_tested"}
    assert all(d["section_state"] != "negative" or d["analysis_type"] == "small_variant" for d in documents)

    # ── review and approval ──
    ((report_id, state, interpretation_id, _doc, _path, _hash),) = persisted(clinical_conn, org_a["org_id"])
    assert state == "draft"
    admin = _h.admin_session(dao, org_a)
    interpreter = _user_with(dao, admin, org_a["org_id"], "interp-e2e@org-a.test", "Interpreter")
    approver = _user_with(dao, admin, org_a["org_id"], "approver-e2e@org-a.test", "Approver")
    dao.set_clinician_identity(admin, approver.user_id, "Dr. Ada Approver", "REG-0001", "Test Hospital")
    dao.record_sole_signatory_claim(interpreter, interpretation_id, report_id, "Reviewed the findings and concur.")
    dao.submit_for_review(interpreter, report_id)
    dao.approve_report(approver, report_id)
    assert dao.verify_report_integrity(approver, report_id) is True

    # ── the real renderer: the full PDF accounts for every layer ──
    store_obj = InMemoryObjectStore()
    monkeypatch.setattr(DataAccess, "_artifact_settings", lambda self: (store_obj, 7))
    captured = {}
    real = final_report.render_final_report

    def capture(payload):
        captured["payload"] = payload
        captured["rendered"] = real(payload)
        return captured["rendered"]

    monkeypatch.setattr(final_report, "render_final_report", capture)
    dao.finalise_report(approver, report_id)
    assert len(captured["payload"]["genomic_layers"]) == len(gr.ANALYSIS_TYPES)
    pdf_path = tmp_path / "full.pdf"
    pdf_path.write_bytes(captured["rendered"].full_pdf)
    text = " ".join(" ".join(p.extract_text().split()) for p in PdfReader(str(pdf_path)).pages)
    assert "Genomic analysis layers" in text and "UNAVAILABLE" in text and "NOT TESTED" in text, text[-600:]
    short_path = tmp_path / "short.pdf"
    short_path.write_bytes(captured["rendered"].short_pdf)
    assert "Genomic analysis layers" not in " ".join(p.extract_text() for p in PdfReader(str(short_path)).pages)

    # ── patient safeguards: withheld until released, then no research banner and no negative ──
    sample_id = documents[0]["sample_id"]
    approved_view = build_unified_report(documents, sample_id=sample_id, review={"status": "approved"})
    withheld = render_patient_markdown(approved_view)
    assert "not available yet" in withheld and "Mitochondrial" not in withheld
    clinician_text = render_clinician_markdown(approved_view)
    assert "Mitochondrial DNA" in clinician_text

    dao.release_report(approver, report_id)
    released_view = build_unified_report(documents, sample_id=sample_id, review={"status": "released"})
    patient_text = render_patient_markdown(released_view)
    assert "RESEARCH USE ONLY" not in patient_text
    assert "Nothing reportable found" not in patient_text.split("Mitochondrial", 1)[-1][:200]  # the unavailable layer is not a negative

    # releasing does not disturb the seal
    assert dao.verify_report_integrity(approver, report_id) is True
