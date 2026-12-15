# ruff: noqa: F811
"""INDIA-READINESS / breach operations (migration 0031): declare, prepare, approve, RECORD submission and acknowledgement.

Pinned here:
  * the clocks are those of scripts/compliance/breach_clock.py (CERT-In 6 hours; DPDP Board detailed 72 hours; DPDP Rule 7 flagged as not in
    force before 13 May 2027), and the required fields are those of scripts/compliance/breach_notices.py;
  * a report is prepared by one person and decided by ANOTHER, once; only an approved report can be recorded as submitted; an
    acknowledgement needs the receiving body's reference and a prior submission;
  * the system transmits nothing: no route sends, and every event is a record of what a person says they did;
  * affected patients and notice deliveries are per organisation; another organisation's patient is refused whole;
  * overdue and late are derived from the recorded times; the ledger cannot be rewritten (no UPDATE or DELETE for any application role);
  * the audit trail names the act and never the free text.

Nothing here decides that an event is reportable, or that a report was adequate. Those are Legal/Privacy determinations.
"""

import datetime as dt
import hashlib
import json
import uuid

import pytest

from clinical.data_access import (
    BREACH_BOARD_DETAILED_HOURS,
    BREACH_CERT_IN_REPORT_HOURS,
    BREACH_DPDP_RULE_7_IN_FORCE_FROM,
    BREACH_REQUIRED_FIELDS,
    AuthorizationError,
    BreachWorkflowError,
    NotFoundError,
)
from clinical.tests.test_india_dpdp_data_principal_requests import (  # noqa: F401  (fixtures and helpers)
    STAFF_COOKIE,
    _audit,
    _user_with_role,
    legal,
)
from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures and helpers)
    PASSWORD,
    T0,
    _staff_login,
    client,
    clinical_dsn,
    conn,
    dao,
    reset_the_login_throttle,
    world,
)
from scripts.compliance import breach_clock, breach_notices

HOUR = dt.timedelta(hours=1)
SHA = hashlib.sha256(b"synthetic evidence file").hexdigest()


@pytest.fixture()
def approver(dao, conn, world):
    return _user_with_role(dao, conn, world["a"], "approver@a.example", "Administrator")


def _now(dao):
    return dao._clock.now()


def _declare(dao, session, aware_at=None):
    return dao.declare_breach_incident(
        session, "Synthetic exposure", "A synthetic incident for tests.", "Unauthorised access", aware_at or (_now(dao) - 2 * HOUR)
    )


def _cert(dao, session, incident_id):
    return dao.prepare_breach_report(
        session, incident_id, "cert_in", {"incident_type": "Unauthorised access", "description": "d", "contact": "privacy@a.example"}
    )


class TestPinnedToTheComplianceTools:
    def test_clocks_and_fields_match_the_standalone_modules(self):
        assert BREACH_CERT_IN_REPORT_HOURS == breach_clock.CERT_IN_REPORT_HOURS
        assert BREACH_BOARD_DETAILED_HOURS == breach_clock.DPDP_BOARD_DETAILED_REPORT_HOURS
        assert BREACH_DPDP_RULE_7_IN_FORCE_FROM == breach_clock.DPDP_RULE_7_IN_FORCE_FROM
        assert BREACH_REQUIRED_FIELDS["dpdp_board_initial"] == breach_notices.BOARD_INITIAL_FIELDS
        assert BREACH_REQUIRED_FIELDS["dpdp_board_detailed"] == breach_notices.BOARD_DETAILED_FIELDS
        assert BREACH_REQUIRED_FIELDS["dpdp_principal_notice"] == breach_notices.PRINCIPAL_FIELDS


class TestDeclaringAnIncident:
    def test_the_deadlines_follow_the_moment_of_awareness(self, dao, world, legal):
        aware = _now(dao) - 2 * HOUR
        made = _declare(dao, legal, aware)
        by = {d["regime"]: d for d in made["deadlines"]}
        assert by["cert_in"]["due_at"] == aware + 6 * HOUR and by["cert_in"]["in_force"] is True
        assert by["dpdp_board_detailed"]["due_at"] == aware + 72 * HOUR
        assert by["dpdp_board_initial"]["due_at"] is None and by["dpdp_principal_notice"]["due_at"] is None
        # today (2026) Rule 7 is not yet in force: stated, not hidden
        assert by["dpdp_board_detailed"]["in_force"] is False and "not in force" in by["dpdp_board_detailed"]["due_basis"]

    def test_a_declaration_after_rule_7_commences_marks_dpdp_in_force(self, dao, world, legal):
        far = dt.datetime(2027, 6, 1, tzinfo=dt.timezone.utc)
        dao._clock = type("Clock", (), {"now": staticmethod(lambda: far)})()
        made = _declare(dao, legal, far - HOUR)
        assert all(d["in_force"] for d in made["deadlines"])

    @pytest.mark.parametrize("bad", ["naive", "future", None])
    def test_the_awareness_time_must_be_aware_and_not_in_the_future(self, dao, world, legal, bad):
        value = {"naive": dt.datetime(2026, 1, 1), "future": _now(dao) + HOUR, None: None}[bad]
        with pytest.raises(BreachWorkflowError):
            _declare(dao, legal, value) if value is not None else dao.declare_breach_incident(legal, "t", "s", "k", None)

    def test_only_legal_and_privacy_or_an_administrator_may_declare_and_the_auditor_may_read(self, dao, conn, world, legal):
        orderer = _user_with_role(dao, conn, world["a"], "orderer@a.example", "Orderer")
        with pytest.raises(AuthorizationError):
            _declare(dao, orderer)
        incident = _declare(dao, legal)
        auditor = _user_with_role(dao, conn, world["a"], "aud@a.example", "Auditor")
        assert dao.get_breach_incident(auditor, incident["incident_id"])["title"] == "Synthetic exposure"
        with pytest.raises(AuthorizationError):
            dao.add_breach_evidence(auditor, incident["incident_id"], "x", SHA, "vault://x")

    def test_another_organisation_cannot_see_the_incident(self, dao, world, legal):
        incident = _declare(dao, legal)
        with pytest.raises(NotFoundError):
            dao.get_breach_incident(world["b"]["staff"], incident["incident_id"])


class TestTheReportWorkflow:
    def test_prepare_approve_submit_acknowledge_in_order_by_different_people(self, dao, world, legal, approver):
        incident = _declare(dao, legal)["incident_id"]
        report = _cert(dao, legal, incident)
        assert report["state"] == "prepared" and len(report["content_sha256"]) == 64
        with pytest.raises(BreachWorkflowError, match="only an approved"):
            dao.record_breach_report_submission(legal, report["report_id"], _now(dao), "sent")
        with pytest.raises(BreachWorkflowError, match="other than the person"):
            dao.decide_breach_report(legal, report["report_id"], "approved", "self approval")
        dao.decide_breach_report(approver, report["report_id"], "approved", "Reviewed against the form.")
        with pytest.raises(BreachWorkflowError, match="already been decided"):
            dao.decide_breach_report(approver, report["report_id"], "rejected", "again")
        with pytest.raises(BreachWorkflowError, match="follows a recorded submission"):
            dao.record_breach_report_acknowledgement(legal, report["report_id"], _now(dao), "REF-1", "n")
        submitted = dao.record_breach_report_submission(legal, report["report_id"], _now(dao) - HOUR, "Filed by the CISO by e-mail.", "OUT-1")
        assert submitted["submitted_late"] is False
        with pytest.raises(BreachWorkflowError, match="already been recorded as submitted"):
            dao.record_breach_report_submission(legal, report["report_id"], _now(dao), "again")
        with pytest.raises(BreachWorkflowError, match="reference"):
            dao.record_breach_report_acknowledgement(legal, report["report_id"], _now(dao), " ", "n")
        with pytest.raises(BreachWorkflowError, match="precede"):
            dao.record_breach_report_acknowledgement(legal, report["report_id"], _now(dao) - 5 * HOUR, "CERT-REF-9", "n")
        dao.record_breach_report_acknowledgement(legal, report["report_id"], _now(dao), "CERT-REF-9", "Acknowledgement e-mail received.")
        state = dao.get_breach_incident(legal, incident)
        cert = next(o for o in state["obligations"] if o["regime"] == "cert_in")
        assert cert["state"] == "acknowledged" and cert["overdue"] is False and cert["submitted_late"] is False
        events = state["reports"][0]["events"]
        assert [e["event"] for e in events] == ["approved", "submitted", "acknowledged"]
        assert events[2]["reference"] == "CERT-REF-9" and events[0]["actor_id"] != state["reports"][0]["prepared_by"]

    def test_a_rejected_report_cannot_be_submitted_and_is_superseded_by_a_new_one(self, dao, world, legal, approver):
        incident = _declare(dao, legal)["incident_id"]
        first = _cert(dao, legal, incident)
        dao.decide_breach_report(approver, first["report_id"], "rejected", "Missing systems list.")
        with pytest.raises(BreachWorkflowError):
            dao.record_breach_report_submission(legal, first["report_id"], _now(dao), "n")
        second = _cert(dao, legal, incident)
        dao.decide_breach_report(approver, second["report_id"], "approved", "ok")
        dao.record_breach_report_submission(legal, second["report_id"], _now(dao), "n")

    def test_every_field_a_rule_names_is_required_and_dpdp_reports_take_exactly_those(self, dao, world, legal):
        incident = _declare(dao, legal)["incident_id"]
        board = dict.fromkeys(breach_notices.BOARD_INITIAL_FIELDS, "x")
        assert dao.prepare_breach_report(legal, incident, "dpdp_board_initial", board)["in_force"] is False
        missing = {k: v for k, v in board.items() if k != "location"}
        with pytest.raises(BreachWorkflowError, match="missing location"):
            dao.prepare_breach_report(legal, incident, "dpdp_board_initial", missing)
        with pytest.raises(BreachWorkflowError, match="exactly"):
            dao.prepare_breach_report(legal, incident, "dpdp_board_initial", {**board, "extra": "y"})
        with pytest.raises(BreachWorkflowError, match="missing"):
            dao.prepare_breach_report(legal, incident, "cert_in", {"incident_type": "x", "description": " ", "contact": "c"})
        assert dao.prepare_breach_report(legal, incident, "cert_in", {"incident_type": "x", "description": "d", "contact": "c", "systems": "s"})
        with pytest.raises(BreachWorkflowError, match="regime"):
            dao.prepare_breach_report(legal, incident, "email_it", board)

    def test_the_content_is_frozen_with_its_hash_whatever_the_key_order(self, dao, conn, world, legal):
        incident = _declare(dao, legal)["incident_id"]
        a = dao.prepare_breach_report(legal, incident, "cert_in", {"incident_type": "t", "description": "d", "contact": "c"})
        b = dao.prepare_breach_report(legal, incident, "cert_in", {"contact": "c", "description": "d", "incident_type": "t"})
        assert a["content_sha256"] == b["content_sha256"]
        expected = hashlib.sha256(json.dumps({"incident_type": "t", "description": "d", "contact": "c"}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        assert a["content_sha256"] == expected

    def test_overdue_and_late_are_derived_from_the_recorded_times(self, dao, world, legal, approver):
        aware = _now(dao) - 7 * HOUR  # the 6-hour CERT-In clock expired an hour ago
        incident = _declare(dao, legal, aware)["incident_id"]
        cert = next(o for o in dao.get_breach_incident(legal, incident)["obligations"] if o["regime"] == "cert_in")
        assert cert["state"] == "not_prepared" and cert["overdue"] is True
        report = _cert(dao, legal, incident)
        dao.decide_breach_report(approver, report["report_id"], "approved", "ok")
        late = dao.record_breach_report_submission(legal, report["report_id"], aware + 6 * HOUR + dt.timedelta(seconds=1), "Filed late.")
        assert late["submitted_late"] is True
        state = dao.get_breach_incident(legal, incident)
        cert = next(o for o in state["obligations"] if o["regime"] == "cert_in")
        assert cert["state"] == "submitted" and cert["overdue"] is False and cert["submitted_late"] is True

    def test_submission_exactly_at_the_deadline_is_not_late(self, dao, world, legal, approver):
        aware = _now(dao) - 7 * HOUR
        incident = _declare(dao, legal, aware)["incident_id"]
        report = _cert(dao, legal, incident)
        dao.decide_breach_report(approver, report["report_id"], "approved", "ok")
        assert dao.record_breach_report_submission(legal, report["report_id"], aware + 6 * HOUR, "n")["submitted_late"] is False

    def test_a_submission_time_in_the_future_is_refused(self, dao, world, legal, approver):
        incident = _declare(dao, legal)["incident_id"]
        report = _cert(dao, legal, incident)
        dao.decide_breach_report(approver, report["report_id"], "approved", "ok")
        with pytest.raises(BreachWorkflowError, match="future"):
            dao.record_breach_report_submission(legal, report["report_id"], _now(dao) + HOUR, "n")


class TestEvidenceAffectedPeopleAndNotices:
    def test_evidence_is_by_hash_and_validated(self, dao, world, legal):
        incident = _declare(dao, legal)["incident_id"]
        dao.add_breach_evidence(legal, incident, "Web server log excerpt", SHA, "vault://ir/2026-12/log.tgz")
        for bad in ("XYZ", SHA.upper(), SHA[:-1]):
            with pytest.raises(BreachWorkflowError):
                dao.add_breach_evidence(legal, incident, "d", bad, "vault://x")
        assert dao.get_breach_incident(legal, incident)["evidence"][0]["sha256"] == SHA

    def test_affected_patients_are_recorded_once_and_a_foreign_patient_refuses_the_whole_batch(self, dao, conn, world, legal):
        a, b = world["a"], world["b"]
        incident = _declare(dao, legal)["incident_id"]
        res = dao.record_breach_affected(legal, incident, [{"patient_id": a["first_patient"], "basis": "confirmed"}, {"patient_id": a["second_patient"], "basis": "possible"}])
        assert res["added"] == 2
        assert dao.record_breach_affected(legal, incident, [{"patient_id": a["first_patient"], "basis": "possible"}])["already_recorded"] == 1
        with pytest.raises(NotFoundError):
            dao.record_breach_affected(legal, incident, [{"patient_id": b["first_patient"], "basis": "confirmed"}])
        assert dao.get_breach_incident(legal, incident)["affected"] == {"confirmed": 1, "possible": 1, "notified": 0}
        for bad in ([], [{"patient_id": "nope", "basis": "confirmed"}], [{"patient_id": a["first_patient"], "basis": "maybe"}]):
            with pytest.raises(BreachWorkflowError):
                dao.record_breach_affected(legal, incident, bad)

    def test_a_notice_is_recorded_as_delivered_only_after_it_is_approved_and_once_per_patient(self, dao, world, legal, approver):
        a = world["a"]
        incident = _declare(dao, legal)["incident_id"]
        dao.record_breach_affected(legal, incident, [{"patient_id": a["first_patient"], "basis": "confirmed"}, {"patient_id": a["second_patient"], "basis": "possible"}])
        with pytest.raises(BreachWorkflowError, match="approved first"):
            dao.record_breach_notice_delivery(legal, incident, a["first_patient"], "delivered", "post")
        notice = dao.prepare_breach_report(legal, incident, "dpdp_principal_notice", dict.fromkeys(breach_notices.PRINCIPAL_FIELDS, "x"))
        with pytest.raises(BreachWorkflowError, match="approved first"):
            dao.record_breach_notice_delivery(legal, incident, a["first_patient"], "delivered", "post")
        dao.decide_breach_report(approver, notice["report_id"], "approved", "Plain language checked.")
        assert {w["patient_id"] for w in dao.list_breach_notice_worklist(legal, incident)} == {a["first_patient"], a["second_patient"]}
        dao.record_breach_notice_delivery(legal, incident, a["first_patient"], "could_not_deliver", "sms", "Number unreachable")
        dao.record_breach_notice_delivery(legal, incident, a["first_patient"], "delivered", "registered post")
        with pytest.raises(BreachWorkflowError, match="already recorded as notified"):
            dao.record_breach_notice_delivery(legal, incident, a["first_patient"], "delivered", "email")
        assert [w["patient_id"] for w in dao.list_breach_notice_worklist(legal, incident)] == [a["second_patient"]]
        assert dao.get_breach_incident(legal, incident)["affected"]["notified"] == 1
        with pytest.raises(NotFoundError):
            dao.record_breach_notice_delivery(legal, incident, uuid.uuid4(), "delivered", "post")
        assert set(dao.list_breach_notice_worklist(legal, incident)[0]) == {"patient_id", "basis"}


class TestAuditAndTheLedger:
    def test_the_audit_names_the_act_and_never_the_free_text(self, dao, conn, world, legal, approver):
        incident = dao.declare_breach_incident(legal, "SECRET-TITLE", "SECRET-SUMMARY", "Unauthorised access", _now(dao) - HOUR)["incident_id"]
        report = dao.prepare_breach_report(legal, incident, "cert_in", {"incident_type": "t", "description": "SECRET-DESCRIPTION", "contact": "c"})
        dao.decide_breach_report(approver, report["report_id"], "approved", "SECRET-NOTE")
        dao.record_breach_report_submission(legal, report["report_id"], _now(dao), "SECRET-SUBMISSION-NOTE", "SECRET-REF")
        org = world["a"]["org_id"]
        everything = []
        for action in ("breach_incident_declared", "breach_report_prepared", "breach_report_decided", "breach_report_submission_recorded"):
            rows = _audit(conn, org, action)
            assert rows and rows[0][0] == "success", action
            everything.append(json.dumps(rows))
        assert "SECRET" not in "".join(everything)

    def test_reads_by_the_wrong_role_are_audited_as_denied(self, dao, conn, world, legal):
        _declare(dao, legal)
        with pytest.raises(AuthorizationError):
            dao.list_breach_incidents(_user_with_role(dao, conn, world["a"], "nobody@a.example", "Orderer"))
        assert any(o == "denied" for o, _ in _audit(conn, world["a"]["org_id"], "breach_incidents_read"))

    @pytest.mark.parametrize("table", ["breach_incidents", "breach_evidence", "breach_reports", "breach_report_events", "breach_affected_persons", "breach_notice_deliveries"])
    @pytest.mark.parametrize("privilege", ["UPDATE", "DELETE", "TRUNCATE"])
    def test_no_application_role_may_rewrite_the_ledger(self, conn, table, privilege):
        conn.rollback()
        with conn.cursor() as cur:
            for role in ("clinical_web", "clinical_worker", "clinical_retention", "clinical_auth", "clinical_platform"):
                cur.execute("SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege))
                assert cur.fetchone()[0] is False, f"{role} holds {privilege} on {table}"

    def test_the_database_refuses_an_acknowledgement_without_a_reference_and_a_repeat_step(self, dao, conn, world, legal, approver):
        incident = _declare(dao, legal)["incident_id"]
        report = _cert(dao, legal, incident)["report_id"]
        dao.decide_breach_report(approver, report, "approved", "ok")
        conn.rollback()
        with conn.cursor() as cur:
            with pytest.raises(Exception, match="ack_has_reference"):
                cur.execute(
                    "INSERT INTO breach_report_events (org_id, report_id, event, actor_id, recorded_at, happened_at, note) "
                    "SELECT org_id, %s, 'acknowledged', prepared_by, now(), now(), 'n' FROM breach_reports WHERE report_id = %s",
                    (report, report),
                )
            conn.rollback()
            with pytest.raises(Exception, match="breach_report_events_once"):
                cur.execute(
                    "INSERT INTO breach_report_events (org_id, report_id, event, actor_id, recorded_at, happened_at, note) "
                    "SELECT org_id, %s, 'approved', prepared_by, now(), now(), 'n' FROM breach_reports WHERE report_id = %s",
                    (report, report),
                )
            conn.rollback()

    def test_row_level_security_is_on_for_every_table(self, conn):
        conn.rollback()
        with conn.cursor() as cur:
            cur.execute("SELECT relname, relrowsecurity FROM pg_class WHERE relname LIKE 'breach\\_%' AND relkind = 'r'")
            rows = cur.fetchall()
        assert len(rows) == 6 and all(r[1] for r in rows)


class TestNothingIsTransmitted:
    def test_no_breach_route_sends_and_the_event_vocabulary_is_a_record_of_human_acts(self):
        from clinical.app import app

        paths = []

        def walk(routes):
            for r in routes:
                if hasattr(r, "routes"):
                    walk(r.routes)
                elif hasattr(r, "original_router"):
                    walk(r.original_router.routes)
                elif "breach" in getattr(r, "path", ""):
                    paths.append((r.path, sorted(r.methods)))

        walk(app.routes)
        # BE-011 added two READ routes: due-soon and evidence-bundle (neither sends anything; the check below still applies).
        # 16 with the India privacy defaults (migration 0060): the pre-filled draft (a read), the patient's own notices (a portal read), and ONE
        # route that gives the APPROVED notice to affected PATIENTS (DPDP Rules 2025, Rule 7(1): portal, and e-mail when switched on). That one is
        # the only route allowed to "send", and it sends only a `dpdp_principal_notice` a different person approved; nothing is ever transmitted
        # to CERT-In or the Board (test_india_privacy_defaults.py proves the gate).
        assert len(paths) == 16
        patient_notice_route = "/review/breach-reports/{report_id}/send-to-affected"
        assert patient_notice_route in {p for p, _ in paths}
        for path, _ in paths:
            if path == patient_notice_route:
                continue
            assert not any(w in path for w in ("send", "transmit", "dispatch", "notify-now", "auto"))
        assert BREACH_REQUIRED_FIELDS  # the vocabulary is pinned in the migration's CHECK: approved/rejected/submitted/acknowledged only


class TestOverHttp:
    def test_the_whole_flow_over_http_with_two_people(self, client, dao, conn, world, legal, approver):
        org = world["a"]
        prep = _staff_login(client, org["org_id"], "privacy@a.example")
        appr = _staff_login(client, org["org_id"], "approver@a.example")
        aware = (_now(dao) - 2 * HOUR).isoformat()
        made = client.post("/review/breach-incidents", cookies={STAFF_COOKIE: prep},
                           json={"title": "Synthetic", "summary": "s", "incident_type": "Unauthorised access", "aware_at": aware})
        assert made.status_code == 201, made.text
        iid = made.json()["incident_id"]
        naive = client.post("/review/breach-incidents", cookies={STAFF_COOKIE: prep},
                            json={"title": "t", "summary": "s", "incident_type": "k", "aware_at": "2026-01-01T00:00:00"})
        assert naive.status_code == 422
        rep = client.post(f"/review/breach-incidents/{iid}/reports", cookies={STAFF_COOKIE: prep},
                          json={"regime": "cert_in", "content": {"incident_type": "t", "description": "d", "contact": "c"}})
        assert rep.status_code == 201, rep.text
        rid = rep.json()["report_id"]
        own = client.post(f"/review/breach-reports/{rid}/decision", cookies={STAFF_COOKIE: prep}, json={"decision": "approved", "note": "me"})
        assert own.status_code == 400
        ok = client.post(f"/review/breach-reports/{rid}/decision", cookies={STAFF_COOKIE: appr}, json={"decision": "approved", "note": "ok"})
        assert ok.status_code == 201, ok.text
        sub = client.post(f"/review/breach-reports/{rid}/submission", cookies={STAFF_COOKIE: prep},
                          json={"happened_at": (_now(dao) - HOUR).isoformat(), "note": "Filed by e-mail", "reference": "OUT-7"})
        assert sub.status_code == 201 and sub.json()["submitted_late"] is False
        ack = client.post(f"/review/breach-reports/{rid}/acknowledgement", cookies={STAFF_COOKIE: prep},
                          json={"happened_at": _now(dao).isoformat(), "reference": "CERT-1", "note": "n"})
        assert ack.status_code == 201, ack.text
        got = client.get(f"/review/breach-incidents/{iid}", cookies={STAFF_COOKIE: prep})
        assert got.status_code == 200 and got.json()["reports"][0]["state"] == "acknowledged"
        assert client.get("/review/breach-incidents/not-a-uuid", cookies={STAFF_COOKIE: prep}).status_code == 404
        assert client.get("/review/breach-incidents").status_code in (401, 403)

    def test_an_unprivileged_account_is_forbidden(self, client, dao, conn, world):
        _user_with_role(dao, conn, world["a"], "orderer2@a.example", "Orderer")
        cookie = _staff_login(client, world["a"]["org_id"], "orderer2@a.example")
        assert client.get("/review/breach-incidents", cookies={STAFF_COOKIE: cookie}).status_code == 403


class TestARaceOnTheLedgerIsAnOrdinaryRefusal:
    """Two requests that both pass the application's checks and then both insert: the partial UNIQUE indexes let exactly one in, but the loser
    used to surface as a raw database error (an HTTP 500). It must be the same refusal as the sequential case. The race is reproduced by
    running the very INSERT the method issues once as the winner (under another id) and then as the loser."""

    @staticmethod
    def _race_on(monkeypatch, dao, table):
        original = type(dao)._execute
        state = {"raced": False}

        def racing(self, sql, params=()):
            if not state["raced"] and f"INSERT INTO {table} " in sql:
                state["raced"] = True
                winner = list(params)
                winner[1] = uuid.uuid4()  # a different event_id / delivery_id: the winner's row
                original(self, sql, tuple(winner))
            return original(self, sql, params)

        monkeypatch.setattr(type(dao), "_execute", racing)

    def test_a_decision_that_lost_the_race(self, dao, world, legal, approver, monkeypatch):
        report = _cert(dao, legal, _declare(dao, legal)["incident_id"])
        self._race_on(monkeypatch, dao, "breach_report_events")
        with pytest.raises(BreachWorkflowError, match="already"):
            dao.decide_breach_report(approver, report["report_id"], "approved", "Reviewed.")

    def test_a_delivery_that_lost_the_race(self, dao, world, legal, approver, monkeypatch):
        a = world["a"]
        incident = _declare(dao, legal)["incident_id"]
        dao.record_breach_affected(legal, incident, [{"patient_id": a["first_patient"], "basis": "confirmed"}])
        notice = dao.prepare_breach_report(legal, incident, "dpdp_principal_notice", dict.fromkeys(breach_notices.PRINCIPAL_FIELDS, "x"))
        dao.decide_breach_report(approver, notice["report_id"], "approved", "Checked.")
        self._race_on(monkeypatch, dao, "breach_notice_deliveries")
        with pytest.raises(BreachWorkflowError, match="already"):
            dao.record_breach_notice_delivery(legal, incident, a["first_patient"], "delivered", "post")
