# ruff: noqa: F811  (fixtures are imported from test_w135_patient_report_access and re-used as parameters)
"""STAFF ALERTS (migration 0056, clinical/staff_alerts.py, clinical/staff_alert_endpoints.py).

Part A (no database): the switch, the GEPER address setting and the emails (never a patient detail, never an id).

Part B (a real database, the real writers): a placed order tells the laboratory; a failed analysis (refused by the service, or out of
attempts) tells the laboratory and whoever asked; nothing is told twice; another organisation hears nothing; the switch turns them off;
an act whose alerts cannot be written still succeeds.

Part C (the real app over HTTP): each member of staff reads and marks only their own alerts.

SYNTHETIC DATA ONLY. Report-ready alerts are in test_staff_alerts_report_ready.py (they need the review fixtures)."""

from __future__ import annotations

import uuid

import pytest

from clinical import staff_alerts as sa
from clinical.data_access import NotFoundError
from clinical.tests.test_analysis_requests import VCF, _ask, _sample, _system, _user
from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures are used by name)
    PASSWORD,
    STAFF_COOKIE,
    T0,
    _staff_login,
    clinical_dsn,
    client,
    conn,
    dao,
    reset_the_login_throttle,
    world,
)

# ── A. no database ───────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_switch_defaults_on_and_a_typo_never_silences_it():
    assert sa.mode({}) == sa.ON and sa.enabled({})
    assert sa.mode({sa.SWITCH_ENV: "OFF"}) == sa.OFF and not sa.enabled({sa.SWITCH_ENV: "off"})
    assert sa.mode({sa.SWITCH_ENV: " screen "}) == sa.SCREEN and sa.enabled({sa.SWITCH_ENV: "screen"})
    assert sa.mode({sa.SWITCH_ENV: "of"}) == sa.ON
    # no outgoing mail in a test run, so no email whatever the switch says
    assert not sa.emails_enabled({}) and not sa.emails_enabled({sa.SWITCH_ENV: "screen"})


def test_the_geper_failure_address_is_optional_and_plain():
    assert sa.geper_failure_addresses({}) == []
    raw = "ops@geper.in, OPS@geper.in ,bad address@x, two@@x, lab@geper.in"
    assert sa.geper_failure_addresses({sa.ANALYSIS_FAILURE_EMAIL_ENV: raw}) == ["ops@geper.in", "lab@geper.in"]


@pytest.mark.parametrize("kind", sa.KINDS)
def test_the_emails_name_the_kind_and_the_hospital_and_nothing_else(kind):
    subject, body = sa.compose(kind, "City Hospital\nBcc: x@y.test", {"CLINICAL_STAFF_CONSOLE_URL": "https://staff.example.test/staff"})
    assert "\n" not in subject and sa.TITLES[kind] in subject
    assert "City Hospital Bcc: x@y.test" in body and "https://staff.example.test/staff" in body
    assert "no patient details" in body
    g_subject, g_body = sa.compose(kind, "City Hospital", {}, for_geper=True)
    assert "City Hospital" in g_subject and "no patient details" in g_body
    assert sa.notify(kind, ["a@hospital.test"], "City Hospital") == 0  # mail is not configured: nothing sent, nothing fails
    assert sa.notify("not_a_kind", ["a@hospital.test"], "x") == 0


# ── B. the data layer ────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _alerts(conn, org_id, kind=None):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT recipient_user_id, kind, subject_type, subject_id, order_id, occurrence FROM staff_alerts WHERE org_id = %s "
            "AND (%s::text IS NULL OR kind = %s::text) ORDER BY created_at, recipient_user_id",
            (org_id, kind, kind),
        )
        rows = cur.fetchall()
    conn.commit()
    return rows


def _people(dao, conn, org, tag):
    """A Lab technician, an Approver and an Auditor of `org` (each one role only), and a disabled Lab technician."""
    tech = _user(dao, conn, org, f"tech-{tag}@a.example", ["Lab technician"])
    approver = _user(dao, conn, org, f"approver-{tag}@a.example", ["Approver"])
    auditor = _user(dao, conn, org, f"auditor-{tag}@a.example", ["Auditor"])
    gone = _user(dao, conn, org, f"gone-{tag}@a.example", ["Lab technician"])
    with conn.cursor() as cur:
        cur.execute("UPDATE users SET disabled = true WHERE user_id = %s", (gone.user_id,))
    conn.commit()
    return tech, approver, auditor, gone


class TestNewOrder:
    def test_the_laboratory_hears_once_and_nobody_else(self, dao, conn, world):
        org = world["a"]
        tech, approver, auditor, gone = _people(dao, conn, org, "o")
        order_id, _sample_id, _ = _sample(dao, org, qc=None)
        rows = _alerts(conn, org["org_id"], sa.NEW_ORDER)
        # the placer (who also holds Lab technician) is not told about their own order; the disabled account is not told
        assert [(r[0], r[2], r[3], r[4], r[5]) for r in rows] == [(tech.user_id, "order", order_id, order_id, 1)]
        assert _alerts(conn, world["b"]["org_id"]) == []
        # placing it again is refused and writes nothing more
        with pytest.raises(ValueError):
            dao.place_order(org["staff"], order_id)
        assert len(_alerts(conn, org["org_id"], sa.NEW_ORDER)) == 1

    def test_switched_off_nothing_is_written_and_the_order_is_placed(self, dao, conn, world, monkeypatch):
        org = world["a"]
        _people(dao, conn, org, "off")
        monkeypatch.setenv(sa.SWITCH_ENV, "off")
        order_id, _s, _c = _sample(dao, org, qc=None)
        assert _alerts(conn, org["org_id"]) == []
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM orders WHERE order_id = %s", (order_id,))
            assert cur.fetchone()[0] != "draft"  # placed (and its sample since received)
        conn.commit()

    def test_an_alert_that_cannot_be_written_never_stops_the_order(self, dao, conn, world, monkeypatch):
        org = world["a"]
        _people(dao, conn, org, "broken")
        # the alert's subject type breaks the table's CHECK: the INSERT fails inside the savepoint, and only the alert is undone
        monkeypatch.setitem(sa.SUBJECT_TYPES, sa.NEW_ORDER, "report")
        order_id, _s, _c = _sample(dao, org, qc=None)
        with conn.cursor() as cur:
            cur.execute("SELECT state FROM orders WHERE order_id = %s", (order_id,))
            assert cur.fetchone()[0] != "draft"  # placed (and its sample since received)
            cur.execute("SELECT count(*) FROM audit_log WHERE org_id = %s AND action = 'order_placed'", (org["org_id"],))
            assert cur.fetchone()[0] >= 1
        conn.commit()
        assert _alerts(conn, org["org_id"], sa.NEW_ORDER) == []


class TestAnalysisFailed:
    def test_a_refusal_by_the_service_tells_the_laboratory_and_the_asker_once(self, dao, conn, world):
        org = world["a"]
        tech, approver, _auditor, _gone = _people(dao, conn, org, "f")
        order_id, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        system = _system(dao, org)
        dao.claim_due_analysis_requests(system)
        assert dao.record_analysis_request_outcome(system, made["request_id"], "failed", error_code="bij_ai_refused")
        rows = _alerts(conn, org["org_id"], sa.ANALYSIS_FAILED)
        assert {r[0] for r in rows} == {tech.user_id, org["staff"].user_id}  # the Lab technician, and the person who asked
        assert {(r[2], r[3], r[4]) for r in rows} == {("analysis_request", made["request_id"], order_id)}
        # a second failure report changes nothing and tells nobody again
        assert not dao.record_analysis_request_outcome(system, made["request_id"], "failed", error_code="bij_ai_refused")
        assert len(_alerts(conn, org["org_id"], sa.ANALYSIS_FAILED)) == 2

    def test_a_transient_error_or_a_service_retry_is_not_a_failure(self, dao, conn, world):
        org = world["a"]
        _people(dao, conn, org, "t")
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        system = _system(dao, org)
        dao.claim_due_analysis_requests(system)
        dao.record_analysis_request_outcome(system, made["request_id"], "retry", error_code="bij_ai_timeout")
        assert _alerts(conn, org["org_id"], sa.ANALYSIS_FAILED) == []

    def test_running_out_of_attempts_is_a_failure(self, dao, conn, world):
        from clinical.data_access import ANALYSIS_REQUEST_MAX_ATTEMPTS

        org = world["a"]
        tech, _a, _b, _c = _people(dao, conn, org, "x")
        _, sample_id, _ = _sample(dao, org)
        made = _ask(dao, org["staff"], sample_id)
        with conn.cursor() as cur:  # ARRANGEMENT: the request has used every attempt and is due again
            cur.execute(
                "UPDATE analysis_requests SET attempts = %s, next_attempt_at = now() - interval '1 second' WHERE request_id = %s",
                (ANALYSIS_REQUEST_MAX_ATTEMPTS, made["request_id"]),
            )
        conn.commit()
        assert dao.claim_due_analysis_requests(_system(dao, org)) == []
        assert {r[0] for r in _alerts(conn, org["org_id"], sa.ANALYSIS_FAILED)} == {tech.user_id, org["staff"].user_id}


# ── C. over HTTP ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _login(client, org, session_email):
    client.cookies.set(STAFF_COOKIE, _staff_login(client, org["org_id"], session_email))
    return client


class TestTheList:
    def test_each_person_reads_and_marks_only_their_own(self, dao, conn, world, client):
        org = world["a"]
        _people(dao, conn, org, "h")
        order_id, _s, _c = _sample(dao, org, qc=None)
        second, _s2, _c2 = _sample(dao, org, qc=None)
        tech = _login(client, org, "tech-h@a.example")
        listed = tech.get("/alerts")
        assert listed.status_code == 200, listed.text
        body = listed.json()
        assert body["total"] == 2 and body["unread"] == 2 and body["limit"] == 50 and body["offset"] == 0
        assert [a["order_id"] for a in body["alerts"]] == [str(second), str(order_id)]  # newest first
        first = body["alerts"][1]
        assert first["kind"] == "new_order" and first["title"] == sa.TITLES[sa.NEW_ORDER] and first["read"] is False
        assert set(first) == {"alert_id", "kind", "title", "subject_type", "subject_id", "order_id", "created_at", "read_at", "read"}

        marked = tech.post(f"/alerts/{first['alert_id']}/read")
        assert marked.status_code == 200 and marked.json()["read"] is True
        read_at = marked.json()["read_at"]
        assert tech.post(f"/alerts/{first['alert_id']}/read").json()["read_at"] == read_at  # the first time counts
        assert tech.get("/alerts?unread_only=true").json()["total"] == 1
        assert tech.post("/alerts/read-all").json() == {"marked": 1}
        assert tech.get("/alerts").json()["unread"] == 0

        # the Approver has none, and cannot mark the technician's
        approver = _login(client, org, "approver-h@a.example")
        assert approver.get("/alerts").json()["total"] == 0
        assert approver.post(f"/alerts/{first['alert_id']}/read").status_code == 404
        assert approver.post("/alerts/not-a-uuid/read").status_code == 404
        # another organisation's staff neither see nor mark it
        other = _login(client, world["b"], world["b"]["staff_email"])
        assert other.get("/alerts").json()["total"] == 0
        assert other.post(f"/alerts/{first['alert_id']}/read").status_code == 404

    def test_without_a_session_it_is_401(self, client):
        client.cookies.clear()
        assert client.get("/alerts").status_code == 401
        assert client.post("/alerts/read-all").status_code == 401

    def test_nothing_an_alert_holds_names_a_patient(self, dao, conn, world):
        org = world["a"]
        tech, _a, _b, _c = _people(dao, conn, org, "p")
        _sample(dao, org, qc=None)
        listed = dao.list_received_staff_alerts(tech)
        text = repr(listed)
        assert "First A" not in text and "analysis-request fixture" not in text and VCF not in text

    def test_an_unknown_alert_is_not_found_in_the_data_layer(self, dao, conn, world):
        tech, _a, _b, _c = _people(dao, conn, world["a"], "u")
        with pytest.raises(NotFoundError):
            dao.mark_staff_alert_read(tech, uuid.uuid4())
        with pytest.raises(NotFoundError):
            dao.mark_staff_alert_read(tech, "nonsense")
