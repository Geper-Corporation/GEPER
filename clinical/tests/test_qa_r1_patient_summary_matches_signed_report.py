"""
QA round 1: the sealed patient summary must not say something the signed report does not.

1. An Approver-upheld disagreement changes the small-variant classification in the signed PDF; the summary's fixed sentences
   cannot describe that change, so the small-variant line is shown as "your doctor is reviewing this result" (owner rule) instead of repeating the engine.
2. Once a report is approved, the summary is built from the layer documents live at approval, as the seal and the PDF are.
"""
# ruff: noqa: F811,F401
import clinical.tests.test_w136_trends_retraction as w136
from clinical.tests.panel_fixture import FIXTURE_PANEL_GENE
from clinical.tests.second_approver import second_approver
from clinical.tests.test_genomic_result_storage import _layer_document
from clinical.tests.test_patient_report_summary import _one
from clinical.tests.test_w136_trends_retraction import (
    PASSWORD,
    _pipeline,
    _sign_and_submit,
    client,
    clinical_dsn,
    conn,
    dao,
    reset_the_login_throttle,
    vcf,
    world,
)
from shared import genomic_result as gr

# The same document as w136's, with the variant in the nested shape the final renderer reads, so the disagreement names a
# variant the document really contains.
DOCUMENT = {
    "variants": [
        {
            "variant": {"chrom": "1", "pos": 1000, "ref": "A", "alt": "T"},
            "candidate_interpretation": {"acmg_classification": {"classification": "Pathogenic"}},
            "interpretation_result": {"gene_symbol": FIXTURE_PANEL_GENE},  # owner rule: in the ordered panel
        }
    ],
    "model_version": "qa-r1",
    "run_complete": True,
}


def _run_of(conn, ids):
    sql = (
        "SELECT v.sequencing_run_id FROM interpretations i JOIN vcfs v ON v.org_id = i.org_id AND v.id = i.vcf_id "
        "WHERE i.id = %s"
    )
    return _one(conn, sql, (ids["interpretation_id"],))[0]


def _small_variant(body):
    return [i for i in body["items"] if i["analysis_type"] == "small_variant"][0]


def test_an_upheld_downgrade_withholds_the_small_variant_line(dao, conn, world, vcf, monkeypatch):
    monkeypatch.setattr(w136, "RUN_DOCUMENT", DOCUMENT)
    org = world["a"]
    staff = org["staff"]
    ids = _pipeline(dao, org, org["first_patient"], vcf, "draft")
    conn.commit()
    finding = {
        "finding_id": "f1",
        "locus": {"gene": FIXTURE_PANEL_GENE},  # owner rule: a layer finding the summary states names a panel gene
        "call_status": gr.CALL_DETECTED,
        "interpretation": {"category": gr.CATEGORY_POSITIVE, "scheme": "ACMG/AMP 2015"},
    }
    doc = _layer_document("small_variant", str(ids["sample_id"]), findings=[finding])
    assert doc["section_state"] == "positive"
    dao.record_genomic_result_documents(dao._create_system_session(org["org_id"]), _run_of(conn, ids), [doc])
    conn.commit()
    claim = dao.record_disagreement_claim(
        staff, ids["interpretation_id"], ids["report_id"], "1:1000:A>T", "Benign", "population frequency rules this out"
    )
    dao.submit_for_review(staff, ids["report_id"])
    conn.commit()
    # before the claim is upheld the engine's state is what the report says
    assert _small_variant(dao.get_report_patient_summary(staff, ids["report_id"])["body"])["state"] == "positive"
    approver = second_approver(dao, org)
    dao.acknowledge_disagreement(approver, claim, "read")
    dao.resolve_disagreement(approver, claim, "claim_upheld", "agreed: benign")
    dao.approve_report(approver, ids["report_id"])
    conn.commit()
    sealed = dao.seal_patient_summary(approver, ids["report_id"])
    conn.commit()
    assert _small_variant(sealed["body"])["state"] == "doctor_review"


def test_a_rejected_disagreement_leaves_the_engine_state(dao, conn, world, vcf, monkeypatch):
    monkeypatch.setattr(w136, "RUN_DOCUMENT", DOCUMENT)
    org = world["a"]
    staff = org["staff"]
    ids = _pipeline(dao, org, org["first_patient"], vcf, "draft")
    conn.commit()
    finding = {
        "finding_id": "f1",
        "locus": {"gene": FIXTURE_PANEL_GENE},  # owner rule: a layer finding the summary states names a panel gene
        "call_status": gr.CALL_DETECTED,
        "interpretation": {"category": gr.CATEGORY_POSITIVE, "scheme": "ACMG/AMP 2015"},
    }
    doc = _layer_document("small_variant", str(ids["sample_id"]), findings=[finding])
    dao.record_genomic_result_documents(dao._create_system_session(org["org_id"]), _run_of(conn, ids), [doc])
    conn.commit()
    claim = dao.record_disagreement_claim(
        staff, ids["interpretation_id"], ids["report_id"], "1:1000:A>T", "Benign", "population frequency rules this out"
    )
    dao.submit_for_review(staff, ids["report_id"])
    conn.commit()
    approver = second_approver(dao, org)
    dao.acknowledge_disagreement(approver, claim, "read")
    dao.resolve_disagreement(approver, claim, "claim_rejected", "the engine is right")
    dao.approve_report(approver, ids["report_id"])
    conn.commit()
    assert _small_variant(dao.seal_patient_summary(approver, ids["report_id"])["body"])["state"] == "positive"


def test_a_layer_document_recorded_after_approval_is_not_in_the_summary(dao, conn, world, vcf):
    org = world["a"]
    ids = _pipeline(dao, org, org["first_patient"], vcf, "draft")
    conn.commit()
    run = _run_of(conn, ids)
    dao.record_genomic_result_documents(
        dao._create_system_session(org["org_id"]), run, [_layer_document("small_variant", str(ids["sample_id"]))]
    )
    conn.commit()
    _sign_and_submit(dao, org["staff"], ids["interpretation_id"], ids["report_id"])
    conn.commit()
    approver = second_approver(dao, org)
    dao.approve_report(approver, ids["report_id"])
    conn.commit()
    dao.record_genomic_result_documents(
        dao._create_system_session(org["org_id"]), run, [_layer_document("copy_number_variant", str(ids["sample_id"]))]
    )
    conn.commit()
    sealed = dao.seal_patient_summary(approver, ids["report_id"])
    conn.commit()
    assert [i["analysis_type"] for i in sealed["body"]["items"]] == ["small_variant"]
