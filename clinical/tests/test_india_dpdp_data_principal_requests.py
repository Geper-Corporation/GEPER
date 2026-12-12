# ruff: noqa: F811
"""INDIA-READINESS / DPDP Act 2023 ss.12-14: tracked Data Principal requests (migration 0027; docs/india_readiness/06_DPDP_GAP_CLOSURE.md,
gaps G-2, G-4, G-5).

Pinned here:
  * a patient records a request about THEIR OWN data from the portal; it carries a due date 90 days out (DPDP Rules 2025, Rule 14(3)),
    which the database itself refuses to exceed;
  * the free text never reaches the audit log; the act does;
  * a patient sees their own requests and replies, never another patient's, and never the staff member's identity;
  * staff can record a request received off the portal; only Legal and Privacy acknowledge, resolve or reject; a request is
    acknowledged at most once and closed exactly once, and the history cannot be rewritten (no UPDATE or DELETE for the request role);
  * an open request past its due date is reported as overdue;
  * recording or resolving a request changes nothing else (a consent stays as it was).

Nothing here decides that the Act is complied with. That is a Legal/Privacy determination.
"""

import datetime as dt
import json
import uuid

import pytest

from clinical.data_access import (
    DATA_PRINCIPAL_REQUEST_DUE_DAYS,
    DATA_PRINCIPAL_REQUEST_OPEN_CAP,
    AuthorizationError,
    DataPrincipalRequestError,
)
from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures and helpers)
    PASSWORD,
    T0,
    _portal_login,
    _staff_login,
    client,
    clinical_dsn,
    conn,
    dao,
    reset_the_login_throttle,
    world,
)

PATIENT_COOKIE = "clinical_patient_session"
STAFF_COOKIE = "clinical_session"


def _patient(dao, org, which="first_email"):
    return dao.patient_login(org[which], org["org_id"], PASSWORD)


def _user_with_role(dao, conn, org, email, role):
    user_id = dao.create_user(org["org_id"], email, PASSWORD)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) VALUES (%s, %s, %s, %s, %s)",
            (user_id, org["org_id"], role, user_id, T0),
        )
    conn.commit()
    return dao.login(email, org["org_id"], PASSWORD)


@pytest.fixture()
def legal(dao, conn, world):
    return _user_with_role(dao, conn, world["a"], "privacy@a.example", "Legal and Privacy")


def _audit(conn, org_id, action):
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT outcome, details FROM audit_log WHERE action = %s AND org_id = %s ORDER BY log_id", (action, org_id)
        )
        return [(r[0], r[1] if isinstance(r[1], dict) else json.loads(r[1])) for r in cur.fetchall()]


class TestThePatientRecordsARequest:
    def test_a_request_is_recorded_for_the_sessions_own_patient_and_a_grievance_is_due_within_the_90_day_ceiling(self, dao, world):
        # CHANGED by migration 0030: 90 days (Rule 14(3)) is the CEILING FOR GRIEVANCES and the default for them; it is no longer applied to
        # every kind. The other kinds take their own period (clinical/tests/test_india_request_deadlines.py).
        org = world["a"]
        created = dao.submit_my_data_principal_request(_patient(dao, org), "grievance", "The report was late.")
        assert created["patient_id"] == org["first_patient"]
        assert created["channel"] == "portal" and created["status"] == "submitted"
        assert created["due_by"] - created["submitted_at"] == dt.timedelta(days=DATA_PRINCIPAL_REQUEST_DUE_DAYS)
        correction = dao.submit_my_data_principal_request(_patient(dao, org), "correction", "My date of birth is wrong.")
        assert correction["due_by"] - correction["submitted_at"] < dt.timedelta(days=DATA_PRINCIPAL_REQUEST_DUE_DAYS)

    @pytest.mark.parametrize("kind,details", [("deletion", "x"), ("grievance", ""), ("grievance", "   "), ("grievance", "x" * 4001)])
    def test_an_unknown_kind_or_an_empty_or_oversized_description_is_refused(self, dao, world, kind, details):
        with pytest.raises(ValueError):
            dao.submit_my_data_principal_request(_patient(dao, world["a"]), kind, details)

    def test_the_free_text_never_reaches_the_audit_log(self, dao, conn, world):
        org = world["a"]
        free_text = "Please erase my record; my diagnosis is SENSITIVE-MARKER-123."
        dao.submit_my_data_principal_request(_patient(dao, org), "erasure", free_text, correlation_id="c-1")
        rows = _audit(conn, org["org_id"], "portal_data_principal_request_submitted")
        assert [r[0] for r in rows] == ["success"]
        assert rows[0][1]["kind"] == "erasure" and rows[0][1]["correlation_id"] == "c-1"
        assert rows[0][1]["patient_id"] == str(org["first_patient"])
        assert "SENSITIVE-MARKER-123" not in json.dumps(rows[0][1])

    def test_a_staff_session_cannot_use_the_portal_method(self, dao, world):
        with pytest.raises(Exception):  # noqa: B017 -- the refusal class is the portal's own; only refusal is pinned
            dao.submit_my_data_principal_request(world["a"]["staff"], "grievance", "x")

    def test_open_requests_per_patient_are_capped_but_closing_one_frees_a_slot(self, dao, world, legal):
        session = _patient(dao, world["a"])
        first = dao.submit_my_data_principal_request(session, "other", "request 0")
        for i in range(1, DATA_PRINCIPAL_REQUEST_OPEN_CAP):
            dao.submit_my_data_principal_request(session, "other", f"request {i}")
        with pytest.raises(DataPrincipalRequestError):
            dao.submit_my_data_principal_request(session, "other", "one too many")
        dao.record_data_principal_request_event(legal, first["request_id"], "resolved", "Answered.")
        dao.submit_my_data_principal_request(session, "other", "now accepted")

    def test_recording_a_withdrawal_request_does_not_itself_withdraw_consent(self, dao, conn, world, legal):
        org = world["a"]
        consent_id = dao.record_consent(org["staff"], org["first_patient"], "testing")
        conn.commit()
        created = dao.submit_my_data_principal_request(_patient(dao, org), "consent_withdrawal", "Withdraw my consent.")
        dao.record_data_principal_request_event(legal, created["request_id"], "acknowledged", "Received.")
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT withdrawn_at FROM consents WHERE consent_id = %s", (consent_id,))
            assert cur.fetchone()[0] is None


class TestThePatientSeesOnlyTheirOwnRequests:
    def test_another_patient_of_the_same_or_another_organisation_is_never_listed(self, dao, world):
        mine = dao.submit_my_data_principal_request(_patient(dao, world["a"]), "grievance", "mine")
        dao.submit_my_data_principal_request(_patient(dao, world["a"], "second_email"), "grievance", "second patient")
        dao.submit_my_data_principal_request(_patient(dao, world["b"]), "grievance", "other organisation")
        listed = dao.list_my_data_principal_requests(_patient(dao, world["a"]))
        assert [r["request_id"] for r in listed] == [mine["request_id"]]

    def test_the_patient_sees_the_reply_but_not_who_wrote_it(self, dao, world, legal):
        created = dao.submit_my_data_principal_request(_patient(dao, world["a"]), "access", "What do you hold?")
        dao.record_data_principal_request_event(legal, created["request_id"], "resolved", "Summary sent by post.")
        [row] = dao.list_my_data_principal_requests(_patient(dao, world["a"]))
        assert row["status"] == "resolved"
        assert [e["note"] for e in row["events"]] == ["Summary sent by post."]
        assert all("actor_id" not in e for e in row["events"]) and "submitted_by_user" not in row


class TestStaffHandleRequests:
    def test_only_legal_and_privacy_may_acknowledge_resolve_or_reject(self, dao, world):
        created = dao.submit_my_data_principal_request(_patient(dao, world["a"]), "grievance", "x")
        with pytest.raises(AuthorizationError):
            dao.record_data_principal_request_event(world["a"]["staff"], created["request_id"], "resolved", "no")

    def test_a_request_is_acknowledged_once_and_closed_once(self, dao, world, legal):
        rid = dao.submit_my_data_principal_request(_patient(dao, world["a"]), "grievance", "x")["request_id"]
        assert dao.record_data_principal_request_event(legal, rid, "acknowledged", "Received.")["status"] == "acknowledged"
        with pytest.raises(DataPrincipalRequestError):
            dao.record_data_principal_request_event(legal, rid, "acknowledged", "Again.")
        assert dao.record_data_principal_request_event(legal, rid, "rejected", "Outside scope; reason given.")["status"] == "rejected"
        with pytest.raises(DataPrincipalRequestError):
            dao.record_data_principal_request_event(legal, rid, "resolved", "Too late.")

    @pytest.mark.parametrize("event,note", [("closed", "x"), ("resolved", ""), ("resolved", "  ")])
    def test_an_unknown_event_or_an_empty_note_is_refused(self, dao, world, legal, event, note):
        rid = dao.submit_my_data_principal_request(_patient(dao, world["a"]), "grievance", "x")["request_id"]
        with pytest.raises(ValueError):
            dao.record_data_principal_request_event(legal, rid, event, note)

    def test_another_organisations_request_is_not_found(self, dao, world, legal):
        from clinical.data_access import NotFoundError

        rid = dao.submit_my_data_principal_request(_patient(dao, world["b"]), "grievance", "x")["request_id"]
        with pytest.raises(NotFoundError):
            dao.record_data_principal_request_event(legal, rid, "resolved", "x")
        assert all(r["request_id"] != rid for r in dao.list_data_principal_requests(legal))

    def test_staff_record_an_off_portal_request_and_the_recorder_is_kept(self, dao, world):
        org = world["a"]
        created = dao.record_data_principal_request(org["staff"], org["second_patient"], "nomination", "Letter received at desk.")
        assert created["channel"] == "staff"
        [row] = dao.list_data_principal_requests(org["staff"], patient_id=org["second_patient"])
        assert row["submitted_by_user"] == org["staff"].user_id

    def test_an_unknown_patient_is_not_found(self, dao, world):
        from clinical.data_access import NotFoundError

        with pytest.raises(NotFoundError):
            dao.record_data_principal_request(world["a"]["staff"], uuid.uuid4(), "grievance", "x")

    def test_an_open_request_past_its_due_date_is_overdue_and_a_closed_one_is_not(self, dao, conn, world, legal):
        org = world["a"]
        late = dao.submit_my_data_principal_request(_patient(dao, org), "grievance", "late")["request_id"]
        closed = dao.submit_my_data_principal_request(_patient(dao, org), "grievance", "closed")["request_id"]
        dao.record_data_principal_request_event(legal, closed, "resolved", "Done.")
        far = T0 + dt.timedelta(days=3650)
        dao._clock = type("FarClock", (), {"now": staticmethod(lambda: far)})()
        overdue = dao.list_data_principal_requests(legal, overdue_only=True)
        assert [r["request_id"] for r in overdue] == [late]


class TestTheDatabaseHoldsTheLine:
    @pytest.mark.parametrize("table", ["data_principal_requests", "data_principal_request_events"])
    @pytest.mark.parametrize("privilege", ["UPDATE", "DELETE", "TRUNCATE"])
    def test_no_application_role_may_rewrite_the_history(self, conn, table, privilege):
        conn.rollback()
        with conn.cursor() as cur:
            for role in ("clinical_web", "clinical_worker", "clinical_retention", "clinical_auth", "clinical_platform"):
                cur.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege))
                assert cur.fetchone()[0] is False, f"{role} holds {privilege} on {table}"

    def test_a_grievance_due_date_beyond_90_days_is_refused_by_the_database(self, conn, world):
        org = world["a"]
        conn.rollback()
        with conn.cursor() as cur, pytest.raises(Exception, match="due_window"):
            cur.execute(
                "INSERT INTO data_principal_requests (org_id, patient_id, kind, channel, details, submitted_at, due_by) "
                "VALUES (%s, %s, 'grievance', 'portal', 'x', now(), now() + interval '91 days')",
                (org["org_id"], org["first_patient"]),
            )
        conn.rollback()

    def test_a_portal_request_cannot_name_a_staff_submitter_and_a_staff_one_must(self, conn, world):
        org = world["a"]
        conn.rollback()
        with conn.cursor() as cur, pytest.raises(Exception, match="channel_actor"):
            cur.execute(
                "INSERT INTO data_principal_requests (org_id, patient_id, kind, channel, details, submitted_at, due_by) "
                "VALUES (%s, %s, 'grievance', 'staff', 'x', now(), now() + interval '90 days')",
                (org["org_id"], org["first_patient"]),
            )
        conn.rollback()

    def test_the_tenant_policy_is_on_both_tables_for_the_request_role(self, conn):
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(
                "SELECT tablename FROM pg_policies WHERE policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles) "
                "AND tablename IN ('data_principal_requests', 'data_principal_request_events') ORDER BY 1"
            )
            assert [r[0] for r in cur.fetchall()] == ["data_principal_request_events", "data_principal_requests"]
            cur.execute(
                "SELECT relname, relrowsecurity FROM pg_class WHERE relname IN ('data_principal_requests', 'data_principal_request_events')"
            )
            assert all(r[1] for r in cur.fetchall())


class TestOverHttp:
    def test_a_patient_submits_and_lists_over_the_portal(self, client, world):
        org = world["a"]
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        created = client.post(
            "/portal/me/requests", json={"kind": "grievance", "details": "Report delayed."}, cookies={PATIENT_COOKIE: cookie}
        )
        assert created.status_code == 201, created.text
        assert created.json()["status"] == "submitted"
        listed = client.get("/portal/me/requests", cookies={PATIENT_COOKIE: cookie})
        assert listed.status_code == 200 and [r["request_id"] for r in listed.json()] == [created.json()["request_id"]]

    def test_an_unknown_kind_is_a_400_and_no_cookie_is_refused(self, client, world):
        org = world["a"]
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        bad = client.post("/portal/me/requests", json={"kind": "nope", "details": "x"}, cookies={PATIENT_COOKIE: cookie})
        assert bad.status_code == 400
        assert client.get("/portal/me/requests").status_code in (401, 403)

    def test_the_portal_routes_take_no_patient_identifier(self):
        from clinical.portal_endpoints import router

        routes = [r for r in router.routes if getattr(r, "path", "").endswith("/me/requests")]
        assert {m for r in routes for m in r.methods} == {"GET", "POST"}
        for route in routes:
            assert "{" not in route.path
            assert {p.name for p in route.dependant.query_params} | {p.name for p in route.dependant.path_params} == set()

    def test_staff_list_and_resolve_over_http(self, client, dao, conn, world, legal):
        org = world["a"]
        rid = dao.submit_my_data_principal_request(_patient(dao, org), "correction", "Wrong name spelling.")["request_id"]
        staff_cookie = _staff_login(client, org["org_id"], "privacy@a.example")
        listed = client.get("/review/data-principal-requests?open_only=true", cookies={STAFF_COOKIE: staff_cookie})
        assert listed.status_code == 200, listed.text
        assert [r["request_id"] for r in listed.json()] == [str(rid)]
        done = client.post(
            f"/review/data-principal-requests/{rid}/events",
            json={"event": "resolved", "note": "Corrected through the amendment workflow."},
            cookies={STAFF_COOKIE: staff_cookie},
        )
        assert done.status_code == 200, done.text
        assert done.json()["status"] == "resolved"
        again = client.post(
            f"/review/data-principal-requests/{rid}/events", json={"event": "rejected", "note": "x"}, cookies={STAFF_COOKIE: staff_cookie}
        )
        assert again.status_code == 409 and again.json()["code"] == "data_principal_request_state"
