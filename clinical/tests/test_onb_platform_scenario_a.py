"""
SCENARIO A (a platform operator onboards Hospital A) and the OPERATOR HALF OF SCENARIO H (audit), at API level: the REAL platform app
(`clinical.platform_app.app`), a REAL scratch PostgreSQL and the REAL roles (`clinical_platform` with a scratch password), no mock of the database.

The story, in the order a person would live it: two custodians bootstrap and activate; one proposes a third operator, the other approves; the third logs
in (password + authenticator), registers Hospital A, invites its initial administrator (the token appears once), reads organisations and audit,
suspends the hospital and a DIFFERENT operator reactivates it (two-operator rule, D4).
"""

from __future__ import annotations

import json
import re
import uuid

import pytest

from clinical.session_tokens import parse_token, token_hash
from clinical.tests.platform_support import COOKIE, PlatformStack, audit_for, last_log_id
from clinical.tests.verify_data11_support import AUTH, login_as


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="module")
def cast(stack):
    """Two custodians (bootstrap, real activation) and a third operator (proposed by one, approved by the other, activated by themselves)."""
    a1 = stack.admin("custodian-one")
    a2 = stack.admin("custodian-two")
    op = stack.operator(a1, a2, "operator-three", role="support_admin")  # hospital setup is a support admin's (0054)
    return a1, a2, op


class TestScenarioA:
    def test_the_whole_story(self, stack, cast, caplog):
        a1, a2, op = cast
        su = stack.su
        before = last_log_id(su)
        caplog.set_level("DEBUG")
        client = op.client

        # who am I
        me = client.get("/platform/auth/me")
        assert me.status_code == 200 and me.json()["email"] == op.email and me.json()["role"] == "support_admin"

        # register Hospital A
        reg = client.post(
            "/platform/organisations",
            json={
                "name": "Hospital A",
                "org_code": "hospital-a",
                "city": "Springfield",
                "country": "US",
                "authorised_contact": {"name": "Dr Contact", "email": "contact@hospital-a.test"},
                "deployment": {"label": "eu-1"},
            },
        )
        assert reg.status_code == 201, reg.text
        org = reg.json()
        assert (
            org["status"] == "pending"
            and org["org_code"] == "hospital-a"
            and org["registration_channel"] == "platform_operator"
        )
        assert org["created_by_operator_email"] == op.email  # derived by the database from the session, not supplied
        assert org["authorised_contact"]["email"] == "contact@hospital-a.test" and org["deployment"]["label"] == "eu-1"
        org_id = org["org_id"]

        # invite its initial administrator: the token is in THIS response only
        inv = client.post(
            f"/platform/organisations/{org_id}/initial-administrator-invitations",
            json=op.step(email="admin@hospital-a.test"),
        )
        assert inv.status_code == 201, inv.text
        issued = inv.json()
        token = issued["activation_token"]
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)  # 256 bits, url-safe
        # the hash contract: the authenticator role finds the invitation by SHA-256 of the 32 raw bytes of the token
        with login_as(AUTH) as auth:
            found = auth.execute(
                "SELECT * FROM public.auth_invitation_lookup(%s)", (token_hash(parse_token(token)),)
            ).fetchall()
        assert len(found) == 1 and found[0][3] == "admin@hospital-a.test"

        # read it back: state only, never the token
        listed = client.get(f"/platform/organisations/{org_id}/initial-administrator-invitations")
        assert listed.status_code == 200 and len(listed.json()) == 1
        assert listed.json()[0]["state"] == "pending" and token not in listed.text
        detail = client.get(f"/platform/organisations/{org_id}")
        assert detail.json()["initial_administrator_invitation"]["status"] == "pending" and token not in detail.text
        all_orgs = client.get("/platform/organisations", params={"q": "hospital"})
        assert [o["org_id"] for o in all_orgs.json()["items"]] == [org_id] and token not in all_orgs.text

        # suspend (one operator) and reactivate (a DIFFERENT operator, after a request): the two-operator rule
        sus = client.post(f"/platform/organisations/{org_id}/suspension", json=op.step(reason="contract paused"))
        assert sus.status_code == 200 and sus.json() == {"sessions_terminated": 0}
        assert client.get(f"/platform/organisations/{org_id}").json()["status"] == "suspended"
        req = client.post(
            f"/platform/organisations/{org_id}/reactivation-requests", json=op.step(reason="contract resumed")
        )
        assert req.status_code == 204, req.text
        same = client.post(f"/platform/organisations/{org_id}/reactivation", json=op.step(reason="by the requester"))
        assert same.status_code == 403 and same.json() == {"detail": "two_person_rule"}
        done = a1.client.post(
            f"/platform/organisations/{org_id}/reactivation", json=a1.step(reason="approved by a second operator")
        )
        assert done.status_code == 200, done.text
        # the organisation never had an active administrator: it returns to `pending`, not `active`
        assert done.json()["status"] == "pending"

        # audit: every state change is a row naming the OPERATOR the database bound, and no row carries the token
        rows = {r[4]: r for r in audit_for(su, since=before) if r[3] == "PlatformOperator"}
        for action in (
            "organisation_registered",
            "initial_administrator_invited",
            "organisation_suspended",
            "organisation_reactivation_requested",
            "organisation_reactivated",
        ):
            assert action in rows, (action, sorted(rows))
        assert rows["organisation_registered"][2] == uuid.UUID(str(op.operator_id))
        assert rows["organisation_reactivated"][2] == uuid.UUID(str(a1.operator_id))
        assert str(rows["organisation_registered"][1]) == org_id
        everything = json.dumps([[str(c) for c in r] for r in audit_for(su, since=before)], default=str)
        assert token not in everything and token_hash(parse_token(token)).hex() not in everything

        # H (operator half): the operator reads the audit trail through the platform's column-limited SELECT
        audit = client.get("/platform/audit", params={"org_id": org_id})
        assert audit.status_code == 200
        actions = [i["action"] for i in audit.json()["items"]]
        assert {
            "organisation_registered",
            "initial_administrator_invited",
            "organisation_suspended",
            "organisation_reactivated",
        } <= set(actions)
        assert token not in audit.text
        assert all(i["actor_role"] == "PlatformOperator" for i in audit.json()["items"])

        # the token is nowhere else: not in any log line the platform wrote while handling the requests
        assert token not in caplog.text

    def test_a_second_hospital_with_the_same_name_is_a_conflict_and_changes_nothing(self, stack, cast):
        _, _, op = cast
        first = op.client.post("/platform/organisations", json={"name": "Hospital Dup", "org_code": "dup-one"})
        assert first.status_code == 201
        count = stack.su.execute("SELECT count(*) FROM organisations WHERE lower(name) = 'hospital dup'").fetchone()[0]
        second = op.client.post("/platform/organisations", json={"name": "HOSPITAL DUP", "org_code": "dup-two"})
        assert second.status_code == 409 and second.json() == {"detail": "organisation_name_in_use"}
        third = op.client.post("/platform/organisations", json={"name": "Another", "org_code": "dup-one"})
        assert third.status_code == 409 and third.json() == {"detail": "organisation_code_in_use"}
        assert (
            stack.su.execute("SELECT count(*) FROM organisations WHERE lower(name) = 'hospital dup'").fetchone()[0]
            == count
        )


def test_the_session_cookie_is_the_host_prefixed_one(stack, cast):
    a1, _, _ = cast
    login = a1.client.post(
        "/platform/auth/login", json={"email": a1.email, "password": a1.password, "totp_code": a1.code()}
    )
    header = login.headers["set-cookie"]
    assert header.startswith(f"{COOKIE}=")
    low = header.lower()
    assert (
        "secure" in low and "httponly" in low and "samesite=strict" in low and "path=/" in low and "domain" not in low
    )
