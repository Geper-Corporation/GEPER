# ruff: noqa: F811
"""INDIA-READINESS engineering: THE GUARDIAN-CONSENT AND BREACH WORKFLOWS THROUGH THE REAL APPLICATION AS THE PRODUCTION ROLES.

The other India tests drive the data layer (and the HTTP layer) as the legacy single role. This module closes that gap: it runs the real FastAPI
application on the PRODUCTION DEFAULT (bound tenancy; `CLINICAL_WEB_DSN` is `clinical_web`, `CLINICAL_AUTH_DSN` is `clinical_auth`) on the final
schema, with real sessions, and drives the workflows over HTTP:

  * a minor's consent is refused (409) until a guardian authorisation exists AND a DIFFERENT person has verified it, then it is accepted;
    the authorisation's own recorder cannot verify it; withdrawing it withdraws the consent resting on it;
  * another organisation can neither read nor act on any of it (404, no byte of it in the answer);
  * the breach ledger: declare, evidence, affected people, a report prepared by one person and decided by ANOTHER, submission and
    acknowledgement RECORDED; another organisation sees nothing; the system transmits nothing (no outbound call is made);
  * the audit trail names the acts and never the guardian's name or contact or the free text of the breach.

Synthetic data, scratch PostgreSQL only. It proves the mechanism under the production database privileges; it does not prove that any
verification method or report content is legally sufficient.
"""

import datetime as dt
import hashlib
import json

import pytest

import uuid

from clinical.session_tokens import encode_token
from clinical.tests.test_verify_data11_http_surface import (  # noqa: F401  (fixtures and helpers)
    SESSION_COOKIE,
    app_env,
    client,
    power_user,
)
from clinical.tests.verify_data11_support import insert_session, new_token, token_hash, world  # noqa: F401

pytestmark = pytest.mark.bound_tenancy

PATIENT_COOKIE = "clinical_patient_session"
METHOD = "desk_register_check"  # an invented LABEL
GUARDIAN_NAME = "Guardian-Name-Must-Not-Reach-The-Audit-Log"
GUARDIAN_CONTACT = "guardian-contact-must-not-reach-the-audit-log@example.org"
BREACH_TEXT = "Breach-Free-Text-Must-Not-Reach-The-Audit-Log"


def _cookie(world, user, org):
    return {SESSION_COOKIE: encode_token(insert_session(world.conn, user, org))}


@pytest.fixture()
def people(world):
    """Two DIFFERENT users of organisation A holding every human role, one of organisation B."""
    a1 = power_user(world, "a")
    a2 = power_user(world, "a")
    b1 = power_user(world, "b")
    return {"a1": _cookie(world, a1, world.a), "a2": _cookie(world, a2, world.a), "b1": _cookie(world, b1, world.b)}


def call(client, who, method, path, **kw):
    client.cookies.clear()
    return client.request(method, path, cookies=who, **kw)


def _years_ago(n):
    t = dt.datetime.now(dt.timezone.utc).date()
    return t.replace(year=t.year - n, day=min(t.day, 28)).isoformat()


def _no_5xx(response):
    assert response.status_code < 500, response.text
    return response


def test_a_minors_consent_needs_a_guardian_verified_by_a_different_person(client, world, people):
    a1, a2, b1 = people["a1"], people["a2"], people["b1"]
    policy = dict(
        mode="enforce", age_of_majority=18, verification_required=True, accepted_methods=[METHOD],
        require_separate_verifier=True, authorisation_valid_days=None, legal_basis_note="",
    )  # fmt: skip
    assert call(client, a1, "PUT", "/clinic/guardian-consent-policy", json=policy).status_code == 200
    # B's policy is its own (the scratch world seeds B's table with arbitrary values, so compare with what A just set, not with a default)
    assert METHOD not in call(client, b1, "GET", "/clinic/guardian-consent-policy").json()["accepted_methods"]

    patient = call(client, a1, "POST", "/clinic/patients", json={"name": "Child Patient", "dob": _years_ago(9), "sex": "F"})
    assert patient.status_code == 201, patient.text
    pid = patient.json()["patient_id"]

    # fail closed: no guardian, no consent
    assert call(client, a1, "POST", f"/clinic/patients/{pid}/consents", json={"scope": "testing"}).status_code == 409

    guardian = call(
        client, a1, "POST", f"/clinic/patients/{pid}/guardians",
        json={"full_name": GUARDIAN_NAME, "relationship": "mother", "contact": GUARDIAN_CONTACT, "identity_evidence_ref": "REG-1"},
    )  # fmt: skip
    assert guardian.status_code == 201, guardian.text
    gid = guardian.json()["guardian_id"]
    auth = call(
        client, a1, "POST", f"/clinic/patients/{pid}/guardian-authorisations",
        json={"guardian_id": gid, "scope": "testing", "method": METHOD},
    )  # fmt: skip
    assert auth.status_code == 201, auth.text
    aid = auth.json()["authorisation_id"]

    # pending is not enough, and the person who recorded it cannot verify it
    assert call(client, a1, "POST", f"/clinic/patients/{pid}/consents", json={"scope": "testing"}).status_code == 409
    own = call(client, a1, "POST", f"/clinic/guardian-authorisations/{aid}/verification", json={"outcome": "verified", "verification_ref": "V1", "note": "n"})
    assert own.status_code in (400, 403), own.text

    # another organisation sees and does nothing
    for path, method, body in (
        (f"/clinic/patients/{pid}/guardian-authorisations", "GET", None),
        (f"/clinic/guardian-authorisations/{aid}/verification", "POST", {"outcome": "verified", "verification_ref": "V", "note": "n"}),
        (f"/clinic/guardian-authorisations/{aid}/withdrawal", "POST", {"reason": "r"}),
    ):
        r = call(client, b1, method, path, json=body) if body else call(client, b1, method, path)
        assert r.status_code in (403, 404), (path, r.status_code)
        assert GUARDIAN_NAME not in r.text and GUARDIAN_CONTACT not in r.text

    # a different person verifies; the consent is then accepted
    ok = call(client, a2, "POST", f"/clinic/guardian-authorisations/{aid}/verification", json={"outcome": "verified", "verification_ref": "V2", "note": "checked"})
    assert ok.status_code == 200, ok.text
    consent = call(client, a1, "POST", f"/clinic/patients/{pid}/consents", json={"scope": "testing"})
    assert consent.status_code == 201, consent.text
    listing = call(client, a1, "GET", f"/clinic/patients/{pid}/guardian-authorisations")
    assert listing.status_code == 200 and GUARDIAN_NAME in listing.text  # the organisation's own staff may read it

    # withdrawing the authorisation withdraws the consent resting on it
    assert call(client, a2, "POST", f"/clinic/guardian-authorisations/{aid}/withdrawal", json={"reason": "family request"}).status_code == 200
    cid = consent.json()["consent_id"]
    assert call(client, a1, "GET", f"/clinic/consents/{cid}").json()["status"] == "withdrawn"
    assert call(client, a1, "POST", f"/clinic/patients/{pid}/consents", json={"scope": "testing"}).status_code == 409

    # the audit trail names the acts and not the person
    rows = world.conn.execute("SELECT details::text FROM audit_log WHERE org_id = %s", (world.a,)).fetchall()
    blob = "\n".join(r[0] for r in rows)
    assert GUARDIAN_NAME not in blob and GUARDIAN_CONTACT not in blob


def test_the_breach_workflow_as_the_production_role(client, world, people, monkeypatch):
    a1, a2, b1 = people["a1"], people["a2"], people["b1"]
    # the system transmits nothing: any outbound socket connection during the workflow is a failure
    import socket

    real = socket.socket.connect

    def refuse_outbound(self, address, *a, **k):
        host = address[0] if isinstance(address, tuple) else address
        if isinstance(host, str) and host not in ("127.0.0.1", "::1", "localhost", "testserver") and not str(host).startswith("/"):
            raise AssertionError(f"outbound connection attempted to {address}")
        return real(self, address, *a, **k)

    monkeypatch.setattr(socket.socket, "connect", refuse_outbound)

    aware = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat()
    inc = call(
        client, a1, "POST", "/review/breach-incidents",
        json={"title": "Synthetic exposure", "summary": BREACH_TEXT, "incident_type": "Unauthorised access", "aware_at": aware},
    )  # fmt: skip
    assert inc.status_code == 201, inc.text
    iid = inc.json()["incident_id"]
    base = f"/review/breach-incidents/{iid}"

    ev = call(client, a1, "POST", f"{base}/evidence", json={"description": "log extract", "sha256": hashlib.sha256(b"x").hexdigest(), "location_ref": "vault://x"})
    assert ev.status_code == 201, ev.text

    patient = call(client, a1, "POST", "/clinic/patients", json={"name": "Affected Patient", "dob": _years_ago(40), "sex": "M"}).json()["patient_id"]
    aff = call(client, a1, "POST", f"{base}/affected", json={"patients": [{"patient_id": patient, "basis": "confirmed"}]})
    assert aff.status_code in (200, 201), aff.text

    content = {"incident_type": "Unauthorised access", "description": BREACH_TEXT, "contact": "privacy@example.org"}
    rep = call(client, a1, "POST", f"{base}/reports", json={"regime": "cert_in", "content": content})
    assert rep.status_code == 201, rep.text
    rid = rep.json()["report_id"]

    # nothing is submitted before approval, and the preparer cannot approve their own report
    early = call(client, a1, "POST", f"/review/breach-reports/{rid}/submission", json={"happened_at": aware, "note": "n"})
    assert early.status_code in (400, 403, 409), early.text
    own = call(client, a1, "POST", f"/review/breach-reports/{rid}/decision", json={"decision": "approved", "note": "n"})
    assert own.status_code in (400, 403, 409), own.text

    # another organisation cannot see or act on the incident
    for method, path, body in (
        ("GET", base, None),
        ("POST", f"{base}/evidence", {"description": "d", "sha256": hashlib.sha256(b"y").hexdigest(), "location_ref": "l"}),
        ("POST", f"/review/breach-reports/{rid}/decision", {"decision": "approved", "note": "n"}),
    ):
        r = call(client, b1, method, path, json=body) if body else call(client, b1, method, path)
        assert r.status_code in (403, 404) and BREACH_TEXT not in r.text, (path, r.status_code)
    assert BREACH_TEXT not in call(client, b1, "GET", "/review/breach-incidents").text

    assert call(client, a2, "POST", f"/review/breach-reports/{rid}/decision", json={"decision": "approved", "note": "reviewed"}).status_code in (200, 201)
    sub = call(client, a2, "POST", f"/review/breach-reports/{rid}/submission", json={"happened_at": aware, "note": "recorded by a person", "reference": "TICKET-1"})
    assert sub.status_code in (200, 201), sub.text
    ack = call(client, a2, "POST", f"/review/breach-reports/{rid}/acknowledgement", json={"happened_at": aware, "reference": "ACK-1", "note": "n"})
    assert ack.status_code in (200, 201), ack.text

    detail = call(client, a1, "GET", base)
    assert detail.status_code == 200 and "cert_in" in detail.text

    rows = world.conn.execute("SELECT details::text FROM audit_log WHERE org_id = %s", (world.a,)).fetchall()
    assert BREACH_TEXT not in "\n".join(r[0] for r in rows)
    # the ledger is append-only for the production role: no UPDATE, no DELETE (checked as the role itself)
    from clinical.tests.verify_data11_support import WEB, login_as

    with login_as(WEB) as web:
        for sql in ("DELETE FROM breach_incidents", "UPDATE breach_reports SET regime = regime", "DELETE FROM guardian_authorisation_events"):
            with pytest.raises(Exception) as err:
                web.execute(sql)
            assert "permission denied" in str(err.value)
            web.rollback()
    _ = json  # (kept: the module documents its payloads as JSON)


def test_the_organisation_follows_the_token_whichever_way_it_is_presented(client, world, people):
    """THE PROPERTY behind several legacy tests that pass a token with the TestClient's per-request `cookies=` argument on a client whose jar
    already holds a same-named cookie. That argument is deprecated and ambiguous: the request then carries TWO `clinical_session` cookies and
    the server (like Starlette's cookie parser) honours exactly one of them, which one depends on the client library. So the property is pinned
    here without that ambiguity: ONE token, in an explicit header on an empty jar, resolves to its OWN organisation, always; and with BOTH
    tokens present the answer is one of the two organisations, never a third and never a mixture of the two."""
    a_token = people["a1"][SESSION_COOKIE]
    b_token = people["b1"][SESSION_COOKIE]
    for token, org in ((a_token, world.a), (b_token, world.b)):
        client.cookies.clear()
        me = client.get("/auth/me", headers={"Cookie": f"{SESSION_COOKIE}={token}"})
        assert me.status_code == 200 and me.json()["org_id"] == str(org)
    client.cookies.clear()
    both = client.get("/auth/me", headers={"Cookie": f"{SESSION_COOKIE}={a_token}; {SESSION_COOKIE}={b_token}"})
    assert both.status_code == 200 and both.json()["org_id"] in (str(world.a), str(world.b))
    # and whichever one it honoured, the data it reaches is that organisation's alone: B's token cannot read A's patient list
    client.cookies.clear()
    a_patients = client.get("/clinic/patients", headers={"Cookie": f"{SESSION_COOKIE}={a_token}"})
    b_patients = client.get("/clinic/patients", headers={"Cookie": f"{SESSION_COOKIE}={b_token}"})
    assert a_patients.status_code == 200 and b_patients.status_code == 200
    a_ids = {p["patient_id"] for p in a_patients.json().get("items", [])}
    b_ids = {p["patient_id"] for p in b_patients.json().get("items", [])}
    assert not (a_ids & b_ids)


def _patient_session_cookie(conn, org, patient_id, staff_user):
    """SETUP ONLY: a patient login and a live patient session written by the owner (the real login path is tested apart); the TOKEN is then presented
    over HTTP to the application running as the production roles."""
    login_id = uuid.uuid4()
    now = dt.datetime.now(dt.timezone.utc)
    conn.execute(
        "INSERT INTO patient_logins (patient_login_id, patient_id, org_id, email, password_hash, password_changed_at, enrolled_by, created_at, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (login_id, patient_id, org, f"p-{login_id.hex[:8]}@example.test", "x", now, staff_user, now, now),
    )
    raw = new_token()
    conn.execute(
        "INSERT INTO patient_sessions (patient_login_id, org_id, patient_id, created_at, expires_at, last_activity_at, token_hash) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (login_id, org, patient_id, now, now + dt.timedelta(hours=8), now, token_hash(raw)),
    )
    return encode_token(raw)


def test_the_request_timelines_are_published_to_the_patient_as_the_production_roles(client, world):
    """QA audit BE-013/test gap: `GET /portal/me/request-timelines` through the real application as `clinical_web` / `clinical_auth` (bound tenancy).
    The patient sees the period per kind and the 90-day legal maximum for a grievance, never the hospital's internal basis note; no cookie, a STAFF token
    in the patient cookie and a made-up cookie are all refused with the same answer."""
    staff = power_user(world, "a")
    staff_cookie = {SESSION_COOKIE: encode_token(insert_session(world.conn, staff, world.a))}
    client.cookies.clear()
    made = client.post("/clinic/patients", cookies=staff_cookie, json={"name": "Timelines Patient", "dob": "1990-01-01", "sex": "F"})
    assert made.status_code == 201, made.text
    token = _patient_session_cookie(world.conn, world.a, uuid.UUID(made.json()["patient_id"]), staff)

    client.cookies.clear()
    ok = client.get("/portal/me/request-timelines", cookies={PATIENT_COOKIE: token})
    assert ok.status_code == 200, ok.text
    by_kind = {row["kind"]: row for row in ok.json()}
    assert set(by_kind) >= {"grievance", "access", "correction", "erasure", "consent_withdrawal"}
    # the scratch world seeds an arbitrary VALID period per organisation, so pin the legal ceiling and the bounds, not a default
    assert 1 <= by_kind["grievance"]["respond_within_days"] <= 90 and by_kind["grievance"]["legal_maximum_days"] == 90
    assert all(row["legal_maximum_days"] is None for kind, row in by_kind.items() if kind != "grievance")
    assert "basis_note" not in ok.text

    client.cookies.clear()
    assert client.get("/portal/me/request-timelines").status_code in (401, 403)
    client.cookies.clear()
    as_staff = client.get("/portal/me/request-timelines", cookies={PATIENT_COOKIE: staff_cookie[SESSION_COOKIE]})
    client.cookies.clear()
    made_up = client.get("/portal/me/request-timelines", cookies={PATIENT_COOKIE: "not-a-token"})
    assert as_staff.status_code == made_up.status_code == 401 and as_staff.text == made_up.text
