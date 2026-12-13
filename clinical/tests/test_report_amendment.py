"""
A corrected (amended) report over HTTP: `POST /review/reports/{report_id}/amendment`.

The route is one call to `DataAccess.create_amendment` (Approver; approved or released originals only). The original is never
changed. The amendment is a new draft on the same interpretation and goes through the SAME sign-off as any report:
concurrence (Interpreter) -> submission (Interpreter) -> approval (Approver, document hash + claims digest) -> release
(Approver). These tests drive that whole chain over HTTP with the helpers of test_w168_review_workflow.
"""

from __future__ import annotations

import uuid

from clinical.admin_endpoints import ADMIN_FORBIDDEN, ADMIN_NOT_FOUND
from clinical.tests import test_w168_review_workflow as _w168
from clinical.tests.test_w162_registration_and_consent import _account, _staff_cookie
from clinical.tests.test_w168_review_workflow import (
    ALL,
    MALFORMED,
    NOT_APPROVER,
    NOWHERE,
    _c,
    _cookie,
    _post,
    _rows,
    _sealed,
    approval_body,
    approved,
    concur,
    draft_report,
    state_of,
    under_review,
)

client = _w168.client
clinical_dsn = _w168.clinical_dsn
conn = _w168.conn
dao = _w168.dao
reader = _w168.reader
reset_the_login_throttle = _w168.reset_the_login_throttle
world = _w168.world

REASON = "Variant reclassified after new evidence; corrected interpretation follows"


def _amend(client, world, report_id, who="approver", reason=REASON, tag="a"):
    return _post(client, _cookie(client, world, who, tag), f"/review/reports/{report_id}/amendment", {"reason": reason})


def _released(client, world, reader, tmp_path, tag="a"):
    flow = approved(client, world, reader, tmp_path, tag)
    done = _post(client, _cookie(client, world, "approver", tag), f"/review/reports/{flow['report_id']}/release")
    assert done.status_code == 201, done.text
    return flow


def _state(report_id):
    return _rows("SELECT state FROM reports WHERE id = %s", (str(report_id),))[0][0]


class TestOpeningACorrectedReport:
    def test_an_approver_opens_a_draft_amendment_and_the_original_is_unchanged(self, client, world, reader, tmp_path):
        flow = approved(client, world, reader, tmp_path)
        original = flow["report_id"]
        before = _sealed(original)

        response = _amend(client, world, original)
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["original_report_id"] == original
        assert body["state"] == "draft"
        amendment = body["amendment_report_id"]
        assert amendment != original
        assert _state(amendment) == "draft"
        assert _sealed(original) == before  # state, approver and sealed hash untouched

        link = _rows(
            "SELECT original_report_id, amendment_report_id, supersedes_amendment_id FROM amendments "
            "WHERE amendment_report_id = %s",
            (amendment,),
        )
        assert [(str(a), str(b), c) for a, b, c in link] == [(original, amendment, None)]
        same_interpretation = _rows(
            "SELECT count(DISTINCT interpretation_id) FROM reports WHERE id IN (%s, %s)", (original, amendment)
        )
        assert same_interpretation == [(1,)]
        notified = _rows(
            "SELECT delivered_to_role FROM amendment_notifications WHERE amendment_report_id = %s",
            (amendment,),
        )
        assert notified == [("ordering_clinician",)]

    def test_a_released_report_can_be_amended(self, client, world, reader, tmp_path):
        flow = _released(client, world, reader, tmp_path)
        response = _amend(client, world, flow["report_id"])
        assert response.status_code == 201, response.text
        assert _state(flow["report_id"]) == "released"

    def test_the_amendment_goes_through_the_same_sign_off_to_release(self, client, world, reader, tmp_path, dao, conn):
        flow = _released(client, world, reader, tmp_path)
        amendment = _amend(client, world, flow["report_id"]).json()["amendment_report_id"]
        amended = {**flow, "report_id": amendment}

        # The Approver who opened the amendment is its creator, so the existing rule (no approval by whoever prepared a
        # report) needs a SECOND Approver to sign it. That rule is the code's own; this route adds none.
        _account(dao, conn, world["a"]["org_id"], "approver2@a.example", ("Approver",))
        conn.commit()
        opener = _cookie(client, world, "approver")
        approver = _c(_staff_cookie(client, world["a"]["org_id"], "approver2@a.example"))
        # A draft cannot be approved or released before it is reviewed.
        assert _post(client, approver, f"/review/reports/{amendment}/release").status_code != 201
        assert concur(client, world, amended, reason="I read the corrected draft and concur").status_code == 201
        interpreter = _cookie(client, world, "interpreter")
        assert _post(client, interpreter, f"/review/reports/{amendment}/submission").status_code == 204
        assert _state(amendment) == "under_review"
        refused = _post(client, opener, f"/review/reports/{amendment}/approval", approval_body(amendment))
        assert refused.status_code == 403, refused.text
        done = _post(client, approver, f"/review/reports/{amendment}/approval", approval_body(amendment))
        assert done.status_code == 204, done.text
        released = _post(client, approver, f"/review/reports/{amendment}/release")
        assert released.status_code == 201, released.text
        assert _state(amendment) == "released"
        assert _state(flow["report_id"]) == "released"  # the original stays as it was

    def test_a_second_amendment_chains_off_the_first(self, client, world, reader, tmp_path):
        flow = approved(client, world, reader, tmp_path)
        first = _amend(client, world, flow["report_id"]).json()["amendment_report_id"]
        second = _amend(client, world, flow["report_id"], reason="A second correction").json()["amendment_report_id"]
        rows = dict(
            (str(a), b)
            for a, b in _rows(
                "SELECT amendment_report_id, supersedes_amendment_id FROM amendments WHERE original_report_id = %s",
                (flow["report_id"],),
            )
        )
        first_id = _rows("SELECT id FROM amendments WHERE amendment_report_id = %s", (first,))[0][0]
        assert rows[first] is None
        assert rows[second] == first_id


class TestWhoAndWhen:
    def test_only_an_approver_may_open_one(self, client, world, reader, tmp_path):
        flow = approved(client, world, reader, tmp_path)
        for who in NOT_APPROVER:
            response = _amend(client, world, flow["report_id"], who=who)
            assert response.status_code == 403, (who, response.text)
            assert response.json()["detail"] == ADMIN_FORBIDDEN
        assert _rows("SELECT count(*) FROM amendments WHERE original_report_id = %s", (flow["report_id"],)) == [(0,)]
        assert "approver" in ALL

    def test_a_draft_or_a_report_under_review_cannot_be_amended(self, client, world, reader, tmp_path):
        for flow in (
            draft_report(client, world, reader, tmp_path),
            under_review(client, world, reader, tmp_path),
        ):
            response = _amend(client, world, flow["report_id"])
            assert response.status_code == 400, response.text
            assert state_of(reader, world, flow) in ("draft", "under_review")

    def test_a_reason_is_required(self, client, world, reader, tmp_path):
        flow = approved(client, world, reader, tmp_path)
        assert _amend(client, world, flow["report_id"], reason="   ").status_code == 400
        approver = _cookie(client, world, "approver")
        path = f"/review/reports/{flow['report_id']}/amendment"
        assert _post(client, approver, path, {}).status_code == 422
        assert _post(client, approver, path, {"reason": "r", "state": "approved"}).status_code == 422
        assert _post(client, approver, path, {"reason": "x" * 100_000}).status_code == 400

    def test_unknown_malformed_and_other_organisation_reports_are_404(self, client, world, reader, tmp_path):
        for target in (NOWHERE, MALFORMED):
            response = _amend(client, world, target)
            assert response.status_code == 404, response.text
            assert response.json()["detail"] == ADMIN_NOT_FOUND
        flow_b = approved(client, world, reader, tmp_path, tag="b")
        assert _amend(client, world, flow_b["report_id"]).status_code == 404  # an approver of organisation a

    def test_the_gate_runs_before_the_identifier_is_judged(self, client, world):
        for target in (NOWHERE, MALFORMED):
            assert _amend(client, world, target, who="labtech").status_code == 403

    def test_no_session_is_401(self, client, world):
        assert _post(client, {}, f"/review/reports/{NOWHERE}/amendment", {"reason": "r"}).status_code == 401


class TestTheAuditRecord:
    def test_success_is_recorded_once_without_the_reason_text(self, client, world, reader, tmp_path):
        flow = approved(client, world, reader, tmp_path)
        amendment = _amend(client, world, flow["report_id"]).json()["amendment_report_id"]
        rows = _rows(
            "SELECT resource_id, details::text FROM audit_log WHERE action = 'amendment_created' AND outcome = 'success'"
        )
        assert [str(r[0]) for r in rows] == [amendment]
        assert REASON not in (rows[0][1] or "")

    def test_a_refused_attempt_is_recorded(self, client, world, reader, tmp_path):
        flow = approved(client, world, reader, tmp_path)
        assert _amend(client, world, flow["report_id"], who="interpreter").status_code == 403
        denied = _rows("SELECT count(*) FROM audit_log WHERE action = 'amendment_created' AND outcome = 'denied'")
        assert denied[0][0] >= 1
        assert uuid.UUID(flow["report_id"])


# ══════════════════════════════════════════════════════════════════════════════
# FOUNDER DECISION D8 (2026-12-12): the clinical sign-off rule for corrected reports
# ══════════════════════════════════════════════════════════════════════════════


def _second_approver(client, world, dao, conn, email="approver2@a.example"):
    user_id, _ = _account(dao, conn, world["a"]["org_id"], email, ("Approver",))
    # R10: a released report names its signing clinician, so the second Approver needs a recorded identity.
    dao.set_clinician_identity(
        world["a"]["admin"], user_id, full_name="Second Approver", registration_number="MCI-00002", hospital="Org A Hospital"
    )
    dao.set_clinician_identity(  # the original's signer, whom the correction's "amends" banner names
        world["a"]["admin"], world["a"]["approver_id"], full_name="First Approver", registration_number="MCI-00001",
        hospital="Org A Hospital",
    )
    conn.commit()
    return _c(_staff_cookie(client, world["a"]["org_id"], email))


def _released_correction(client, world, reader, tmp_path, dao, conn, reason=REASON):
    """An original released, then a correction opened, reviewed, approved by a SECOND Approver and released."""
    flow = _released(client, world, reader, tmp_path)
    amendment = _amend(client, world, flow["report_id"], reason=reason).json()["amendment_report_id"]
    amended = {**flow, "report_id": amendment}
    assert concur(client, world, amended, reason="I read the corrected draft and concur").status_code == 201
    assert _post(client, _cookie(client, world, "interpreter"), f"/review/reports/{amendment}/submission").status_code == 204
    second = _second_approver(client, world, dao, conn)
    assert _post(client, second, f"/review/reports/{amendment}/approval", approval_body(amendment)).status_code == 204
    assert _post(client, second, f"/review/reports/{amendment}/release").status_code == 201
    return flow, amendment


class TestD8WhoSigns:
    def test_neither_the_opener_nor_the_reviewer_who_made_the_change_can_approve_it(
        self, client, world, reader, tmp_path, dao, conn
    ):
        flow = approved(client, world, reader, tmp_path)
        amendment = _amend(client, world, flow["report_id"]).json()["amendment_report_id"]
        # A person holding both Interpreter and Approver records the review claim on the correction and submits it.
        both = "both@a.example"
        _account(dao, conn, world["a"]["org_id"], both, ("Interpreter", "Approver"))
        conn.commit()
        both_cookie = _c(_staff_cookie(client, world["a"]["org_id"], both))
        claim = _post(
            client,
            both_cookie,
            f"/review/reports/{amendment}/concurrence",
            {"interpretation_id": flow["interpretation_id"], "reason": "I corrected and concur"},
        )
        assert claim.status_code == 201, claim.text
        assert _post(client, both_cookie, f"/review/reports/{amendment}/submission").status_code == 204
        body = approval_body(amendment)
        assert _post(client, both_cookie, f"/review/reports/{amendment}/approval", body).status_code == 403  # made the change
        opener = _cookie(client, world, "approver")
        assert _post(client, opener, f"/review/reports/{amendment}/approval", body).status_code == 403  # opened it
        assert _state(amendment) == "under_review"
        second = _second_approver(client, world, dao, conn)
        assert _post(client, second, f"/review/reports/{amendment}/approval", body).status_code == 204  # someone else


class TestD8TheOriginalIsKeptMarkedAndLinked:
    def test_the_original_reads_as_replaced_and_points_at_the_correction(self, client, world, reader, tmp_path, dao, conn):
        flow, amendment = _released_correction(client, world, reader, tmp_path, dao, conn)
        original = flow["report_id"]
        assert _state(original) == "released"  # kept, never deleted
        approver = _cookie(client, world, "approver")
        revision = client.get(f"/review/reports/{original}/revision", cookies=approver)
        assert revision.status_code == 200, revision.text
        assert "superseded_by" in revision.json()["revision"], revision.text
        assert amendment in revision.text
        own = client.get(f"/review/reports/{amendment}/revision", cookies=approver)
        assert own.status_code == 200, own.text
        assert "amends" in own.json()["revision"], own.text
        reports = client.get(f"/clinic/orders/{flow['order_id']}/reports", cookies=_cookie(client, world, "orderer"))
        assert reports.status_code == 200, reports.text
        by_id = {r["report_id"]: r for r in reports.json()["reports"]}
        assert by_id[original]["superseded_by"] == amendment
        assert by_id[amendment]["kind"] == "amendment"

    def test_a_correction_still_in_draft_replaces_nothing(self, client, world, reader, tmp_path):
        flow = _released(client, world, reader, tmp_path)
        _amend(client, world, flow["report_id"])
        revision = client.get(f"/review/reports/{flow['report_id']}/revision", cookies=_cookie(client, world, "approver"))
        assert "superseded_by" not in revision.json()["revision"]


class TestD8TheOrderingDoctorIsTold:
    def test_the_notice_appears_only_once_the_correction_is_released(self, client, world, reader, tmp_path, dao, conn):
        orderer = _cookie(client, world, "orderer")
        flow = _released(client, world, reader, tmp_path)
        _amend(client, world, flow["report_id"])
        assert client.get("/clinic/corrected-reports", cookies=orderer).json()["items"] == []  # a draft is not available

        flow2, amendment = _released_correction(client, world, reader, tmp_path, dao, conn)
        page = client.get("/clinic/corrected-reports", cookies=orderer)
        assert page.status_code == 200, page.text
        items = page.json()["items"]
        assert [i["corrected_report_id"] for i in items] == [amendment]
        notice = items[0]
        assert notice["original_report_id"] == flow2["report_id"]
        assert notice["order_id"] == flow2["order_id"]
        assert notice["patient_id"] == str(world["a"]["patient"])
        assert notice["reason"] == REASON
        assert notice["released_at"] and notice["read"] is False

    def test_marking_it_read(self, client, world, reader, tmp_path, dao, conn):
        orderer = _cookie(client, world, "orderer")
        _released_correction(client, world, reader, tmp_path, dao, conn)
        notice = client.get("/clinic/corrected-reports", cookies=orderer).json()["items"][0]
        marked = _post(client, orderer, f"/clinic/corrected-reports/{notice['notification_id']}/read")
        assert marked.status_code == 204, marked.text
        assert client.get("/clinic/corrected-reports", cookies=orderer).json()["items"][0]["read"] is True
        assert client.get("/clinic/corrected-reports?unread_only=true", cookies=orderer).json()["items"] == []
        audit = _rows("SELECT count(*) FROM audit_log WHERE action = 'corrected_report_notice_marked_read' AND outcome = 'success'")
        assert audit == [(1,)]

    def test_another_clinician_does_not_see_or_mark_it(self, client, world, reader, tmp_path, dao, conn):
        _released_correction(client, world, reader, tmp_path, dao, conn)
        notice = client.get("/clinic/corrected-reports", cookies=_cookie(client, world, "orderer")).json()["items"][0]
        _account(dao, conn, world["a"]["org_id"], "orderer2@a.example", ("Orderer",))
        conn.commit()
        other = _c(_staff_cookie(client, world["a"]["org_id"], "orderer2@a.example"))
        assert client.get("/clinic/corrected-reports", cookies=other).json()["items"] == []
        refused = _post(client, other, f"/clinic/corrected-reports/{notice['notification_id']}/read")
        assert refused.status_code == 404 and refused.json()["detail"] == ADMIN_NOT_FOUND
        for target in (NOWHERE, MALFORMED):
            assert _post(client, other, f"/clinic/corrected-reports/{target}/read").status_code == 404

    def test_only_an_orderer_reads_the_notices(self, client, world):
        for who in ("labtech", "admin", "auditor", "interpreter", "approver", "nobody"):
            assert client.get("/clinic/corrected-reports", cookies=_cookie(client, world, who)).status_code == 403, who
            assert _post(client, _cookie(client, world, who), f"/clinic/corrected-reports/{NOWHERE}/read").status_code == 403
        assert client.get("/clinic/corrected-reports").status_code == 401
