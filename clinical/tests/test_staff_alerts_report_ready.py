# ruff: noqa: F811  (fixtures are imported from test_phase_6_submit_for_review and re-used as parameters)
"""STAFF ALERTS (migration 0056): a report submitted for sign-off tells the organisation's Approvers, never the Interpreter who submitted
it; a report returned and submitted again tells them again, once; another organisation hears nothing. Real database, the real writers."""

from __future__ import annotations

from clinical import staff_alerts as sa
from clinical.tests.test_phase_6_submit_for_review import (  # noqa: F401  (fixtures are used by name)
    _add_claim,
    _role_session,
    approver_a,
    conn,
    dao,
    draft_report_a,
    interp_a,
    interpreter_a,
    org_a,
    org_b,
    session_a,
    session_b,
)


def _ready(conn, org_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT recipient_user_id, subject_type, subject_id, occurrence FROM staff_alerts WHERE org_id = %s AND kind = 'report_ready' "
            "ORDER BY occurrence, recipient_user_id",
            (org_id,),
        )
        rows = cur.fetchall()
    conn.commit()
    return rows


def test_the_approvers_hear_it_and_not_the_submitter(dao, conn, org_a, org_b, session_a, session_b, interpreter_a, approver_a, interp_a, draft_report_a):
    both = _role_session(dao, session_a, org_a, "interp-approver@org-a.test", "Interpreter")
    dao.assign_role(session_a, both.user_id, "Approver", basis="Test fixture role grant")
    _add_claim(dao, session_a, interp_a, draft_report_a, session_a.user_id)
    dao.submit_for_review(both, draft_report_a)
    # the Approver is told; the submitter holds Approver too and is not; the Interpreter-only account is not
    assert _ready(conn, org_a) == [(approver_a.user_id, "report", draft_report_a, 1)]
    assert _ready(conn, org_b) == []


def test_a_returned_report_submitted_again_is_ready_a_second_time(
    dao, conn, org_a, session_a, interpreter_a, approver_a, interp_a, draft_report_a
):
    _add_claim(dao, session_a, interp_a, draft_report_a, session_a.user_id)
    dao.submit_for_review(interpreter_a, draft_report_a)
    dao.return_report(approver_a, draft_report_a, "Wording of the summary", "Rewrite the summary line")
    _add_claim(dao, session_a, interp_a, draft_report_a, session_a.user_id)
    dao.submit_for_review(interpreter_a, draft_report_a)
    assert [(r[0], r[3]) for r in _ready(conn, org_a)] == [
        (approver_a.user_id, 1),
        (approver_a.user_id, 2),
    ]
    listed = dao.list_received_staff_alerts(approver_a)
    assert listed["unread"] == 2 and {a["kind"] for a in listed["alerts"]} == {sa.REPORT_READY}
