# ruff: noqa: F811, F401
"""Audit STEP 4b: cross-hospital and cross-patient authorization, probed over HTTP against the REAL app and a DISPOSABLE database.

Extends the suite's own route census (clinical/tests/test_stab_tst_n09_tenant_isolation_route_census.py), which plants a patient,
consent, order, exception, test, user and invitation in hospital A. This file also plants the objects that census does not: a real
SAMPLE, SEQUENCING RUN, VCF, INTERPRETATION, REPORT and a PATIENT PORTAL LOGIN, then, for every OpenAPI operation with a path parameter:

  M1  hospital B's staff (one account holding every grantable role, plus B's Administrator) never gets a 2xx naming A's real ids,
      and the answer is byte-identical to the one for an id that exists nowhere (no existence oracle);
  M2  a patient never reaches another patient's report or order through /portal/me/... (same patient org, and other org);
  M3  a patient's portal cookie never authenticates a staff route, and a staff cookie never authenticates a patient route.

A positive control records which routes A's own staff can read with the same ids, so a refusal is not mistaken for coverage.
All people and records are synthetic. Nothing here talks to any network service.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid

import pytest

from clinical.tests.onb_http_support import COOKIE, GOOD_PASSWORD, app_env, env, logged_in, make_client  # noqa: F401
from clinical.tests.onb_dao_support import Hospital

PATIENT_COOKIE = "clinical_patient_session"
PARAM = re.compile(r"\{([^}:]+)(?::[^}]+)?\}")
NOWHERE = "00000000-0000-4000-8000-000000000000"
SKIP_PREFIXES = ("/docs", "/redoc", "/openapi", "/healthz", "/readyz")
# Operations whose side effect would end the probing session or that start external flows; never called with A's ids.
NEVER_CALL = re.compile(r"/logout$|/oauth/")
STAFF_ROLES = ("Administrator", "Orderer", "Lab technician", "Interpreter", "Approver", "Auditor", "Legal and Privacy")
NOW = dt.datetime(2026, 12, 17, 9, 0, 0, tzinfo=dt.timezone.utc)
_TWIN_OK = {"action": "register_anyway", "reason": "QA audit fixture registers synthetic patients"}


def _operations():
    from clinical.app import app

    ops = []
    for path, item in app.openapi()["paths"].items():
        if path.startswith(SKIP_PREFIXES) or not PARAM.search(path) or NEVER_CALL.search(path):
            continue
        for method in item:
            if method.upper() in ("GET", "POST", "PUT", "PATCH", "DELETE"):
                ops.append((method.upper(), path))
    return sorted(ops)


def _plant_chain(env, h, orderer_session, interpreter_session, admin_session):
    """test -> patient -> consent -> order -> sample -> run -> vcf -> interpretation -> report, all in hospital `h`."""
    from clinical.tests.panel_fixture import FIXTURE_PANEL_GENE, record_panel

    dao, conn, org = env.dao, env.conn, h.org
    test_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO tests (test_id, org_id, name, assembly, status, created_at) VALUES (%s,%s,%s,%s,%s,%s)",
        (test_id, org, f"QA panel {test_id.hex[:6]}", "GRCh38", "active", NOW),
    )
    record_panel(conn, org, test_id, orderer_session.user_id, (FIXTURE_PANEL_GENE,))
    conn.commit()
    patients = {}
    for tag in ("alice", "bob"):
        pid = dao.create_patient(
            orderer_session,
            f"QA {tag.title()} {uuid.uuid4().hex[:4]}",
            dt.date(1990, 1, 2),
            "F",
            duplicate_decision=_TWIN_OK,
        )
        email = f"{tag}.{uuid.uuid4().hex[:6]}@portal.example"
        login_id = dao.enrol_patient_login(admin_session, pid, email, GOOD_PASSWORD)
        patients[tag] = {"patient_id": pid, "email": email, "login_id": login_id}
    pid = patients["alice"]["patient_id"]
    consent_id = dao.record_consent(orderer_session, pid, "testing")
    order_id = dao.create_order(
        orderer_session,
        patient_id=pid,
        test_id=test_id,
        consent_id=consent_id,
        required_scope="testing",
        priority="routine",
    )
    sample_id, run_id, vcf_id, interp_id = (uuid.uuid4() for _ in range(4))
    conn.execute(
        "INSERT INTO samples (sample_id, order_id, org_id, type, collected_at, collected_by, qc_status) "
        "VALUES (%s,%s,%s,'blood',%s,%s,'passed')",
        (sample_id, order_id, org, NOW, orderer_session.user_id),
    )
    conn.execute(
        "INSERT INTO sequencing_runs (org_id, id, sample_id, created_at, created_by) VALUES (%s,%s,%s,%s,%s)",
        (org, run_id, sample_id, NOW, orderer_session.user_id),
    )
    conn.execute(
        "INSERT INTO vcfs (org_id, id, sequencing_run_id, vcf_path, content_hash, created_at, created_by) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (org, vcf_id, run_id, "/nonexistent/qa.vcf", "0" * 64, NOW, orderer_session.user_id),
    )
    conn.execute(
        "INSERT INTO interpretations (org_id, id, vcf_id, run_document, submission_key, created_at, created_by) "
        "VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (org, interp_id, vcf_id, json.dumps({"variants": []}), "qa-" + str(interp_id), NOW, orderer_session.user_id),
    )
    conn.commit()
    report_id = dao.create_report(interpreter_session, interp_id)
    conn.commit()
    # A second sample with a FAILED verdict and an open QC-correction request, so the qc-corrections routes have a real row to leak.
    failed_sample = uuid.uuid4()
    conn.execute(
        "INSERT INTO samples (sample_id, order_id, org_id, type, collected_at, collected_by, qc_status, qc_reason) "
        "VALUES (%s,%s,%s,'blood',%s,%s,'failed','QA synthetic haemolysed')",
        (failed_sample, order_id, org, NOW, orderer_session.user_id),
    )
    conn.commit()
    qc_request_id = dao.request_qc_correction(orderer_session, failed_sample, "QA synthetic re-check request")
    conn.commit()
    ids = {
        "patient_id": pid,
        "consent_id": consent_id,
        "order_id": order_id,
        "test_id": test_id,
        "sample_id": failed_sample,
        "passed_sample_id": sample_id,
        "request_id": qc_request_id,
        "report_id": report_id,
        "patient_login_id": patients["alice"]["login_id"],
        "user_id": orderer_session.user_id,
        "target_user_id": orderer_session.user_id,
        "run_id": run_id,
        "vcf_id": vcf_id,
        "interpretation_id": interp_id,
    }
    return {k: str(v) for k, v in ids.items()}, patients


@pytest.fixture(scope="module")
def world(env):
    a, b = Hospital(env, "QA Hospital A"), Hospital(env, "QA Hospital B")
    a_staff = a.staff(
        *STAFF_ROLES[1:]
    )  # Administrator already exists as a.admin; Approver self-grant rules do not apply to setup SQL
    b_staff = b.staff(*STAFF_ROLES[1:])
    a_ids, a_patients = _plant_chain(env, a, a_staff[3], a_staff[3], a.session)
    _b_ids, b_patients = _plant_chain(env, b, b_staff[3], b_staff[3], b.session)
    return {
        "a": a,
        "b": b,
        "a_staff": a_staff,
        "b_staff": b_staff,
        "a_ids": a_ids,
        "a_patients": a_patients,
        "b_patients": b_patients,
    }


def _fill(path, ids, default=NOWHERE):
    return PARAM.sub(lambda m: ids.get(m.group(1), default), path)


def _masked(text, ids):
    """The body with every planted id and the nonexistent id replaced, so a 404 that merely echoes the requested id
    is not mistaken for an existence oracle."""
    for value in list(ids.values()) + [NOWHERE]:
        text = text.replace(value, "<ID>")
    return text


def _send(client, method, path):
    body = {} if method in ("POST", "PUT", "PATCH") else None
    return client.request(method, path, json=body)


def _portal_client(env, make_client, org, email):
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    c = make_client("203.0.113.90")
    r = c.post("/portal/login", json={"email": email, "org_id": str(org), "password": GOOD_PASSWORD})
    assert r.status_code == 204, f"portal login failed: {r.status_code} {r.text[:200]}"
    assert c.cookies.get(PATIENT_COOKIE), "no patient cookie after a 204 portal login"
    return c


def test_M1_hospital_b_never_reaches_hospital_a_objects(env, make_client, world, record_property):
    b = world["b"]
    ids = world["a_ids"]
    a_client = logged_in(env, make_client, world["a_staff"][1], world["a_staff"][2], ip="203.0.113.21")
    b_clients = {
        "B-all-roles": logged_in(env, make_client, world["b_staff"][1], world["b_staff"][2], ip="203.0.113.22"),
        "B-admin": logged_in(env, make_client, b.admin_email, b.admin_secret, ip="203.0.113.23"),
    }
    leaks, oracles, notes, positive, probed = [], [], [], [], 0
    for method, path in _operations():
        if path.startswith("/portal"):
            continue
        real, fake = _fill(path, ids), _fill(path, {})
        if method == "GET":
            r = a_client.get(real)
            if 200 <= r.status_code < 300:
                positive.append(path)
        for who, c in b_clients.items():
            probed += 1
            r_real, r_fake = _send(c, method, real), _send(c, method, fake)
            same = (r_real.status_code, _masked(r_real.text, ids)) == (r_fake.status_code, _masked(r_fake.text, ids))
            if 200 <= r_real.status_code < 300 and not same:
                leaks.append(f"{who} {method} {path} -> {r_real.status_code} {r_real.text[:160]}")
            elif 200 <= r_real.status_code < 300:
                notes.append(
                    f"{who} {method} {path} -> {r_real.status_code} {r_real.text[:60]!r} (same answer for a nonexistent id)"
                )
            elif not same:
                oracles.append(
                    f"{who} {method} {path}: real={r_real.status_code} {r_real.text[:80]!r} "
                    f"nowhere={r_fake.status_code} {r_fake.text[:80]!r}"
                )
    record_property("probed", probed)
    record_property("a_positive_get_routes", len(positive))
    print(f"M1 probed={probed} A-positive GET routes={len(positive)}: {positive}")
    print("M1 ORACLES:\n" + "\n".join(oracles))
    print("M1 NOTES (2xx, but identical to the answer for an id that exists nowhere):\n" + "\n".join(notes))
    assert not leaks, "cross-hospital 2xx:\n" + "\n".join(leaks)
    assert not oracles, "existence oracle (A's real id answered differently from a nonexistent id):\n" + "\n".join(
        oracles
    )


def test_M2_a_patient_never_reaches_another_patients_report_or_order(env, make_client, world):
    a, b = world["a"], world["b"]
    ids = world["a_ids"]
    bob = _portal_client(env, make_client, a.org, world["a_patients"]["bob"]["email"])
    other_org_patient = _portal_client(env, make_client, b.org, world["b_patients"]["alice"]["email"])
    leaks, oracles = [], []
    for method, path in _operations():
        if not path.startswith("/portal/me"):
            continue
        real, fake = _fill(path, ids), _fill(path, {})
        for who, c in (("same-org patient", bob), ("other-org patient", other_org_patient)):
            r_real, r_fake = _send(c, method, real), _send(c, method, fake)
            if 200 <= r_real.status_code < 300:
                leaks.append(f"{who} {method} {path} -> {r_real.status_code} {r_real.text[:160]}")
            elif (r_real.status_code, _masked(r_real.text, ids)) != (r_fake.status_code, _masked(r_fake.text, ids)):
                oracles.append(f"{who} {method} {path}: real={r_real.status_code} nowhere={r_fake.status_code}")
    # and the patient's own list never names another patient's objects
    for listing in ("/portal/me/reports", "/portal/me/tests", "/portal/me/consents", "/portal/me"):
        text = bob.get(listing).text
        for key in ("patient_id", "order_id", "report_id", "consent_id", "sample_id"):
            if ids[key] in text:
                leaks.append(f"same-org patient {listing} names Alice's {key}")
    assert not leaks, "cross-patient access:\n" + "\n".join(leaks)
    assert not oracles, "existence oracle on the patient surface:\n" + "\n".join(oracles)


def test_M3_patient_and_staff_cookies_do_not_cross_surfaces(env, make_client, world):
    a = world["a"]
    ids = world["a_ids"]
    alice = _portal_client(env, make_client, a.org, world["a_patients"]["alice"]["email"])
    patient_cookie = alice.cookies.get(PATIENT_COOKIE)
    staff = logged_in(env, make_client, world["a_staff"][1], world["a_staff"][2], ip="203.0.113.24")
    staff_cookie = staff.cookies.get(COOKIE)
    bad = []
    for method, path in _operations() + [("GET", "/auth/me"), ("GET", "/portal/me"), ("GET", "/portal/me/reports")]:
        url = _fill(path, ids)
        c = make_client("203.0.113.25")
        if path.startswith("/portal"):
            # a staff session presented under BOTH cookie names must not open the patient surface
            c.cookies.set(COOKIE, staff_cookie)
            c.cookies.set(PATIENT_COOKIE, staff_cookie)
        else:
            c.cookies.set(COOKIE, patient_cookie)
            c.cookies.set(PATIENT_COOKIE, patient_cookie)
        r = _send(c, method, url)
        if 200 <= r.status_code < 300:
            bad.append(f"{method} {path} -> {r.status_code} with the other surface's session")
    assert not bad, "\n".join(bad)


def test_M4_staff_responses_that_carry_patient_data_are_not_cacheable(env, make_client, world):
    """Patient-portal routes send `Cache-Control: no-store` (clinical/route_classes.py::PrivateRoute). This checks the STAFF
    reads that return the same patient's identity, results and report document (QA-F10, fixed by
    clinical/route_classes.py::StaffPrivateRoute; the staff-portal nginx adds `no-store` as a second layer)."""
    ids = world["a_ids"]
    staff = logged_in(env, make_client, world["a_staff"][1], world["a_staff"][2], ip="203.0.113.26")
    cacheable = {}
    for path in (
        "/clinic/patients/{patient_id}",
        "/clinic/orders/{order_id}",
        "/lab/samples/{sample_id}",
        "/review/reports/{report_id}",
        "/review/reports/{report_id}/document",
        "/clinic/patients/{patient_id}/genome/results",
    ):
        r = staff.get(_fill(path, ids))
        if r.status_code == 200 and "no-store" not in r.headers.get("cache-control", ""):
            cacheable[path] = r.headers.get("cache-control")
    assert not cacheable, f"200 responses with patient data and no `Cache-Control: no-store`: {cacheable}"


def test_M5_a_refused_report_id_gets_the_one_anonymous_refusal_and_the_session_lives_on(env, make_client, world):
    """Schemathesis saw `GET /portal/me/reports/0` answer 401 to a valid patient session, and 401 is not among that operation's
    documented responses. clinical/portal_endpoints.py:765-785 says this is deliberate: every refusal on the route
    (malformed id, unknown id, another patient's, the caller's own UNRELEASED report) is the same anonymous 401, so the
    answer never reveals that an unreleased report exists. This pins that design: one byte-identical refusal for every kind
    of id, and the session still valid afterwards. The OpenAPI declaration of that 401 was missing (QA-F20); it is now checked too."""
    # Bob (same hospital) asks; Alice's real report id is one of the refused ids
    p = _portal_client(env, make_client, world["a"].org, world["a_patients"]["bob"]["email"])
    paths = [
        "/portal/me/reports/0",
        "/portal/me/reports/not-a-uuid",
        f"/portal/me/reports/{NOWHERE}",
        f"/portal/me/reports/{world['a_ids']['report_id']}",
    ]
    answers = {path: p.get(path) for path in paths}
    anonymous = make_client("203.0.113.91").get(f"/portal/me/reports/{NOWHERE}")
    print("M5", {k: v.status_code for k, v in answers.items()}, "anonymous", anonymous.status_code)
    assert p.get("/portal/me").status_code == 200
    for path, r in answers.items():
        assert (r.status_code, r.content) == (anonymous.status_code, anonymous.content), path
    declared = p.app.openapi()["paths"]["/portal/me/reports/{report_id}"]["get"]["responses"]
    assert str(anonymous.status_code) in declared, (
        f"QA-F20: {anonymous.status_code} is not a documented response: {sorted(declared)}"
    )
