"""
ORGANISATIONS, INVITATIONS AND AUDIT through the platform HTTP API (WP2; design 2d, 2e/2f, 2g, 7), against the real platform app and a real scratch
PostgreSQL with the real roles: validation and conflicts, optimistic concurrency, suspension (it ends the hospital's live sessions) and the two-operator
reactivation, the one-time invitation token (returned once, stored only as a hash, never in a later response, a log line or an audit row), rotation and
revocation, and an audit row for every state change that carries no secret.
"""

from __future__ import annotations

import json
import re
import uuid

import pytest

from clinical.session_tokens import parse_token, token_hash
from clinical.tests.onb_db_support import fresh_org
from clinical.tests.platform_support import PlatformStack, audit_for, last_log_id
from clinical.tests.verify_data11_support import AUTH, login_as

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

FORBIDDEN_KEY = re.compile(r"passw|secret|token|hash|backup|totp|enrol|activation|credential", re.I)


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="module")
def cast(stack):
    a1 = stack.admin("org-admin-one")
    a2 = stack.admin("org-admin-two")
    op = stack.operator(a1, a2, "org-operator", role="support_admin")  # hospital setup is a support admin's (0054)
    return a1, a2, op


def register(client, name=None, **extra):
    r = client.post("/platform/organisations", json={"name": name or f"Hospital {uuid.uuid4().hex[:8]}", **extra})
    assert r.status_code == 201, r.text
    return r.json()


def lookup_hash(token: str) -> bytes:
    return token_hash(parse_token(token))


def auth_lookup(token: str):
    with login_as(AUTH) as auth:
        return auth.execute("SELECT * FROM public.auth_invitation_lookup(%s)", (lookup_hash(token),)).fetchall()


class TestRegistrationAndEdit:
    def test_validation_is_a_422_and_writes_nothing(self, stack, cast):
        *_, op = cast
        n = stack.su.execute("SELECT count(*) FROM organisations").fetchone()[0]
        bad = [
            {"name": "x"},  # too short
            {"name": "Valid Name", "org_code": "Has Spaces"},
            {"name": "Valid Name", "org_code": "UPPER"},
            {"name": "Valid Name", "org_code": "-lead"},
            {"name": "Valid Name", "country": "usa"},
            {"name": "Valid Name", "country": "u1"},
            {"name": "Valid Name", "authorised_contact": {"surname": "x"}},
            {"name": "Valid Name", "deployment": {"label": "x" * 101}},
            {"name": "Valid Name", "unknown_field": "x"},
            {"name": "Valid Name", "status": "active"},
            {},
        ]
        for body in bad:
            r = op.client.post("/platform/organisations", json=body)
            assert r.status_code == 422, body
        assert stack.su.execute("SELECT count(*) FROM organisations").fetchone()[0] == n

    def test_a_generated_code_and_the_profile_round_trip(self, stack, cast):
        *_, op = cast
        org = register(
            op.client, "Generated Code Hospital", city="Springfield", address_line1="1 Main St", phone="+1 555 0100"
        )
        assert re.fullmatch(r"org-[0-9a-f]{12}", org["org_code"]) and org["status"] == "pending"
        again = op.client.get(f"/platform/organisations/{org['org_id']}").json()
        assert (
            again["city"] == "Springfield"
            and again["address_line1"] == "1 Main St"
            and again["initial_administrator_invitation"] is None
        )

    def test_edit_with_optimistic_concurrency(self, stack, cast):
        *_, op = cast
        org = register(
            op.client,
            "Concurrency Hospital",
            city="Old City",
            authorised_contact={"name": "Dr Old", "email": "old@h.test"},
        )
        url = f"/platform/organisations/{org['org_id']}"
        since = last_log_id(stack.su)
        first = op.client.patch(
            url, json={"city": "New City", "deployment": {"notes": "rack 4"}, "expected_updated_at": org["updated_at"]}
        )
        assert first.status_code == 200, first.text
        assert first.json()["city"] == "New City" and first.json()["deployment"]["notes"] == "rack 4"
        assert first.json()["updated_at"] != org["updated_at"]
        # the same (now stale) expectation again: 409, and nothing is written
        stale = op.client.patch(url, json={"city": "Stale City", "expected_updated_at": org["updated_at"]})
        assert stale.status_code == 409 and stale.json() == {"detail": "stale_organisation"}
        assert op.client.get(url).json()["city"] == "New City"
        # an explicit null clears a field; an omitted field is untouched
        cleared = op.client.patch(url, json={"city": None, "expected_updated_at": first.json()["updated_at"]})
        assert cleared.json()["city"] is None and cleared.json()["deployment"]["notes"] == "rack 4"
        # a patch that changes nothing writes nothing: no new timestamp, no audit row
        marker = last_log_id(stack.su)
        noop = op.client.patch(url, json={"city": None, "expected_updated_at": cleared.json()["updated_at"]})
        assert noop.status_code == 200 and noop.json()["updated_at"] == cleared.json()["updated_at"]
        assert last_log_id(stack.su) == marker
        # the audit row records the authorised contact only as a change marker, never the person's data
        contact = op.client.patch(
            url, json={"authorised_contact": {"name": "Dr New"}, "expected_updated_at": noop.json()["updated_at"]}
        )
        assert contact.status_code == 200
        text = json.dumps([r[8] for r in audit_for(stack.su, "organisation_profile_updated", since)], default=str)
        assert "Dr New" not in text and "Dr Old" not in text and "old@h.test" not in text and '"changed": true' in text
        # the immutable and the privileged fields are not editable here
        for body in (
            {"org_code": "other-code"},
            {"status": "active"},
            {"org_id": str(uuid.uuid4())},
            {"registration_channel": "legacy"},
        ):
            r = op.client.patch(url, json={**body, "expected_updated_at": contact.json()["updated_at"]})
            assert r.status_code == 422, body
        missing = op.client.patch(url, json={"city": "x"})
        assert missing.status_code == 422  # `expected_updated_at` is required
        unknown = op.client.patch(
            f"/platform/organisations/{uuid.uuid4()}", json={"city": "x", "expected_updated_at": org["updated_at"]}
        )
        assert unknown.status_code == 404

    def test_a_rename_cannot_take_another_hospitals_name(self, stack, cast):
        *_, op = cast
        register(op.client, "Rename One Hospital")
        two = register(op.client, "Rename Two Hospital")
        r = op.client.patch(
            f"/platform/organisations/{two['org_id']}",
            json={"name": "rename one hospital", "expected_updated_at": two["updated_at"]},
        )
        assert r.status_code == 409 and r.json() == {"detail": "organisation_name_in_use"}
        assert (
            op.client.patch(
                f"/platform/organisations/{two['org_id']}",
                json={"name": None, "expected_updated_at": two["updated_at"]},
            ).status_code
            == 422
        )

    def test_listing_filters_pages_and_escapes_wildcards(self, stack, cast):
        *_, op = cast
        tag = uuid.uuid4().hex[:6]
        names = [f"List-{tag} Alpha", f"List-{tag} Beta", f"List-{tag} 100% Gamma"]
        ids = [register(op.client, n)["org_id"] for n in names]
        listed = op.client.get("/platform/organisations", params={"q": f"list-{tag}"}).json()
        assert {o["org_id"] for o in listed["items"]} == set(ids)
        page = op.client.get("/platform/organisations", params={"q": f"list-{tag}", "limit": 2}).json()
        rest = op.client.get("/platform/organisations", params={"q": f"list-{tag}", "limit": 2, "offset": 2}).json()
        assert len(page["items"]) == 2 and len(rest["items"]) == 1
        assert {o["org_id"] for o in page["items"] + rest["items"]} == set(ids)
        assert [o["name"] for o in op.client.get("/platform/organisations", params={"q": "100%"}).json()["items"]] == [
            names[2]
        ]  # `%` is literal
        assert op.client.get("/platform/organisations", params={"q": "_"}).json()["items"] == []  # `_` is literal
        assert all(
            o["status"] == "pending"
            for o in op.client.get("/platform/organisations", params={"status": "pending", "q": tag}).json()["items"]
        )
        assert op.client.get("/platform/organisations", params={"status": "bogus"}).status_code == 422


class TestSuspensionEndsTheHospitalsSessions:
    def test_suspend_terminates_live_sessions_and_the_two_operator_reactivation_restores_it(self, stack, cast):
        a1, a2, op = cast
        org_id, admin_user, raw = fresh_org(stack.su, f"Live Hospital {uuid.uuid4().hex[:6]}")
        live = lambda: stack.su.execute(  # noqa: E731
            "SELECT count(*) FROM sessions WHERE org_id = %s AND terminated_at IS NULL", (org_id,)
        ).fetchone()[0]
        assert live() == 1
        sus = op.client.post(f"/platform/organisations/{org_id}/suspension", json=op.step(reason="security incident"))
        assert sus.status_code == 200 and sus.json() == {"sessions_terminated": 1}
        assert live() == 0
        row = stack.su.execute(
            "SELECT status, disabled, status_reason, status_changed_by_operator FROM organisations WHERE org_id = %s",
            (org_id,),
        ).fetchone()
        assert row == ("suspended", True, "security incident", op.operator_id)
        again = op.client.post(f"/platform/organisations/{org_id}/suspension", json=op.step(reason="again"))
        assert again.status_code == 409 and again.json() == {"detail": "organisation_status_unchanged"}
        # reactivation needs a request first, and a DIFFERENT operator
        direct = a1.client.post(f"/platform/organisations/{org_id}/reactivation", json=a1.step(reason="no request yet"))
        assert direct.status_code == 403 and direct.json() == {"detail": "reactivation_needs_request"}
        assert (
            a2.client.post(
                f"/platform/organisations/{org_id}/reactivation-requests", json=a2.step(reason="restore")
            ).status_code
            == 204
        )
        assert (
            a2.client.post(f"/platform/organisations/{org_id}/reactivation", json=a2.step(reason="self")).status_code
            == 403
        )
        done = op.client.post(
            f"/platform/organisations/{org_id}/reactivation", json=op.step(reason="approved by another operator")
        )
        assert (
            done.status_code == 200 and done.json()["status"] == "active"
        )  # this hospital has an active Administrator: it returns to active
        assert live() == 0  # the ended sessions stay ended: people log in again

    def test_a_request_on_an_active_hospital_is_refused(self, stack, cast):
        *_, op = cast
        org_id, _, _ = fresh_org(stack.su, f"Active Hospital {uuid.uuid4().hex[:6]}")
        r = op.client.post(
            f"/platform/organisations/{org_id}/reactivation-requests", json=op.step(reason="not suspended")
        )
        assert r.status_code == 409 and r.json() == {"detail": "organisation_not_suspended"}
        missing = op.client.post(f"/platform/organisations/{uuid.uuid4()}/suspension", json=op.step(reason="nobody"))
        assert missing.status_code == 404

    def test_a_pending_hospital_can_be_suspended_and_returns_to_pending(self, stack, cast):
        a1, a2, op = cast
        org = register(op.client)
        org_id = org["org_id"]
        assert (
            op.client.post(f"/platform/organisations/{org_id}/suspension", json=op.step(reason="on hold")).status_code
            == 200
        )
        assert (
            op.client.post(
                f"/platform/organisations/{org_id}/reactivation-requests", json=op.step(reason="resume")
            ).status_code
            == 204
        )
        done = a1.client.post(f"/platform/organisations/{org_id}/reactivation", json=a1.step(reason="resume"))
        assert done.json()["status"] == "pending"  # never had an administrator: not 'active'


class TestInitialAdministratorInvitations:
    def test_the_token_is_returned_once_and_only_its_hash_is_stored(self, stack, cast, caplog):
        *_, op = cast
        caplog.set_level("DEBUG")
        org = register(op.client)
        url = f"/platform/organisations/{org['org_id']}/initial-administrator-invitations"
        r = op.client.post(url, json=op.step(email="First.Admin@Hospital.test"))
        assert r.status_code == 201, r.text
        body = r.json()
        token = body["activation_token"]
        assert set(body) == {"invitation_id", "expires_at", "activation_token"}
        # stored: the SHA-256 of the 32 raw bytes, nothing else
        stored = stack.su.execute(
            "SELECT token_hash, email FROM staff_invitations WHERE invitation_id = %s", (body["invitation_id"],)
        ).fetchone()
        assert bytes(stored[0]) == lookup_hash(token) and stored[1] == "First.Admin@Hospital.test"
        # no later response, no audit row, no log line contains it or its hash
        outputs = [
            op.client.get(url).text,
            op.client.get(f"/platform/organisations/{org['org_id']}").text,
            op.client.get("/platform/organisations", params={"q": org["name"]}).text,
            op.client.get("/platform/audit", params={"org_id": org["org_id"]}).text,
            json.dumps([[str(c) for c in row] for row in stack.su.execute("SELECT * FROM audit_log").fetchall()]),
            caplog.text,
        ]
        for text in outputs:
            assert (
                token not in text
                and lookup_hash(token).hex() not in text
                and lookup_hash(token).hex().upper() not in text
            )
        # the raw token appears in no column of any platform-visible table
        dump = json.dumps(
            [[str(c) for c in row] for row in stack.su.execute("SELECT * FROM staff_invitations").fetchall()]
        )
        assert token not in dump
        # the authenticator's hash-contract: it resolves, and an unrelated token does not
        assert len(auth_lookup(token)) == 1 and auth_lookup(token)[0][3] == "First.Admin@Hospital.test"
        other_token = "A" * 43
        assert auth_lookup(other_token) == []
        # audit: the inviter is the operator the database bound; the address is recorded as the invitation's, the token never
        row = audit_for(stack.su, "initial_administrator_invited")[-1]
        assert row[2] == op.operator_id and row[3] == "PlatformOperator" and str(row[1]) == org["org_id"]

    def test_one_pending_invitation_per_address_and_other_conflicts(self, stack, cast):
        *_, op = cast
        org = register(op.client)
        url = f"/platform/organisations/{org['org_id']}/initial-administrator-invitations"
        assert op.client.post(url, json=op.step(email="a@hospital.test")).status_code == 201
        dup = op.client.post(url, json=op.step(email="A@Hospital.test"))
        assert dup.status_code == 409 and dup.json() == {"detail": "invitation_already_pending"}
        assert op.client.post(url, json=op.step(email="not an email")).status_code == 422
        assert op.client.post(url, json=op.step(email="b@hospital.test", expires_in_hours=0)).status_code == 422
        assert (
            op.client.post(url, json=op.step(email="b@hospital.test", expires_in_hours=14 * 24 + 1)).status_code == 422
        )
        assert (
            op.client.post(
                f"/platform/organisations/{uuid.uuid4()}/initial-administrator-invitations",
                json=op.step(email="c@h.test"),
            ).status_code
            == 404
        )
        # a hospital that has an active Administrator is not given a second initial administrator
        org_id, _, _ = fresh_org(stack.su, f"Has Admin {uuid.uuid4().hex[:6]}")
        has = op.client.post(
            f"/platform/organisations/{org_id}/initial-administrator-invitations", json=op.step(email="d@hospital.test")
        )
        assert has.status_code == 409 and has.json() == {"detail": "organisation_has_administrator"}

    def test_an_address_that_is_already_a_user_of_the_hospital_is_refused(self, stack, cast):
        *_, op = cast
        org_id, user, _ = fresh_org(stack.su, f"Taken Hospital {uuid.uuid4().hex[:6]}", admin=True)
        email = stack.su.execute("SELECT email FROM users WHERE user_id = %s", (user,)).fetchone()[0]
        stack.su.execute(
            "DELETE FROM role_assignments WHERE user_id = %s", (user,)
        )  # no active administrator any more, the address still exists
        r = op.client.post(
            f"/platform/organisations/{org_id}/initial-administrator-invitations", json=op.step(email=email.upper())
        )
        assert r.status_code == 409 and r.json() == {"detail": "user_email_in_use"}

    def test_a_suspended_hospital_cannot_be_invited(self, stack, cast):
        *_, op = cast
        org = register(op.client)
        assert (
            op.client.post(
                f"/platform/organisations/{org['org_id']}/suspension", json=op.step(reason="hold")
            ).status_code
            == 200
        )
        r = op.client.post(
            f"/platform/organisations/{org['org_id']}/initial-administrator-invitations",
            json=op.step(email="e@hospital.test"),
        )
        assert r.status_code == 409 and r.json() == {"detail": "organisation_suspended"}

    def test_resend_rotates_the_token_and_the_old_one_dies(self, stack, cast):
        *_, op = cast
        org = register(op.client)
        base = f"/platform/organisations/{org['org_id']}/initial-administrator-invitations"
        first = op.client.post(base, json=op.step(email="rot@hospital.test")).json()
        old = first["activation_token"]
        assert len(auth_lookup(old)) == 1
        second = op.client.post(f"{base}/{first['invitation_id']}/resend", json=op.step())
        assert second.status_code == 200, second.text
        new = second.json()["activation_token"]
        assert new != old and second.json()["invitation_id"] == first["invitation_id"]
        assert auth_lookup(old) == [] and len(auth_lookup(new)) == 1
        listed = op.client.get(base).json()
        assert (
            len(listed) == 1
            and listed[0]["resend_count"] == 1
            and old not in json.dumps(listed)
            and new not in json.dumps(listed)
        )
        # an invitation of ANOTHER organisation is not addressable through this one's path
        other = register(op.client)
        wrong = op.client.post(
            f"/platform/organisations/{other['org_id']}/initial-administrator-invitations/{first['invitation_id']}/resend",
            json=op.step(),
        )
        assert wrong.status_code == 404
        # an expired invitation is shown as expired, refused by the authenticator, and revived by a resend
        stack.su.execute(
            "UPDATE staff_invitations SET expires_at = now() - interval '1 minute', last_sent_at = now() - interval '2 days', created_at = now() - interval '2 days' "
            "WHERE invitation_id = %s",
            (first["invitation_id"],),
        )
        assert op.client.get(base).json()[0]["state"] == "expired" and auth_lookup(new) == []
        revived = op.client.post(f"{base}/{first['invitation_id']}/resend", json=op.step(expires_in_hours=24))
        assert revived.status_code == 200 and len(auth_lookup(revived.json()["activation_token"])) == 1

    def test_revocation_kills_the_token_and_cannot_be_repeated(self, stack, cast):
        *_, op = cast
        org = register(op.client)
        base = f"/platform/organisations/{org['org_id']}/initial-administrator-invitations"
        inv = op.client.post(base, json=op.step(email="rev@hospital.test")).json()
        assert len(auth_lookup(inv["activation_token"])) == 1
        assert op.client.post(f"{base}/{inv['invitation_id']}/revocation").status_code == 204
        assert auth_lookup(inv["activation_token"]) == []
        again = op.client.post(f"{base}/{inv['invitation_id']}/revocation")
        assert again.status_code == 409 and again.json() == {"detail": "invitation_not_open"}
        resend = op.client.post(f"{base}/{inv['invitation_id']}/resend", json=op.step())
        assert resend.status_code == 409 and resend.json() == {"detail": "invitation_not_open"}
        assert op.client.get(base).json()[0]["state"] == "revoked"
        # a new invitation for the same address is possible again
        assert op.client.post(base, json=op.step(email="rev@hospital.test")).status_code == 201
        unknown = op.client.post(f"{base}/{uuid.uuid4()}/revocation")
        assert unknown.status_code == 404


class TestAuditCarriesEveryStateChangeAndNoSecret:
    def test_every_state_change_through_the_api_writes_exactly_one_operator_row(self, stack, cast):
        a1, a2, op = cast
        org = register(op.client, "Audit Walk Hospital")
        org_id = org["org_id"]
        base = f"/platform/organisations/{org_id}"
        steps = [
            (
                "organisation_profile_updated",
                lambda: op.client.patch(base, json={"city": "Walk", "expected_updated_at": org["updated_at"]}),
            ),
            (
                "initial_administrator_invited",
                lambda: op.client.post(f"{base}/initial-administrator-invitations", json=op.step(email="w@h.test")),
            ),
            ("organisation_suspended", lambda: op.client.post(f"{base}/suspension", json=op.step(reason="walk"))),
            (
                "organisation_reactivation_requested",
                lambda: op.client.post(f"{base}/reactivation-requests", json=op.step(reason="walk")),
            ),
            ("organisation_reactivated", lambda: a1.client.post(f"{base}/reactivation", json=a1.step(reason="walk"))),
        ]
        for action, call in steps:
            marker = last_log_id(stack.su)
            response = call()
            assert response.status_code in (200, 201, 204), (action, response.text)
            rows = [r for r in audit_for(stack.su, since=marker) if r[4] == action]
            assert len(rows) == 1, (action, [r[4] for r in audit_for(stack.su, since=marker)])
            assert str(rows[0][1]) == org_id and rows[0][3] == "PlatformOperator" and rows[0][7] == "success"
        invitations = op.client.get(f"{base}/initial-administrator-invitations").json()
        marker = last_log_id(stack.su)
        assert (
            op.client.post(
                f"{base}/initial-administrator-invitations/{invitations[0]['invitation_id']}/revocation"
            ).status_code
            == 204
        )
        assert [r[4] for r in audit_for(stack.su, since=marker)] == ["invitation_revoked"]

    def test_no_audit_detail_anywhere_carries_a_secret(self, stack, cast):
        def walk(value, path=""):
            if isinstance(value, dict):
                for key, inner in value.items():
                    assert not FORBIDDEN_KEY.search(key), (path, key)
                    yield from walk(inner, f"{path}.{key}")
            elif isinstance(value, list):
                for inner in value:
                    yield from walk(inner, path)
            else:
                yield value

        rows = stack.su.execute(
            "SELECT details FROM audit_log WHERE actor_role IN ('PlatformOperator', 'PlatformBootstrap')"
        ).fetchall()
        assert len(rows) > 30
        for (details,) in rows:
            for leaf in walk(details):
                assert not (isinstance(leaf, str) and re.fullmatch(r"[A-Za-z0-9_-]{43}", leaf)), (
                    "a 43-character token-shaped value in an audit row"
                )
                assert not (isinstance(leaf, str) and leaf.startswith("$2")), "a bcrypt hash in an audit row"

    def test_the_platform_reads_only_operator_origin_rows_and_pages_newest_first(self, stack, cast):
        *_, op = cast
        stack.su.execute(
            "INSERT INTO audit_log (org_id, \"timestamp\", actor_role, action, outcome, details) VALUES (NULL, now(), 'Administrator', 'tenant_only_event', 'success', '{}')"
        )
        everything = op.client.get("/platform/audit", params={"limit": 500}).json()["items"]
        assert everything and {i["actor_role"] for i in everything} <= {"PlatformOperator", "PlatformBootstrap"}
        assert "tenant_only_event" not in {i["action"] for i in everything}
        ids = [i["log_id"] for i in everything]
        assert ids == sorted(ids, reverse=True)
        page = op.client.get("/platform/audit", params={"limit": 5}).json()
        assert len(page["items"]) == 5 and page["next_before_log_id"] == page["items"][-1]["log_id"]
        nxt = op.client.get("/platform/audit", params={"limit": 5, "before_log_id": page["next_before_log_id"]}).json()
        assert nxt["items"][0]["log_id"] < page["items"][-1]["log_id"]
        assert {
            i["action"]
            for i in op.client.get("/platform/audit", params={"action": "organisation_registered"}).json()["items"]
        } == {"organisation_registered"}
        assert op.client.get("/platform/audit", params={"action": "x; drop table"}).status_code == 422
        assert op.client.get("/platform/audit", params={"limit": 501}).status_code == 422
        # the operator-facing row shows who acted by e-mail, never a credential
        sample = everything[0]
        assert set(sample) == {
            "log_id",
            "org_id",
            "user_id",
            "timestamp",
            "actor_role",
            "action",
            "resource_type",
            "resource_id",
            "outcome",
            "details",
            "ip_address",
            "operator_email",
        }
