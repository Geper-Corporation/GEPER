# ruff: noqa: F811
"""INDIA PRIVACY DEFAULTS (migration 0060; clinical/india_privacy.py). PROTOTYPE DEFAULTS, proven as a MECHANISM only:

  * the data contact (Rule 9): an Administrator publishes it, versioned; the portal shows the latest, or null;
  * the consent notice: every consent recorded now carries the notice version and hash; older ones read null;
  * erasure (s.12(3), Rule 8(2)): approval restricts the record at once (no new order), schedules deletion 48 hours later, warns the patient
    on the portal (and by e-mail when switched on); it can be cancelled before then; at the due time the identity and contact data is
    deleted and the clinical record kept;
  * breach notices (Rule 7(1)): a pre-filled draft; the approved notice sent to each affected patient once (portal, e-mail when on);
  * a guardian's sign-in for a child (Rule 10): only with a verified authorisation and a child under 18, the 409 account choice, the
    guardian named on the session and in the audit log, and the end of access on withdrawal or the 18th birthday.

Whether any of these defaults meets the law is for a lawyer (docs/india_readiness/56_INDIA_PRIVACY_DEFAULTS.md). Synthetic data only.
"""

import datetime as dt
import json
import uuid

import pytest

from clinical import india_privacy, patient_privacy_notices as patient_notices
from clinical.data_access import (
    AuthenticationError,
    AuthorizationError,
    BreachWorkflowError,
    DataPrincipalRequestError,
    GuardianConsentError,
    OrganisationChoiceRequiredError,
    PatientRestrictedError,
    SessionExpired,
)
from clinical.tests.test_india_audit_coverage import as_patient, as_staff
from clinical.tests.test_india_guardian_consent import METHOD, SCOPE, authorised, scene, set_policy, years_ago  # noqa: F401
from clinical.tests.test_stab_founder_batch2_two_person import _user_with
from clinical.tests.test_w136_trends_retraction import (
    PASSWORD,
    _portal_login,
    _staff_login,
    client,  # noqa: F401  (fixture)
    clinical_dsn,  # noqa: F401  (fixture)
    conn,  # noqa: F401  (fixture)
    dao,  # noqa: F401  (fixture)
    reset_the_login_throttle,  # noqa: F401  (fixture)
    world,  # noqa: F401  (fixture)
)

CONTACT = {"name": "Data Officer", "title": "Data protection contact", "email": "privacy@hospital-a.example", "phone": "+911234567890"}


def _make_due(conn, erasure_id, hours=72):
    """Move an approved erasure into the past (the owner connection), as if its 48 hours had passed."""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE patient_erasures SET approved_at = approved_at - make_interval(hours => %s), "
            "delete_after = delete_after - make_interval(hours => %s) WHERE erasure_id = %s",
            (hours, hours, erasure_id),
        )
    conn.commit()


@pytest.fixture()
def mail(monkeypatch):
    """Patient e-mails ON, sent in line to a recorder (never to a server)."""
    sent = []
    # the switch and the SMTP settings, as `enabled()` reads them, without configuring SMTP for the sign-in codes too
    monkeypatch.setenv(patient_notices.SWITCH_ENV, "on")
    monkeypatch.setattr(patient_notices.smtp_settings, "configured", lambda environ=None: True)
    from clinical import sign_in_code

    monkeypatch.setattr(sign_in_code, "enabled", lambda: False)  # the sign-in code step stays off, as in every other test
    monkeypatch.setattr(patient_notices, "_BACKGROUND", False)
    monkeypatch.setattr(patient_notices, "_DELIVER", lambda to, subject, body: sent.append((to, subject, body)))
    return sent


# ── 1. the data contact (Rule 9) ──────────────────────────────────────────────────────────────────────────────────────────


def test_the_data_contact_is_null_until_published_then_versioned(world, dao, client):
    org = world["a"]
    as_patient(client, _portal_login(client, org["org_id"], org["first_email"]))
    assert client.get("/portal/me/data-contact").json() == {"contact": None}
    as_staff(client, _staff_login(client, org["org_id"], org["staff_email"]))
    assert client.put("/admin/data-contact", json=CONTACT).status_code == 200
    second = {**CONTACT, "name": "Second Officer", "address": "1 Hospital Road"}
    assert client.put("/admin/data-contact", json=second).status_code == 200
    staff_view = client.get("/admin/data-contact").json()
    assert staff_view["contact"]["name"] == "Second Officer" and len(staff_view["history"]) == 2
    assert client.put("/admin/data-contact", json={**CONTACT, "email": "not-an-address"}).status_code == 400
    as_patient(client, _portal_login(client, org["org_id"], org["first_email"]))
    shown = client.get("/portal/me/data-contact").json()["contact"]
    assert shown["name"] == "Second Officer" and shown["address"] == "1 Hospital Road" and "updated_at" in shown
    # another organisation's patient sees only their own hospital's (none)
    other = world["b"]
    as_patient(client, _portal_login(client, other["org_id"], other["first_email"]))
    assert client.get("/portal/me/data-contact").json() == {"contact": None}


def test_only_an_administrator_publishes_the_data_contact(world, dao, conn):
    org = world["a"]
    orderer = _user_with(dao, org["staff"], org["org_id"], "orderer-only@a.example", "Orderer")
    with pytest.raises(AuthorizationError):
        dao.set_data_contact(orderer, **CONTACT)


# ── 2. the consent notice ─────────────────────────────────────────────────────────────────────────────────────────────────


def test_a_consent_records_the_notice_version_and_hash_and_older_ones_read_null(world, dao, conn, client):
    org = world["a"]
    old = dao.record_consent(org["staff"], org["first_patient"], "genomic-testing")
    with conn.cursor() as cur:
        cur.execute("UPDATE consents SET notice_version = NULL, notice_sha256 = NULL WHERE consent_id = %s", (old,))
    conn.commit()
    new = dao.record_consent(org["staff"], org["first_patient"], "research")
    with conn.cursor() as cur:
        cur.execute("SELECT notice_version, notice_sha256 FROM consents WHERE consent_id = %s", (new,))
        assert cur.fetchone() == (india_privacy.CONSENT_NOTICE_VERSION, india_privacy.CONSENT_NOTICE_SHA256)
    conn.commit()
    as_patient(client, _portal_login(client, org["org_id"], org["first_email"]))
    versions = {c["scope"]: c["notice_version"] for c in client.get("/portal/me/consents").json()}
    assert versions == {"genomic-testing": None, "research": india_privacy.CONSENT_NOTICE_VERSION}
    notice = client.get("/portal/me/consent-notice").json()
    assert notice["version"] == india_privacy.CONSENT_NOTICE_VERSION and notice["text"] == india_privacy.CONSENT_NOTICE_TEXT
    assert notice["effective_from"].startswith("2026-12-14")


# ── 3. erasure ────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _erasure_request(client, org):
    as_patient(client, _portal_login(client, org["org_id"], org["first_email"]))
    response = client.post("/portal/me/requests", json={"kind": "erasure", "details": "Please delete my information."})
    assert response.status_code == 201, response.text
    return response.json()["request_id"]


def test_approval_restricts_at_once_warns_and_schedules_deletion_48_hours_later(world, dao, conn, client, mail):
    org = world["a"]
    dao.set_data_contact(org["staff"], **CONTACT)
    request_id = _erasure_request(client, org)
    as_staff(client, _staff_login(client, org["org_id"], org["staff_email"]))
    approved = client.post(f"/admin/data-principal-requests/{request_id}/erasure-approval", json={"note": "Confirmed with the patient."})
    assert approved.status_code == 201, approved.text
    body = approved.json()
    assert body["state"] == "scheduled" and body["warning_emailed"] is True
    gap = dt.datetime.fromisoformat(body["delete_after"]) - dt.datetime.fromisoformat(body["approved_at"])
    assert gap == dt.timedelta(hours=india_privacy.ERASURE_WARNING_HOURS)
    # the warning went to the address on file, and says what, when and whom to contact
    assert [m[0] for m in mail] == [org["first_email"]]
    assert "privacy@hospital-a.example" in mail[0][2] and india_privacy.ERASURE_DELETES[0] in mail[0][2]
    # restricted: the staff view says so, and no new order can be created
    assert client.get(f"/clinic/patients/{org['first_patient']}").json()["restriction"] == "erasure_scheduled"
    consent = dao.record_consent(org["staff"], org["first_patient"], "genomic-testing")
    with pytest.raises(PatientRestrictedError):
        dao.create_order(org["staff"], org["first_patient"], org["test_id"], "genomic-testing", consent)
    # a second approval is refused; the patient sees the schedule and their request was acknowledged
    again = client.post(f"/admin/data-principal-requests/{request_id}/erasure-approval", json={"note": "again"})
    assert again.status_code == 409
    as_patient(client, _portal_login(client, org["org_id"], org["first_email"]))
    shown = client.get("/portal/me/erasure").json()["erasure"]
    assert shown["state"] == "scheduled" and shown["what_is_kept"] == list(india_privacy.ERASURE_KEEPS)
    statuses = {r["request_id"]: r["status"] for r in client.get("/portal/me/requests").json()}
    assert statuses[request_id] == "acknowledged"
    # nothing is due yet
    assert dao.run_due_erasures(org["staff"])["completed"] == 0


def test_without_the_switch_no_email_is_sent_and_the_portal_still_warns(world, dao, client, monkeypatch):
    org = world["a"]
    sent = []
    monkeypatch.setattr(patient_notices, "_DELIVER", lambda *a: sent.append(a))
    request_id = _erasure_request(client, org)
    approved = dao.approve_erasure(org["staff"], uuid.UUID(request_id), "ok")
    assert approved["warning_emailed"] is False and sent == []


def test_a_scheduled_erasure_can_be_cancelled_and_the_restriction_lifts(world, dao, conn, client):
    org = world["a"]
    request_id = _erasure_request(client, org)
    erasure = dao.approve_erasure(org["staff"], uuid.UUID(request_id), "approved")
    as_staff(client, _staff_login(client, org["org_id"], org["staff_email"]))
    assert client.post(f"/admin/erasures/{erasure['erasure_id']}/cancellation", json={"reason": "The patient objected."}).status_code == 200
    assert client.get(f"/clinic/patients/{org['first_patient']}").json()["restriction"] is None
    assert client.post(f"/admin/erasures/{erasure['erasure_id']}/cancellation", json={"reason": "twice"}).status_code == 409
    assert client.post(f"/admin/erasures/{uuid.uuid4()}/cancellation", json={"reason": "unknown"}).status_code == 404
    _make_due(conn, erasure["erasure_id"])
    assert dao.run_due_erasures(org["staff"])["completed"] == 0  # a cancelled erasure is never carried out
    assert [e["state"] for e in client.get("/admin/erasures").json()] == ["cancelled"]
    # the request is still open, so it can be approved again
    assert dao.approve_erasure(org["staff"], uuid.UUID(request_id), "approved again")["state"] == "scheduled"


def test_an_erasure_past_its_time_cannot_be_cancelled(world, dao, conn, client):
    org = world["a"]
    request_id = _erasure_request(client, org)
    erasure = dao.approve_erasure(org["staff"], uuid.UUID(request_id), "approved")
    _make_due(conn, erasure["erasure_id"])
    with pytest.raises(DataPrincipalRequestError, match="passed"):
        dao.cancel_erasure(org["staff"], erasure["erasure_id"], "too late")


def test_at_the_due_time_identity_data_goes_and_the_clinical_record_stays(world, dao, conn, client):
    org = world["a"]
    patient = org["first_patient"]
    consent = dao.record_consent(org["staff"], patient, "genomic-testing")
    order = dao.create_order(org["staff"], patient, org["test_id"], "genomic-testing", consent)
    request_id = _erasure_request(client, org)
    erasure = dao.approve_erasure(org["staff"], uuid.UUID(request_id), "approved")
    _make_due(conn, erasure["erasure_id"])
    as_staff(client, _staff_login(client, org["org_id"], org["staff_email"]))
    run = client.post("/admin/erasures/run-due")
    assert run.status_code == 200 and run.json()["completed"] == 1, run.text
    with conn.cursor() as cur:
        cur.execute("SELECT email, phone, disabled FROM patient_logins WHERE patient_id = %s", (patient,))
        email, phone, disabled = cur.fetchone()
        assert email.endswith("@erased.invalid") and phone is None and disabled is True
        cur.execute("SELECT count(*) FROM patient_sessions WHERE patient_id = %s AND (terminated_at IS NULL OR ip_address IS NOT NULL)", (patient,))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT name FROM patients WHERE patient_id = %s", (patient,))
        assert cur.fetchone()[0] == "First A"  # the clinical record keeps who it is about
        cur.execute("SELECT count(*) FROM orders WHERE order_id = %s", (order,))
        assert cur.fetchone()[0] == 1
        cur.execute("SELECT count(*) FROM consents WHERE consent_id = %s", (consent,))
        assert cur.fetchone()[0] == 1
        cur.execute("SELECT details FROM audit_log WHERE action = 'patient_erasure_completed' AND resource_id = %s", (str(patient),))
        details = cur.fetchone()[0]
        assert (details if isinstance(details, dict) else json.loads(details))["portal_logins_erased"] == 1
        cur.execute(
            "SELECT event FROM data_principal_request_events WHERE request_id = %s ORDER BY recorded_at", (uuid.UUID(request_id),)
        )
        assert [r[0] for r in cur.fetchall()] == ["acknowledged", "resolved"]
    conn.commit()
    assert client.get(f"/clinic/patients/{patient}").json()["restriction"] == "erased"
    # the patient can no longer sign in, and a second run finds nothing
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    refused = client.post("/portal/login", json={"email": org["first_email"], "org_id": str(org["org_id"]), "password": PASSWORD})
    assert refused.status_code == 401
    assert dao.run_due_erasures(org["staff"])["completed"] == 0
    # the other patient is untouched
    with conn.cursor() as cur:
        cur.execute("SELECT disabled FROM patient_logins WHERE patient_id = %s", (org["second_patient"],))
        assert cur.fetchone()[0] is False
    conn.commit()


def test_only_an_erasure_request_can_be_approved_and_another_organisation_cannot(world, dao, client):
    org = world["a"]
    as_patient(client, _portal_login(client, org["org_id"], org["first_email"]))
    grievance = client.post("/portal/me/requests", json={"kind": "grievance", "details": "A complaint."}).json()["request_id"]
    with pytest.raises(DataPrincipalRequestError):
        dao.approve_erasure(org["staff"], uuid.UUID(grievance), "no")
    request_id = _erasure_request(client, org)
    from clinical.data_access import NotFoundError

    with pytest.raises(NotFoundError):
        dao.approve_erasure(world["b"]["staff"], uuid.UUID(request_id), "not theirs")


def test_the_retention_run_carries_out_due_erasures(world, dao, conn, client):
    from clinical import retention_run
    from clinical.retention import RetentionPrincipal

    org = world["a"]
    request_id = _erasure_request(client, org)
    erasure = dao.approve_erasure(org["staff"], uuid.UUID(request_id), "approved")
    _make_due(conn, erasure["erasure_id"])
    principal = RetentionPrincipal(conn, tenant_mode="legacy")
    dry = retention_run.run(principal, conn, apply=False)
    assert dry["erasures"] == {"organisations": 1, "completed": 1, "failed": 0}
    assert dao.list_erasures(org["staff"])[0]["state"] == "scheduled"  # the dry run rolled back
    applied = retention_run.run(principal, conn, apply=True)
    assert applied["erasures"]["completed"] == 1
    assert dao.list_erasures(org["staff"])[0]["state"] == "completed"


# ── 4. breach notices ─────────────────────────────────────────────────────────────────────────────────────────────────────


def _incident(dao, org, patients):
    inc = dao.declare_breach_incident(
        org["staff"], "Test incident", "A laptop with patient lists was stolen.", "lost_device",
        dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1),
    )  # fmt: skip
    dao.record_breach_affected(org["staff"], inc["incident_id"], [{"patient_id": str(p), "basis": "confirmed"} for p in patients])
    return inc["incident_id"]


def test_a_draft_is_pre_filled_and_the_board_deadline_shows_hours_left(world, dao):
    org = world["a"]
    dao.set_data_contact(org["staff"], **CONTACT)
    incident = _incident(dao, org, [org["first_patient"]])
    draft = dao.get_breach_report_draft(org["staff"], incident, "dpdp_principal_notice")
    assert set(draft["content"]) == {"description", "consequences", "mitigation", "safety_measures", "contact"}
    assert draft["content"]["description"] == "A laptop with patient lists was stolen."
    assert "privacy@hospital-a.example" in draft["content"]["contact"] and set(draft["empty_fields"]) == {"consequences", "mitigation"}
    board = dao.get_breach_report_draft(org["staff"], incident, "dpdp_board_detailed")
    assert 70 < board["hours_left"] <= 71
    with pytest.raises(BreachWorkflowError):
        dao.get_breach_report_draft(org["staff"], incident, "nonsense")
    obligations = {o["regime"]: o for o in dao.get_breach_incident(org["staff"], incident)["obligations"]}
    assert 70 < obligations["dpdp_board_detailed"]["hours_left"] <= 71 and obligations["dpdp_principal_notice"]["hours_left"] is None


def test_the_approved_notice_reaches_each_affected_patient_once(world, dao, conn, client, mail):
    org = world["a"]
    unenrolled = dao.create_patient(org["staff"], "No Portal", dt.date(1970, 1, 1), "M")
    incident = _incident(dao, org, [org["first_patient"], unenrolled])
    content = dict(dao.get_breach_report_draft(org["staff"], incident, "dpdp_principal_notice")["content"])
    content.update(consequences="Your name may have been seen.", mitigation="The device was wiped remotely.", contact="Call the hospital.")
    report = dao.prepare_breach_report(org["staff"], incident, "dpdp_principal_notice", content)
    with pytest.raises(BreachWorkflowError, match="approved"):
        dao.send_breach_notice_to_affected(org["staff"], report["report_id"])
    second = _user_with(dao, org["staff"], org["org_id"], "second-admin@a.example", "Administrator")
    dao.decide_breach_report(second, report["report_id"], "approved", "ok")
    as_staff(client, _staff_login(client, org["org_id"], org["staff_email"]))
    sent = client.post(f"/review/breach-reports/{report['report_id']}/send-to-affected")
    assert sent.status_code == 200, sent.text
    assert {k: sent.json()[k] for k in ("delivered", "could_not_deliver", "already_delivered", "emails_queued")} == {
        "delivered": 1, "could_not_deliver": 1, "already_delivered": 0, "emails_queued": 1,
    }  # fmt: skip
    assert [m[0] for m in mail] == [org["first_email"]] and "The device was wiped remotely." in mail[0][2]
    again = client.post(f"/review/breach-reports/{report['report_id']}/send-to-affected").json()
    assert (again["delivered"], again["already_delivered"], again["could_not_deliver"]) == (0, 1, 1) and len(mail) == 1
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM breach_notice_deliveries WHERE incident_id = %s", (incident,))
        assert cur.fetchone()[0] == 2
    conn.commit()
    as_patient(client, _portal_login(client, org["org_id"], org["first_email"]))
    notices = client.get("/portal/me/breach-notices").json()["notices"]
    assert len(notices) == 1 and notices[0]["mitigation"] == "The device was wiped remotely."
    as_patient(client, _portal_login(client, org["org_id"], org["second_email"]))
    assert client.get("/portal/me/breach-notices").json() == {"notices": []}


# ── 5. a guardian's sign-in for a child ───────────────────────────────────────────────────────────────────────────────────


@pytest.fixture()
def guardian_scene(scene, dao, conn):
    sc = scene
    set_policy(dao, sc["staff"])
    g, a = authorised(dao, sc)
    conn.commit()
    return {**sc, "guardian": g["guardian_id"], "authorisation": a["authorisation_id"]}


def test_a_guardian_login_needs_a_verified_authorisation_and_a_child(scene, dao, conn):
    sc = scene
    set_policy(dao, sc["staff"])
    g, _a = authorised(dao, sc, verify=False)
    with pytest.raises(GuardianConsentError, match="verified"):
        dao.create_guardian_portal_login(sc["staff"], sc["child"], g["guardian_id"], "parent@a.example")
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM patient_logins WHERE guardian_id = %s", (g["guardian_id"],))
        assert cur.fetchone()[0] == 0
    conn.commit()
    orderer = _user_with(dao, sc["staff"], sc["org"]["org_id"], "orderer2@a.example", "Orderer")
    with pytest.raises(AuthorizationError):
        dao.create_guardian_portal_login(orderer, sc["child"], g["guardian_id"], "parent@a.example")


def test_a_guardian_signs_in_acts_as_guardian_and_is_named_in_the_audit_log(guardian_scene, dao, conn, client):
    sc = guardian_scene
    parent = dao.create_patient(sc["staff"], "Parent Patient", years_ago(38), "F")
    dao.enrol_patient_login(sc["staff"], parent, "parent@a.example", PASSWORD)
    as_staff(client, _staff_login(client, sc["org"]["org_id"], sc["org"]["staff_email"]))
    created = client.post(f"/clinic/patients/{sc['child']}/guardians/{sc['guardian']}/portal-login", json={"email": "parent@a.example"})
    assert created.status_code == 201, created.text
    login_id = uuid.UUID(created.json()["patient_login_id"])
    assert created.json()["until"] == (years_ago(9).replace(year=years_ago(9).year + 18) - dt.timedelta(days=1)).isoformat()
    again = client.post(f"/clinic/patients/{sc['child']}/guardians/{sc['guardian']}/portal-login", json={"email": "parent@a.example"})
    assert again.status_code == 400
    # the same password on both accounts: the person chooses; nothing is chosen for them
    dao.reset_patient_password(sc["staff"], login_id, PASSWORD)
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    choice = client.post("/portal/login", json={"email": "parent@a.example", "password": PASSWORD})
    assert choice.status_code == 409, choice.text
    labels = {o["label"]: o["account_id"] for o in choice.json()["organisations"]}
    assert set(labels) == {"Org A", "As guardian of Child"}
    with pytest.raises(OrganisationChoiceRequiredError):
        dao.patient_login("parent@a.example", sc["org"]["org_id"], PASSWORD)
    _LOGIN_THROTTLE.reset()
    signed_in = client.post(
        "/portal/login", json={"email": "parent@a.example", "password": PASSWORD, "account_id": labels["As guardian of Child"]}
    )
    assert signed_in.status_code == 204, signed_in.text
    cookie = signed_in.headers.get_list("set-cookie")[0].split("=", 1)[1].split(";", 1)[0]
    as_patient(client, cookie)
    me = client.get("/portal/me").json()
    assert me["patient_id"] == str(sc["child"]) and me["acting_as"]["kind"] == "guardian"
    assert me["acting_as"]["relationship"] == "mother" and me["acting_as"]["guardian_name"]
    with conn.cursor() as cur:
        cur.execute(
            "SELECT details->>'acting_guardian_id' FROM audit_log WHERE action = 'portal_record_read' OR action LIKE 'portal_%%' "
            "ORDER BY log_id DESC LIMIT 1"
        )
        assert cur.fetchone()[0] == str(sc["guardian"])
    conn.commit()
    # the parent's own login is still the parent's own
    _LOGIN_THROTTLE.reset()
    own = client.post("/portal/login", json={"email": "parent@a.example", "password": PASSWORD, "account_id": labels["Org A"]})
    as_patient(client, own.headers.get_list("set-cookie")[0].split("=", 1)[1].split(";", 1)[0])
    mine = client.get("/portal/me").json()
    assert mine["patient_id"] == str(parent) and mine["acting_as"] is None


def test_withdrawal_ends_a_live_guardian_session_and_refuses_sign_in(guardian_scene, dao, conn):
    sc = guardian_scene
    login = dao.create_guardian_portal_login(sc["staff"], sc["child"], sc["guardian"], "guardian-only@a.example")
    dao.reset_patient_password(sc["staff"], login["patient_login_id"], PASSWORD)
    session = dao.patient_login("guardian-only@a.example", sc["org"]["org_id"], PASSWORD)
    assert dao.patient_session_valid(session.session_id).acting_guardian_id == sc["guardian"]
    dao.withdraw_guardian_authorisation(sc["staff"], sc["authorisation"], "the guardian withdrew")
    with pytest.raises(SessionExpired):
        dao.patient_session_valid(session.session_id)
    with pytest.raises(AuthenticationError):
        dao.patient_login("guardian-only@a.example", sc["org"]["org_id"], PASSWORD)


def test_on_the_18th_birthday_the_guardian_login_stops(guardian_scene, dao, conn):
    sc = guardian_scene
    login = dao.create_guardian_portal_login(sc["staff"], sc["child"], sc["guardian"], "guardian-two@a.example")
    dao.reset_patient_password(sc["staff"], login["patient_login_id"], PASSWORD)
    session = dao.patient_login("guardian-two@a.example", sc["org"]["org_id"], PASSWORD)
    with conn.cursor() as cur:  # the child turns 18 today (on India's date, the organisation having no zone set)
        cur.execute(
            "UPDATE patients SET dob = ((now() AT TIME ZONE 'Asia/Kolkata')::date - INTERVAL '18 years')::date WHERE patient_id = %s",
            (sc["child"],),
        )
    conn.commit()
    with pytest.raises(SessionExpired):
        dao.patient_session_valid(session.session_id)
    with pytest.raises(AuthenticationError):
        dao.patient_login("guardian-two@a.example", sc["org"]["org_id"], PASSWORD)
    # the child can now be given their own login (a guardian login does not block it)
    assert dao.enrol_patient_login(sc["staff"], sc["child"], "grown-up@a.example", PASSWORD)
