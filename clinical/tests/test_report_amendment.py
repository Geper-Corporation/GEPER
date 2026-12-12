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
