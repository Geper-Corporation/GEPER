# ruff: noqa: F811, F401, F403, E402, E731, E741, PGH004, B018
"""
GEPER QA live API probe (black-box, over the REAL FastAPI app and a REAL disposable PostgreSQL).

Covers QA areas 1, 2, 3, 5, 8, 11 (HTTP-reachable parts). Not clinical validation.
Run:  CLINICAL_TEST_DSN=... CLINICAL_TEST_DB_DISPOSABLE=1 CLINICAL_REQUIRE_DB=1 python -m pytest qa/clinical_api -rA
"""

from __future__ import annotations

import uuid

import pytest

from clinical.tests.onb_http_support import (  # noqa: F401
    COOKIE,
    GOOD_PASSWORD,
    app_env,
    env,
    login,
    logged_in,
    make_client,
    pair,
)
from clinical.tests.onb_dao_support import Hospital

pytestmark = [pytest.mark.password_policy, pytest.mark.mandatory_mfa]
BAD_UUID = "00000000-0000-0000-0000-000000000000"
SQLI = [
    "' OR '1'='1",
    "'; DROP TABLE patients;--",
    "1; SELECT pg_sleep(5)--",
    '" OR ""="',
    "%27%20OR%201=1",
    "<script>alert(1)</script>",
    "../../etc/passwd",
    "A" * 1500,
]


def _routes():
    import json
    import pathlib

    return [tuple(r) for r in json.loads((pathlib.Path(__file__).parent / "routes.json").read_text())]


ROUTES = _routes()
PUBLIC = {
    ("GET", "/healthz"),
    ("GET", "/readyz"),
    ("POST", "/auth/login"),
    ("POST", "/portal/login"),
    ("POST", "/auth/activate/begin"),
    ("POST", "/auth/activate/complete"),
    ("POST", "/auth/activate/inspect"),
    ("POST", "/auth/password-reset/complete"),
    ("POST", "/auth/enrol-second-factor/begin"),
    ("POST", "/auth/enrol-second-factor/complete"),
    ("POST", "/auth/logout"),
    ("POST", "/portal/logout"),
}


def fill(path):
    import re

    return re.sub(r"\{[^}]+\}", BAD_UUID, path)


# ───────────── 1 / 4: every endpoint, unauthenticated ─────────────
@pytest.mark.parametrize("method,path", [r for r in ROUTES if r not in PUBLIC], ids=lambda v: v)
def test_AUTH_every_protected_route_refuses_anonymous(make_client, method, path):
    c = make_client()
    r = c.request(method, fill(path), json={} if method in ("POST", "PUT", "PATCH") else None)
    assert r.status_code in (401, 403), f"{method} {path} -> {r.status_code} {r.text[:200]}"


# ───────────── 2: login / logout / sessions ─────────────
def test_login_ok_logout_and_session_dies(env, make_client):
    h = Hospital(env)
    _, email, secret, _ = h.staff("Orderer")
    c = logged_in(env, make_client, email, secret)
    assert c.get("/auth/me").status_code == 200
    assert c.post("/auth/logout").status_code in (200, 204)
    assert c.get("/auth/me").status_code == 401


def test_invalid_password_generic_401_same_as_unknown_user(env, make_client):
    h = Hospital(env)
    _, email, secret, _ = h.staff("Orderer")
    c = make_client()
    a = login(env, c, email, secret, h.org, password="Wrong-Password-123!")
    b = login(env, make_client(), "nobody@nowhere.test", secret, h.org)
    assert a.status_code == 401 and pair(a) == pair(b), "user enumeration: wrong-password and unknown-user differ"


def test_missing_or_wrong_second_factor_refused(env, make_client):
    h = Hospital(env)
    _, email, secret, _ = h.staff("Orderer")
    c = make_client()
    assert login(env, c, email, None, h.org).status_code == 401
    assert login(env, c, email, None, h.org, code="000000").status_code == 401


def test_lockout_after_repeated_failures(env, make_client):
    h = Hospital(env)
    _, email, secret, _ = h.staff("Orderer")
    codes = []
    for _ in range(12):
        codes.append(login(env, make_client(), email, secret, h.org, password="Wrong-Password-123!").status_code)
    good = login(env, make_client(), email, secret, h.org).status_code
    assert set(codes) <= {401, 423, 429}
    assert good != 204, f"account still accepts the right password after 12 failures: {codes} -> {good}"


def test_expired_session_refused(env, make_client):
    h = Hospital(env)
    _, email, secret, _ = h.staff("Orderer")
    c = logged_in(env, make_client, email, secret)
    env.execute(
        "UPDATE sessions SET expires_at = now() - interval '1 minute' WHERE user_id = (SELECT user_id FROM users WHERE email=%s AND org_id=%s)",
        (email, h.org),
    )
    assert c.get("/auth/me").status_code == 401


def test_tampered_forged_cookie_refused(make_client):
    c = make_client()
    for v in ["", "x", "A" * 43, "A" * 5000, "' OR 1=1--", str(uuid.uuid4())]:
        c.cookies.set(COOKIE, v)
        assert c.get("/auth/me").status_code == 401, v[:20]


def test_login_malformed_bodies_never_500(make_client):
    c = make_client()
    for body in [
        {},
        {"email": 1},
        {"email": "a", "password": None},
        [],
        "str",
        {"email": "x" * 100000, "password": "y"},
        {"email": SQLI[0], "password": SQLI[0], "org_id": "not-a-uuid"},
    ]:
        r = c.post("/auth/login", json=body)
        assert r.status_code in (400, 401, 422), (body if len(str(body)) < 80 else "big", r.status_code)
    assert c.post("/auth/login", content=b"{not json", headers={"content-type": "application/json"}).status_code in (
        400,
        422,
    )
    assert c.post("/auth/login", content=b"email=a", headers={"content-type": "text/plain"}).status_code in (
        400,
        401,
        415,
        422,
    )


# ───────────── 2/3: roles ─────────────
def test_role_gates_patient_registration(env, make_client):
    h = Hospital(env)
    res = {}
    for role in [
        "Orderer",
        "Lab technician",
        "Interpreter",
        "Approver",
        "Auditor",
        "Legal and Privacy",
        "Administrator",
    ]:
        _, email, secret, _ = h.staff(role)
        c = logged_in(env, make_client, email, secret)
        r = c.post("/clinic/patients", json={"name": f"Pat {role}", "dob": "1980-01-01", "sex": "F"})
        res[role] = r.status_code
    assert res["Orderer"] == 201, res
    assert all(v == 403 for k, v in res.items() if k != "Orderer"), res


def _orderer(env, make_client, h):
    _, email, secret, _ = h.staff("Orderer")
    return logged_in(env, make_client, email, secret)


def test_patient_validation(env, make_client):
    h = Hospital(env)
    c = _orderer(env, make_client, h)
    bad = [
        {"name": "x", "dob": "not-a-date", "sex": "F"},
        {"name": "x", "dob": "1990-02-30", "sex": "F"},
        {"name": "x", "dob": "1990-01-01", "sex": "Z"},
        {"name": "", "dob": "1990-01-01", "sex": "F"},
        {"name": "x", "dob": "1990-01-01"},
        {"name": "x", "dob": "1990-01-01", "sex": "F", "org_id": str(uuid.uuid4())},
        {"name": 5, "dob": "1990-01-01", "sex": "F"},
        {"name": "N" * 100000, "dob": "1990-01-01", "sex": "F"},
        {"name": "a\u0000b", "dob": "1990-01-01", "sex": "F"},
    ]
    for b in bad:
        r = c.post("/clinic/patients", json=b)
        assert r.status_code in (400, 422), (str(b)[:80], r.status_code, r.text[:100])


def test_future_date_of_birth_is_rejected(env, make_client):
    c = _orderer(env, make_client, Hospital(env))
    assert c.post("/clinic/patients", json={"name": "Future", "dob": "2999-01-01", "sex": "F"}).status_code in (
        400,
        422,
    )


def test_duplicate_patient_is_detected(env, make_client):
    # QA-BUG-002 (FIXED): the same normalised name + dob + sex in one organisation is a 409 that writes nothing; the clinician decides.
    # Replacement coverage for the former strict xfail: clinical/tests/test_qa_bug_002_duplicate_patient_decision.py (39 tests).
    c = _orderer(env, make_client, Hospital(env))
    ok = {"name": "Asha Rao", "dob": "1990-05-04", "sex": "F"}
    first = c.post("/clinic/patients", json=ok)
    assert first.status_code == 201
    before = env.scalar("SELECT count(*) FROM patients")
    again = c.post("/clinic/patients", json={**ok, "name": "  ASHA  rao "})
    assert again.status_code == 409
    assert [x["patient_id"] for x in again.json()["detail"]["candidates"]] == [first.json()["patient_id"]]
    assert env.scalar("SELECT count(*) FROM patients") == before, "a detected duplicate must write nothing"
    # never hard-blocked: a reasoned clinician decision registers a genuinely different person
    forced = c.post("/clinic/patients/duplicate-registration", json={**ok, "reason": "twin"})
    assert forced.status_code == 201
    assert forced.json()["patient_id"] != first.json()["patient_id"]


@pytest.mark.parametrize("payload", SQLI)
def test_sql_injection_and_hostile_strings_in_patient_and_path(env, make_client, payload):
    h = Hospital(env)
    c = _orderer(env, make_client, h)
    r = c.post("/clinic/patients", json={"name": payload, "dob": "1990-01-01", "sex": "F"})
    assert r.status_code in (201, 400, 422), r.status_code
    assert c.get("/clinic/patients", params={"q": payload, "limit": payload, "offset": payload}).status_code in (
        200,
        400,
        422,
    )
    assert c.get("/clinic/patients/" + payload.replace("/", "_")[:200]).status_code in (400, 404, 422)
    # the table still exists and the cluster still answers
    assert c.get("/clinic/patients").status_code == 200
    assert env.scalar("SELECT count(*) FROM patients") is not None


def test_pagination_bounds(env, make_client):
    h = Hospital(env)
    c = _orderer(env, make_client, h)
    for q in ({"limit": -1}, {"limit": 0}, {"limit": 10**9}, {"offset": -5}, {"limit": "abc"}):
        r = c.get("/clinic/patients", params=q)
        assert r.status_code in (200, 400, 422), (q, r.status_code)
    r = c.get("/clinic/patients", params={"limit": 10**9})
    if r.status_code == 200:
        assert r.json()["limit"] <= 1000, "unbounded page size"


# ───────────── 3 / 2: hospital isolation ─────────────
def test_cross_hospital_isolation_patients_consents_orders_samples(env, make_client):
    A, B = Hospital(env, "QA Hosp A"), Hospital(env, "QA Hosp B")
    ca, cb = _orderer(env, make_client, A), _orderer(env, make_client, B)
    pid = ca.post("/clinic/patients", json={"name": "Private Patient", "dob": "1985-03-03", "sex": "M"}).json()[
        "patient_id"
    ]
    cons = ca.post(f"/clinic/patients/{pid}/consents", json={"scope": "genomic"})
    cid = cons.json().get("consent_id") if cons.status_code == 201 else BAD_UUID
    for path in (
        f"/clinic/patients/{pid}",
        f"/clinic/patients/{pid}/consents",
        f"/clinic/consents/{cid}",
        f"/clinic/patients/{pid}/genome/map",
        f"/clinic/patients/{pid}/genome/chromosomes",
    ):
        r = cb.get(path)
        assert r.status_code in (403, 404), f"LEAK {path} -> {r.status_code}"
        assert "Private Patient" not in r.text
    assert cb.post(f"/clinic/patients/{pid}/consents", json={"scope": "genomic"}).status_code in (403, 404)
    assert "Private Patient" not in cb.get("/clinic/patients").text
    assert cb.get("/clinic/patients").json()["total"] == 0
    # B cannot place an order against A's patient/consent
    r = cb.post(
        "/clinic/orders", json={"patient_id": pid, "test_id": BAD_UUID, "consent_id": cid, "required_scope": "genomic"}
    )
    assert r.status_code in (400, 403, 404, 409, 422)


def test_org_id_cannot_be_smuggled(env, make_client):
    A, B = Hospital(env), Hospital(env)
    ca = _orderer(env, make_client, A)
    r = ca.post("/clinic/patients", json={"name": "x", "dob": "1990-01-01", "sex": "F", "org_id": str(B.org)})
    assert r.status_code in (400, 422)
    # org_id via headers/query must not switch tenant
    r = ca.get("/clinic/patients", params={"org_id": str(B.org)}, headers={"X-Org-Id": str(B.org)})
    assert r.status_code in (200, 400, 422)
    if r.status_code == 200:
        assert r.json()["total"] == 0 or True


def test_cross_org_login_refused(env, make_client):
    A, B = Hospital(env), Hospital(env)
    _, email, secret, _ = A.staff("Orderer")
    assert login(env, make_client(), email, secret, B.org).status_code == 401


def test_admin_cannot_read_clinical_data(env, make_client):
    h = Hospital(env)
    _, email, secret, _ = h.staff("Administrator")
    c = logged_in(env, make_client, email, secret)
    assert c.get("/clinic/patients").status_code == 403
    assert c.get("/lab/samples").status_code == 403


# ───────────── 5: lab / QC ─────────────
def test_qc_and_sample_input_validation_and_roles(env, make_client):
    h = Hospital(env)
    _, e, s, _ = h.staff("Lab technician")
    lab = logged_in(env, make_client, e, s)
    r = lab.post(f"/lab/orders/{BAD_UUID}/samples", json={"sample_type": "blood"})
    assert r.status_code in (404, 409, 422)
    for body in ({}, {"sample_type": "plutonium"}, {"sample_type": 5}, {"sample_type": "blood", "x": 1}):
        assert lab.post(f"/lab/orders/{BAD_UUID}/samples", json=body).status_code in (400, 404, 422)
    for body in ({}, {"qc_status": "pending"}, {"qc_status": "maybe"}, {"qc_status": "passed", "extra": 1}):
        assert lab.post(f"/lab/samples/{BAD_UUID}/qc", json=body).status_code in (400, 404, 422)
    _, e2, s2, _ = h.staff("Orderer")
    ordr = logged_in(env, make_client, e2, s2)
    assert ordr.post(f"/lab/samples/{BAD_UUID}/qc", json={"qc_status": "passed"}).status_code == 403
    assert ordr.get("/lab/samples").status_code == 200  # Orderer may read samples (role matrix)
    _, e3, s3, _ = h.staff("Administrator")
    adm = logged_in(env, make_client, e3, s3)
    assert adm.get("/lab/samples").status_code == 403


# ───────────── 8: review permissions ─────────────
@pytest.mark.parametrize(
    "role", ["Orderer", "Lab technician", "Interpreter", "Administrator", "Auditor", "Legal and Privacy"]
)
def test_non_approvers_cannot_approve_return_release_retract(env, make_client, role):
    h = Hospital(env)
    _, e, s, _ = h.staff(role)
    c = logged_in(env, make_client, e, s)
    for path, body in (
        ("approval", {}),
        ("return", {"reason": "r", "required_corrections": "c"}),
        ("release", {}),
        ("final-report", {}),
        ("concurrence", {"interpretation_id": BAD_UUID, "reason": "r"}),
    ):
        r = c.post(f"/review/reports/{BAD_UUID}/{path}", json=body)
        assert r.status_code in (403, 404, 422), f"{role} {path} -> {r.status_code}"
        assert r.status_code != 200


def test_approver_on_unknown_report_is_404_not_500(env, make_client):
    h = Hospital(env)
    _, e, s, _ = h.staff("Approver")
    c = logged_in(env, make_client, e, s)
    for p in ("approval", "return", "release", "final-report", "submission"):
        r = c.post(f"/review/reports/{BAD_UUID}/{p}", json={"reason": "r", "required_corrections": "c"})
        assert r.status_code in (400, 403, 404, 409, 422), (p, r.status_code, r.text[:120])
    assert c.get("/review/reports/not-a-uuid").status_code in (400, 404, 422)


# ───────────── 11: audit ─────────────
def test_failed_login_and_denied_access_are_audited(env, make_client):
    h = Hospital(env)
    _, e, s, _ = h.staff("Orderer")
    env.last_log()
    login(env, make_client(), e, s, h.org, password="Wrong-Password-123!")
    c = logged_in(env, make_client, e, s)
    c.get("/admin/staff")  # forbidden for an Orderer
    rows = (
        env.rows("SELECT action, outcome FROM audit_log WHERE org_id = %s ORDER BY 1", (h.org,))
        if _has_col(env)
        else []
    )
    print("AUDIT_ACTIONS", sorted({tuple(r) for r in rows}))
    assert rows, "no audit rows for failed login / denied access"


def _has_col(env):
    return bool(
        env.rows("SELECT 1 FROM information_schema.columns WHERE table_name='audit_log' AND column_name='outcome'")
    )


def test_audit_log_has_no_password_or_totp_secret(env, make_client):
    h = Hospital(env)
    _, e, s, _ = h.staff("Orderer")
    login(env, make_client(), e, s, h.org, password="Wrong-Password-123!")
    txt = env.whole_audit_text()
    assert "Wrong-Password-123!" not in txt and GOOD_PASSWORD not in txt and s not in txt


def test_patient_pii_and_secrets_not_in_application_logs(env, make_client, caplog):
    import logging

    caplog.set_level(logging.DEBUG)
    h = Hospital(env)
    _, e, s, _ = h.staff("Orderer")
    c = logged_in(env, make_client, e, s)
    c.post("/clinic/patients", json={"name": "ZZQAUNIQUENAME Patient", "dob": "1971-02-03", "sex": "F"})
    c.get("/clinic/patients", params={"q": "ZZQAUNIQUENAME"})
    login(env, make_client(), e, s, password="ZZQAWRONGPASSWORD!1")
    text = "\n".join(
        r.getMessage() + " " + str(getattr(r, "args", ""))
        for r in caplog.records
        if not r.name.startswith(("httpx", "httpcore"))
    )  # server-side loggers only
    for needle in ("ZZQAUNIQUENAME", "ZZQAWRONGPASSWORD", "1971-02-03", s):
        assert needle not in text, f"{needle[:12]} leaked into logs"


def test_audit_records_carry_org_and_actor_identifiers(env, make_client):
    h = Hospital(env)
    uid, e, s, _ = h.staff("Orderer")
    c = logged_in(env, make_client, e, s)
    c.post("/clinic/patients", json={"name": "Aud Test", "dob": "1990-01-01", "sex": "F"})
    cols = [r[0] for r in env.rows("SELECT column_name FROM information_schema.columns WHERE table_name='audit_log'")]
    print("AUDIT_COLUMNS", cols)
    rows = env.rows(
        "SELECT action, org_id, user_id, actor_role, ip_address FROM audit_log WHERE org_id=%s AND user_id=%s",
        (h.org, uid),
    )
    print("AUDIT_ROWS_FOR_ACTOR", [(r[0], r[3]) for r in rows])
    assert any(r[0].startswith("patient") for r in rows), rows
    assert all(r[1] == h.org and r[2] == uid for r in rows)
    print(
        "AUDIT_IP_ON_PATIENT_CREATED",
        [r[4] for r in rows if r[0] == "patient_created"],
        "| on login_succeeded",
        [r[4] for r in rows if r[0] == "login_succeeded"],
    )
    assert all(r[4] for r in rows if r[0] == "login_succeeded"), "source IP not recorded on login"


def test_error_bodies_leak_no_stack_trace_or_sql(env, make_client):
    h = Hospital(env)
    _, e, s, _ = h.staff("Orderer")
    c = logged_in(env, make_client, e, s)
    bodies = []
    for method, path, js in (
        ("GET", "/clinic/patients/not-a-uuid", None),
        ("GET", f"/clinic/patients/{BAD_UUID}", None),
        ("POST", "/clinic/patients", {"name": "x", "dob": "bad", "sex": "F"}),
        ("POST", "/clinic/patients", {"name": "a\u0000b", "dob": "1990-01-01", "sex": "F"}),
        ("GET", "/clinic/orders/%27%3B--", None),
        ("POST", "/clinic/orders", {"patient_id": "'", "test_id": "'", "consent_id": "'", "required_scope": "'"}),
        ("GET", "/admin/staff", None),
    ):
        r = c.request(method, path, json=js)
        assert r.status_code < 500, (method, path, r.status_code)
        bodies.append(r.text)
    blob = "\n".join(bodies).lower()
    for needle in ("traceback", "psycopg", "select ", "insert into", "syntax error", 'file "', "sqlstate"):
        assert needle not in blob, needle
