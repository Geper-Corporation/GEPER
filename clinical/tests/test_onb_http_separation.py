"""
HOSPITAL ONBOARDING, WP4 (HTTP, migration 0024): SCENARIO E -- INTERPRETER / APPROVER SEPARATION over HTTP, on accounts that exist only because an Administrator invited
them and they activated themselves, against the REAL report chain (the phase-6 world: test, patient, consent, order, sample, run, VCF, interpretation; nothing mocked).

  * an invited Interpreter cannot approve (403, the report is untouched);
  * an Administrator cannot grant themselves Approver over HTTP, even with a valid fresh code (403 naming the rule), and cannot grant it to anyone WITHOUT a fresh code (403
    `step_up_failed`) or with a code that is not theirs / is wrong / was already used;
  * a person invited with BOTH Interpreter and Approver (the Approver part confirmed by the Administrator's fresh code) cannot approve a report they prepared (403, the report
    stays `under_review`), and a separately invited Approver can (204, and the row names THEM);
  * no cross-organisation assignment is possible and an invitation cannot carry `System`.

This file builds its own database per test (the phase-6 fixtures rebuild the schema), so it never shares one with the scratch-world fixtures of the other `test_onb_http_*` files.
"""

from __future__ import annotations

import pytest

from clinical.report_binding import document_binding_sha256
from clinical.tests.onb_http_support import (  # noqa: F401  (fixtures)
    COOKIE,
    GOOD_PASSWORD,
    IP,
    activate,
    app_env,
    make_client,
    pair,
)
from clinical.tests.onb_stepup_support import enable_step_up, fresh_code
from clinical.tests.test_phase_6_approval_release import (  # noqa: F401  (fixtures)
    conn,
    dao,
    interp_a,
    org_a,
    org_b,
    session_a,
)

# ruff: noqa: F811

# (no AUTH-14 / AUTH-15 markers: the phase-6 world builds its users with the throw-away password "password" and no factor, which the production policies refuse; both
# policies are proved over HTTP in test_onb_http_activation.py, and everything this file ASSERTS about runs on people who activated with a real factor)

BASIS = "Board-certified clinical geneticist, licence #E-001"
DOCUMENT_HASH = document_binding_sha256({"variants": []})  # the phase-6 interpretation's run document


class World:
    """The phase-6 Administrator with a real factor, logged in over HTTP, and the helpers to invite and activate people."""

    def __init__(self, monkeypatch, conn, dao, session_a, make_client) -> None:
        self.conn, self.dao, self.make_client = conn, dao, make_client
        self.admin_user = session_a.user_id
        self.secret = enable_step_up(monkeypatch, conn, session_a.user_id)
        self.admin = make_client()
        conn.execute("UPDATE users SET totp_last_used_step = NULL WHERE user_id = %s", (self.admin_user,))
        conn.commit()
        import pyotp

        r = self.admin.post(
            "/auth/login",
            json={"email": "admin@org-a.test", "password": "password", "totp_code": pyotp.TOTP(self.secret).now()},
        )
        assert r.status_code == 204, r.text

    def code(self) -> str:
        return fresh_code(self.admin_user, self.secret)

    def invite(self, email, roles, **extra):
        body = {"email": email, "roles": roles, **extra}
        if "Approver" in roles:
            body.update(approver_basis=BASIS, totp_code=self.code())
        r = self.admin.post("/admin/invitations", json=body)
        assert r.status_code == 201, r.text
        return r.json()["activation_token"]

    def person(self, email, roles):
        """Invite, then the PERSON activates over HTTP. Returns an HTTP client holding their session."""
        client = self.make_client()
        complete, _secret, _begin = activate(
            _ClockOnly(self), client, self.invite(email, roles), GOOD_PASSWORD, "Invited Person"
        )
        assert complete.status_code == 204, complete.text
        return client

    def report(self, interp_a, preparer_client):
        """A draft report created by the Administrator (data layer), then the PREPARER records the concurrence and submits it over HTTP."""
        report = self.dao.create_report(self._admin_session, interp_a)
        concurrence = preparer_client.post(
            f"/review/reports/{report}/concurrence",
            json={"interpretation_id": str(interp_a), "reason": "Reviewed the findings and concur."},
        )
        assert concurrence.status_code == 201, concurrence.text
        submitted = preparer_client.post(f"/review/reports/{report}/submission")
        assert submitted.status_code == 204, submitted.text
        return report

    def state(self, report):
        row = self.conn.execute("SELECT state, approver_id FROM reports WHERE id = %s", (report,)).fetchone()
        self.conn.rollback()
        return row


class _ClockOnly:
    """`activate()` needs only the data layer's clock to compute the first authenticator code."""

    def __init__(self, world: World) -> None:
        self.dao = world.dao


@pytest.fixture()
def world(app_env, monkeypatch, conn, dao, session_a, make_client):
    w = World(monkeypatch, conn, dao, session_a, make_client)
    w._admin_session = session_a
    return w


def test_an_invited_interpreter_cannot_approve_and_the_report_is_untouched(world, interp_a):
    interpreter = world.person("interp@org-a.test", ["Interpreter"])
    report = world.report(interp_a, interpreter)
    refused = interpreter.post(f"/review/reports/{report}/approval", json={"document_sha256": DOCUMENT_HASH})
    assert pair(refused) == (403, b'{"detail":"Not permitted."}')
    assert world.state(report) == ("under_review", None)


def test_an_administrator_cannot_grant_themselves_approver_with_or_without_a_code(world):
    me = world.admin_user
    with_code = world.admin.post(
        f"/admin/users/{me}/roles", json={"role": "Approver", "basis": BASIS, "totp_code": world.code()}
    )
    assert with_code.status_code == 403 and "cannot grant themselves" in with_code.json()["detail"], with_code.text
    without = world.admin.post(f"/admin/users/{me}/roles", json={"role": "Approver", "basis": BASIS})
    assert pair(without) == (403, b'{"detail":"step_up_failed"}')
    roles = world.conn.execute(
        "SELECT role FROM role_assignments WHERE user_id = %s AND revoked_at IS NULL", (me,)
    ).fetchall()
    world.conn.rollback()
    assert "Approver" not in {r[0] for r in roles}


def test_an_approver_grant_needs_a_fresh_code_that_is_the_callers_own_and_unspent(world, org_a):
    person = world.person("someone@org-a.test", ["Orderer"])
    target = person.get("/auth/me").json()["user_id"]
    for body in (
        {"role": "Approver", "basis": BASIS},  # no code
        {"role": "Approver", "basis": BASIS, "totp_code": "000000"},  # wrong code
        {"role": "Approver", "basis": BASIS, "totp_code": ""},
    ):
        assert pair(world.admin.post(f"/admin/users/{target}/roles", json=body)) == (
            403,
            b'{"detail":"step_up_failed"}',
        )
    code = world.code()
    ok = world.admin.post(f"/admin/users/{target}/roles", json={"role": "Approver", "basis": BASIS, "totp_code": code})
    assert ok.status_code == 201, ok.text
    # the SAME code cannot be spent again (single use per authenticator step)
    again = world.admin.post(
        f"/admin/users/{target}/roles", json={"role": "Approver", "basis": BASIS, "totp_code": code}
    )
    assert pair(again) == (403, b'{"detail":"step_up_failed"}')


def test_a_person_holding_both_roles_cannot_approve_what_they_prepared_and_another_approver_can(world, interp_a):
    both = world.person("both@org-a.test", ["Interpreter", "Approver"])
    report = world.report(interp_a, both)
    refused = both.post(f"/review/reports/{report}/approval", json={"document_sha256": DOCUMENT_HASH})
    assert refused.status_code == 403 and "prepared it" in refused.json()["detail"], refused.text
    assert world.state(report) == ("under_review", None)

    approver = world.person("approver@org-a.test", ["Approver"])
    digest = approver.get(f"/review/reports/{report}/document").json()["claims_digest"]
    done = approver.post(
        f"/review/reports/{report}/approval", json={"document_sha256": DOCUMENT_HASH, "claims_digest": digest}
    )
    assert done.status_code == 204, done.text
    state, approver_id = world.state(report)
    assert state == "approved" and str(approver_id) == approver.get("/auth/me").json()["user_id"]
    # the Administrator who invited them holds neither role and cannot approve anything
    assert (
        world.admin.post(f"/review/reports/{report}/approval", json={"document_sha256": DOCUMENT_HASH}).status_code
        == 403
    )


def test_the_approver_invitation_itself_needs_the_basis_and_the_code_and_system_cannot_be_invited(world):
    no_code = world.admin.post(
        "/admin/invitations", json={"email": "a1@org-a.test", "roles": ["Approver"], "approver_basis": BASIS}
    )
    assert pair(no_code) == (403, b'{"detail":"step_up_failed"}')
    no_basis = world.admin.post(
        "/admin/invitations", json={"email": "a2@org-a.test", "roles": ["Approver"], "totp_code": world.code()}
    )
    assert no_basis.status_code == 422 and no_basis.json() == {"detail": "approver_basis_required"}
    system = world.admin.post("/admin/invitations", json={"email": "a3@org-a.test", "roles": ["System"]})
    assert system.status_code == 422 and system.json() == {"detail": "invalid_role"}
    assert world.conn.execute("SELECT count(*) FROM staff_invitations").fetchone()[0] == 0
    world.conn.rollback()


def test_no_role_can_be_assigned_across_organisations(world, org_b, dao, conn):
    foreign = dao.create_user(org_b, "foreign@org-b.test", "password")
    conn.commit()
    for role, extra in (("Orderer", {}), ("Approver", {"basis": BASIS, "totp_code": world.code()})):
        r = world.admin.post(f"/admin/users/{foreign}/roles", json={"role": role, **extra})
        assert pair(r) == (404, b'{"detail":"Not found."}'), (role, r.text)
        # (a fresh code for the second attempt: the first spent none, but be explicit that the refusal is the target's, not the code's)
    n = conn.execute("SELECT count(*) FROM role_assignments WHERE user_id = %s", (foreign,)).fetchone()[0]
    conn.rollback()
    assert n == 0
