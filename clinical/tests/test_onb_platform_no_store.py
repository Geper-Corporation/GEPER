"""
`Cache-Control: no-store` on EVERY platform response (found while documenting the platform plane: the one-time activation codes and initial-administrator
tokens were returned without it, whereas the tenant app sets it on its one-time-secret responses). The REAL platform app, a REAL scratch PostgreSQL.
"""

from __future__ import annotations

import pytest

from clinical.tests.platform_support import PlatformStack


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


class TestNoStore:
    def test_every_route_of_the_router_is_covered_by_the_dependency(self):
        from clinical import platform_endpoints as pe

        assert any(getattr(d.dependency, "__name__", "") == "_no_store" for d in pe.router.dependencies)

    def test_secret_bearing_and_refusal_responses_are_never_cacheable(self, stack):
        a1 = stack.admin("nostore-one")
        a2 = stack.admin("nostore-two")
        op = stack.operator(a1, a2, "nostore-three", role="support_admin")  # hospital setup is a support admin's (0054)
        client = op.client

        # a refusal (no cookie) is also no-store
        anon = stack.new_client().get("/platform/auth/me")
        assert anon.status_code == 401 and anon.headers.get("cache-control") == "no-store"

        me = client.get("/platform/auth/me")
        assert me.status_code == 200 and me.headers.get("cache-control") == "no-store"

        reg = client.post("/platform/organisations", json={"name": "Hospital NoStore", "org_code": "hospital-nostore"})
        assert reg.status_code == 201, reg.text
        assert reg.headers.get("cache-control") == "no-store"

        # the response that carries the raw one-time invitation token
        inv = client.post(
            f"/platform/organisations/{reg.json()['org_id']}/initial-administrator-invitations",
            json=op.step(email="admin@hospital-nostore.test"),
        )
        assert inv.status_code == 201, inv.text
        assert inv.headers.get("cache-control") == "no-store"

        # a route that returns an explicit Response object (the dependency must still apply)
        out = client.post("/platform/auth/logout")
        assert out.headers.get("cache-control") == "no-store"


class TestNoEcho:
    """WP6b finding F-2: the platform's 422 for a malformed request must not echo the body (a login without `totp_code` carried the password)."""

    def test_a_malformed_login_does_not_echo_the_password_or_the_codes(self, stack):
        client = stack.new_client()
        probe_value = "Correct-Horse-Battery-Staple-77"
        for body in (
            {"email": "someone@example.test", "password": probe_value},
            {"email": "someone@example.test", "password": probe_value, "totp_code": 123},
        ):
            res = client.post("/platform/auth/login", json=body)
            assert res.status_code == 422, res.text
            assert probe_value not in res.text and "someone@example.test" not in res.text
            assert "input" not in res.text
            assert res.headers.get("cache-control") == "no-store"
