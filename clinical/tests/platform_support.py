"""
Shared support for the platform-plane tests `test_onb_platform_*.py` (HOSPITAL ONBOARDING, work package WP2). NOT a test module.

Everything here runs on a SCRATCH PostgreSQL only (the same `CLINICAL_TEST_DB_DISPOSABLE=1` gate as every database test: `build_database` refuses to run
without it) with the REAL roles `clinical_platform` / `clinical_web` / `clinical_auth` (LOGIN, a scratch password), and talks to the REAL platform app
(`clinical.platform_app.app`) through `fastapi.testclient.TestClient` over `https://` (the session cookie is `Secure`).

  * `PlatformStack`   the module-scoped fixture value: a freshly built database, the platform DSN in the environment, a controllable clock for the
                      second factor (the DATABASE keeps its own `now()`), a cheap bcrypt cost for speed (the production default of 12 is pinned by a
                      structural test), and helpers to bootstrap and ACTIVATE operators through the real HTTP flow (so every operator a test uses has a
                      real password, a real authenticator secret and real backup codes);
  * `Operator`        one such operator: credentials, the authenticator, a logged-in `TestClient`, and `code()` = a fresh single-use authenticator code
                      (each call moves the controllable clock one 30-second step forward, so a code is never the replay of the previous one).
"""

from __future__ import annotations

import contextlib
import datetime as dt
import secrets
import uuid
from typing import Any, Dict, Iterator, List, Optional

import pytest

from clinical.data_access import BcryptHasher, FernetSecretCipher
from clinical.platform_access import PlatformAccess
from clinical.tests.test_privilege_boundary import _LOCAL_TEST_PASSWORD
from clinical.tests.verify_data11_support import DSN, PLATFORM, build_database, login_as, psycopg

COOKIE = "__Host-platform_session"
BASE_URL = "https://testserver"


class FakeClock:
    """The platform layer's clock for TOTP and lock-out arithmetic (the database's `now()` is not affected)."""

    def __init__(self) -> None:
        self.offset = dt.timedelta(0)

    def now(self) -> dt.datetime:
        return dt.datetime.now(dt.timezone.utc) + self.offset

    def advance(self, seconds: float) -> None:
        self.offset += dt.timedelta(seconds=seconds)


def strong_password() -> str:
    return "Pw-" + secrets.token_urlsafe(18)


def platform_dsn() -> str:
    from psycopg.conninfo import make_conninfo

    assert DSN
    return make_conninfo(DSN, user=PLATFORM, password=_LOCAL_TEST_PASSWORD)


class Operator:
    """An ACTIVATED operator (real password, real authenticator, real backup codes) with a logged-in client."""

    def __init__(
        self,
        stack: "PlatformStack",
        operator_id: uuid.UUID,
        email: str,
        password: str,
        secret: str,
        backup_codes: List[str],
        role: str,
    ):
        self.stack = stack
        self.operator_id = operator_id
        self.email = email
        self.password = password
        self.secret = secret
        self.backup_codes = backup_codes
        self.role = role
        self.client = stack.new_client()

    def code(self) -> str:
        """A fresh authenticator code: moves the clock one TOTP step forward first, so it is never the replay of an earlier one."""
        import pyotp

        self.stack.clock.advance(30)
        return pyotp.TOTP(self.secret).at(self.stack.clock.now())

    def login(self, client: Optional[Any] = None) -> Any:
        client = client or self.client
        response = client.post(
            "/platform/auth/login", json={"email": self.email, "password": self.password, "totp_code": self.code()}
        )
        assert response.status_code == 204, response.text
        return client

    def step(self, **extra: Any) -> Dict[str, Any]:
        """The body fragment of a sensitive act: a fresh authenticator code plus whatever else."""
        return {"totp_code": self.code(), **extra}


class PlatformStack:
    def __init__(self, *, key_in_environment: bool = True) -> None:
        self.su = build_database()
        self.mp = pytest.MonkeyPatch()
        self.clock = FakeClock()
        self.key = _new_fernet_key()
        self.mp.setenv("CLINICAL_PLATFORM_DSN", platform_dsn())
        if key_in_environment:  # the legacy single-key variable (accepted only while the suite's legacy pin is on); a test of the PRODUCTION custody sets none
            self.mp.setenv("CLINICAL_TOTP_SECRET_KEYS", self.key)
        from clinical import platform_endpoints
        from clinical.auth_endpoints import _InProcessLoginThrottle

        self.endpoints = platform_endpoints
        self.mp.setattr(platform_endpoints, "_new_access", self.new_access)
        self.mp.setattr(platform_endpoints, "_LOGIN_THROTTLE", _InProcessLoginThrottle(100_000, 60, 64))
        platform_endpoints._reset_gate()
        from clinical.platform_app import app

        self.app = app
        self.operators: List[Operator] = []

    # -- wiring ----------------------------------------------------------------------------------------------------------------

    def cipher(self) -> FernetSecretCipher:
        return FernetSecretCipher([self.key])

    def new_access(self, connection: Any) -> PlatformAccess:
        return PlatformAccess(connection, hasher=BcryptHasher(rounds=4), cipher=self.cipher(), clock=self.clock)

    def new_client(self) -> Any:
        from fastapi.testclient import TestClient

        return TestClient(self.app, base_url=BASE_URL, raise_server_exceptions=False)

    @contextlib.contextmanager
    def access(self) -> Iterator[PlatformAccess]:
        """A direct `PlatformAccess` on a real `clinical_platform` connection (for the data-layer tests)."""
        connection = login_as(PLATFORM)
        access = self.new_access(connection)
        try:
            yield access
        finally:
            access.close()

    def close(self) -> None:
        for operator in self.operators:
            operator.client.close()
        self.mp.undo()
        self.su.close()

    # -- operators --------------------------------------------------------------------------------------------------------------

    def bootstrap(self, email: str, display_name: str = "Custodian") -> tuple[uuid.UUID, str]:
        with self.access() as access:
            operator_id, code = access.bootstrap_create_operator(email, display_name, "test: a scratch database")
        return operator_id, code.token

    def activate(self, operator_id: uuid.UUID, email: str, code: str, role: str = "support_admin") -> Operator:
        """The REAL activation flow over HTTP: begin (activation code + chosen password), then complete with the first authenticator code."""
        import pyotp

        password = strong_password()
        client = self.new_client()
        begin = client.post(
            "/platform/auth/activate/begin", json={"email": email, "activation_code": code, "password": password}
        )
        assert begin.status_code == 200, begin.text
        body = begin.json()
        self.clock.advance(30)
        done = client.post(
            "/platform/auth/activate/complete",
            json={
                "email": email,
                "activation_code": code,
                "password": password,
                "ticket": body["ticket"],
                "totp_code": pyotp.TOTP(body["secret"]).at(self.clock.now()),
            },
        )
        assert done.status_code == 204, done.text
        assert COOKIE in done.cookies or client.cookies.get(COOKIE)
        operator = Operator(self, operator_id, email, password, body["secret"], body["backup_codes"], role)
        operator.client.close()
        operator.client = client  # already logged in by the activation
        self.operators.append(operator)
        return operator

    def admin(self, name: str = "admin") -> Operator:
        """A bootstrap operator_admin, activated through the real flow (only two can exist per database: use `admins()` once per module)."""
        email = f"{name}-{uuid.uuid4().hex[:8]}@platform.test"
        operator_id, code = self.bootstrap(email, name)
        return self.activate(operator_id, email, code)

    def operator(
        self, proposer: Operator, approver: Operator, name: str = "operator", role: str = "support_agent"
    ) -> Operator:
        """propose (by one admin) -> approve (by a DIFFERENT admin) -> issue the activation code -> activate, all through the HTTP API."""
        email = f"{name}-{uuid.uuid4().hex[:8]}@platform.test"
        proposed = proposer.client.post(
            "/platform/operators", json={"email": email, "display_name": name, "role": role, **proposer.step()}
        )
        assert proposed.status_code == 201, proposed.text
        operator_id = uuid.UUID(proposed.json()["operator_id"])
        approved = approver.client.post(f"/platform/operators/{operator_id}/approval", json=approver.step())
        assert approved.status_code == 204, approved.text
        issued = approver.client.post(f"/platform/operators/{operator_id}/activation-code", json=approver.step())
        assert issued.status_code == 201, issued.text
        return self.activate(operator_id, email, issued.json()["activation_code"], role=role)


def _new_fernet_key() -> str:
    from cryptography.fernet import Fernet

    return Fernet.generate_key().decode()


def audit_for(su: Any, action: Optional[str] = None, since: int = 0) -> list:
    sql = "SELECT log_id, org_id, user_id, actor_role, action, resource_type, resource_id, outcome, details FROM audit_log WHERE log_id > %s"
    params: list = [since]
    if action:
        sql += " AND action = %s"
        params.append(action)
    return su.execute(sql + " ORDER BY log_id", params).fetchall()


def last_log_id(su: Any) -> int:
    return int(su.execute("SELECT coalesce(max(log_id), 0) FROM audit_log").fetchone()[0])


__all__ = [
    "COOKIE",
    "BASE_URL",
    "FakeClock",
    "Operator",
    "PlatformStack",
    "audit_for",
    "last_log_id",
    "psycopg",
    "strong_password",
]
