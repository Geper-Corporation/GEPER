"""
QA-BUG-010 regression: a FAILED QC verdict is final. It can no longer be overwritten by a second `record_qc`; the only way to change it is a
reasoned correction REQUEST by a Lab technician and a DECISION by a different Approver who is also not the person who recorded the failure.

Before: `POST /lab/samples/{id}/qc` accepted failed -> passed from the same principal, with no second person and no trace of the original
verdict beyond the audit rows. Pinned here, at three layers (domain method, HTTP, database trigger): the flip is refused; the original verdict
is preserved on the sample and frozen in the request row; the two-person rule holds in the domain AND in the database; a rejection changes
nothing; there is one open request per sample; tenants cannot see or decide each other's requests; all three events are audited separately;
the migration is reversible (and refuses to be reversed while correction history exists).
"""

from __future__ import annotations

import pathlib
import uuid

import psycopg
import pytest

from clinical.data_access import (
    AuthorizationError,
    NotFoundError,
    QcCorrectionError,
    QcFailureIsFinalError,
    TwoPersonApprovalError,
)
from clinical.tests import test_w162_registration_and_consent as _w162
from clinical.tests.test_staff_read_endpoints import _cookie, _staff_cookie
from clinical.tests.test_w162_registration_and_consent import _account
from clinical.tests.test_w166_catalogue_and_orders import _make_test, _order_body

client = _w162.client
clinical_dsn = _w162.clinical_dsn
conn = _w162.conn
dao = _w162.dao
reader = _w162.reader
reset_the_login_throttle = _w162.reset_the_login_throttle
world = _w162.world

MIGRATIONS = pathlib.Path(__file__).resolve().parents[1]


def _w162_cookie_name():
    from clinical.tests.test_staff_read_endpoints import STAFF_COOKIE

    return STAFF_COOKIE


def _received_sample(client, world, tag="a"):
    test_id = _make_test(client, world, tag)
    order = client.post(
        "/clinic/orders", json=_order_body(world, tag, test_id), cookies=_cookie(client, world, "orderer", tag)
    )
    assert order.status_code == 201, order.text
    order_id = order.json()["order_id"]
    assert (
        client.post(f"/clinic/orders/{order_id}/placement", cookies=_cookie(client, world, "orderer", tag)).status_code
        == 204
    )
    sample = client.post(
        f"/lab/orders/{order_id}/samples", json={"sample_type": "blood"}, cookies=_cookie(client, world, "labtech", tag)
    )
    assert sample.status_code == 201, sample.text
    return uuid.UUID(sample.json()["sample_id"])


@pytest.fixture()
def failed(client, world, dao):
    """A received sample whose QC was recorded as FAILED by the world's Lab technician."""
    sample = _received_sample(client, world)
    dao.record_qc(world["a"]["labtech"], sample, "failed", "contaminated")
    return sample


def _sample(dao, session, sample):
    return dao.get_sample(session, sample)


def _audit_count(conn, action):
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM audit_log WHERE action = %s", (action,))
        return cur.fetchone()[0]


class TestTheFlipIsRefused:
    def test_record_qc_cannot_overwrite_a_failed_verdict(self, world, dao, failed):
        with pytest.raises(QcFailureIsFinalError):
            dao.record_qc(world["a"]["labtech"], failed, "passed", "looks fine now")
        row = _sample(dao, world["a"]["labtech"], failed)
        assert row["qc_status"] == "failed" and row["qc_reason"] == "contaminated"

    def test_a_failed_verdict_cannot_be_rewritten_even_as_failed(self, world, dao, failed):
        with pytest.raises(QcFailureIsFinalError):
            dao.record_qc(world["a"]["labtech"], failed, "failed", "a different reason")
        assert _sample(dao, world["a"]["labtech"], failed)["qc_reason"] == "contaminated"

    def test_the_http_flip_is_a_409_and_the_sample_stays_failed(self, client, world, dao, failed):
        response = client.post(
            f"/lab/samples/{failed}/qc",
            json={"qc_status": "passed", "qc_reason": "retry"},
            cookies=_cookie(client, world, "labtech"),
        )
        assert response.status_code == 409, response.text
        assert _sample(dao, world["a"]["labtech"], failed)["qc_status"] == "failed"

    def test_a_passed_verdict_can_still_be_recorded_and_re_recorded_before_any_failure(self, client, world, dao):
        sample = _received_sample(client, world)
        dao.record_qc(world["a"]["labtech"], sample, "passed", None)
        dao.record_qc(world["a"]["labtech"], sample, "failed", "found a problem later")
        assert _sample(dao, world["a"]["labtech"], sample)["qc_status"] == "failed"

    def test_a_direct_sql_update_is_refused_by_the_database(self, conn, failed):
        with pytest.raises(psycopg.errors.Error):
            with conn.cursor() as cur:
                cur.execute("UPDATE samples SET qc_status = 'passed' WHERE sample_id = %s", (failed,))
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT qc_status FROM samples WHERE sample_id = %s", (failed,))
            assert cur.fetchone()[0] == "failed"


class TestTheCorrection:
    def test_request_then_a_different_approver_approves(self, world, dao, failed):
        a = world["a"]
        request = dao.request_qc_correction(a["labtech"], failed, "re-extracted and re-assayed; QC now meets threshold")
        assert _sample(dao, a["labtech"], failed)["qc_status"] == "failed", "a request alone changes nothing"
        dao.decide_qc_correction(a["approver"], request, "approved", "reviewed the re-assay")
        row = _sample(dao, a["labtech"], failed)
        assert row["qc_status"] == "passed"
        history = dao.list_qc_corrections(a["labtech"], failed)
        assert len(history) == 1
        assert history[0]["original_qc_status"] == "failed" and history[0]["original_qc_reason"] == "contaminated"
        assert history[0]["decision"] == "approved"

    def test_a_rejection_changes_nothing_and_the_original_stays(self, world, dao, failed):
        a = world["a"]
        request = dao.request_qc_correction(a["labtech"], failed, "please reconsider")
        dao.decide_qc_correction(a["approver"], request, "rejected", "the failure stands")
        row = _sample(dao, a["labtech"], failed)
        assert row["qc_status"] == "failed" and row["qc_reason"] == "contaminated"
        assert dao.list_qc_corrections(a["labtech"], failed)[0]["decision"] == "rejected"

    def test_after_a_rejection_a_new_request_may_be_made(self, world, dao, failed):
        a = world["a"]
        first = dao.request_qc_correction(a["labtech"], failed, "one")
        dao.decide_qc_correction(a["approver"], first, "rejected", "no")
        second = dao.request_qc_correction(a["labtech"], failed, "two, with more evidence")
        assert second != first

    def test_only_one_request_may_be_open(self, world, dao, failed):
        a = world["a"]
        dao.request_qc_correction(a["labtech"], failed, "one")
        with pytest.raises(QcCorrectionError):
            dao.request_qc_correction(a["labtech"], failed, "two")

    def test_a_decided_request_cannot_be_decided_again(self, world, dao, failed):
        a = world["a"]
        request = dao.request_qc_correction(a["labtech"], failed, "one")
        dao.decide_qc_correction(a["approver"], request, "rejected", "no")
        with pytest.raises(QcCorrectionError):
            dao.decide_qc_correction(a["approver"], request, "approved", "changed my mind")

    def test_a_correction_needs_a_reason_and_a_valid_decision(self, world, dao, failed):
        a = world["a"]
        with pytest.raises(ValueError):
            dao.request_qc_correction(a["labtech"], failed, "   ")
        request = dao.request_qc_correction(a["labtech"], failed, "valid")
        with pytest.raises(ValueError):
            dao.decide_qc_correction(a["approver"], request, "approved", "")
        with pytest.raises(ValueError):
            dao.decide_qc_correction(a["approver"], request, "maybe", "because")

    def test_a_sample_that_has_not_failed_cannot_have_a_correction_requested(self, client, world, dao):
        sample = _received_sample(client, world)
        dao.record_qc(world["a"]["labtech"], sample, "passed", None)
        with pytest.raises(QcCorrectionError):
            dao.request_qc_correction(world["a"]["labtech"], sample, "no failure to correct")


class TestTheTwoPersonRule:
    def _dual(self, dao, conn, world):
        """One account holding BOTH Lab technician and Approver (the case the rule exists for)."""
        _, session = _account(dao, conn, world["a"]["org_id"], "dual@a.example", ("Lab technician", "Approver"))
        return session

    def test_the_requester_cannot_decide_their_own_request(self, world, dao, conn, failed):
        dual = self._dual(dao, conn, world)
        request = dao.request_qc_correction(dual, failed, "my own request")
        with pytest.raises(TwoPersonApprovalError):
            dao.decide_qc_correction(dual, request, "approved", "self approval")
        assert _sample(dao, dual, failed)["qc_status"] == "failed"

    def test_the_person_who_recorded_the_failure_cannot_approve_its_correction(self, client, world, dao, conn):
        dual = self._dual(dao, conn, world)
        sample = _received_sample(client, world)
        dao.record_qc(dual, sample, "failed", "recorded by the dual-role user")
        request = dao.request_qc_correction(world["a"]["labtech"], sample, "someone else asks")
        with pytest.raises(TwoPersonApprovalError):
            dao.decide_qc_correction(dual, request, "approved", "approving my own failure")
        assert _sample(dao, dual, sample)["qc_status"] == "failed"

    def test_the_database_enforces_the_same_rule_independently(self, world, dao, conn, failed):
        a = world["a"]
        request = dao.request_qc_correction(a["labtech"], failed, "needs a second person")
        with pytest.raises(psycopg.errors.Error):
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO sample_qc_correction_decisions (org_id, request_id, decision, reason, decided_by, decided_at) "
                    "VALUES (%s, %s, 'approved', 'forged', %s, now())",
                    (a["org_id"], request, a["labtech_id"]),
                )
        conn.rollback()

    def test_the_database_refuses_a_sample_flip_with_no_approved_decision(self, world, dao, conn, failed):
        a = world["a"]
        request = dao.request_qc_correction(a["labtech"], failed, "pending")
        with pytest.raises(psycopg.errors.Error):
            with conn.cursor() as cur:
                cur.execute("SELECT set_config('geper.qc_correction_request', %s, true)", (str(request),))
                cur.execute("UPDATE samples SET qc_status = 'passed' WHERE sample_id = %s", (failed,))
        conn.rollback()
        assert _sample(dao, a["labtech"], failed)["qc_status"] == "failed"


class TestRolesAndTenants:
    def test_only_a_lab_technician_may_request(self, world, dao, failed):
        for who in ("orderer", "approver", "admin", "auditor", "interpreter", "nobody"):
            with pytest.raises(AuthorizationError):
                dao.request_qc_correction(world["a"][who], failed, "not mine to ask")

    def test_only_an_approver_may_decide(self, world, dao, failed):
        request = dao.request_qc_correction(world["a"]["labtech"], failed, "ask")
        for who in ("labtech", "orderer", "admin", "auditor", "interpreter", "nobody"):
            with pytest.raises(AuthorizationError):
                dao.decide_qc_correction(world["a"][who], request, "approved", "no standing")

    def test_another_organisation_cannot_see_request_or_decide(self, world, dao, failed):
        request = dao.request_qc_correction(world["a"]["labtech"], failed, "ask")
        with pytest.raises(NotFoundError):
            dao.request_qc_correction(world["b"]["labtech"], failed, "cross-tenant")
        with pytest.raises(NotFoundError):
            dao.decide_qc_correction(world["b"]["approver"], request, "approved", "cross-tenant")
        with pytest.raises(NotFoundError):  # QA-F18: another organisation's sample is not found, not an empty history
            dao.list_qc_corrections(world["b"]["labtech"], failed)
        assert _sample(dao, world["a"]["labtech"], failed)["qc_status"] == "failed"

    def test_the_history_is_staff_readable_only(self, world, dao, failed):
        with pytest.raises(AuthorizationError):
            dao.list_qc_corrections(world["a"]["admin"], failed)


class TestAudit:
    def test_each_event_is_audited_separately(self, world, dao, conn, failed):
        a = world["a"]
        before = {k: _audit_count(conn, k) for k in ("qc_correction_requested", "qc_correction_decided")}
        request = dao.request_qc_correction(a["labtech"], failed, "audited")
        dao.decide_qc_correction(a["approver"], request, "approved", "audited too")
        assert _audit_count(conn, "qc_correction_requested") == before["qc_correction_requested"] + 1
        assert _audit_count(conn, "qc_correction_decided") == before["qc_correction_decided"] + 1


class TestOverHttp:
    def test_the_full_flow(self, client, world, dao, failed):
        r = client.post(
            f"/lab/samples/{failed}/qc-corrections",
            json={"reason": "re-assayed"},
            cookies=_cookie(client, world, "labtech"),
        )
        assert r.status_code == 201, r.text
        request_id = r.json()["request_id"]
        # the requester cannot decide (not an Approver): the generic refusal
        refused = client.post(
            f"/lab/qc-corrections/{request_id}/decision",
            json={"decision": "approved", "reason": "x"},
            cookies=_cookie(client, world, "labtech"),
        )
        assert refused.status_code == 403
        ok = client.post(
            f"/lab/qc-corrections/{request_id}/decision",
            json={"decision": "approved", "reason": "verified"},
            cookies=_cookie(client, world, "approver"),
        )
        assert ok.status_code == 204, ok.text
        listing = client.get(f"/lab/samples/{failed}/qc-corrections", cookies=_cookie(client, world, "labtech"))
        assert listing.status_code == 200 and listing.json()[0]["decision"] == "approved"
        assert _sample(dao, world["a"]["labtech"], failed)["qc_status"] == "passed"

    def test_another_organisations_or_an_unknown_sample_is_404_like_its_siblings(self, client, world, failed):
        """QA-F18: hospital B asking for hospital A's real sample id, and anyone asking for a sample that does not exist, get the same
        404 as `GET /lab/samples/{id}`, not `200 []`."""
        cross = client.get(f"/lab/samples/{failed}/qc-corrections", cookies=_cookie(client, world, "labtech", "b"))
        unknown = client.get(f"/lab/samples/{uuid.uuid4()}/qc-corrections", cookies=_cookie(client, world, "labtech"))
        assert (cross.status_code, unknown.status_code) == (404, 404), (cross.text, unknown.text)
        assert cross.json() == unknown.json()

    def test_one_person_holding_both_roles_cannot_close_their_own_request_over_http(
        self, client, world, dao, conn, failed
    ):
        """Strict requester/approver separation, end to end: an account that is BOTH Lab technician and Approver may request, may not decide
        its own request (generic 403, nothing written), and a DIFFERENT Approver then can."""
        _account(dao, conn, world["a"]["org_id"], "dual-http@a.example", ("Lab technician", "Approver"))
        cookie = {_w162_cookie_name(): _staff_cookie(client, world["a"]["org_id"], "dual-http@a.example")}
        made = client.post(f"/lab/samples/{failed}/qc-corrections", json={"reason": "same person"}, cookies=cookie)
        assert made.status_code == 201, made.text
        request_id = made.json()["request_id"]
        own = client.post(
            f"/lab/qc-corrections/{request_id}/decision",
            json={"decision": "approved", "reason": "self"},
            cookies=cookie,
        )
        assert own.status_code == 403, own.text
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM sample_qc_correction_decisions WHERE request_id = %s", (request_id,))
            assert cur.fetchone()[0] == 0
        conn.rollback()
        assert _sample(dao, world["a"]["labtech"], failed)["qc_status"] == "failed"
        other = client.post(
            f"/lab/qc-corrections/{request_id}/decision",
            json={"decision": "approved", "reason": "second person"},
            cookies=_cookie(client, world, "approver"),
        )
        assert other.status_code == 204, other.text

    def test_an_approver_who_is_not_a_lab_technician_cannot_request(self, client, world, failed):
        refused = client.post(
            f"/lab/samples/{failed}/qc-corrections",
            json={"reason": "wrong role"},
            cookies=_cookie(client, world, "approver"),
        )
        assert refused.status_code == 403

    def test_a_second_open_request_is_a_409(self, client, world, failed):
        cookie = _cookie(client, world, "labtech")
        assert (
            client.post(f"/lab/samples/{failed}/qc-corrections", json={"reason": "a"}, cookies=cookie).status_code
            == 201
        )
        assert (
            client.post(f"/lab/samples/{failed}/qc-corrections", json={"reason": "b"}, cookies=cookie).status_code
            == 409
        )

    def test_another_tenant_gets_the_same_404_as_a_missing_sample(self, client, world, failed):
        response = client.post(
            f"/lab/samples/{failed}/qc-corrections",
            json={"reason": "x"},
            cookies=_cookie(client, world, "labtech", "b"),
        )
        assert response.status_code == 404


class TestTheMigration:
    def test_the_rollback_exists_and_refuses_while_history_exists(self, world, dao, conn, failed):
        rollback = (MIGRATIONS / "migrations_rollback" / "0035_sample_qc_failure_is_final.rollback.sql").read_text()
        dao.request_qc_correction(world["a"]["labtech"], failed, "history")
        with pytest.raises(psycopg.errors.Error):
            with conn.cursor() as cur:
                cur.execute(rollback)
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('sample_qc_correction_requests')")
            assert cur.fetchone()[0] is not None
