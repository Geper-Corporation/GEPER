# ruff: noqa: F811
"""BE-011: structured incident fields, a due-soon read, and the evidence bundle.

Pinned here:
  * the incident category list is a PLACEHOLDER (it is not the CERT-In list and not confirmed by counsel): its exact content is pinned so that a
    change is a deliberate edit, a category outside it is refused, and the bundle says the list is unconfirmed;
  * the structured fields (category, affected systems, detection time, a reporter who may differ from the declarer) round-trip, are validated, and
    stay within the organisation;
  * the due-soon read lists what is overdue or falls due inside the warning window, drops what was submitted, ignores "without delay" and not-yet
    -in-force obligations, takes its window from the call or from configuration, and shows one organisation only;
  * a simulated incident yields a complete evidence bundle whose digest can be recomputed, which says it is UNSIGNED, and which holds counts of
    people and never an identifier of one;
  * nothing here transmits: both new routes are GETs.
"""

import datetime as dt
import hashlib
import json

import pytest

from clinical.data_access import (
    BREACH_INCIDENT_CATEGORIES_UNCONFIRMED,
    BREACH_WARN_HOURS_ENV,
    AuthorizationError,
    BreachWorkflowError,
    NotFoundError,
)
from clinical.tests.test_india_breach_workflow import (  # noqa: F401  (fixtures and helpers)
    SHA,
    STAFF_COOKIE,
    _audit,
    _cert,
    _declare,
    _now,
    _staff_login,
    _user_with_role,
    approver,
    client,
    clinical_dsn,
    conn,
    dao,
    legal,
    reset_the_login_throttle,
    world,
)

HOUR = dt.timedelta(hours=1)


def _declare_with(dao, session, **fields):
    aware = fields.pop("aware_at", _now(dao) - 2 * HOUR)
    return dao.declare_breach_incident(session, "Synthetic exposure", "A synthetic incident.", "Unauthorised access", aware, **fields)


class TestTheCategoryListIsAPlaceholder:
    def test_the_list_is_pinned_so_a_change_is_deliberate(self):
        assert BREACH_INCIDENT_CATEGORIES_UNCONFIRMED == (
            "unauthorised_access", "credential_compromise", "data_exfiltration", "malware_or_ransomware", "denial_of_service",
            "web_application_compromise", "insider_misuse", "lost_or_stolen_device", "third_party_or_supplier_incident", "other",
        )
        assert len(set(BREACH_INCIDENT_CATEGORIES_UNCONFIRMED)) == len(BREACH_INCIDENT_CATEGORIES_UNCONFIRMED)

    def test_a_category_outside_the_list_is_refused_and_one_inside_is_kept(self, dao, world, legal):
        with pytest.raises(BreachWorkflowError, match="placeholder"):
            _declare_with(dao, legal, incident_category="ransomware-ish")
        made = _declare_with(dao, legal, incident_category="malware_or_ransomware")
        assert dao.get_breach_incident(legal, made["incident_id"])["incident_category"] == "malware_or_ransomware"

    def test_the_list_is_not_claimed_to_be_official(self):
        import inspect

        from clinical import data_access

        source = inspect.getsource(data_access)
        assert "NOT the CERT-In list" in source and "not confirmed by counsel" in source


class TestTheStructuredFields:
    def test_they_default_to_nothing_for_an_incident_declared_the_old_way(self, dao, world, legal):
        got = dao.get_breach_incident(legal, _declare(dao, legal)["incident_id"])
        assert got["incident_category"] is None and got["affected_systems"] is None
        assert got["detected_at"] is None and got["reporter_user_id"] is None

    def test_they_round_trip_and_the_reporter_can_differ_from_the_declarer(self, dao, conn, world, legal):
        reporter = _user_with_role(dao, conn, world["a"], "reporter@a.example", "Orderer")
        detected = _now(dao) - 3 * HOUR
        made = _declare_with(
            dao, legal, incident_category="credential_compromise", affected_systems=["  lims-web ", "report-store"], detected_at=detected,
            reporter_user_id=reporter.user_id,
        )
        got = dao.get_breach_incident(legal, made["incident_id"])
        assert got["affected_systems"] == ["lims-web", "report-store"]
        assert got["detected_at"] == detected
        assert got["reporter_user_id"] == reporter.user_id and got["reporter_user_id"] != got["declared_by"]
        assert [i["incident_category"] for i in dao.list_breach_incidents(legal)] == ["credential_compromise"]

    def test_the_reporter_must_belong_to_the_same_organisation(self, dao, world, legal):
        with pytest.raises(BreachWorkflowError, match="not a user of this organisation"):
            _declare_with(dao, legal, reporter_user_id=world["b"]["staff"].user_id)

    @pytest.mark.parametrize(
        "bad",
        [
            {"affected_systems": ["s"] * 51},
            {"affected_systems": [""]},
            {"affected_systems": "lims"},
            {"affected_systems": ["x" * 201]},
            {"detected_at": "yesterday"},
        ],
    )
    def test_malformed_fields_are_refused(self, dao, world, legal, bad):
        with pytest.raises((BreachWorkflowError, ValueError)):
            _declare_with(dao, legal, **bad)

    def test_a_detection_time_in_the_future_or_without_a_zone_is_refused(self, dao, world, legal):
        with pytest.raises(BreachWorkflowError, match="future"):
            _declare_with(dao, legal, detected_at=_now(dao) + HOUR)
        with pytest.raises(BreachWorkflowError, match="timezone"):
            _declare_with(dao, legal, detected_at=dt.datetime(2026, 1, 1))


class TestDueSoon:
    def _regimes(self, result):
        return {(str(i["incident_id"]), i["regime"]): i for i in result["items"]}

    def test_overdue_and_due_soon_are_listed_and_the_rest_are_not(self, dao, world, legal):
        soon = _declare(dao, legal, _now(dao) - 5 * HOUR)["incident_id"]      # CERT-In due in 1 hour
        late = _declare(dao, legal, _now(dao) - 8 * HOUR)["incident_id"]      # CERT-In overdue by 2 hours
        far = _declare(dao, legal, _now(dao) - 1 * HOUR)["incident_id"]       # CERT-In due in 5 hours
        got = self._regimes(dao.list_breach_due_soon(legal))
        assert got[(str(soon), "cert_in")]["level"] == "due_soon"
        assert got[(str(late), "cert_in")]["level"] == "overdue" and got[(str(late), "cert_in")]["seconds_until_due"] < 0
        assert (str(far), "cert_in") not in got
        # only the 6-hour clock is in force and fixed in 2026: no other regime appears
        assert {r for _, r in got} == {"cert_in"}

    def test_a_wider_window_catches_the_later_deadline_and_the_order_is_by_due_time(self, dao, world, legal):
        a = _declare(dao, legal, _now(dao) - 1 * HOUR)["incident_id"]
        b = _declare(dao, legal, _now(dao) - 5 * HOUR)["incident_id"]
        out = dao.list_breach_due_soon(legal, within_hours=6)
        assert [str(i["incident_id"]) for i in out["items"]] == [str(b), str(a)]
        assert out["within_hours"] == 6.0

    def test_the_window_comes_from_configuration_when_the_call_gives_none(self, dao, world, legal, monkeypatch):
        _declare(dao, legal, _now(dao) - 1 * HOUR)
        assert dao.list_breach_due_soon(legal)["items"] == []
        monkeypatch.setenv(BREACH_WARN_HOURS_ENV, "6")
        assert len(dao.list_breach_due_soon(legal)["items"]) == 1
        monkeypatch.setenv(BREACH_WARN_HOURS_ENV, "soon")
        with pytest.raises(BreachWorkflowError):
            dao.list_breach_due_soon(legal)

    @pytest.mark.parametrize("bad", [0, -1, 169, True])
    def test_a_silly_window_is_refused(self, dao, world, legal, bad):
        with pytest.raises(BreachWorkflowError):
            dao.list_breach_due_soon(legal, within_hours=bad)

    def test_a_submitted_report_stops_the_warning(self, dao, world, legal, approver):
        incident = _declare(dao, legal, _now(dao) - 5 * HOUR)["incident_id"]
        assert len(dao.list_breach_due_soon(legal)["items"]) == 1
        report = _cert(dao, legal, incident)
        assert dao.list_breach_due_soon(legal)["items"][0]["state"] == "prepared"
        dao.decide_breach_report(approver, report["report_id"], "approved", "Reviewed.")
        assert dao.list_breach_due_soon(legal)["items"][0]["state"] == "approved"
        dao.record_breach_report_submission(legal, report["report_id"], _now(dao) - HOUR, "Filed.", "OUT-1")
        assert dao.list_breach_due_soon(legal)["items"] == []

    def test_it_shows_one_organisation_only_and_needs_a_breach_role_or_the_auditor(self, dao, conn, world, legal):
        _declare(dao, legal, _now(dao) - 5 * HOUR)
        assert dao.list_breach_due_soon(world["b"]["staff"])["items"] == []
        orderer = _user_with_role(dao, conn, world["a"], "o@a.example", "Orderer")
        with pytest.raises(AuthorizationError):
            dao.list_breach_due_soon(orderer)
        auditor = _user_with_role(dao, conn, world["a"], "aud@a.example", "Auditor")
        assert len(dao.list_breach_due_soon(auditor)["items"]) == 1

    def test_it_is_audited_without_free_text(self, dao, conn, world, legal):
        _declare(dao, legal, _now(dao) - 5 * HOUR)
        dao.list_breach_due_soon(legal)
        rows = _audit(conn, world["a"]["org_id"], "breach_due_soon_read")
        assert rows and "Synthetic" not in json.dumps(rows, default=str)


class TestTheEvidenceBundle:
    def _simulated_incident(self, dao, conn, world, legal, approver):
        reporter = _user_with_role(dao, conn, world["a"], "reporter@a.example", "Orderer")
        incident = _declare_with(
            dao, legal, aware_at=_now(dao) - 4 * HOUR, incident_category="data_exfiltration", affected_systems=["report-store"],
            detected_at=_now(dao) - 5 * HOUR, reporter_user_id=reporter.user_id,
        )["incident_id"]
        dao.add_breach_evidence(legal, incident, "Synthetic access log excerpt", SHA, "vault://synthetic/log-1")
        report = _cert(dao, legal, incident)
        dao.decide_breach_report(approver, report["report_id"], "approved", "Reviewed.")
        dao.record_breach_report_submission(legal, report["report_id"], _now(dao) - HOUR, "Filed.", "OUT-1")
        return incident

    def test_a_simulated_incident_gives_a_complete_bundle(self, dao, conn, world, legal, approver):
        incident = self._simulated_incident(dao, conn, world, legal, approver)
        out = dao.export_breach_evidence_bundle(legal, incident)
        bundle = out["bundle"]
        assert out["signed"] is False
        assert bundle["incident"]["incident_category"] == "data_exfiltration" and bundle["incident"]["affected_systems"] == ["report-store"]
        assert bundle["incident"]["detected_at"] is not None and bundle["incident"]["reporter_user_id"] is not None
        assert [o["regime"] for o in bundle["obligations"]][0] == "cert_in" and bundle["obligations"][0]["state"] == "submitted"
        assert len(bundle["reports"]) == 1 and [e["event"] for e in bundle["reports"][0]["events"]] == ["approved", "submitted"]
        assert bundle["reports"][0]["content"]["contact"] == "privacy@a.example"
        assert bundle["evidence"][0]["sha256"] == SHA and bundle["evidence"][0]["location_ref"] == "vault://synthetic/log-1"
        assert set(bundle["affected"]) == {"confirmed", "possible", "notified"}
        assert "not confirmed by counsel" in bundle["category_list_status"]

    def test_the_digest_can_be_recomputed_and_a_changed_copy_no_longer_matches(self, dao, conn, world, legal, approver):
        out = dao.export_breach_evidence_bundle(legal, self._simulated_incident(dao, conn, world, legal, approver))

        def digest(b):
            return hashlib.sha256(json.dumps(b, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False).encode()).hexdigest()

        assert digest(out["bundle"]) == out["sha256"]
        out["bundle"]["evidence"][0]["sha256"] = "0" * 64
        assert digest(out["bundle"]) != out["sha256"]

    def test_it_holds_counts_of_people_and_never_an_identifier_of_one(self, dao, conn, world, legal, approver):
        incident = self._simulated_incident(dao, conn, world, legal, approver)
        a = world["a"]
        dao.record_breach_affected(
            legal, incident, [{"patient_id": a["first_patient"], "basis": "confirmed"}, {"patient_id": a["second_patient"], "basis": "possible"}]
        )
        out = dao.export_breach_evidence_bundle(legal, incident)
        text = json.dumps(out, default=str)
        assert out["bundle"]["affected"] == {"confirmed": 1, "possible": 1, "notified": 0}
        assert str(a["first_patient"]) not in text and str(a["second_patient"]) not in text

    def test_another_organisation_and_non_breach_roles_are_refused_and_the_export_is_audited(self, dao, conn, world, legal, approver):
        incident = self._simulated_incident(dao, conn, world, legal, approver)
        with pytest.raises(NotFoundError):
            dao.export_breach_evidence_bundle(world["b"]["staff"], incident)
        orderer = _user_with_role(dao, conn, world["a"], "o2@a.example", "Orderer")
        with pytest.raises(AuthorizationError):
            dao.export_breach_evidence_bundle(orderer, incident)
        dao.export_breach_evidence_bundle(legal, incident)
        rows = _audit(conn, world["a"]["org_id"], "breach_bundle_exported")
        outcomes = [o for o, _ in rows]
        assert "denied" in outcomes and len(outcomes) >= 2 and outcomes[-1] != "denied"
        assert "Synthetic" not in json.dumps(rows, default=str)


class TestOverHttp:
    def test_the_two_new_reads_work_and_a_non_breach_role_is_refused(self, client, dao, conn, world, legal):
        org = world["a"]
        cookie = _staff_login(client, org["org_id"], "privacy@a.example")
        aware = (_now(dao) - 5 * HOUR).isoformat()
        made = client.post(
            "/review/breach-incidents",
            cookies={STAFF_COOKIE: cookie},
            json={
                "title": "Synthetic", "summary": "s", "incident_type": "Unauthorised access", "aware_at": aware,
                "incident_category": "unauthorised_access", "affected_systems": ["lims-web"],
            },
        )
        assert made.status_code == 201, made.text
        iid = made.json()["incident_id"]
        due = client.get("/review/breach-incidents/due-soon", cookies={STAFF_COOKIE: cookie})
        assert due.status_code == 200 and due.json()["items"][0]["incident_id"] == iid
        bundle = client.get(f"/review/breach-incidents/{iid}/evidence-bundle", cookies={STAFF_COOKIE: cookie})
        assert bundle.status_code == 200 and bundle.json()["signed"] is False and len(bundle.json()["sha256"]) == 64
        bad = client.post("/review/breach-incidents", cookies={STAFF_COOKIE: cookie},
                          json={"title": "t", "summary": "s", "incident_type": "k", "aware_at": aware, "incident_category": "made-up"})
        assert bad.status_code == 400
        _user_with_role(dao, conn, org, "orderer@a.example", "Orderer")
        other = _staff_login(client, org["org_id"], "orderer@a.example")
        assert client.get("/review/breach-incidents/due-soon", cookies={STAFF_COOKIE: other}).status_code == 403
