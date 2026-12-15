"""
Founder decisions RPT-06, RPT-21, RPT-11 and RPT-01 (migrations 0014, 0015, 0016), on a real database with real roles:

  RPT-06  an OPEN clinical disagreement blocks approval until it is acknowledged and resolved
  RPT-21  an Approver returns a report under review to the Interpreter with reasons and corrections; the revised report is
          reviewed again; the whole history is kept
  RPT-11  a tracked worklist of retraction notifications: delivery, acknowledgement, completion
  RPT-01  the server verifies, before accepting a sign-off, that the document it was prepared from is the document the
          server stores; and it stores the hashes of the files presented

The tables these use are created by `clinical/schema.sql` (a fresh database) and by migrations 0014 to 0016 (an upgrade).
"""

import importlib.util
import pathlib

import pytest

from clinical.tests.panel_fixture import FIXTURE_PANEL_GENE

from clinical.data_access import (
    AuthorizationError,
    NotFoundError,
    OpenDisagreementError,
    ReportBindingMismatchError,
    TwoPersonApprovalError,
)
from clinical.report_binding import binding_document, document_binding_sha256
from clinical.tests.test_phase_6_approval_release import (  # noqa: F401  (fixtures)
    _make_interpretation,
    conn,
    dao,
    interp_a,
    org_a,
    session_a,
)

ROOT = pathlib.Path(__file__).resolve().parents[2]
BASIS = "Board-certified clinical geneticist, licence #W-001"


# QA round 1: a 'disagree' claim must name, in the renderer's chrom:pos:ref>alt grammar, a variant the
# interpretation's document holds with a classification to disagree with. `interp_a`'s document is empty
# (the RPT-01 tests below pin its hash), so the RPT-06 disagreement tests use this interpretation instead.
DISAGREEABLE_DOCUMENT = {
    "variants": [
        {
            "variant": {"chrom": chrom, "pos": pos, "ref": ref, "alt": alt},
            "candidate_interpretation": {"acmg_classification": {"classification": "Pathogenic"}},
            "interpretation_result": {"gene_symbol": FIXTURE_PANEL_GENE},  # owner rule: in the ordered panel
        }
        for chrom, pos, ref, alt in (("17", 43106534, "C", "A"), ("17", 1, "A", "C"))
    ]
}


@pytest.fixture
def interp_v(dao, conn, session_a):
    return _make_interpretation(dao, conn, session_a, run_document=DISAGREEABLE_DOCUMENT)


def _user(dao, admin, org_id, email, *roles):
    user_id = dao.create_user(org_id, email, "password")
    for role in roles:
        dao.assign_role(admin, user_id, role, basis=BASIS if role == "Approver" else None)
    return dao.login(email, org_id, "password")


@pytest.fixture
def people(dao, session_a, org_a):
    return {
        "interpreter": _user(dao, session_a, org_a, "interp@w.test", "Interpreter"),
        "approver": _user(dao, session_a, org_a, "approver1@w.test", "Approver"),
        "approver2": _user(dao, session_a, org_a, "approver2@w.test", "Approver"),
        "both": _user(dao, session_a, org_a, "both@w.test", "Interpreter", "Approver"),
        "auditor": _user(dao, session_a, org_a, "auditor@w.test", "Auditor"),
    }


def _state(conn, report_id):
    with conn.cursor() as cur:
        cur.execute("SELECT state FROM reports WHERE id = %s", (report_id,))
        value = cur.fetchone()[0]
    conn.commit()
    return value


def _claim_ids(conn, report_id, claim_type="disagree"):
    with conn.cursor() as cur:
        cur.execute("SELECT id FROM reviewer_claims WHERE report_id = %s AND claim_type = %s", (report_id, claim_type))
        rows = [r[0] for r in cur.fetchall()]
    conn.commit()
    return rows


def _submitted_with_disagreement(dao, conn, interpreter, interp):
    report_id = dao.create_report(interpreter, interp)
    dao.record_disagreement_claim(interpreter, interp, report_id, "17:43106534:C>A", "Likely Benign", "frequency")
    dao.submit_for_review(interpreter, report_id)
    return report_id, _claim_ids(conn, report_id)[0]


def _submitted_clean(dao, interpreter, interp):
    report_id = dao.create_report(interpreter, interp)
    dao.record_sole_signatory_claim(interpreter, interp, report_id, "Reviewed and concur.")
    dao.submit_for_review(interpreter, report_id)
    return report_id


# ── RPT-06 ──


def test_an_open_disagreement_blocks_approval_and_changes_nothing(dao, conn, people, interp_v):
    report_id, _claim = _submitted_with_disagreement(dao, conn, people["interpreter"], interp_v)
    with pytest.raises(OpenDisagreementError, match="1 open clinical disagreement"):
        dao.approve_report(people["approver"], report_id)
    assert _state(conn, report_id) == "under_review"
    (open_one,) = dao.list_open_disagreements(people["approver"], report_id)
    assert open_one["acknowledged"] is False


def test_acknowledging_alone_does_not_unblock_and_resolving_needs_the_acknowledgement_first(
    dao, conn, people, interp_v
):
    report_id, claim = _submitted_with_disagreement(dao, conn, people["interpreter"], interp_v)
    with pytest.raises(ValueError, match="acknowledged before"):
        dao.resolve_disagreement(people["approver"], claim, "claim_rejected", "no")
    dao.acknowledge_disagreement(people["approver"], claim, "Read it.")
    with pytest.raises(OpenDisagreementError):
        dao.approve_report(people["approver2"], report_id)
    with pytest.raises(ValueError, match="already acknowledged"):
        dao.acknowledge_disagreement(people["approver"], claim, "again")
    assert dao.list_open_disagreements(people["approver"], report_id)[0]["acknowledged"] is True


def test_acknowledged_and_resolved_then_a_separate_approver_can_approve_and_the_history_is_kept(
    dao, conn, people, interp_v
):
    report_id, claim = _submitted_with_disagreement(dao, conn, people["interpreter"], interp_v)
    dao.acknowledge_disagreement(people["approver"], claim, "Read the disagreement.")
    dao.resolve_disagreement(people["approver"], claim, "claim_rejected", "Frequency data do not support the change.")
    assert dao.list_open_disagreements(people["approver"], report_id) == []
    dao.approve_report(people["approver2"], report_id)
    assert _state(conn, report_id) == "approved"
    assert dao.verify_report_integrity(people["approver2"], report_id) is True
    history = dao.get_report_review_history(people["auditor"], report_id)
    assert [r["action"] for r in history["resolutions"]] == ["acknowledged", "resolved"]
    assert history["resolutions"][1]["outcome"] == "claim_rejected"
    # The reviewers' own claims are in the history too (the staff console's History tab lists them): the disagreement is there.
    assert claim in [c["id"] for c in history["claims"]]
    assert "disagree" in [c["claim_type"] for c in history["claims"]]
    assert _claim_ids(conn, report_id) == [claim], "the claim itself is never touched"


def test_the_author_cannot_acknowledge_or_resolve_their_own_disagreement(dao, conn, people, interp_v):
    both = people["both"]
    report_id = dao.create_report(both, interp_v)
    dao.record_disagreement_claim(both, interp_v, report_id, "17:1:A>C", "Likely Benign", "frequency")
    dao.submit_for_review(both, report_id)
    (claim,) = _claim_ids(conn, report_id)
    with pytest.raises(TwoPersonApprovalError):
        dao.acknowledge_disagreement(both, claim, "I read mine")
    with pytest.raises(TwoPersonApprovalError):
        dao.resolve_disagreement(both, claim, "claim_withdrawn", "mine")


def test_the_roles_and_the_vocabulary_are_enforced(dao, conn, people, interp_v):
    report_id, claim = _submitted_with_disagreement(dao, conn, people["interpreter"], interp_v)
    with pytest.raises(AuthorizationError):
        dao.acknowledge_disagreement(people["interpreter"], claim, "x")
    with pytest.raises(AuthorizationError):
        dao.acknowledge_disagreement(people["auditor"], claim, "x")
    dao.acknowledge_disagreement(people["approver"], claim, "ok")
    with pytest.raises(ValueError, match="outcome"):
        dao.resolve_disagreement(people["approver"], claim, "whatever", "x")
    with pytest.raises(ValueError, match="note"):
        dao.resolve_disagreement(people["approver"], claim, "claim_upheld", "   ")
    with pytest.raises(NotFoundError):
        dao.acknowledge_disagreement(people["approver"], __import__("uuid").uuid4(), "x")


def test_a_report_with_no_disagreement_is_not_affected(dao, conn, people, interp_a):
    report_id = _submitted_clean(dao, people["interpreter"], interp_a)
    dao.approve_report(people["approver"], report_id)
    assert _state(conn, report_id) == "approved"


# ── RPT-21 ──


def test_an_approver_returns_a_report_with_reasons_and_the_history_is_kept(dao, conn, people, interp_a):
    report_id = _submitted_clean(dao, people["interpreter"], interp_a)
    return_id = dao.return_report(
        people["approver"], report_id, "Variant table incomplete.", "Add the segregation data."
    )
    assert _state(conn, report_id) == "returned"
    (entry,) = dao.get_report_review_history(people["interpreter"], report_id)["returns"]
    assert entry["id"] == return_id and entry["reason"] == "Variant table incomplete."
    assert entry["required_corrections"] == "Add the segregation data."
    assert entry["returned_by"] == people["approver"].user_id


def test_a_return_needs_both_a_reason_and_corrections_and_an_approver_and_a_report_under_review(
    dao, conn, people, interp_a
):
    report_id = _submitted_clean(dao, people["interpreter"], interp_a)
    with pytest.raises(ValueError, match="reason"):
        dao.return_report(people["approver"], report_id, "  ", "fix it")
    with pytest.raises(ValueError, match="corrections"):
        dao.return_report(people["approver"], report_id, "why", "")
    with pytest.raises(AuthorizationError):
        dao.return_report(people["interpreter"], report_id, "why", "fix")
    draft = dao.create_report(people["interpreter"], interp_a)
    with pytest.raises(ValueError, match="under review"):
        dao.return_report(people["approver"], draft, "why", "fix")
    assert _state(conn, report_id) == "under_review"


def test_a_returned_report_must_be_revised_then_is_reviewed_again_and_can_be_returned_twice(
    dao, conn, people, interp_a
):
    interpreter = people["interpreter"]
    report_id = _submitted_clean(dao, interpreter, interp_a)
    dao.return_report(people["approver"], report_id, "first reason", "first corrections")
    with pytest.raises(ValueError, match="revised"):
        dao.submit_for_review(interpreter, report_id)  # nothing was changed since the return
    dao.record_sole_signatory_claim(interpreter, interp_a, report_id, "Added the segregation data.")
    dao.submit_for_review(interpreter, report_id)
    assert _state(conn, report_id) == "under_review"
    dao.return_report(people["approver2"], report_id, "second reason", "second corrections")
    dao.record_sole_signatory_claim(interpreter, interp_a, report_id, "Addressed the second round.")
    dao.submit_for_review(interpreter, report_id)
    dao.approve_report(people["approver"], report_id)
    assert _state(conn, report_id) == "approved"
    assert dao.verify_report_integrity(people["approver"], report_id) is True
    history = dao.get_report_review_history(people["auditor"], report_id)["returns"]
    assert [h["reason"] for h in history] == ["first reason", "second reason"]


def test_a_returned_report_cannot_be_approved_directly(dao, conn, people, interp_a):
    report_id = _submitted_clean(dao, people["interpreter"], interp_a)
    dao.return_report(people["approver"], report_id, "why", "fix")
    with pytest.raises(ValueError, match="under_review"):
        dao.approve_report(people["approver2"], report_id)


# ── RPT-11 ──


def _retracted_report_with_debt(dao, conn, people, interp_a):
    report_id = _submitted_clean(dao, people["interpreter"], interp_a)
    dao.approve_report(people["approver"], report_id)
    dao._release_report(people["approver"], report_id, consumer="LIMS", actor_id=people["approver"].user_id)
    dao.retract_report(people["approver2"], report_id, "wrong sample identified")
    return report_id


def test_a_retraction_puts_the_consumer_on_the_worklist_with_the_whole_lifecycle_tracked(dao, conn, people, interp_a):
    report_id = _retracted_report_with_debt(dao, conn, people, interp_a)
    (row,) = dao.list_retraction_notifications(people["auditor"])
    assert row["report_id"] == report_id and row["consumer"] == "LIMS" and row["state"] == "owed"
    nid = row["notification_id"]
    with pytest.raises(ValueError, match="delivered before"):
        dao.record_retraction_notification_event(people["approver"], nid, "acknowledged")
    dao.record_retraction_notification_event(people["approver"], nid, "delivered", "emailed the LIMS contact")
    with pytest.raises(ValueError, match="already recorded as delivered"):
        dao.record_retraction_notification_event(people["approver"], nid, "delivered")
    assert dao.list_retraction_notifications(people["auditor"])[0]["state"] == "delivered"
    # RPT-13 (c): a 'delivered' or 'acknowledged' record now needs a note saying how and to whom (a bare click cannot close the loop)
    with pytest.raises(ValueError, match="note is required"):
        dao.record_retraction_notification_event(people["approver"], nid, "acknowledged")
    dao.record_retraction_notification_event(people["approver"], nid, "acknowledged", "LIMS contact confirmed by telephone")
    assert dao.list_retraction_notifications(people["auditor"], state="acknowledged")[0]["acknowledged_at"] is not None
    dao.record_retraction_notification_event(people["approver"], nid, "completed", "LIMS record corrected")
    assert dao.list_retraction_notifications(people["auditor"]) == [], "completed debts leave the OPEN worklist"
    (done,) = dao.list_retraction_notifications(people["auditor"], state="all")
    assert done["state"] == "completed" and done["delivered_at"] <= done["acknowledged_at"] <= done["completed_at"]


def test_the_worklist_enforces_roles_vocabulary_and_paging(dao, conn, people, interp_a):
    _retracted_report_with_debt(dao, conn, people, interp_a)
    nid = dao.list_retraction_notifications(people["auditor"])[0]["notification_id"]
    with pytest.raises(AuthorizationError):
        dao.list_retraction_notifications(people["interpreter"])
    with pytest.raises(AuthorizationError):
        dao.record_retraction_notification_event(people["auditor"], nid, "delivered")  # read-only role
    with pytest.raises(ValueError, match="event"):
        dao.record_retraction_notification_event(people["approver"], nid, "shrugged")
    with pytest.raises(ValueError, match="state"):
        dao.list_retraction_notifications(people["auditor"], state="bogus")
    with pytest.raises(ValueError, match="limit"):
        dao.list_retraction_notifications(people["auditor"], limit=0)
    with pytest.raises(NotFoundError):
        dao.record_retraction_notification_event(people["approver"], __import__("uuid").uuid4(), "delivered")


# ── RPT-01 ──

DOCUMENT = {
    "assembly": "GRCh38",
    "variants": [
        {
            "variant": {"chrom": "17", "pos": 1},
            "candidate_interpretation": {"acmg_classification": {"classification": "Pathogenic"}},
        }
    ],
}


def test_the_binding_hash_ignores_only_what_a_signoff_or_an_override_adds():
    clean = document_binding_sha256(DOCUMENT)
    signed = {**DOCUMENT, "review_status": "reviewed", "reviewed_by": "Dr X", "reviewed_at": "t", "content_hash": "h"}
    overridden = {
        **DOCUMENT,
        "variants": [
            {
                **DOCUMENT["variants"][0],
                "overrides": [{"new_classification": "Likely Benign"}],
                "candidate_interpretation": {
                    "acmg_classification": {"classification": "Pathogenic", "clinician_override": {"x": 1}}
                },
            }
        ],
    }
    assert document_binding_sha256(signed) == clean == document_binding_sha256(overridden)
    changed = {**DOCUMENT, "assembly": "GRCh37"}
    assert document_binding_sha256(changed) != clean
    assert binding_document(signed) == DOCUMENT


def test_the_tool_side_copy_of_the_hash_function_gives_the_same_answers():
    spec = importlib.util.spec_from_file_location(
        "tool_report_binding", ROOT / "geper" / "review" / "report_binding.py"
    )
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    for document in (DOCUMENT, {}, {"variants": []}, {**DOCUMENT, "n": [1.5, "é", None, {"b": 1, "a": 2}]}):
        assert tool.document_binding_sha256(document) == document_binding_sha256(document)


def test_a_signoff_presenting_the_right_document_is_accepted_and_a_wrong_one_is_refused_before_anything_is_written(
    dao, conn, people, interp_a
):
    report_id = _submitted_clean(dao, people["interpreter"], interp_a)
    right = dao.get_report_document_sha256(people["approver"], report_id)
    assert right == document_binding_sha256({"variants": []})
    with pytest.raises(ReportBindingMismatchError):
        dao.approve_report(people["approver"], report_id, document_sha256="0" * 64)
    with pytest.raises(ReportBindingMismatchError):
        dao.approve_report(people["approver"], report_id, document_sha256="not a hash")
    assert _state(conn, report_id) == "under_review"
    dao.approve_report(people["approver"], report_id, document_sha256=right.upper())
    assert _state(conn, report_id) == "approved"


def test_the_presented_artifacts_are_recorded_once_by_the_signing_approver_and_can_be_verified(
    dao, conn, people, interp_a
):
    report_id = _submitted_clean(dao, people["interpreter"], interp_a)
    document = dao.get_report_document_sha256(people["approver"], report_id)
    dao.approve_report(people["approver"], report_id, document_sha256=document)
    hashes = {"results_json_sha256": "a" * 64, "full_pdf_sha256": "b" * 64, "short_pdf_sha256": "c" * 64}
    assert dao.verify_presented_artifacts(people["approver"], report_id, full_pdf_sha256="b" * 64)["recorded"] is False
    with pytest.raises(AuthorizationError):  # another Approver did not sign it
        dao.record_presented_artifacts(people["approver2"], report_id, document_sha256=document, **hashes)
    with pytest.raises(ReportBindingMismatchError):
        dao.record_presented_artifacts(people["approver"], report_id, document_sha256="1" * 64, **hashes)
    with pytest.raises(ValueError, match="SHA-256"):
        dao.record_presented_artifacts(
            people["approver"], report_id, document_sha256=document, **{**hashes, "full_pdf_sha256": "zz"}
        )
    dao.record_presented_artifacts(people["approver"], report_id, document_sha256=document, **hashes)
    with pytest.raises(ValueError, match="already recorded"):
        dao.record_presented_artifacts(people["approver"], report_id, document_sha256=document, **hashes)
    ok = dao.verify_presented_artifacts(people["auditor"], report_id, **hashes)
    assert ok == {"recorded": True, "matches": {k: True for k in hashes}, "all_match": True}
    bad = dao.verify_presented_artifacts(people["auditor"], report_id, full_pdf_sha256="d" * 64)
    assert bad["recorded"] is True and bad["all_match"] is False and bad["matches"] == {"full_pdf_sha256": False}


def test_presented_artifacts_cannot_be_recorded_before_approval(dao, people, interp_a):
    report_id = _submitted_clean(dao, people["interpreter"], interp_a)
    with pytest.raises(ValueError, match="after approval"):
        dao.record_presented_artifacts(
            people["approver"],
            report_id,
            document_sha256=dao.get_report_document_sha256(people["approver"], report_id),
            results_json_sha256="a" * 64,
            full_pdf_sha256="b" * 64,
            short_pdf_sha256="c" * 64,
        )


# pytest fixtures are imported from the module that defines them (the repo-wide idiom): F811 is the idiom, not a defect.
# ruff: noqa: F811
