# ruff: noqa: F811
"""Migration 0039: a patient asks for one of their own orders to be cancelled; staff decide.

Pinned: asking cancels nothing; the order is bound to the patient and organisation of the session (an unknown id and another patient's order
are the same refusal); one open request per order; the free text never reaches the audit log; the generic request path cannot create this
kind; a request cannot be RESOLVED until the order is actually cancelled (it can be rejected); the patient sees it with its order id and the
staff list carries the order id. Real database, real sessions.
"""

import datetime as dt
import json
import uuid

import pytest

from clinical.data_access import DataPrincipalRequestError, NotFoundError
from clinical.tests import test_w134_patient_status as _w134

client = _w134.client
clinical_dsn = _w134.clinical_dsn
conn = _w134.conn
dao = _w134.dao
reset_the_login_throttle = _w134.reset_the_login_throttle
world = _w134.world
PASSWORD = _w134.PASSWORD
PATIENT_COOKIE = _w134.PATIENT_COOKIE
T0 = dt.datetime(2026, 9, 1, tzinfo=dt.timezone.utc)


def _patient(dao, org, which="first_email"):
    return dao.patient_login(org[which], org["org_id"], PASSWORD)


@pytest.fixture()
def legal(dao, conn, world):
    org = world["a"]
    user_id = dao.create_user(org["org_id"], "privacy@a.example", PASSWORD)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) VALUES (%s, %s, %s, %s, %s)",
            (user_id, org["org_id"], "Legal and Privacy", user_id, T0),
        )
    conn.commit()
    return dao.login("privacy@a.example", org["org_id"], PASSWORD)


def _order(dao, conn, world, which="first_patient", tag="a"):
    order_id = _w134._order(dao, world[tag], world[tag][which])
    conn.commit()
    return order_id


def _cancelled_at(conn, order_id):
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute("SELECT cancelled_at FROM orders WHERE order_id = %s", (order_id,))
        return cur.fetchone()[0]


class TestThePatientAsks:
    def test_asking_records_a_request_for_the_order_and_cancels_nothing(self, dao, conn, world):
        order_id = _order(dao, conn, world)
        created = dao.submit_my_order_cancellation_request(_patient(dao, world["a"]), order_id, "I changed my mind.")
        assert created["kind"] == "order_cancellation" and created["order_id"] == order_id
        assert created["channel"] == "portal" and created["status"] == "submitted"
        assert _cancelled_at(conn, order_id) is None

    def test_the_reason_is_optional(self, dao, conn, world):
        order_id = _order(dao, conn, world)
        created = dao.submit_my_order_cancellation_request(_patient(dao, world["a"]), order_id)
        assert created["request_id"]

    def test_the_free_text_never_reaches_the_audit_log_but_the_order_does(self, dao, conn, world):
        order_id = _order(dao, conn, world)
        dao.submit_my_order_cancellation_request(
            _patient(dao, world["a"]), order_id, "Because of SENSITIVE-MARKER-777", correlation_id="c-9"
        )
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT outcome, details FROM audit_log WHERE action = 'portal_order_cancellation_requested'")
            rows = cur.fetchall()
        assert [r[0] for r in rows] == ["success"]
        details = rows[0][1] if isinstance(rows[0][1], dict) else json.loads(rows[0][1])
        assert details["order_id"] == str(order_id) and details["correlation_id"] == "c-9"
        assert "SENSITIVE-MARKER-777" not in json.dumps(details)

    def test_an_unknown_order_and_another_patients_order_are_the_same_refusal(self, dao, conn, world):
        theirs = _order(dao, conn, world, which="second_patient")
        other_org = _order(dao, conn, world, tag="b")
        session = _patient(dao, world["a"])
        for target in (uuid.uuid4(), theirs, other_org):
            with pytest.raises(NotFoundError) as caught:
                dao.submit_my_order_cancellation_request(session, target)
            assert str(caught.value) == "order not found"

    def test_a_second_open_request_for_the_order_is_refused_but_a_new_one_follows_a_rejection(self, dao, conn, world, legal):
        order_id = _order(dao, conn, world)
        session = _patient(dao, world["a"])
        first = dao.submit_my_order_cancellation_request(session, order_id)
        with pytest.raises(DataPrincipalRequestError):
            dao.submit_my_order_cancellation_request(session, order_id)
        dao.record_data_principal_request_event(legal, first["request_id"], "rejected", "The sample is already being processed.")
        again = dao.submit_my_order_cancellation_request(session, order_id)
        assert again["request_id"] != first["request_id"]

    def test_an_order_that_is_already_cancelled_cannot_be_asked_about(self, dao, conn, world):
        order_id = _order(dao, conn, world)
        dao.cancel_order(world["a"]["staff"], order_id)
        conn.commit()
        with pytest.raises(DataPrincipalRequestError):
            dao.submit_my_order_cancellation_request(_patient(dao, world["a"]), order_id)

    def test_the_generic_request_path_cannot_create_this_kind(self, dao, world):
        with pytest.raises(ValueError):
            dao.submit_my_data_principal_request(_patient(dao, world["a"]), "order_cancellation", "cancel it")


class TestStaffDecide:
    def test_a_request_cannot_be_resolved_until_the_order_is_cancelled(self, dao, conn, world, legal):
        order_id = _order(dao, conn, world)
        req = dao.submit_my_order_cancellation_request(_patient(dao, world["a"]), order_id)
        with pytest.raises(DataPrincipalRequestError, match="not been cancelled"):
            dao.record_data_principal_request_event(legal, req["request_id"], "resolved", "Done.")
        dao.cancel_order(world["a"]["staff"], order_id)
        conn.commit()
        closed = dao.record_data_principal_request_event(legal, req["request_id"], "resolved", "Your order has been cancelled.")
        assert closed["status"] == "resolved" and closed["order_id"] == order_id

    def test_a_request_can_be_rejected_and_the_order_stays_as_it_was(self, dao, conn, world, legal):
        order_id = _order(dao, conn, world)
        req = dao.submit_my_order_cancellation_request(_patient(dao, world["a"]), order_id)
        closed = dao.record_data_principal_request_event(legal, req["request_id"], "rejected", "Testing has begun.")
        assert closed["status"] == "rejected"
        assert _cancelled_at(conn, order_id) is None

    def test_the_staff_list_carries_the_order_id(self, dao, conn, world, legal):
        order_id = _order(dao, conn, world)
        dao.submit_my_order_cancellation_request(_patient(dao, world["a"]), order_id)
        rows = [r for r in dao.list_data_principal_requests(legal) if r["kind"] == "order_cancellation"]
        assert [r["order_id"] for r in rows] == [order_id]


class TestOverHttp:
    def test_the_route_creates_the_request_and_the_patient_sees_it(self, client, dao, conn, world):
        org = world["a"]
        order_id = _order(dao, conn, world)
        cookie = _w134._portal_login(client, org["org_id"], org["first_email"])
        cookies = {PATIENT_COOKIE: cookie}
        made = client.post(f"/portal/me/tests/{order_id}/cancellation-requests", json={"reason": "No longer needed"}, cookies=cookies)
        assert made.status_code == 201, made.text
        assert made.json()["kind"] == "order_cancellation" and made.json()["order_id"] == str(order_id)
        listed = client.get("/portal/me/requests", cookies=cookies).json()
        assert [r["order_id"] for r in listed if r["kind"] == "order_cancellation"] == [str(order_id)]
        again = client.post(f"/portal/me/tests/{order_id}/cancellation-requests", json={}, cookies=cookies)
        assert again.status_code == 409, again.text
        assert _cancelled_at(conn, order_id) is None

    def test_unknown_malformed_and_foreign_orders_are_one_identical_refusal(self, client, dao, conn, world):
        org = world["a"]
        theirs = _order(dao, conn, world, which="second_patient")
        cookie = _w134._portal_login(client, org["org_id"], org["first_email"])
        cookies = {PATIENT_COOKIE: cookie}
        answers = {
            (r.status_code, json.dumps(r.json(), sort_keys=True))
            for r in (
                client.post(f"/portal/me/tests/{uuid.uuid4()}/cancellation-requests", json={}, cookies=cookies),
                client.post("/portal/me/tests/not-a-uuid/cancellation-requests", json={}, cookies=cookies),
                client.post(f"/portal/me/tests/{theirs}/cancellation-requests", json={}, cookies=cookies),
            )
        }
        assert len(answers) == 1 and next(iter(answers))[0] == 401, answers

    def test_no_session_is_refused(self, client, dao, conn, world):
        order_id = _order(dao, conn, world)
        assert client.post(f"/portal/me/tests/{order_id}/cancellation-requests", json={}).status_code == 401
