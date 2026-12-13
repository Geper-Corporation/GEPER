"""
D8 addition (founder decision 2026-12-13): a doctor's override is carried into a corrected report, flagged so the approver
confirms it again.

An override is an UPHELD 'disagree' claim (RPT-06). When an Approver opens a corrected report (`create_amendment`), every
upheld disagreement in force on the version being corrected is recorded again on the correction as an OPEN disagreement, by
its original author, with the same variant, classification and reason, and marked in `evidence_json -> 'carried_over'`.
Being open, it blocks approval of the correction until an Approver other than its author acknowledges and resolves it again.
"""

import pytest

from clinical.data_access import OpenDisagreementError
from clinical.tests.test_phase_6_approval_release import (  # noqa: F401  (fixtures)
    conn,
    dao,
    interp_a,
    org_a,
    session_a,
)
from clinical.tests.test_stab_overnight_report_workflow import (  # noqa: F401  (fixtures)
    _claim_ids,
    _state,
    interp_v,
    people,
)

VARIANT = "17:43106534:C>A"


def _approved_with_override(dao, conn, people, interp, outcome="claim_upheld"):
    report_id = dao.create_report(people["interpreter"], interp)
    dao.record_disagreement_claim(people["interpreter"], interp, report_id, VARIANT, "Likely Benign", "population frequency")
    dao.submit_for_review(people["interpreter"], report_id)
    (claim,) = _claim_ids(conn, report_id)
    dao.acknowledge_disagreement(people["approver"], claim, "Read it.")
    dao.resolve_disagreement(people["approver"], claim, outcome, "The frequency data support it.")
    dao.approve_report(people["approver2"], report_id)
    return report_id, claim


def _correct(dao, people, report_id, who="approver"):
    amendment_report_id, _notification = dao.create_amendment(people[who], report_id, "Typo in the patient's name")
    return amendment_report_id


def test_an_upheld_override_is_carried_into_the_correction_as_an_open_flagged_disagreement(dao, conn, people, interp_v):
    report_id, claim = _approved_with_override(dao, conn, people, interp_v)
    correction = _correct(dao, people, report_id)

    (carried,) = dao.list_open_disagreements(people["approver2"], correction)
    assert carried["carried_over_from_claim_id"] == str(claim)
    assert carried["variant_key"] == VARIANT and carried["classification"] == "Likely Benign"
    assert carried["raised_by"] == people["interpreter"].user_id  # still the doctor who made the override
    assert carried["acknowledged"] is False
    # the original is not touched: its seal still verifies and it has no open disagreement
    assert dao.verify_report_integrity(people["approver2"], report_id) is True
    assert dao.list_open_disagreements(people["approver2"], report_id) == []


def test_a_rejected_disagreement_is_not_carried(dao, conn, people, interp_v):
    report_id, _claim = _approved_with_override(dao, conn, people, interp_v, outcome="claim_rejected")
    correction = _correct(dao, people, report_id)
    assert dao.list_open_disagreements(people["approver2"], correction) == []
    assert _claim_ids(conn, correction) == []


def test_the_correction_cannot_be_approved_until_the_override_is_confirmed_again(dao, conn, people, interp_v):
    report_id, _claim = _approved_with_override(dao, conn, people, interp_v)
    correction = _correct(dao, people, report_id)
    dao.record_sole_signatory_claim(people["interpreter"], interp_v, correction, "Reviewed the corrected report.")
    dao.submit_for_review(people["interpreter"], correction)
    with pytest.raises(OpenDisagreementError, match="1 open clinical disagreement"):
        dao.approve_report(people["approver2"], correction)

    (carried,) = dao.list_open_disagreements(people["approver2"], correction)
    dao.acknowledge_disagreement(people["approver2"], carried["claim_id"], "Checked the override again.")
    dao.resolve_disagreement(people["approver2"], carried["claim_id"], "claim_upheld", "Still supported.")
    dao.approve_report(people["approver2"], correction)
    assert _state(conn, correction) == "approved"
    assert dao.verify_report_integrity(people["approver2"], correction) is True


def test_the_carried_mark_is_on_the_claim_the_reviewer_reads(dao, conn, people, interp_v):
    report_id, claim = _approved_with_override(dao, conn, people, interp_v)
    correction = _correct(dao, people, report_id)
    (read,) = dao.get_reviewer_claims(people["approver2"], correction)
    assert read["claim_type"] == "disagree"
    assert read["evidence_json"] == {"carried_over": {"from_claim_id": str(claim), "from_report_id": str(report_id)}}


def test_a_second_correction_carries_from_the_first_once_it_is_approved(dao, conn, people, interp_v):
    report_id, _claim = _approved_with_override(dao, conn, people, interp_v)
    first = _correct(dao, people, report_id)
    dao.record_sole_signatory_claim(people["interpreter"], interp_v, first, "Reviewed the corrected report.")
    dao.submit_for_review(people["interpreter"], first)
    (carried,) = dao.list_open_disagreements(people["approver2"], first)
    dao.acknowledge_disagreement(people["approver2"], carried["claim_id"], "Checked again.")
    dao.resolve_disagreement(people["approver2"], carried["claim_id"], "claim_upheld", "Still supported.")
    dao.approve_report(people["approver2"], first)

    second = _correct(dao, people, report_id)
    (again,) = dao.list_open_disagreements(people["approver2"], second)
    assert again["carried_over_from_claim_id"] == str(carried["claim_id"])


# pytest fixtures are imported from the module that defines them (the repo-wide idiom): F811 is the idiom, not a defect.
# ruff: noqa: F811
