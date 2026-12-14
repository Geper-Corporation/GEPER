# ruff: noqa: F811
"""INDIA-READINESS / production security readiness, API level (synthetic data, in-process).

  * EVERY route other than a short, reasoned list of public ones refuses a caller with no credentials with 401 or 403 -- before it looks at the
    body, so an unauthenticated caller learns nothing from a validation error. A new route that forgets its dependency fails here;
  * a staff cookie does not open a portal route and a patient cookie does not open a staff route;
  * the session cookies are Secure, HttpOnly and SameSite=Strict, on login and when cleared at logout;
  * the application does not add HSTS or TLS settings itself: those belong to the TLS terminator (GEPER_DECISION_SHEET AUTH-11), and
    scripts/compliance/verify_production.py is what checks them on a deployed endpoint. This file says so rather than pretend.
"""

import re
import uuid

import pytest

from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures and helpers)
    PASSWORD,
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

# Routes that are public by design, each with its reason. Anything else must refuse an anonymous caller.
PUBLIC = {
    ("GET", "/"): "service banner",
    ("GET", "/healthz"): "liveness probe",
    ("GET", "/readyz"): "readiness probe",
    ("POST", "/auth/login"): "staff sign-in",
    ("POST", "/portal/login"): "patient sign-in",
    ("POST", "/auth/logout"): "clears a cookie; harmless without one",
    ("POST", "/portal/logout"): "clears a cookie; harmless without one",
    # the patient portal port: the sign-in steps that come BEFORE a session exists. Each answers by a signed challenge cookie or an outside provider's
    # redirect, never by a patient identifier, and each refuses a wrong or missing challenge.
    ("GET", "/portal/login/code"): "is a sign-in code waiting (answers by the signed challenge cookie)",
    ("POST", "/portal/login/code"): "redeems the e-mailed sign-in code (the challenge cookie is the credential)",
    ("GET", "/portal/oauth/providers"): "which outside sign-ins are offered",
    ("GET", "/portal/oauth/{provider}/start"): "starts an outside sign-in (redirect)",
    ("GET", "/portal/oauth/{provider}/callback"): "the outside provider's way back (state cookie checked)",
    ("POST", "/portal/password-reset"): "emails a reset code if the address has an account (same answer and a challenge cookie either way)",
    ("POST", "/portal/password-reset/complete"): "redeems the e-mailed reset code (the challenge cookie is the credential)",
    # authorised by a single-use token in the body, not by a session: the caller has no session yet
    ("POST", "/auth/activate/begin"): "invitation token",
    ("POST", "/auth/activate/complete"): "invitation token",
    ("POST", "/auth/activate/inspect"): "invitation token",
    ("POST", "/auth/enrol-second-factor/begin"): "enrolment token",
    ("POST", "/auth/enrol-second-factor/complete"): "enrolment token",
    ("POST", "/auth/password-reset/complete"): "reset token",
    # migration 0051: before sign-in, may this address try at all? One boolean, no organisation, range or address
    ("GET", "/auth/staff-network"): "hospital network pre-check for the sign-in page",
    ("GET", "/auth/computer"): "registered-computer pre-check for the sign-in page",
    ("POST", "/auth/computer/register"): "redeems an Administrator's one-time registration code on a new hospital computer",
}
SUBSTITUTE = {"name": "1", "kind": "results-json", "analysis_type": "pathways"}


def _all_routes():
    from clinical.app import app

    found = []

    def walk(routes):
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                walk(inner.routes)
                continue
            children = getattr(route, "routes", None)
            if children:
                walk(children)
                continue
            for method in getattr(route, "methods", None) or ():
                if method not in ("HEAD", "OPTIONS"):
                    found.append((method, route.path))

    walk(app.routes)
    assert len(found) > 100, "the census would be vacuous"
    return sorted(set(found))


def _fill(path):
    return re.sub(r"\{(\w+)\}", lambda m: SUBSTITUTE.get(m.group(1)) or str(uuid.uuid4()), path)


def test_every_route_that_is_not_public_refuses_an_anonymous_caller(client, world):
    leaks = []
    for method, path in _all_routes():
        if (method, path) in PUBLIC:
            continue
        response = client.request(method, _fill(path), json={} if method in ("POST", "PUT", "PATCH", "DELETE") else None)
        if response.status_code not in (401, 403):
            leaks.append((method, path, response.status_code))
    assert not leaks, f"routes that answered an anonymous caller with something other than 401/403: {leaks}"


def test_the_public_list_has_no_stale_entries():
    routes = set(_all_routes())
    assert set(PUBLIC) <= routes, set(PUBLIC) - routes


def test_a_staff_cookie_does_not_open_portal_routes_and_a_patient_cookie_does_not_open_staff_routes(client, world):
    org = world["a"]
    staff = _staff_login(client, org["org_id"], org["staff_email"])
    patient = _portal_login(client, org["org_id"], org["first_email"])
    portal = [(m, p) for m, p in _all_routes() if p.startswith("/portal/") and (m, p) not in PUBLIC]
    staff_side = [(m, p) for m, p in _all_routes() if p.startswith(("/clinic/", "/review/", "/admin/")) and (m, p) not in PUBLIC]
    assert portal and staff_side
    client.cookies.clear()
    for method, path in portal:
        r = client.request(method, _fill(path), cookies={STAFF_COOKIE: staff}, json={} if method != "GET" else None)
        assert r.status_code in (401, 403), (method, path, r.status_code)
    for method, path in staff_side:
        r = client.request(method, _fill(path), cookies={PATIENT_COOKIE: patient}, json={} if method != "GET" else None)
        assert r.status_code in (401, 403), (method, path, r.status_code)


@pytest.mark.parametrize("login,payload_key", [("/auth/login", "staff"), ("/portal/login", "patient")])
def test_session_cookies_are_secure_httponly_and_samesite_strict(client, world, login, payload_key):
    org = world["a"]
    email = org["staff_email"] if payload_key == "staff" else org["first_email"]
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    response = client.post(login, json={"email": email, "org_id": str(org["org_id"]), "password": PASSWORD})
    assert response.status_code == 204
    cookies = response.headers.get_list("set-cookie")
    assert cookies
    for header in cookies:
        low = header.lower()
        assert "secure" in low and "httponly" in low and "samesite=strict" in low, header
        # no Max-Age/Expires: a browser-session cookie. Its lifetime is enforced SERVER-side (the session row expires), not by the cookie.
    logout = client.post(login.replace("login", "logout"), cookies={c.split("=", 1)[0]: "x" for c in cookies})
    for header in logout.headers.get_list("set-cookie"):
        low = header.lower()
        assert "secure" in low and "httponly" in low and "samesite=strict" in low, header


def test_the_application_leaves_hsts_to_the_tls_terminator(client):
    """Documented, not hidden: the app sets no HSTS (a structural guard forbids middleware). A deployment is only as protected as its proxy;
    scripts/compliance/verify_production.py FAILS a deployed endpoint that lacks the header."""
    response = client.get("/healthz")
    assert "strict-transport-security" not in {k.lower() for k in response.headers}
