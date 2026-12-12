# ruff: noqa: F811
"""INDIA-READINESS / DPDP Rules 2025: the response period is set PER KIND of Data Principal request (migration 0030).

The only numeric period found in the Rules is Rule 14(3): a grievance is answered within a reasonable period NOT EXCEEDING NINETY DAYS.
It is a ceiling for grievances, not a period for every request. So here:
  * a grievance defaults to, and can never exceed, 90 days (in the DAO and again in the database);
  * every other kind carries a configurable ENGINEERING default (30 days), which is not a statutory figure, and an organisation can set its own
    with a recorded basis; nothing here claims what the law requires for them;
  * the period is a new version, never an overwrite, and requests already recorded keep the due date they were given;
  * the patient is told the period for each kind (and, for a grievance, the 90-day legal maximum) and never sees the internal basis note;
  * boundaries: a request due exactly now is not overdue, one second later it is; a closed request is never overdue.
"""

import datetime as dt
import json

import pytest

from clinical.data_access import (
    DATA_PRINCIPAL_REQUEST_DEFAULT_DAYS,
    DATA_PRINCIPAL_REQUEST_KINDS,
    DATA_PRINCIPAL_REQUEST_MAX_NON_STATUTORY_DAYS,
    AuthorizationError,
    DataPrincipalRequestError,
)
from clinical.tests.test_india_dpdp_data_principal_requests import (  # noqa: F401  (fixtures and helpers)
    PATIENT_COOKIE,
    STAFF_COOKIE,
    _audit,
    _patient,
    _user_with_role,
    legal,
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

DAY = dt.timedelta(days=1)


def _by_kind(rows):
    return {r["kind"]: r for r in rows}


class TestDefaults:
    def test_a_grievance_is_90_days_and_no_other_kind_borrows_that_figure(self, dao, world, legal):
        periods = _by_kind(dao.get_data_principal_request_periods(legal))
        assert set(periods) == set(DATA_PRINCIPAL_REQUEST_KINDS)
        assert periods["grievance"]["due_days"] == 90 and periods["grievance"]["statutory_ceiling_days"] == 90
        for kind in DATA_PRINCIPAL_REQUEST_KINDS:
            assert periods[kind]["source"] == "default"
            if kind != "grievance":
                assert periods[kind]["due_days"] == DATA_PRINCIPAL_REQUEST_DEFAULT_DAYS[kind] < 90
                assert periods[kind]["statutory_ceiling_days"] is None

    def test_each_kind_is_stamped_with_its_own_due_date(self, dao, world):
        session = _patient(dao, world["a"])
        for kind in DATA_PRINCIPAL_REQUEST_KINDS:
            made = dao.submit_my_data_principal_request(session, kind, f"{kind} request")
            assert made["due_by"] - made["submitted_at"] == DATA_PRINCIPAL_REQUEST_DEFAULT_DAYS[kind] * DAY
            break
        staff = world["a"]["staff"]  # staff recording has no per-patient open cap
        # `order_cancellation` is recorded only through its own act (it names an order; migration 0039), never by the generic staff path
        for kind in [k for k in DATA_PRINCIPAL_REQUEST_KINDS[1:] if k != "order_cancellation"]:
            made = dao.record_data_principal_request(staff, world["a"]["first_patient"], kind, f"{kind} by phone")
            assert made["due_by"] - made["submitted_at"] == DATA_PRINCIPAL_REQUEST_DEFAULT_DAYS[kind] * DAY


class TestSettingAPeriod:
    def test_a_new_period_applies_to_later_requests_only_and_is_a_new_version(self, dao, conn, world, legal):
        session = _patient(dao, world["a"])
        before = dao.submit_my_data_principal_request(session, "access", "before")
        row = dao.set_data_principal_request_period(legal, "access", 15, "Hospital policy HP-7; counsel to confirm.")
        assert row["due_days"] == 15 and row["source"] == "organisation"
        after = dao.record_data_principal_request(world["a"]["staff"], world["a"]["first_patient"], "access", "after")
        assert after["due_by"] - after["submitted_at"] == 15 * DAY
        assert before["due_by"] - before["submitted_at"] == DATA_PRINCIPAL_REQUEST_DEFAULT_DAYS["access"] * DAY
        dao.set_data_principal_request_period(legal, "access", 20, "Revised.")
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT due_days FROM data_principal_request_period_versions WHERE org_id = %s AND kind = 'access' ORDER BY set_at", (world["a"]["org_id"],))
            assert [r[0] for r in cur.fetchall()] == [15, 20]
        assert _by_kind(dao.get_data_principal_request_periods(legal))["access"]["due_days"] == 20

    def test_a_period_is_one_organisations_alone(self, dao, world, legal):
        dao.set_data_principal_request_period(legal, "erasure", 10, "Org A policy.")
        other = dao.submit_my_data_principal_request(_patient(dao, world["b"]), "erasure", "b")
        assert other["due_by"] - other["submitted_at"] == DATA_PRINCIPAL_REQUEST_DEFAULT_DAYS["erasure"] * DAY

    @pytest.mark.parametrize("days", [0, -1, 91, 365, True, "30", 30.0, None])
    def test_a_grievance_period_outside_1_to_90_is_refused(self, dao, world, legal, days):
        with pytest.raises(DataPrincipalRequestError):
            dao.set_data_principal_request_period(legal, "grievance", days, "x")

    def test_a_grievance_period_of_exactly_1_and_90_is_accepted(self, dao, world, legal):
        assert dao.set_data_principal_request_period(legal, "grievance", 1, "min")["due_days"] == 1
        assert dao.set_data_principal_request_period(legal, "grievance", 90, "max")["due_days"] == 90

    @pytest.mark.parametrize("days", [0, -5, DATA_PRINCIPAL_REQUEST_MAX_NON_STATUTORY_DAYS + 1, True, "30"])
    def test_other_kinds_are_bounded_by_the_sanity_limit_only(self, dao, world, legal, days):
        with pytest.raises(DataPrincipalRequestError):
            dao.set_data_principal_request_period(legal, "correction", days, "x")

    def test_other_kinds_may_exceed_90_up_to_the_sanity_limit(self, dao, world, legal):
        assert dao.set_data_principal_request_period(legal, "other", 120, "Counsel advice 2027-01.")["due_days"] == 120

    def test_a_basis_note_and_a_known_kind_are_required(self, dao, world, legal):
        for note in ("", "   ", None):
            with pytest.raises((DataPrincipalRequestError, ValueError, TypeError)):
                dao.set_data_principal_request_period(legal, "access", 30, note)
        with pytest.raises(DataPrincipalRequestError):
            dao.set_data_principal_request_period(legal, "nonsense", 30, "x")

    def test_only_legal_and_privacy_or_an_administrator_may_set_it(self, dao, conn, world, legal):
        auditor = _user_with_role(dao, conn, world["a"], "aud@a.example", "Auditor")
        assert dao.get_data_principal_request_periods(auditor)  # may read
        with pytest.raises(AuthorizationError):
            dao.set_data_principal_request_period(auditor, "access", 30, "x")

    def test_setting_a_period_is_audited_without_the_note(self, dao, conn, world, legal):
        dao.set_data_principal_request_period(legal, "access", 25, "PRIVATE-BASIS-MARKER")
        rows = _audit(conn, world["a"]["org_id"], "data_principal_request_period_set")
        assert rows and rows[0][0] == "success" and rows[0][1]["kind"] == "access" and rows[0][1]["due_days"] == 25
        assert "PRIVATE-BASIS-MARKER" not in json.dumps(rows[0][1])


class TestTheDatabaseHoldsTheLine:
    def _insert(self, conn, org, kind, interval):
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO data_principal_requests (org_id, patient_id, kind, channel, details, submitted_at, due_by) "
                "VALUES (%s, %s, %s, 'portal', 'x', now(), now() + %s::interval)",
                (org["org_id"], org["first_patient"], kind, interval),
            )

    def test_a_grievance_at_90_days_is_accepted_and_at_91_refused(self, conn, world):
        self._insert(conn, world["a"], "grievance", "90 days")
        conn.rollback()
        with pytest.raises(Exception, match="due_window"):
            self._insert(conn, world["a"], "grievance", "91 days")
        conn.rollback()

    def test_another_kind_may_be_due_beyond_90_days_but_not_beyond_365(self, conn, world):
        self._insert(conn, world["a"], "access", "120 days")
        conn.rollback()
        with pytest.raises(Exception, match="due_window"):
            self._insert(conn, world["a"], "access", "366 days")
        conn.rollback()

    def test_the_grievance_cap_is_enforced_on_the_period_table_too(self, conn, world):
        conn.rollback()
        with conn.cursor() as cur, pytest.raises(Exception):  # noqa: B017  (a CHECK violation, whatever the driver names it)
            cur.execute(
                "INSERT INTO data_principal_request_period_versions (org_id, kind, due_days, basis_note, set_by, set_at) "
                "VALUES (%s, 'grievance', 91, 'x', (SELECT user_id FROM users WHERE org_id = %s LIMIT 1), now())",
                (world["a"]["org_id"], world["a"]["org_id"]),
            )
        conn.rollback()

    @pytest.mark.parametrize("privilege", ["UPDATE", "DELETE", "TRUNCATE"])
    def test_period_history_cannot_be_rewritten(self, conn, privilege):
        conn.rollback()
        with conn.cursor() as cur:
            for role in ("clinical_web", "clinical_worker", "clinical_retention", "clinical_auth"):
                cur.execute("SELECT has_table_privilege(%s, 'data_principal_request_period_versions', %s)", (role, privilege))
                assert cur.fetchone()[0] is False, f"{role} holds {privilege}"


class TestBoundaryAndOverdue:
    def _clock(self, dao, at):
        dao._clock = type("Clock", (), {"now": staticmethod(lambda: at)})()

    def test_due_exactly_now_is_not_overdue_and_one_second_later_it_is(self, dao, world, legal):
        made = dao.submit_my_data_principal_request(_patient(dao, world["a"]), "access", "boundary")
        due = made["due_by"]
        self._clock(dao, due)
        assert dao.list_data_principal_requests(legal, overdue_only=True) == []
        self._clock(dao, due + dt.timedelta(seconds=1))
        assert [r["request_id"] for r in dao.list_data_principal_requests(legal, overdue_only=True)] == [made["request_id"]]

    def test_a_30_day_kind_is_overdue_while_a_grievance_of_the_same_age_is_not(self, dao, world, legal):
        session = _patient(dao, world["a"])
        access = dao.submit_my_data_principal_request(session, "access", "a")
        grievance = dao.submit_my_data_principal_request(session, "grievance", "g")
        self._clock(dao, access["submitted_at"] + 31 * DAY)
        overdue = [r["request_id"] for r in dao.list_data_principal_requests(legal, overdue_only=True)]
        assert overdue == [access["request_id"]] and grievance["request_id"] not in overdue
        self._clock(dao, grievance["submitted_at"] + 91 * DAY)
        assert {r["request_id"] for r in dao.list_data_principal_requests(legal, overdue_only=True)} == {
            access["request_id"],
            grievance["request_id"],
        }

    def test_a_closed_request_is_never_overdue_however_late(self, dao, world, legal):
        made = dao.submit_my_data_principal_request(_patient(dao, world["a"]), "correction", "c")
        dao.record_data_principal_request_event(legal, made["request_id"], "resolved", "Done.")
        self._clock(dao, made["due_by"] + 400 * DAY)
        assert dao.list_data_principal_requests(legal, overdue_only=True) == []

    def test_changing_the_period_does_not_move_a_recorded_requests_due_date(self, dao, world, legal):
        made = dao.submit_my_data_principal_request(_patient(dao, world["a"]), "access", "keep")
        dao.set_data_principal_request_period(legal, "access", 1, "Shorter now.")
        row = dao.list_data_principal_requests(legal)[0]
        assert row["due_by"] == made["due_by"]


class TestThePatientIsToldThePeriods:
    def test_timelines_list_every_kind_with_the_legal_maximum_for_a_grievance_only(self, dao, world, legal):
        dao.set_data_principal_request_period(legal, "access", 12, "PRIVATE-BASIS-MARKER")
        rows = _by_kind(dao.get_my_request_timelines(_patient(dao, world["a"])))
        assert set(rows) == set(DATA_PRINCIPAL_REQUEST_KINDS)
        assert rows["access"]["respond_within_days"] == 12 and rows["access"]["legal_maximum_days"] is None
        assert rows["grievance"]["respond_within_days"] == 90 and rows["grievance"]["legal_maximum_days"] == 90
        assert "PRIVATE-BASIS-MARKER" not in json.dumps(rows) and not any("basis" in k for r in rows.values() for k in r)

    def test_reading_the_timelines_is_audited(self, dao, conn, world):
        dao.get_my_request_timelines(_patient(dao, world["a"]))
        rows = _audit(conn, world["a"]["org_id"], "portal_request_timelines_read")
        assert rows and rows[0][0] == "success"

    def test_a_staff_session_cannot_use_the_portal_method(self, dao, world):
        with pytest.raises(Exception):  # noqa: B017  (the refusal class is the portal's own; only refusal is pinned)
            dao.get_my_request_timelines(world["a"]["staff"])


class TestOverHttp:
    def test_the_portal_publishes_the_timelines_and_refuses_no_cookie(self, client, world):
        org = world["a"]
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        got = client.get("/portal/me/request-timelines", cookies={PATIENT_COOKIE: cookie})
        assert got.status_code == 200, got.text
        body = _by_kind(got.json())
        assert body["grievance"]["respond_within_days"] == 90 and body["grievance"]["legal_maximum_days"] == 90
        assert body["access"]["respond_within_days"] == DATA_PRINCIPAL_REQUEST_DEFAULT_DAYS["access"]
        assert client.get("/portal/me/request-timelines").status_code in (401, 403)

    def test_staff_read_and_set_over_http_and_a_grievance_over_90_is_a_400(self, client, dao, world, legal):
        org = world["a"]
        cookie = _staff_login(client, org["org_id"], "privacy@a.example")
        listed = client.get("/review/data-principal-request-periods", cookies={STAFF_COOKIE: cookie})
        assert listed.status_code == 200 and len(listed.json()) == len(DATA_PRINCIPAL_REQUEST_KINDS)
        ok = client.put(
            "/review/data-principal-request-periods",
            json={"kind": "erasure", "due_days": 45, "basis_note": "Policy HP-9."},
            cookies={STAFF_COOKIE: cookie},
        )
        assert ok.status_code == 200 and ok.json()["due_days"] == 45
        bad = client.put(
            "/review/data-principal-request-periods",
            json={"kind": "grievance", "due_days": 91, "basis_note": "x"},
            cookies={STAFF_COOKIE: cookie},
        )
        assert bad.status_code == 400
        assert client.get("/review/data-principal-request-periods").status_code in (401, 403)

    def test_a_patient_cookie_cannot_reach_the_staff_period_routes(self, client, world):
        org = world["a"]
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert client.get("/review/data-principal-request-periods", cookies={PATIENT_COOKIE: cookie}).status_code in (401, 403)
