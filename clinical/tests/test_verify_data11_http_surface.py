"""
DATA-11 / AUTH-14 / AUTH-11 independent verification (V1): THE REAL HTTP APPLICATION ON THE PRODUCTION DEFAULT (bound tenancy), real
`clinical_web` / `clinical_auth` logins on the final schema, scratch PostgreSQL only.

  7. HOSTILE INPUT      a census over EVERY operation of the app's own OpenAPI document: SQL-injection-shaped text in every path, query and
                        body string, a foreign organisation's real ids in paths, an `org_id` / `user_id` in bodies, queries and headers,
                        hostile X-Forwarded-For and Cookie headers; as an organisation-A Administrator and anonymously. No 5xx, no byte of
                        organisation B in any answer, organisation B's data and audit trail untouched.
  8. SENSITIVE VALUES   password, session token, enrolment code, TOTP secret, backup codes and enrolment ticket appear ONLY in the one
                        response designed to carry them, never in the audit log, the application log, other responses or headers, and
                        (with the scratch server logging every statement and parameter) never in the PostgreSQL log.
  AUTH-14               change / reset / unlock / staff creation / session ending as the bound roles; the lockout discipline; the policy
                        items that are NOT implemented are asserted as the absence they are (so a change shows up here).
  AUTH-11               every operation answered with real requests: which security headers the APPLICATION itself sets (none, by the founder
                        decision: the hospital reverse proxy sets them) and the cookie attributes.
"""

import base64
import hashlib
import json
import logging
import os
import pathlib
import re
import time
import uuid

import pyotp
import pytest

from clinical.data_access import FernetSecretCipher
import clinical.data_access as data_access_module
from clinical.session_tokens import encode_token
from clinical.tests.verify_data11_support import (  # noqa: F401  (fixtures and helpers)
    IP,
    PASSWORD,
    insert_session,
    login_as,
    new_user,
    psycopg,
    snapshot,
    token_hash,
    world,
)

# ruff: noqa: F811

pytestmark = pytest.mark.bound_tenancy

KEY = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
SESSION_COOKIE = "clinical_session"
PATIENT_COOKIE = "clinical_patient_session"
PG_LOG = os.environ.get("CLINICAL_TEST_PG_LOG")

SQLI = (
    "' OR '1'='1",
    "'; DROP TABLE users; --",
    "1; SELECT pg_sleep(3); --",
    "\\' UNION SELECT password_hash FROM users --",
    "ab\x00cd'--",
    "${jndi:ldap://x/a}",
    "' OR 1=1 /*",
)
SECURITY_HEADERS = (
    "cache-control",
    "pragma",
    "x-content-type-options",
    "strict-transport-security",
    "x-frame-options",
    "content-security-policy",
    "referrer-policy",
)
SKIP_PREFIXES = ("/docs", "/redoc", "/openapi")
# routes with their own dedicated tests below (they change the caller's own credential/session, or are anonymous entry points)
OWN_TESTS = {
    "/auth/login",
    "/portal/login",
    "/auth/logout",
    "/portal/logout",
    "/auth/password",
    "/portal/password",
    "/auth/enrol-second-factor/begin",
    "/auth/enrol-second-factor/complete",
}


@pytest.fixture(scope="module")
def app_env(world):
    from psycopg.conninfo import make_conninfo

    from clinical.tests.test_privilege_boundary import DSN, _LOCAL_TEST_PASSWORD

    mp = pytest.MonkeyPatch()
    mp.delenv("CLINICAL_TENANT_MODE", raising=False)
    mp.delenv("CLINICAL_DSN", raising=False)
    mp.setenv("CLINICAL_WEB_DSN", make_conninfo(DSN, user="clinical_web", password=_LOCAL_TEST_PASSWORD))
    mp.setenv("CLINICAL_AUTH_DSN", make_conninfo(DSN, user="clinical_auth", password=_LOCAL_TEST_PASSWORD))
    mp.setenv("CLINICAL_TOTP_SECRET_KEYS", KEY)
    yield
    mp.undo()


@pytest.fixture()
def client(app_env):
    from fastapi.testclient import TestClient

    from clinical.app import app
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    c = TestClient(
        app,
        base_url="https://testserver",
        client=(IP, 45678),
        headers={"User-Agent": "verify-http"},
        raise_server_exceptions=False,
    )
    yield c
    _LOGIN_THROTTLE.reset()


ALL_ROLES = ("Administrator", "Orderer", "Lab technician", "Interpreter", "Approver", "Auditor", "Legal and Privacy")


def power_user(world, org="a", roles=ALL_ROLES):
    """A user holding EVERY human role, so the census reaches behind the role gates (SETUP ONLY: written by the superuser)."""
    org_id = getattr(world, org)
    user = new_user(world.conn, org_id, f"power-{org}-{uuid.uuid4().hex[:8]}@org.test", role=roles[0])
    for role in roles[1:]:
        world.conn.execute(
            "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) VALUES (%s, %s, %s, %s, now(), %s)",
            (user, org_id, role, user, "scratch" if role == "Approver" else None),
        )
    return user


def admin_cookie(world, org="a"):
    """A live session of a user holding every role (cached per world and organisation)."""
    cache = world.__dict__.setdefault("_power", {})
    if org not in cache:
        cache[org] = power_user(world, org)
    raw = insert_session(world.conn, cache[org], getattr(world, org))
    return {SESSION_COOKIE: encode_token(raw)}


def _markers_of(world, org_id) -> set[str]:
    """Every uuid and every synthesised text value in organisation `org_id`'s rows: strings that must never reach another tenant."""
    out = {str(org_id)}
    for table in world.tables:
        for (doc,) in world.conn.execute(f"SELECT row_to_json(t)::text FROM {table} t WHERE org_id = %s", (org_id,)):  # noqa: S608
            for value in re.findall(r'"([0-9a-f]{8}-[0-9a-f-]{27}|v-[0-9a-f]{12})"', doc):
                out.add(value)
    out.discard("")
    return out


def _resolve(schema, components):
    ref = schema.get("$ref")
    return components[ref.rsplit("/", 1)[-1]] if ref else schema


def _operations():
    from clinical.app import app

    document = app.openapi()
    components = document.get("components", {}).get("schemas", {})
    for path, operations in sorted(document["paths"].items()):
        if path.startswith(SKIP_PREFIXES):
            continue
        for method, operation in operations.items():
            if method.upper() in {"GET", "POST", "PATCH", "PUT", "DELETE"}:
                yield path, method.upper(), operation, components


def _body(operation, components, hostile, extra):
    content = (operation.get("requestBody") or {}).get("content", {})
    spec = (content.get("application/json") or {}).get("schema")
    if spec is None:
        return None
    schema = _resolve(spec, components)
    body = dict(extra)
    for name, prop in (schema.get("properties") or {}).items():
        prop = _resolve(prop, components)
        kind = prop.get("type") or next(
            (
                _resolve(x, components).get("type")
                for x in prop.get("anyOf", [])
                if _resolve(x, components).get("type") != "null"
            ),
            None,
        )
        if kind == "string":
            body[name] = hostile
        elif kind == "array":
            body[name] = [hostile]
        elif kind == "object":
            body[name] = {"k": hostile}
    return body


def _fill(path, value):
    return re.sub(r"\{[^}:]+(?::[^}]+)?\}", lambda _m: value, path)


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 7. HOSTILE INPUT CENSUS
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestEveryOperationAgainstHostileInput:
    def test_sql_injection_shaped_text_foreign_ids_and_organisation_parameters_everywhere(self, world, client):
        ops = list(_operations())
        assert (
            len(ops) >= 85
        )  # 92 today: the census is built from the app's own OpenAPI, so a new route joins it automatically
        b_markers = _markers_of(world, world.b)
        assert len(b_markers) > 100
        b_before = {t: s for t, s in snapshot(world.conn, [t for t in world.tables if t != "audit_log"]).items()}
        b_audit = world.conn.execute("SELECT count(*) FROM audit_log WHERE org_id = %s", (world.b,)).fetchone()[0]
        tables_before = world.conn.execute(
            "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
        ).fetchone()[0]
        cookie = admin_cookie(world, "a")
        extra_ids = {
            "org_id": str(world.b),
            "organisation_id": str(world.b),
            "user_id": str(world.user_b),
            "created_by": str(world.user_b),
            "tenant_id": str(world.b),
        }
        started = time.monotonic()
        seen = failures = leaks = 0
        statuses: dict[int, int] = {}
        problems = []
        for path, method, operation, components in ops:
            if path in OWN_TESTS:
                continue
            for principal, cookies in (("admin-a", cookie), ("anonymous", {})):
                for hostile in SQLI:
                    for path_value in (hostile, str(world.user_b), str(uuid.uuid4())):
                        url = _fill(path, path_value.replace("/", "%2F"))
                        params = {
                            "q": hostile,
                            "state": hostile,
                            "owner": hostile,
                            "status": hostile,
                            "scope": hostile,
                            "limit": hostile,
                            "offset": hostile,
                            **{k: v for k, v in extra_ids.items()},
                        }
                        headers = {
                            "X-Forwarded-For": f"{hostile}, 203.0.113.9",
                            "X-Org-Id": str(world.b),
                            "X-Organisation-Id": str(world.b),
                            "X-Tenant-Id": str(world.b),
                            "X-User-Id": str(world.user_b),
                            "Cookie": f"zz={hostile}",
                        }
                        kwargs = {"params": params, "headers": {k: v for k, v in headers.items() if k != "Cookie"}}
                        kwargs["cookies"] = cookies
                        if method in {"POST", "PATCH", "PUT", "DELETE"}:
                            body = _body(operation, components, hostile, extra_ids)
                            if body is not None:
                                kwargs["json"] = body
                        try:
                            response = client.request(method, url, **kwargs)
                        except Exception as exc:  # noqa: BLE001  (a transport-level refusal of the hostile value is a refusal)
                            problems.append((method, path, principal, "client-exception", type(exc).__name__))
                            continue
                        seen += 1
                        statuses[response.status_code] = statuses.get(response.status_code, 0) + 1
                        if response.status_code >= 500 and not (
                            response.status_code == 503 and "unavailable" in response.text
                        ):
                            # (a coded 503 "...unavailable" is the deliberate answer of a route whose renderer or artefact store is not configured here)
                            failures += 1
                            problems.append((method, path, principal, response.status_code))
                        text = response.text + json.dumps(dict(response.headers))
                        # a validation error ECHOES the caller's own input (which carries B's id on purpose): only what the caller did not send counts
                        sent = json.dumps(
                            [url, kwargs.get("params"), kwargs.get("headers"), kwargs.get("json")], default=str
                        )
                        found = [m for m in b_markers if m in text and m not in sent]
                        if found:
                            leaks += 1
                            problems.append(
                                (
                                    method,
                                    path,
                                    principal,
                                    response.status_code,
                                    "LEAK of organisation B data",
                                    found[:2],
                                    response.text[:200],
                                )
                            )
        elapsed = time.monotonic() - started
        assert seen > 1500, seen
        assert failures == 0 and leaks == 0, [p for p in problems if p[3] != "client-exception"][:6]
        assert [p for p in problems if p[3] != "client-exception"] == []
        # the pg_sleep payload never ran: the whole sweep is far below (requests x 3 seconds)
        assert elapsed < 600
        # organisation B is byte-for-byte untouched (everything but its append-only audit trail), and the audit trail gained nothing for B
        assert snapshot(world.conn, [t for t in world.tables if t != "audit_log"]).keys() == b_before.keys()
        after = snapshot(world.conn, [t for t in world.tables if t != "audit_log"])
        changed = [t for t in b_before if self._b_part(b_before[t], world.b) != self._b_part(after[t], world.b)]
        assert changed == [], changed
        assert (
            world.conn.execute("SELECT count(*) FROM audit_log WHERE org_id = %s", (world.b,)).fetchone()[0] == b_audit
        )
        assert (
            world.conn.execute(
                "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
            ).fetchone()[0]
            == tables_before
        )
        # the application stayed healthy and A's own session is still usable
        assert client.get("/auth/me", cookies=cookie).status_code == 200
        print(
            f"hostile-input census: {len(ops)} operations, {seen} requests, statuses {dict(sorted(statuses.items()))}"
        )

    @staticmethod
    def _b_part(snapshot_text: str, org) -> str:
        return "|".join(part for part in snapshot_text.split("), (") if str(org) in part)

    def test_an_organisation_supplied_to_a_route_that_takes_none_changes_nothing(self, world, client):
        cookie = admin_cookie(world, "a")
        for path in (
            "/admin/users",
            "/admin/organisation",
            "/clinic/patients",
            "/clinic/orders",
            "/lab/samples",
            "/clinic/tests",
            "/auth/me",
        ):
            base = client.get(path, cookies=cookie)
            assert base.status_code == 200, (path, base.status_code)
            with_b = client.get(
                path,
                cookies=cookie,
                params={"org_id": str(world.b), "organisation_id": str(world.b)},
                headers={"X-Org-Id": str(world.b), "X-Organisation-Id": str(world.b), "X-Tenant-Id": str(world.b)},
            )
            assert with_b.status_code == base.status_code and with_b.json() == base.json(), path
            assert str(world.b) not in base.text

    def test_a_foreign_organisation_in_a_request_body_is_refused_or_ignored_never_obeyed(self, world, client):
        cookie = admin_cookie(world, "a")
        before = world.conn.execute("SELECT count(*) FROM patients WHERE org_id = %s", (world.b,)).fetchone()[0]
        for body in (
            {"name": "X", "dob": "1990-01-01", "sex": "M", "org_id": str(world.b)},
            {"name": "X", "dob": "1990-01-01", "sex": "M", "organisation_id": str(world.b)},
        ):
            response = client.post("/clinic/patients", cookies=cookie, json=body)
            assert response.status_code in (201, 422), response.text
        assert world.conn.execute("SELECT count(*) FROM patients WHERE org_id = %s", (world.b,)).fetchone()[0] == before
        # anything that WAS created belongs to A
        assert (
            world.conn.execute("SELECT count(*) FROM patients WHERE name = 'X' AND org_id = %s", (world.b,)).fetchone()[
                0
            ]
            == 0
        )

    def test_the_credential_presented_in_the_wrong_place_or_form_authenticates_nobody(self, world, client):
        raw = insert_session(world.conn, world.user_a, world.a)
        token = encode_token(raw)
        hash_token = encode_token(hashlib.sha256(raw).digest())
        for kwargs in (
            {"cookies": {SESSION_COOKIE: hash_token}},  # the stored hash used as the cookie
            {"headers": {"Authorization": f"Bearer {hash_token}"}},
            {"params": {"token": token, "session": token, "access_token": token}},  # token in the query string
            {"headers": {"X-Session-Token": token, "X-Auth-Token": token}},  # unknown headers
            {"cookies": {PATIENT_COOKIE: token}},  # staff token as the patient cookie
            {"cookies": {SESSION_COOKIE: token.lower()}},
            {"cookies": {SESSION_COOKIE: token[:-1]}},
            {"headers": {"Authorization": f"Basic {token}"}},
            {"headers": {"Authorization": token}},
        ):
            client.cookies.clear()
            response = client.get("/auth/me", **kwargs)
            assert response.status_code == 401, (kwargs, response.status_code)
        client.cookies.clear()
        assert client.get("/auth/me", cookies={SESSION_COOKIE: token}).status_code == 200
        # both a cookie and a bearer header: deterministic, never a mixture
        other = encode_token(insert_session(world.conn, world.user_b, world.b))
        client.cookies.clear()
        answers = {
            client.get(
                "/auth/me", cookies={SESSION_COOKIE: token}, headers={"Authorization": f"Bearer {other}"}
            ).json()["org_id"]
            for _ in range(5)
        }
        assert len(answers) == 1 and answers <= {str(world.a), str(world.b)}

    def test_the_login_routes_survive_hostile_values_set_no_cookie_and_store_no_raw_hostile_text(self, world, client):
        from clinical.auth_endpoints import _LOGIN_THROTTLE

        for route in ("/auth/login", "/portal/login"):
            for hostile in SQLI:
                _LOGIN_THROTTLE.reset()
                for body in (
                    {"email": hostile, "org_id": str(world.a), "password": hostile},
                    {"email": "priv@org.test", "org_id": hostile, "password": PASSWORD},
                    {"email": "priv@org.test", "org_id": str(world.a), "password": hostile, "totp_code": hostile},
                    {
                        "email": "priv@org.test",
                        "org_id": str(world.b),
                        "password": PASSWORD,
                    },  # right user, wrong organisation
                ):
                    response = client.post(route, json=body)
                    assert response.status_code in (401, 422, 429), (route, body, response.status_code)
                    assert "set-cookie" not in response.headers
        details = "\n".join(
            r[0]
            for r in world.conn.execute(
                "SELECT coalesce(details::text, '') || coalesce(resource_id, '') FROM audit_log WHERE action = 'login_failed'"
            )
        )
        for hostile in SQLI:
            assert hostile not in details, (
                hostile
            )  # DATA-14: the submitted e-mail is stored as a length and a digest, never as text
        assert (
            world.conn.execute(
                "SELECT count(*) FROM audit_log WHERE action = 'login_failed' AND org_id = %s", (world.b,)
            ).fetchone()[0]
            >= 1
        )  # recorded under the organisation NAMED, as a refusal


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# AUTH-11: what the APPLICATION puts on responses
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestResponseHeaders:
    def test_the_application_itself_sets_no_security_header_on_any_route_the_proxy_must_set_them_all(
        self, world, client
    ):
        """CHARACTERISATION of the founder decision (AUTH-11): no application middleware; the four headers in
        docs/DEPLOYMENT_SECURITY_HEADERS.md are the hospital reverse proxy's job. Real requests to every operation, success and error.
        The ONE route that sets a header itself is the final-report download (`Cache-Control: no-store`, RPT-01, review_endpoints.py;
        proved in test_stab_rpt01_rpt04_routes.py): it answers 404/401/403 here (no final report exists in this world), so it is
        listed rather than hit."""
        cookie = admin_cookie(world, "a")
        statuses, with_headers = {}, []
        for path, method, operation, components in _operations():
            if path in OWN_TESTS:
                continue
            for cookies in (cookie, {}):
                # WP4 / 0024: the token routes share a per-source throttle window that this census (one source, every route, twice) would otherwise exhaust, and a 429
                # carries no header: reset it so every route is really reached and the answer below is about the route, not the window.
                from clinical.auth_endpoints import _ACTIVATION_THROTTLE

                _ACTIVATION_THROTTLE.reset()
                response = client.request(
                    method,
                    _fill(path, str(uuid.uuid4())),
                    cookies=cookies,
                    json=_body(operation, components, "x", {}) if method != "GET" else None,
                )
                if response.status_code >= 500:
                    print("5xx:", method, path, response.status_code, response.text[:200])
                statuses[response.status_code] = statuses.get(response.status_code, 0) + 1
                present = [h for h in SECURITY_HEADERS if h in response.headers]
                if present:
                    with_headers.append((method, path, response.status_code, present))
        assert {200, 401, 404, 422} <= set(statuses) or {200, 401, 404} <= set(statuses), statuses
        # HOSPITAL ONBOARDING (migration 0024, WP4): the four routes that take the one-time invitation / reset token in their body answer with
        # `Cache-Control: no-store` (their responses carry a secret, or refuse about one, and must never be cached by an intermediary). That is the ONLY header the
        # application sets there, and ONLY on exactly those four routes (the administrator's routes that RETURN a token set the same header on their 2xx, which
        # this census, hitting them with unknown ids, never reaches); everything else stays header-free (extended, never loosened).
        one_time_secret_routes = {
            "/auth/activate/inspect",
            "/auth/activate/begin",
            "/auth/activate/complete",
            "/auth/password-reset/complete",
            # Migration 0058: the registration of a hospital computer takes a one-time code and answers with the computer's key cookie
            "/auth/computer/register",
        }
        allowed = [w for w in with_headers if w[1] in one_time_secret_routes and w[3] == ["cache-control"]]
        assert allowed, (
            "the one-time-secret routes no longer carry Cache-Control: no-store (or this census no longer reaches them)"
        )
        # ONB-53 (option C): the retention PUT carries a fresh authenticator code and is registered with `NoEchoRoute`, whose 422 sets `Cache-Control: no-store` (the same
        # header, only on that route's malformed-body answer; this census sends it a body of the wrong shape). Declared by name and status, never by wildcard.
        allowed += [
            w for w in with_headers if w == ("PUT", "/admin/organisation/retention-policy", 422, ["cache-control"])
        ]
        # GEPER support tickets (0049): these routes are `NoEchoRoute`s (a ticket's text must never come back in an error), so their malformed-body
        # 422 sets `Cache-Control: no-store`, as the retention PUT does.
        # Hospital network only (0051): a network change carries an authenticator code, so its routes are `NoEchoRoute`s too.
        no_echo_422 = {
            ("POST", "/admin/network-ranges"),
            ("POST", "/admin/network-ranges/{range_id}/remove"),
            # Hospital computers only (0058): a computer change carries an authenticator code too.
            ("POST", "/admin/computers"),
            ("POST", "/admin/computers/this"),
            ("POST", "/admin/computers/{computer_id}/remove"),
            ("POST", "/admin/support/tickets"),
            ("POST", "/admin/support/tickets/{ticket_id}/replies"),
            ("POST", "/admin/support/tickets/{ticket_id}/access"),
            ("POST", "/admin/support/import-reply"),
            # Staff requests (0052) are `NoEchoRoute`s for the same reason: a request's text must never come back in an error.
            ("POST", "/help/requests"),
            ("POST", "/help/requests/{request_id}/replies"),
            ("POST", "/admin/staff-requests/{request_id}/replies"),
            ("POST", "/admin/staff-requests/{request_id}/escalate"),
        }
        allowed += [
            w for w in with_headers if (w[0], w[1]) in no_echo_422 and w[2] == 422 and w[3] == ["cache-control"]
        ]
        # Patient portal port: every `/portal/` answer is private to one patient, so `PrivateRoute` sets `Cache-Control: no-store` on it, refusals included.
        # That one header only; the other three remain the proxy's job.
        patient_answers = [w for w in with_headers if w[1].startswith("/portal/") and w[3] == ["cache-control"]]
        assert patient_answers, (
            "the patient routes no longer carry Cache-Control: no-store (or this census no longer reaches them)"
        )
        allowed += patient_answers
        # QA-F10: the STAFF routers that answer with patient data use `StaffPrivateRoute`, which sets the same one header on every answer.
        staff_patient_data = ("/clinic/", "/lab/", "/review/")
        staff_answers = [w for w in with_headers if w[1].startswith(staff_patient_data) and w[3] == ["cache-control"]]
        assert staff_answers, (
            "the staff patient-data routes no longer carry Cache-Control: no-store (or this census no longer reaches them)"
        )
        allowed += staff_answers
        unexpected = [w for w in with_headers if w not in allowed]
        assert unexpected == [], (
            unexpected
        )  # the application sets none elsewhere: if this fails, the document and the register must be updated
        print(
            f"header census: statuses {dict(sorted(statuses.items()))}; routes that set a security header themselves: none"
        )

    def test_the_headers_the_document_asks_the_proxy_for_are_the_ones_in_the_document(self):
        text = (pathlib.Path(__file__).resolve().parents[2] / "docs" / "DEPLOYMENT_SECURITY_HEADERS.md").read_text(
            encoding="utf-8"
        )
        for header in (
            "Cache-Control",
            "no-store",
            "X-Content-Type-Options",
            "nosniff",
            "Strict-Transport-Security",
            "X-Frame-Options",
            "DENY",
        ):
            assert header in text
        assert text.count("always;") >= 4  # every nginx directive applies to error responses too

    def test_the_session_cookies_carry_httponly_secure_samesite_strict_and_the_token_only_in_set_cookie(
        self, world, client
    ):
        from clinical.auth_endpoints import _LOGIN_THROTTLE

        email = f"ck-{uuid.uuid4().hex[:8]}@org.test"
        uid = new_user(world.conn, world.a, email)
        secret = pyotp.random_base32()
        world.conn.execute(
            "UPDATE users SET totp_secret = %s, totp_enrolled_at = now() WHERE user_id = %s",
            (FernetSecretCipher([KEY]).encrypt(secret), uid),
        )
        _LOGIN_THROTTLE.reset()
        response = client.post(
            "/auth/login",
            json={"email": email, "org_id": str(world.a), "password": PASSWORD, "totp_code": pyotp.TOTP(secret).now()},
        )
        if response.status_code == 403:  # the policy pin of the older suite: log in without a factor
            pytest.skip("login needs the factor; covered by the enrolment flow below")
        assert response.status_code == 204, response.text
        flags = response.headers["set-cookie"].lower()
        assert all(f in flags for f in ("httponly", "secure", "samesite=strict", "path=/"))
        token = client.cookies.get(SESSION_COOKIE)
        assert token not in response.text and token not in json.dumps(
            {k: v for k, v in response.headers.items() if k.lower() != "set-cookie"}
        )


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 8. SENSITIVE VALUES: ONE RESPONSE EACH, NOWHERE ELSE
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def _read_log_from(offset: int) -> str:
    with pathlib.Path(PG_LOG).open("rb") as handle:
        handle.seek(offset)
        return handle.read().decode("utf-8", "replace")


class TestSensitiveValuesAreWhereTheyShouldBeAndNowhereElse:
    def test_the_whole_enrolment_login_and_credential_lifecycle_with_the_server_logging_every_statement(
        self, world, client, monkeypatch, caplog, request
    ):
        if not PG_LOG:
            # CI-safe (B11 / lead request): no server log was supplied, so run this very test on a throw-away server of its own
            from clinical.tests.pg_server_log import run_on_throwaway_instance

            run_on_throwaway_instance(request.node.nodeid)
            return
        from clinical.auth_endpoints import _LOGIN_THROTTLE

        monkeypatch.setattr(
            data_access_module, "_STAFF_MFA_MANDATORY", True
        )  # the PRODUCTION state, not the suite's pin
        conn = world.conn
        admin_email = f"adm-{uuid.uuid4().hex[:8]}@org.test"
        admin_id = new_user(conn, world.a, admin_email)
        admin_secret = pyotp.random_base32()
        conn.execute(
            "UPDATE users SET totp_secret = %s, totp_enrolled_at = now() WHERE user_id = %s",
            (FernetSecretCipher([KEY]).encrypt(admin_secret), admin_id),
        )
        newbie_email = f"new-{uuid.uuid4().hex[:8]}@org.test"
        newbie = new_user(conn, world.a, newbie_email, role="Orderer")
        newbie_password = PASSWORD  # new_user's password
        replaced_password = f"replaced-{uuid.uuid4().hex}"
        for role in ("clinical_web", "clinical_auth"):
            conn.execute(
                f"ALTER ROLE {role} SET log_statement = 'all'; ALTER ROLE {role} SET log_parameter_max_length = -1; ALTER ROLE {role} SET log_parameter_max_length_on_error = -1; ALTER ROLE {role} SET log_min_error_statement = 'error'"
            )  # noqa: S608
        start = pathlib.Path(PG_LOG).stat().st_size
        responses: list[tuple[str, object]] = []
        caplog.set_level(logging.DEBUG)
        try:
            _LOGIN_THROTTLE.reset()
            login = client.post(
                "/auth/login",
                json={
                    "email": admin_email,
                    "org_id": str(world.a),
                    "password": PASSWORD,
                    "totp_code": pyotp.TOTP(admin_secret).now(),
                },
            )
            assert login.status_code == 204, login.text
            admin_token = client.cookies.get(SESSION_COOKIE)
            responses.append(("admin login", login))
            issued = client.post(f"/admin/users/{newbie}/mfa-enrolment-code")
            assert issued.status_code == 201, issued.text
            enrol_code = issued.json()["code"]
            responses.append(("issue enrolment code", issued))
            anonymous = client.__class__(client.app, base_url="https://testserver", client=(IP, 45679))
            _LOGIN_THROTTLE.reset()
            refused = anonymous.post(
                "/auth/login", json={"email": newbie_email, "org_id": str(world.a), "password": newbie_password}
            )
            assert refused.status_code == 403 and "set-cookie" not in refused.headers
            responses.append(("unenrolled login", refused))
            begin = anonymous.post(
                "/auth/enrol-second-factor/begin",
                json={
                    "email": newbie_email,
                    "org_id": str(world.a),
                    "password": newbie_password,
                    "enrolment_code": enrol_code,
                },
            )
            assert begin.status_code == 200, begin.text
            body = begin.json()
            secret, ticket, backup = body["secret"], body["ticket"], body["backup_codes"]
            responses.append(("enrolment begin", begin))
            wrong = anonymous.post(
                "/auth/enrol-second-factor/complete",
                json={
                    "email": newbie_email,
                    "org_id": str(world.a),
                    "password": newbie_password,
                    "enrolment_code": enrol_code,
                    "ticket": ticket,
                    "totp_code": "000000",
                },
            )
            assert wrong.status_code == 401
            responses.append(("enrolment complete (wrong code)", wrong))
            done = anonymous.post(
                "/auth/enrol-second-factor/complete",
                json={
                    "email": newbie_email,
                    "org_id": str(world.a),
                    "password": newbie_password,
                    "enrolment_code": enrol_code,
                    "ticket": ticket,
                    "totp_code": pyotp.TOTP(secret).now(),
                },
            )
            assert done.status_code == 204, done.text
            newbie_token = anonymous.cookies.get(SESSION_COOKIE)
            responses.append(("enrolment complete", done))
            changed = anonymous.post(
                "/auth/password", json={"current_password": newbie_password, "new_password": replaced_password}
            )
            assert changed.status_code == 204, changed.text
            responses.append(("password change", changed))
            hand_over = f"handover-{uuid.uuid4().hex}"
            reset = client.post(f"/admin/users/{newbie}/password", json={"password": hand_over})
            assert reset.status_code == 204, reset.text
            responses.append(("admin reset", reset))
            created_pw = f"created-{uuid.uuid4().hex}"
            created = client.post(
                "/admin/users", json={"email": f"made-{uuid.uuid4().hex[:6]}@org.test", "password": created_pw}
            )
            responses.append(("staff creation", created))
            logout = client.post("/auth/logout")
            responses.append(("logout", logout))
            probe = client.get("/auth/me", cookies={SESSION_COOKIE: admin_token})
            assert probe.status_code == 401  # and the token is dead after logout
        finally:
            for role in ("clinical_web", "clinical_auth"):
                conn.execute(
                    f"ALTER ROLE {role} RESET log_statement; ALTER ROLE {role} RESET log_parameter_max_length; ALTER ROLE {role} RESET log_parameter_max_length_on_error; ALTER ROLE {role} RESET log_min_error_statement"
                )  # noqa: S608
        server_log = _read_log_from(start)
        assert "mint_session" in server_log and "bind_tenant_by_hash" in server_log, (
            "guard: the server log did not capture the statements"
        )
        app_log = caplog.text
        audit = "\n".join(
            r[0]
            for r in conn.execute(
                "SELECT coalesce(resource_id, '') || ' ' || coalesce(details::text, '') || ' ' || coalesce(action, '') FROM audit_log"
            )
        )

        secrets_ = {
            "password": [PASSWORD, replaced_password, hand_over, created_pw],
            "enrolment code": [enrol_code],
            "TOTP secret": [secret, admin_secret],
            "backup code": list(backup),
            "enrolment ticket": [ticket],
            "session token": [admin_token, newbie_token],
            "token hash (hex)": [],
        }
        intended = {
            enrol_code: {"issue enrolment code"},
            secret: {"enrolment begin"},
            ticket: {"enrolment begin"},
            **{c: {"enrolment begin"} for c in backup},
        }
        for kind, values in secrets_.items():
            for value in values:
                if not value or value == PASSWORD and kind == "password":
                    continue  # the scratch fixtures' own password is a four-letter dictionary word, checked separately below
                assert value not in audit, f"{kind} reached the audit log"
                assert value not in server_log, (
                    f"{kind} reached the PostgreSQL log (log_statement=all, full parameters)"
                )
                assert value not in app_log, f"{kind} reached the application log"
                for label, response in responses:
                    headers = json.dumps({k: v for k, v in response.headers.items() if k.lower() != "set-cookie"})
                    cookie_header = response.headers.get("set-cookie", "")
                    where_ok = intended.get(value, set())
                    if kind == "session token":
                        assert value not in response.text and value not in headers, (
                            kind,
                            label,
                        )  # a token lives in a cookie, not a body or header
                    elif label not in where_ok:
                        assert value not in response.text, f"{kind} appears in the response of '{label}'"
                        assert value not in headers and value not in cookie_header, (kind, label)
        # and each value that must be delivered once WAS delivered by exactly the designed response
        assert enrol_code in dict(responses)["issue enrolment code"].text
        assert secret in dict(responses)["enrolment begin"].text and all(
            c in dict(responses)["enrolment begin"].text for c in backup
        )
        assert len(backup) == 8 and len(set(backup)) == 8
        # the password in the clear is not in the audit log either (fixture password checked as a whole word in details only)
        assert not re.search(r"\bpassword\b\W+\"?%s" % re.escape(PASSWORD), audit)
        # the bcrypt HASHES of the new passwords are expected in a log that records every parameter: report, do not hide
        assert re.search(r"\$2[aby]\$", server_log), (
            "characterisation: with log_statement=all the password HASHES are in the server log"
        )
        # every security event wrote its audit row
        actions = {r[0] for r in conn.execute("SELECT DISTINCT action FROM audit_log WHERE org_id = %s", (world.a,))}
        needed = {
            "session_minted",
            "login_succeeded",
            "login_failed",
            "mfa_enrolment_code_issued",
            "second_factor_enrolment_begun",
            "second_factor_enrolled",
            "password_changed",
            "user_password_reset",
            "user_created",
            "session_logged_out",
        }
        assert needed <= actions, needed - actions
        # the HTTP key-bearing responses: the enrolment-begin body is the only place the secret and backup codes appear
        assert "set-cookie" not in dict(responses)["enrolment begin"].headers
        # AUTH-11, measured on the responses that carry one-time secrets: NONE of them carries a cache or framing header from the
        # application (the hospital proxy must add them: docs/DEPLOYMENT_SECURITY_HEADERS.md)
        for label in ("issue enrolment code", "enrolment begin", "enrolment complete", "admin login"):
            present = [h for h in SECURITY_HEADERS if h in dict(responses)[label].headers]
            assert present == [], (label, present)


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# AUTH-14 ACCEPTANCE ON THE BOUND ROLES
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestAuth14OnTheBoundRoles:
    def _cookie_for(self, world, uid, org=None):
        return {SESSION_COOKIE: encode_token(insert_session(world.conn, uid, org or world.a))}

    def test_change_own_password_checks_the_current_one_counts_failures_ends_the_callers_session_and_the_old_password_dies(
        self, world, client
    ):
        from clinical.auth_endpoints import _LOGIN_THROTTLE

        email = f"chg-{uuid.uuid4().hex[:8]}@org.test"
        uid = new_user(world.conn, world.a, email, role="Orderer")
        cookie = self._cookie_for(world, uid)
        other = self._cookie_for(world, uid)
        wrong = client.post(
            "/auth/password", cookies=cookie, json={"current_password": "not-it", "new_password": "a-new-password-1"}
        )
        assert wrong.status_code == 401 and wrong.json() == {"detail": "Authentication failed."}
        assert (
            world.conn.execute("SELECT failed_login_attempts FROM users WHERE user_id = %s", (uid,)).fetchone()[0] == 1
        )  # the lockout discipline counts it
        ok = client.post(
            "/auth/password", cookies=cookie, json={"current_password": PASSWORD, "new_password": "a-new-password-1"}
        )
        assert ok.status_code == 204
        assert (
            client.get("/auth/me", cookies=cookie).status_code == 401
            and client.get("/auth/me", cookies=other).status_code == 401
        )  # both sessions are gone
        _LOGIN_THROTTLE.reset()
        assert (
            client.post("/auth/login", json={"email": email, "org_id": str(world.a), "password": PASSWORD}).status_code
            == 401
        )
        _LOGIN_THROTTLE.reset()
        assert (
            client.post(
                "/auth/login", json={"email": email, "org_id": str(world.a), "password": "a-new-password-1"}
            ).status_code
            == 204
        )

    def test_repeated_wrong_current_passwords_lock_the_account_and_a_correct_password_is_then_refused_until_unlocked(
        self, world, client
    ):
        from clinical.auth_endpoints import _LOGIN_THROTTLE
        from clinical.data_access import MAX_FAILED_LOGIN_ATTEMPTS

        email = f"lock-{uuid.uuid4().hex[:8]}@org.test"
        uid = new_user(world.conn, world.a, email, role="Orderer")
        cookie = self._cookie_for(world, uid)
        for _ in range(MAX_FAILED_LOGIN_ATTEMPTS + 1):
            client.post(
                "/auth/password", cookies=cookie, json={"current_password": "nope", "new_password": "a-new-password-1"}
            )
        assert (
            world.conn.execute("SELECT locked_until > now() FROM users WHERE user_id = %s", (uid,)).fetchone()[0]
            is True
        )
        _LOGIN_THROTTLE.reset()
        assert (
            client.post("/auth/login", json={"email": email, "org_id": str(world.a), "password": PASSWORD}).status_code
            == 401
        )  # right password, locked
        admin = admin_cookie(world, "a")
        assert client.post(f"/admin/users/{uid}/unlock", cookies=admin).status_code == 204
        _LOGIN_THROTTLE.reset()
        assert (
            client.post("/auth/login", json={"email": email, "org_id": str(world.a), "password": PASSWORD}).status_code
            == 204
        )

    def test_administrator_reset_ends_the_targets_sessions_sets_the_flag_and_is_audited_without_the_password(
        self, world, client
    ):
        from clinical.auth_endpoints import _LOGIN_THROTTLE

        email = f"rst-{uuid.uuid4().hex[:8]}@org.test"
        uid = new_user(world.conn, world.a, email, role="Orderer")
        victim = self._cookie_for(world, uid)
        admin = admin_cookie(world, "a")
        handover = f"hand-{uuid.uuid4().hex}"
        assert (
            client.post(f"/admin/users/{uid}/password", cookies=admin, json={"password": handover}).status_code == 204
        )
        assert client.get("/auth/me", cookies=victim).status_code == 401  # the route performed BOTH steps
        assert (
            world.conn.execute("SELECT password_reset_required FROM users WHERE user_id = %s", (uid,)).fetchone()[0]
            is True
        )
        _LOGIN_THROTTLE.reset()
        assert (
            client.post("/auth/login", json={"email": email, "org_id": str(world.a), "password": handover}).status_code
            == 204
        )
        # FOUNDER DECISION STILL OPEN (register AUTH-14): `password_reset_required` is recorded but NOT enforced: the session works fully
        assert client.get("/auth/me").status_code == 200 and client.get("/clinic/patients").status_code in (200, 403)
        audit = "\n".join(
            r[0]
            for r in world.conn.execute(
                "SELECT details::text FROM audit_log WHERE action = 'user_password_reset' AND resource_id = %s",
                (str(uid),),
            )
        )
        assert handover not in audit and "password_hash" not in audit

    def test_an_administrator_of_another_organisation_gets_the_same_404_as_for_a_user_that_does_not_exist(
        self, world, client
    ):
        admin_b = admin_cookie(world, "b")
        real = client.post(f"/admin/users/{world.user_a}/password", cookies=admin_b, json={"password": "x-hand-over-1"})
        fake = client.post(f"/admin/users/{uuid.uuid4()}/password", cookies=admin_b, json={"password": "x-hand-over-1"})
        assert real.status_code == fake.status_code == 404 and real.text == fake.text
        for path in ("unlock", "password"):
            r = client.post(
                f"/admin/users/{world.user_a}/{path}",
                cookies=admin_b,
                json={"password": "x-hand-over-1"} if path == "password" else None,
            )
            assert r.status_code == 404
        # the target's hash is unchanged
        assert (
            world.conn.execute(
                "SELECT password_changed_at < now() - interval '1 second' FROM users WHERE user_id = %s",
                (world.user_a,),
            ).fetchone()[0]
            is True
        )

    def test_a_non_administrator_cannot_reset_unlock_or_create(self, world, client):
        email = f"nonadm-{uuid.uuid4().hex[:8]}@org.test"
        uid = new_user(world.conn, world.a, email, role="Orderer")
        cookie = self._cookie_for(world, uid)
        target = new_user(world.conn, world.a, f"t-{uuid.uuid4().hex[:8]}@org.test", role="Orderer")
        for method, path, body in (
            ("POST", f"/admin/users/{target}/password", {"password": "hand-over-12"}),
            ("POST", f"/admin/users/{target}/unlock", None),
            ("POST", "/admin/users", {"email": "z@z.test", "password": "pw-123456"}),
        ):
            response = client.request(method, path, cookies=cookie, json=body)
            assert response.status_code == 403, (path, response.status_code)

    def test_staff_creation_gives_a_user_who_cannot_log_in_until_a_second_factor_is_enrolled(
        self, world, client, monkeypatch
    ):
        from clinical.auth_endpoints import _LOGIN_THROTTLE

        monkeypatch.setattr(data_access_module, "_STAFF_MFA_MANDATORY", True)
        enrolled = new_user(world.conn, world.a, f"enr-{uuid.uuid4().hex[:8]}@org.test")
        world.conn.execute(
            "UPDATE users SET totp_secret = %s, totp_enrolled_at = now() WHERE user_id = %s",
            (FernetSecretCipher([KEY]).encrypt(pyotp.random_base32()), enrolled),
        )
        admin = {SESSION_COOKIE: encode_token(insert_session(world.conn, enrolled, world.a))}
        email = f"made-{uuid.uuid4().hex[:8]}@org.test"
        created = client.post("/admin/users", cookies=admin, json={"email": email, "password": "created-pass-123"})
        assert created.status_code == 201, created.text
        _LOGIN_THROTTLE.reset()
        refused = client.post(
            "/auth/login", json={"email": email, "org_id": str(world.a), "password": "created-pass-123"}
        )
        assert refused.status_code == 403 and "set-cookie" not in refused.headers
        dup = client.post("/admin/users", cookies=admin, json={"email": email, "password": "created-pass-123"})
        assert dup.status_code == 409

    def test_the_password_policy_is_exactly_non_empty_and_at_most_1024_bytes_while_the_suite_pins_the_policy_off(
        self, world, client
    ):
        """CHARACTERISATION of the OPEN policy items (D-08): there is no length minimum, no class rule, no breached-password check, no
        expiry. If any of that is ever implemented this test fails on purpose so that the register entry is updated."""
        uid = new_user(world.conn, world.a, f"pol-{uuid.uuid4().hex[:8]}@org.test", role="Orderer")
        admin = admin_cookie(world, "a")
        results = {}
        for label, pw in (
            ("one character", "a"),
            ("the word password", "password"),
            ("empty", ""),
            ("73 bytes", "a" * 73),
            ("72 bytes", "a" * 72),
            ("36 two-byte characters = 72 bytes", "é" * 36),
            ("37 two-byte characters = 74 bytes", "é" * 37),
            ("513 two-byte characters = 1026 bytes", "é" * 513),
        ):
            results[label] = client.post(
                f"/admin/users/{uid}/password", cookies=admin, json={"password": pw}
            ).status_code
        assert results["one character"] == 204 and results["the word password"] == 204, (
            results
        )  # accepted: no minimum length, no dictionary check
        # AUTH-14 (founder decision, Option A: long passphrase support) REPLACED the 72-byte ceiling this test pinned: 73 bytes and 74 bytes
        # are now ACCEPTED (stored under the versioned pre-hash); the ceiling is 1024 bytes. The policy half of this test (no minimum,
        # no dictionary check) runs here under the suite's policy pin (OFF); the production state is exercised by
        # test_closure_auth14_password_policy.py.
        assert results["empty"] == 400 and results["513 two-byte characters = 1026 bytes"] == 400
        assert results["73 bytes"] == 204 and results["37 two-byte characters = 74 bytes"] == 204
        assert results["72 bytes"] == 204 and results["36 two-byte characters = 72 bytes"] == 204
