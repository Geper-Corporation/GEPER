"""Staff inbox for patient cancel requests: what is waiting, what needs attention. Pull-based: it sends nothing and changes nothing."""

import datetime as dt

import pytest

from clinical.data_access import AuthorizationError
from clinical.tests import test_order_cancellation_requests as _base
from clinical.tests import test_w134_patient_status as _w134

client = _w134.client
clinical_dsn = _w134.clinical_dsn
conn = _w134.conn
dao = _w134.dao
reset_the_login_throttle = _w134.reset_the_login_throttle
world = _w134.world
legal = _base.legal
_order = _base._order
_patient = _base._patient


def _ask(dao, conn, world, which="first_patient", email="first_email"):
    order_id = _order(dao, conn, world, which=which)
    req = dao.submit_my_order_cancellation_request(_patient(dao, world["a"], email), order_id)
    conn.commit()
    return order_id, req


class TestTheInbox:
    def test_an_empty_inbox_says_so(self, dao, world, legal):
        out = dao.get_data_principal_request_inbox(legal)
        assert out["kind"] == "order_cancellation" and out["items"] == []
        assert out["counts"] == {"open": 0, "awaiting_acknowledgement": 0, "overdue": 0, "due_soon": 0}

    def test_a_new_request_is_waiting_and_unacknowledged_and_carries_no_free_text(self, dao, conn, world, legal):
        order_id, req = _ask(dao, conn, world)
        out = dao.get_data_principal_request_inbox(legal)
        assert [i["request_id"] for i in out["items"]] == [req["request_id"]]
        item = out["items"][0]
        assert item["order_id"] == order_id and item["needs"] == ["unacknowledged"]
        assert "details" not in item
        assert out["counts"]["open"] == 1 and out["counts"]["awaiting_acknowledgement"] == 1

    def test_acknowledging_removes_the_unacknowledged_flag_but_it_stays_open(self, dao, conn, world, legal):
        _, req = _ask(dao, conn, world)
        dao.record_data_principal_request_event(legal, req["request_id"], "acknowledged", "Seen.")
        conn.commit()
        item = dao.get_data_principal_request_inbox(legal)["items"][0]
        assert item["status"] == "acknowledged" and "unacknowledged" not in item["needs"]

    def test_resolved_and_rejected_requests_leave_the_inbox(self, dao, conn, world, legal):
        _, req = _ask(dao, conn, world)
        dao.record_data_principal_request_event(legal, req["request_id"], "rejected", "Testing has begun.")
        conn.commit()
        assert dao.get_data_principal_request_inbox(legal)["items"] == []

    def test_a_request_near_or_past_its_due_date_is_flagged(self, dao, conn, world, legal):
        _, near = _ask(dao, conn, world)
        _, late = _ask(dao, conn, world, which="second_patient", email="second_email")
        now = dao._clock.now()
        with conn.cursor() as cur:
            cur.execute("UPDATE data_principal_requests SET submitted_at = %s, due_by = %s WHERE request_id = %s", (now - dt.timedelta(days=29), now + dt.timedelta(days=1), near["request_id"]))
            cur.execute("UPDATE data_principal_requests SET submitted_at = %s, due_by = %s WHERE request_id = %s", (now - dt.timedelta(days=31), now - dt.timedelta(days=1), late["request_id"]))
        conn.commit()
        out = dao.get_data_principal_request_inbox(legal)
        by_id = {i["request_id"]: i for i in out["items"]}
        assert "due_soon" in by_id[near["request_id"]]["needs"] and "overdue" in by_id[late["request_id"]]["needs"]
        assert [i["request_id"] for i in out["items"]] == [late["request_id"], near["request_id"]]  # most urgent first
        assert out["counts"]["overdue"] == 1 and out["counts"]["due_soon"] == 1

    def test_an_order_cancelled_meanwhile_is_flagged_so_staff_only_have_to_resolve(self, dao, conn, world, legal):
        order_id, _ = _ask(dao, conn, world)
        dao.cancel_order(world["a"]["staff"], order_id)
        conn.commit()
        item = dao.get_data_principal_request_inbox(legal)["items"][0]
        assert item["order_already_cancelled"] is True and "order_already_cancelled" in item["needs"]

    def test_the_inbox_cancels_nothing(self, dao, conn, world, legal):
        order_id, _ = _ask(dao, conn, world)
        dao.get_data_principal_request_inbox(legal)
        assert _base._cancelled_at(conn, order_id) is None

    def test_an_unknown_kind_is_refused(self, dao, world, legal):
        with pytest.raises(ValueError):
            dao.get_data_principal_request_inbox(legal, "nonsense")

    def test_other_kinds_can_be_viewed_and_are_kept_apart(self, dao, conn, world, legal):
        _ask(dao, conn, world)
        dao.submit_my_data_principal_request(_patient(dao, world["a"]), "grievance", "A complaint.")
        conn.commit()
        assert len(dao.get_data_principal_request_inbox(legal)["items"]) == 1
        assert len(dao.get_data_principal_request_inbox(legal, "grievance")["items"]) == 1

    def test_another_organisations_requests_are_never_shown(self, dao, conn, world, legal):
        _ask(dao, conn, world)
        other = world["b"]
        order_b = _w134._order(dao, other, other["first_patient"])
        conn.commit()
        dao.submit_my_order_cancellation_request(dao.patient_login(other["first_email"], other["org_id"], _w134.PASSWORD), order_b)
        conn.commit()
        assert [i["order_id"] for i in dao.get_data_principal_request_inbox(legal)["items"]] != []
        assert all(i["order_id"] != order_b for i in dao.get_data_principal_request_inbox(legal)["items"])

    def test_staff_without_a_request_handling_role_are_refused(self, dao, conn, world):
        _ask(dao, conn, world)
        org = world["a"]
        user_id = dao.create_user(org["org_id"], "orderer@a.example", _w134.PASSWORD)
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) VALUES (%s, %s, %s, %s, %s)",
                (user_id, org["org_id"], "Orderer", user_id, _base.T0),
            )
        conn.commit()
        orderer = dao.login("orderer@a.example", org["org_id"], _w134.PASSWORD)
        with pytest.raises(AuthorizationError):
            dao.get_data_principal_request_inbox(orderer)

    def test_reading_the_inbox_is_audited(self, dao, conn, world, legal):
        dao.get_data_principal_request_inbox(legal)
        conn.commit()
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM audit_log WHERE action = 'data_principal_request_inbox_read'")
            assert cur.fetchone()[0] >= 1


class TestOverHttp:
    def test_the_route_lists_the_waiting_request_and_refuses_without_a_session(self, client, dao, conn, world, legal):
        order_id, _ = _ask(dao, conn, world)
        org = world["a"]
        cookie = _w134._staff_login(client, org["org_id"], "privacy@a.example")
        got = client.get("/review/data-principal-requests/inbox", cookies={"clinical_session": cookie})
        assert got.status_code == 200, got.text
        body = got.json()
        assert body["counts"]["open"] == 1 and body["items"][0]["order_id"] == str(order_id)
        assert client.get("/review/data-principal-requests/inbox?kind=nonsense", cookies={"clinical_session": cookie}).status_code == 400
        assert client.get("/review/data-principal-requests/inbox").status_code == 401
