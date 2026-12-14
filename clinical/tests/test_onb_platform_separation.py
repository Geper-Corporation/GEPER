"""
THE TWO PLANES DO NOT MIX (WP2; design 2a "Session kind", "Deployment", 2g): a tenant session is refused by the platform app, an operator session is
refused by the tenant app, the platform app serves no tenant route and the tenant app serves no platform or operator route, neither process imports the
other's application, and the tenant process never reads the platform credential.

The tenant app is exercised in its PRODUCTION mode (bound tenancy: `clinical_web` / `clinical_auth` DSNs, a 256-bit token validated by the database),
not the legacy test mode, because a refusal in a mode that cannot accept tokens at all would prove nothing: the positive control (a real tenant token IS
accepted by the tenant app) comes first.
"""

from __future__ import annotations

import ast
import pathlib
import re
import subprocess
import sys
import uuid

import pytest
from psycopg.conninfo import make_conninfo

from clinical.session_tokens import encode_token
from clinical.tests.onb_db_support import fresh_org
from clinical.tests.platform_support import COOKIE, PlatformStack
from clinical.tests.test_privilege_boundary import _LOCAL_TEST_PASSWORD
from clinical.tests.test_w132_structural_guards import served_routes
from clinical.tests.verify_data11_support import AUTH, DSN, WEB

pytestmark = [pytest.mark.filterwarnings("ignore::DeprecationWarning"), pytest.mark.bound_tenancy]
ROOT = pathlib.Path(__file__).resolve().parents[2]
TENANT_COOKIE = "clinical_session"


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    a1, a2 = s.admin("sep-one"), s.admin("sep-two")
    s.cast = (a1, a2, s.operator(a1, a2, "sep-op"))
    s.org, s.user, s.raw = fresh_org(s.su, f"Separation Hospital {uuid.uuid4().hex[:6]}")
    yield s
    s.close()


@pytest.fixture()
def tenant(stack, monkeypatch):
    """The REAL tenant app in its production mode against the same scratch database, as the real request / authenticator roles."""
    from fastapi.testclient import TestClient

    # WPfix (hospital onboarding test-infrastructure pass): the tenant user is built by the MODULE-scoped `stack` fixture, before the per-test bound-roles
    # harness is switched on, so under CLINICAL_TEST_BOUND_ROLES_MFA=1 nothing enrolled that account and the tenant app (AUTH-15, mandatory second factor)
    # correctly refused its live token, making the positive control 401. This file is about the separation of the two planes, not the factor: enrol the
    # tenant user here, per test, through the harness's own enrolment (a no-op in every run without that option).
    from clinical.tests import bound_roles

    bound_roles.enrol_accounts_when_mfa_is_on(stack.su, stack.user)
    monkeypatch.setenv("CLINICAL_WEB_DSN", make_conninfo(DSN, user=WEB, password=_LOCAL_TEST_PASSWORD))
    monkeypatch.setenv("CLINICAL_AUTH_DSN", make_conninfo(DSN, user=AUTH, password=_LOCAL_TEST_PASSWORD))
    monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
    from clinical.app import app

    return TestClient(app, base_url="https://testserver", raise_server_exceptions=False)


def tenant_token(stack) -> str:
    return encode_token(stack.raw)


def operator_token(stack, which=2) -> str:
    client = stack.new_client()
    stack.cast[which].login(client)
    return client.cookies.get(COOKIE)


GENERIC = {"detail": "Authentication failed."}


class TestATenantSessionIsNotAnOperatorSession:
    def test_the_positive_control_the_tenant_app_accepts_its_own_token_and_the_platform_app_does_not(
        self, stack, tenant
    ):
        token = tenant_token(stack)
        ok = tenant.get("/auth/me", cookies={TENANT_COOKIE: token})
        assert ok.status_code == 200 and ok.json()["user_id"] == str(stack.user), (
            ok.text
        )  # the control: this token is REAL and live
        ok_bearer = tenant.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert ok_bearer.status_code == 200
        platform = stack.new_client()
        for cookies, headers in (
            ({COOKIE: token}, {}),  # a tenant token in the operator cookie
            ({TENANT_COOKIE: token}, {}),  # the tenant cookie under its own name
            ({}, {"Authorization": f"Bearer {token}"}),
            ({COOKIE: token, TENANT_COOKIE: token}, {"Authorization": f"Bearer {token}"}),
        ):
            platform.cookies.clear()
            r = platform.get("/platform/auth/me", cookies=cookies, headers=headers)
            assert r.status_code == 401 and r.json() == GENERIC, (cookies, headers)

    def test_every_platform_route_answers_a_tenant_token_with_the_same_401_as_no_credential(self, stack):
        token = tenant_token(stack)
        client = stack.new_client()
        sample = uuid.uuid4()
        routes = [
            r
            for r in served_routes(stack.app)
            if r[0].startswith("/platform/")
            and not r[0].startswith("/platform/auth/")
            and "PATCH" not in r[1]
            or r[0] in ("/platform/auth/me", "/platform/auth/logout", "/platform/auth/password")
        ]
        assert len(routes) >= 20
        for path, methods in routes:
            url = re.sub(r"\{[a-z_]+\}", str(sample), path)
            for method in methods:
                body = {} if method in ("POST", "PATCH") else None
                with_token = client.request(method, url, json=body, cookies={COOKIE: token})
                bare = client.request(method, url, json=body)
                # a body that is invalid for the route may answer 422 before authentication in FastAPI's order; an AUTHENTICATED answer never differs
                assert with_token.status_code == bare.status_code, (
                    method,
                    path,
                    with_token.status_code,
                    bare.status_code,
                )
                assert with_token.content == bare.content, (method, path)
                assert with_token.status_code in (401, 422)

    def test_a_tenant_login_cannot_produce_an_operator_session_and_an_operator_password_is_no_tenant_password(
        self, stack, tenant
    ):
        a1, a2, op = stack.cast
        r = tenant.post(
            "/auth/login",
            json={"email": op.email, "org_id": str(stack.org), "password": op.password, "totp_code": op.code()},
        )
        assert r.status_code == 401 and r.json() == GENERIC
        assert "set-cookie" not in r.headers


class TestAnOperatorSessionIsNotATenantSession:
    def test_the_operator_token_in_every_place_the_tenant_app_looks_is_the_401(self, stack, tenant):
        a1, a2, op = stack.cast
        token = operator_token(stack)
        assert (
            stack.new_client().get("/platform/auth/me", cookies={COOKIE: token}).status_code == 200
        )  # the control: it IS live on the platform
        for path in ("/auth/me", "/auth/me/signing-identity", "/admin/users", "/admin/organisation"):
            for cookies, headers in (
                ({TENANT_COOKIE: token}, {}),
                ({}, {"Authorization": f"Bearer {token}"}),
                ({COOKIE: token}, {}),  # the operator cookie under its own name: the tenant app does not read it
            ):
                tenant.cookies.clear()
                r = tenant.get(path, cookies=cookies, headers=headers)
                assert r.status_code == 401 and r.json() == GENERIC, (path, cookies, headers, r.text)

    def test_the_tenant_app_has_no_platform_route_at_all(self, tenant):
        for method, path in (
            ("post", "/platform/auth/login"),
            ("get", "/platform/organisations"),
            ("post", "/platform/organisations"),
            ("get", "/platform/audit"),
            ("get", "/platform/auth/me"),
            ("get", "/platform/operators"),
        ):
            r = getattr(tenant, method)(path)
            assert r.status_code == 404, (path, r.status_code)

    def test_a_disabled_or_ended_operator_session_stays_dead_on_both_planes(self, stack, tenant):
        a1, a2, op = stack.cast
        client = stack.new_client()
        op.login(client)
        token = client.cookies.get(COOKIE)
        assert client.post("/platform/auth/logout").status_code == 204
        assert tenant.get("/auth/me", cookies={TENANT_COOKIE: token}).status_code == 401
        assert stack.new_client().get("/platform/auth/me", cookies={COOKIE: token}).status_code == 401


class TestTheCensusOfBothApps:
    PLATFORM_ROUTES = sorted(
        [
            ("/healthz", ("GET",)),
            ("/readyz", ("GET",)),
            ("/platform/audit", ("GET",)),
            ("/platform/audit/initial-administrator-acceptances", ("GET",)),
            ("/platform/auth/activate/begin", ("POST",)),
            ("/platform/auth/activate/complete", ("POST",)),
            ("/platform/auth/login", ("POST",)),
            ("/platform/auth/logout", ("POST",)),
            ("/platform/auth/me", ("GET",)),
            ("/platform/auth/password", ("POST",)),
            ("/platform/operators", ("GET",)),
            ("/platform/operators", ("POST",)),
            ("/platform/operators/{operator_id}/activation-code", ("POST",)),
            ("/platform/operators/{operator_id}/approval", ("POST",)),
            ("/platform/operators/{operator_id}/disabled", ("POST",)),
            ("/platform/operators/{operator_id}/mfa-recovery/approval", ("POST",)),
            ("/platform/operators/{operator_id}/mfa-recovery/request", ("POST",)),
            ("/platform/organisations", ("GET",)),
            ("/platform/organisations", ("POST",)),
            ("/platform/organisations/{org_id}", ("GET",)),
            ("/platform/organisations/{org_id}", ("PATCH",)),
            ("/platform/organisations/{org_id}/initial-administrator-invitations", ("GET",)),
            ("/platform/organisations/{org_id}/initial-administrator-invitations", ("POST",)),
            ("/platform/organisations/{org_id}/initial-administrator-invitations/{invitation_id}/resend", ("POST",)),
            (
                "/platform/organisations/{org_id}/initial-administrator-invitations/{invitation_id}/revocation",
                ("POST",),
            ),
            ("/platform/organisations/{org_id}/listing", ("GET",)),
            ("/platform/organisations/{org_id}/listing", ("PUT",)),
            ("/platform/organisations/{org_id}/listing/logo", ("PUT",)),
            ("/platform/organisations/{org_id}/listing/publication", ("POST",)),
            ("/platform/organisations/{org_id}/listing/withdrawal", ("POST",)),
            ("/platform/organisations/{org_id}/reactivation", ("POST",)),
            ("/platform/organisations/{org_id}/reactivation-requests", ("POST",)),
            ("/platform/organisations/{org_id}/suspension", ("POST",)),
            # migration 0049: GEPER support tickets
            ("/platform/support/assignees", ("GET",)),
            ("/platform/support/tickets", ("GET",)),
            ("/platform/support/tickets/{ticket_id}", ("GET",)),
            ("/platform/support/tickets/{ticket_id}/access/errors", ("GET",)),
            ("/platform/support/tickets/{ticket_id}/access/settings", ("GET",)),
            ("/platform/support/tickets/{ticket_id}/access/users", ("GET",)),
            # migration 0053: the three safe fixes under a "read and fix" grant (each with a step-up code)
            ("/platform/support/tickets/{ticket_id}/actions/reset-sign-in", ("POST",)),
            ("/platform/support/tickets/{ticket_id}/actions/setting", ("POST",)),
            ("/platform/support/tickets/{ticket_id}/actions/unlock", ("POST",)),
            ("/platform/support/tickets/{ticket_id}/assignment", ("POST",)),
            ("/platform/support/tickets/{ticket_id}/attachment", ("GET",)),
            ("/platform/support/tickets/{ticket_id}/replies", ("POST",)),
            ("/platform/support/tickets/{ticket_id}/status", ("POST",)),
            ("/platform/support/import", ("POST",)),
            ("/platform/support/inbox", ("GET",)),
            ("/platform/support/inbox/import", ("POST",)),
            ("/platform/support/tickets/{ticket_id}/reply-file", ("GET",)),
            ("/platform/support/tickets/{ticket_id}/help-note-draft", ("GET",)),
            # Soma for support staff (clinical/support_soma.py): read-only helpers, nothing is sent
            ("/platform/support/tickets/{ticket_id}/soma/reply-draft", ("POST",)),
            ("/platform/support/tickets/{ticket_id}/soma/similar", ("GET",)),
            ("/platform/support/tickets/{ticket_id}/soma/summary", ("POST",)),
            # the support desk (migration 0059): internal notes, metrics, response-time targets, the help notes for review
            ("/platform/support/tickets/{ticket_id}/notes", ("GET",)),
            ("/platform/support/tickets/{ticket_id}/notes", ("POST",)),
            ("/platform/support/metrics", ("GET",)),
            ("/platform/support/sla-targets", ("GET",)),
            ("/platform/support/help-notes", ("GET",)),
            # offline hospitals' approved outbound link (signature-checked, no session)
            ("/support-link/v1/deliver", ("POST",)),
            ("/support-link/v1/replies", ("POST",)),
        ]
    )

    def test_the_platform_app_serves_exactly_the_documented_surface_and_no_tenant_route(self, stack):
        served = served_routes(stack.app)
        assert served == self.PLATFORM_ROUTES
        tenant_prefixes = (
            "/auth",
            "/admin",
            "/portal",
            "/orders",
            "/exceptions",
            "/clinic",
            "/lab",
            "/review",
            "/genome",
            "/credentials",
        )
        assert not [p for p, _ in served if p.startswith(tenant_prefixes)]
        assert stack.app.user_middleware == []  # no middleware (AUTH-11), as for the tenant app

    def test_the_tenant_app_serves_no_platform_or_operator_route(self):
        from clinical.app import app

        paths = [p for p, _ in served_routes(app)]
        assert len(paths) > 80
        assert not [p for p in paths if "platform" in p.lower() or "operator" in p.lower()], paths
        assert app.user_middleware == []

    def test_the_documentation_routes_are_off_by_default_on_the_platform_app(self, stack):
        assert stack.new_client().get("/openapi.json").status_code == 404
        assert stack.new_client().get("/docs").status_code == 404

    def test_neither_process_imports_the_others_application(self):
        code = (
            "import sys\n"
            "import clinical.platform_app\n"
            "assert 'clinical.app' not in sys.modules, 'the platform process imported the tenant application object'\n"
            "print('platform-ok')\n"
        )
        out = subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"},
        )
        assert "platform-ok" in out.stdout, out.stderr
        code2 = (
            "import sys\n"
            "import clinical.app\n"
            "bad = [m for m in sys.modules if m.startswith('clinical.platform')]\n"
            "assert not bad, bad\n"
            "print('tenant-ok')\n"
        )
        out2 = subprocess.run(
            [sys.executable, "-c", code2],
            cwd=ROOT,
            capture_output=True,
            text=True,
            env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin:/bin"},
        )
        assert "tenant-ok" in out2.stdout, out2.stderr

    def test_only_the_platform_modules_read_the_platform_credential(self):
        readers = set()
        for path in sorted((ROOT / "clinical").glob("*.py")):
            text = path.read_text(encoding="utf-8")
            if re.search(
                r"CLINICAL_PLATFORM_DSN|dsn_for\(\s*[\"']platform[\"']|dsn_env_name\(\s*[\"']platform[\"']", text
            ):
                readers.add(path.name)
        assert readers == {
            "tenancy.py",
            "platform_access.py",
            "platform_app.py",
            "platform_endpoints.py",
            "platform_bootstrap.py",
        }, readers  # access: a docstring
        # and no tenant module so much as imports the platform modules
        for path in sorted((ROOT / "clinical").glob("*.py")):
            if path.name.startswith("platform_"):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module] + [f"{node.module}.{a.name}" for a in node.names]
                elif isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                assert not [n for n in names if n.startswith("clinical.platform")], (path.name, names)

    def test_the_platform_cookie_name_is_prefixed_and_distinct_from_every_tenant_cookie(self):
        from clinical import platform_endpoints
        from clinical.endpoints import _SESSION_COOKIE
        from clinical.portal_endpoints import _PATIENT_SESSION_COOKIE

        assert platform_endpoints.PLATFORM_COOKIE == COOKIE == "__Host-platform_session"
        assert platform_endpoints.PLATFORM_COOKIE not in (_SESSION_COOKIE, _PATIENT_SESSION_COOKIE)
        assert platform_endpoints.PLATFORM_COOKIE_PATH == "/"  # the `__Host-` prefix requires Path=/
        # the platform sets and clears its cookie only through the repository's ONE cookie policy (no `set_cookie` / `delete_cookie` call of its own)
        for name in ("platform_endpoints.py", "platform_app.py", "platform_access.py"):
            tree = ast.parse((ROOT / "clinical" / name).read_text(encoding="utf-8"))
            calls = [
                n.func.attr for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            ]
            assert "set_cookie" not in calls and "delete_cookie" not in calls, name
