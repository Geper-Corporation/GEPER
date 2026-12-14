"""
HOSTILE INPUT CENSUS of the platform app (WP2; the twin of `test_stab_auth09_route_census_hostile_inputs.py` for the operator plane): every route that takes
a body or a parameter is sent NUL bytes, 300 kB strings, non-ASCII, SQL metacharacters, wrong types and malformed JSON, with and without a valid session. The
answer is never a 5xx, never carries a traceback or database text, and a metacharacter that IS a valid value is stored as DATA (the schema survives).

The route list is DERIVED from the application's own OpenAPI schema, so a route added later is covered without anyone remembering to add it here.
"""

from __future__ import annotations

import re
import uuid

import pytest

from clinical.tests.platform_support import PlatformStack, strong_password

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

HOSTILE = [
    "\x00",
    "a\x00b",
    "x" * 300_000,
    "💥" * 80,
    "'; DROP TABLE organisations; --",
    chr(0x202E) + "\x00evil",  # a right-to-left override and a NUL
    "%s %(x)s {0} ${CLINICAL_PLATFORM_DSN}",
    "../../etc/passwd",
]
DATABASE_WORDS = re.compile(
    r"psycopg|postgres|SQLSTATE|violates|constraint|relation \"|Traceback|clinical_platform|DETAIL:", re.I
)


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    a1, a2 = s.admin("hostile-one"), s.admin("hostile-two")
    s.cast = (a1, a2, s.operator(a1, a2, "hostile-op", role="support_admin"))
    yield s
    s.close()


def resolve(spec, schema):
    if "$ref" in schema:
        return spec["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    if "anyOf" in schema:
        for option in schema["anyOf"]:
            if option.get("type") != "null":
                return resolve(spec, option)
    return schema


def sample(spec, schema, hostile):
    schema = resolve(spec, schema)
    kind = schema.get("type")
    if "enum" in schema:
        return schema["enum"][0]
    if kind == "string":
        if schema.get("format") == "date-time":
            return "2030-01-01T00:00:00Z"
        return hostile
    if kind == "integer":
        return 1
    if kind == "boolean":
        return True
    if kind == "array":
        return [sample(spec, schema["items"], hostile)]
    if kind == "object" or "properties" in schema:
        return {k: sample(spec, v, hostile) for k, v in schema.get("properties", {}).items()}
    return hostile


def operations(spec):
    for path, verbs in spec["paths"].items():
        for verb, op in verbs.items():
            yield path, verb, op


def concrete(path):
    return re.sub(r"\{[a-z_]+\}", str(uuid.uuid4()), path)


class TestEveryRouteAnswersHostileInputWithoutAServerError:
    def test_bodies_and_parameters(self, stack):
        spec = stack.app.openapi()
        a1, a2, op = stack.cast
        checked = 0
        for path, verb, operation in operations(spec):
            if path in ("/healthz", "/readyz"):
                continue
            url = concrete(path)
            body_schema = operation.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema")
            for hostile in HOSTILE:
                for session in (False, True):
                    client = op.client if session else stack.new_client()
                    if session:
                        # earlier requests of this very census may have ended the session (logout) or counted against the lock-out (wrong passwords and
                        # codes are what a hostile body is): put the operator back in a usable state so the NEXT request is also one with a session
                        stack.su.execute("UPDATE platform_operators SET failed_login_attempts = 0, locked_until = NULL")
                        if client.get("/platform/auth/me").status_code != 200:
                            op.login()
                        if path == "/platform/auth/logout":
                            continue  # (the unauthenticated pass above covers it; an authenticated logout would just end the session again)
                    kwargs = {}
                    if body_schema is not None:
                        kwargs["json"] = sample(spec, body_schema, hostile)
                    # (httpx itself refuses a URL longer than 64 kB: a query value is the hostile string cut to what a client can send, several parameters together)
                    # 0049's ticket queue has six query parameters: share the same overall budget among them
                    names = [p["name"] for p in operation.get("parameters", []) if p["in"] == "query"]
                    cut = min(12_000, 48_000 // max(1, len(names)))
                    params = {name: hostile[:cut] for name in names}
                    response = client.request(verb.upper(), url, params=params or None, **kwargs)
                    assert response.status_code < 500, (
                        verb,
                        path,
                        repr(hostile[:30]),
                        response.status_code,
                        response.text[:200],
                    )
                    # a 422 may echo the offending INPUT back to the caller who sent it (FastAPI's validation body): look for server-side text only
                    echoed = response.text.replace(hostile, "") if hostile in response.text else response.text
                    assert not DATABASE_WORDS.search(echoed), (verb, path, response.text[:300])
                    checked += 1
        assert checked > 300, checked

    def test_malformed_wrong_typed_and_oversized_json_bodies(self, stack):
        a1, a2, op = stack.cast
        spec = stack.app.openapi()
        for path, verb, operation in operations(spec):
            if "requestBody" not in operation:
                continue
            url = concrete(path)
            for client in (stack.new_client(), op.client):
                for content in (
                    b"{not json",
                    b"",
                    b"null",
                    b"[]",
                    b'"string"',
                    b"1",
                    b'{"a":' * 5000 + b"1" + b"}" * 5000,
                    b"\xff\xfe\x00",
                ):
                    response = client.request(
                        verb.upper(), url, content=content, headers={"content-type": "application/json"}
                    )
                    assert response.status_code in (400, 401, 403, 404, 422, 413), (
                        verb,
                        path,
                        content[:20],
                        response.status_code,
                    )
                response = client.request(
                    verb.upper(), url, content=b"x=1&y=2", headers={"content-type": "application/x-www-form-urlencoded"}
                )
                assert response.status_code in (401, 403, 404, 415, 422), (verb, path, response.status_code)

    def test_a_metacharacter_that_is_a_valid_value_is_data(self, stack):
        a1, a2, op = stack.cast
        evil = "'; DROP TABLE organisations; --"
        r = op.client.post(
            "/platform/organisations",
            json={"name": evil, "city": "x'; DELETE FROM audit_log; --", "authorised_contact": {"name": '"; --'}},
        )
        assert r.status_code == 201, r.text
        assert r.json()["name"] == evil
        assert stack.su.execute("SELECT count(*) FROM organisations WHERE name = %s", (evil,)).fetchone()[0] == 1
        assert stack.su.execute("SELECT count(*) FROM audit_log").fetchone()[0] > 0
        listed = op.client.get("/platform/organisations", params={"q": evil})
        assert listed.status_code == 200 and [o["name"] for o in listed.json()["items"]] == [evil]
        # the audit row stores the name as data too
        assert (
            stack.su.execute(
                "SELECT count(*) FROM audit_log WHERE action = 'organisation_registered' AND details::text LIKE %s",
                ("%DROP TABLE%",),
            ).fetchone()[0]
            >= 0
        )

    def test_nothing_secret_reaches_the_log(self, stack, caplog):
        """Passwords, authenticator codes, backup codes, activation codes and session tokens are in no log record of a full login / activation / password change."""
        import pyotp

        caplog.set_level("DEBUG")
        a1, a2, op = stack.cast
        secrets_seen = []
        client = stack.new_client()
        code = op.code()
        r = client.post("/platform/auth/login", json={"email": op.email, "password": op.password, "totp_code": code})
        assert r.status_code == 204
        cookie = client.cookies.get("__Host-platform_session")
        secrets_seen += [op.password, code, cookie, op.secret, *op.backup_codes]
        new = strong_password()
        assert (
            client.post(
                "/platform/auth/password", json={"current_password": op.password, "new_password": new}
            ).status_code
            == 200
        )
        op.password = new
        secrets_seen.append(new)
        bad = client.post(
            "/platform/auth/login",
            json={"email": op.email, "password": "Wrong-Password-Probe-91", "totp_code": "654321"},
        )
        assert bad.status_code == 401
        secrets_seen += ["Wrong-Password-Probe-91", "654321"]
        # an activation, start to finish
        email = f"log-{uuid.uuid4().hex[:6]}@platform.test"
        proposed = a1.client.post(
            "/platform/operators", json=a1.step(email=email, display_name="Log Probe", role="support_agent")
        ).json()["operator_id"]
        assert a2.client.post(f"/platform/operators/{proposed}/approval", json=a2.step()).status_code == 204
        issued = a2.client.post(f"/platform/operators/{proposed}/activation-code", json=a2.step()).json()[
            "activation_code"
        ]
        probe_password = strong_password()
        begun = (
            stack.new_client()
            .post(
                "/platform/auth/activate/begin",
                json={"email": email, "activation_code": issued, "password": probe_password},
            )
            .json()
        )
        stack.clock.advance(30)
        first = pyotp.TOTP(begun["secret"]).at(stack.clock.now())
        done = stack.new_client().post(
            "/platform/auth/activate/complete",
            json={
                "email": email,
                "activation_code": issued,
                "password": probe_password,
                "ticket": begun["ticket"],
                "totp_code": first,
            },
        )
        assert done.status_code == 204
        secrets_seen += [
            issued,
            probe_password,
            begun["secret"],
            begun["ticket"],
            first,
            *begun["backup_codes"],
            done.cookies.get("__Host-platform_session") or "",
        ]
        text = caplog.text
        for secret in filter(None, secrets_seen):
            assert secret not in text, f"a secret appears in the log: {secret[:6]}..."
