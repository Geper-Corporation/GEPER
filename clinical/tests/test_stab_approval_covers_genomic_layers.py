"""The approval seal covers the analysis-layer documents (migration 0026) live at approval time, end to end through PostgreSQL.

  * layer documents stored BEFORE approval are in the seal and in the renderer's input (so the PDF and the seal agree);
  * a layer stored AFTER approval (a later re-analysis) does not break the seal and is not in the final report's input;
  * a report whose run has no layer documents is sealed and verified exactly as before.
"""

import pytest

from clinical import final_report
from clinical.genomic_results import ANALYSIS_TYPES
from clinical.tests.test_genomic_result_storage import _layer_document
from clinical.tests.test_stab_d07_final_artifact_gate import (  # noqa: F401  (fixtures)
    _approved,
    _the_fixture_report_has_the_retention_period_a_dao_created_report_always_has,
)
from clinical.tests.test_stab_rpt01_final_report import (  # noqa: F401  (fixtures)
    FakeRenderer,
    conn,
    dao,
    interp_a,
    interp_r,
    memory_store,
    org_a,
    session_a,
    world,
)

pytestmark = pytest.mark.final_artifact_gate
# ruff: noqa: F811


@pytest.fixture()
def seen(monkeypatch, memory_store):
    renderer = FakeRenderer()
    monkeypatch.setattr(final_report, "render_final_report", renderer)
    monkeypatch.setattr(final_report, "renderer_available", lambda: True)
    return renderer


def _run_and_sample(conn, org, interpretation_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT sr.id, sr.sample_id FROM interpretations i JOIN vcfs v ON v.org_id=i.org_id AND v.id=i.vcf_id "
            "JOIN sequencing_runs sr ON sr.org_id=v.org_id AND sr.id=v.sequencing_run_id WHERE i.org_id=%s AND i.id=%s",
            (org, interpretation_id),
        )
        row = cur.fetchone()
    conn.commit()
    return row


def _store(dao, conn, org_a, interp_a, layer, **overrides):
    org = org_a.org_id if hasattr(org_a, "org_id") else org_a
    run_id, sample_id = _run_and_sample(conn, org, interp_a)
    system = dao._create_system_session(org)
    return dao.record_genomic_result_documents(system, run_id, [_layer_document(layer, str(sample_id), **overrides)])


def test_layers_stored_before_approval_are_sealed_and_rendered(dao, conn, world, seen, org_a, interp_r):
    _store(dao, conn, org_a, interp_r, "mitochondrial")
    _store(dao, conn, org_a, interp_r, "copy_number_variant")
    report = _approved(dao, world)
    assert dao.verify_report_integrity(world["approver"], report) is True
    dao.finalise_report(world["approver"], report)
    layers = seen.calls[0]["genomic_layers"]
    assert sorted(d["analysis_type"] for d in layers) == ["copy_number_variant", "mitochondrial"]


def test_a_layer_stored_after_approval_does_not_break_the_seal_or_enter_the_report(dao, conn, world, seen, org_a, interp_r):
    _store(dao, conn, org_a, interp_r, "mitochondrial")
    report = _approved(dao, world)
    _store(dao, conn, org_a, interp_r, "rna")
    assert dao.verify_report_integrity(world["approver"], report) is True
    dao.finalise_report(world["approver"], report)
    assert [d["analysis_type"] for d in seen.calls[0]["genomic_layers"]] == ["mitochondrial"]


def test_a_report_with_no_layer_documents_is_sealed_as_before(dao, conn, world, seen):
    report = _approved(dao, world)
    assert dao.verify_report_integrity(world["approver"], report) is True
    dao.finalise_report(world["approver"], report)
    assert "genomic_layers" not in seen.calls[0]


def test_every_known_layer_name_is_one_the_validator_accepts():
    assert "mitochondrial" in ANALYSIS_TYPES and "rna" in ANALYSIS_TYPES and "copy_number_variant" in ANALYSIS_TYPES
