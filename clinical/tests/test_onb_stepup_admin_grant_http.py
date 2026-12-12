"""
WP9 (final engineering freeze, founder decision 2026-11-29), over HTTP against the REAL app and a REAL scratch PostgreSQL: the fresh second-factor step-up (D5)
now gates EVERY grant of the Administrator role (`POST /admin/users/{id}/roles`, and `POST /admin/invitations` whose `roles` include Administrator) and the
RESEND of a password-reset invitation (`POST /admin/invitations/{id}/resend`). The creation of a password-reset invitation, the Approver grant and the
Administrator revocation stay gated; ordinary acts are not newly gated.

THE HTTP LAYER HOLDS NO LIST OF WHICH ACTS NEED A CODE: every refusal below is the one the existing step-up acts give (403 `{"detail": "step_up_failed"}`), raised by
the data layer. The ticket never reaches a client (the body carries a `totp_code`, never a ticket). The audit rows are read from `audit_log`. Default, bound and
bound+MFA modes.
"""

from __future__ import annotations

import uuid

import pytest

from clinical.tests.onb_http_support import (  # noqa: F401  (fixtures)
    Hospital,
    activate,
    app_env,
    env,
    logged_in,
    make_client,
    operator,
    pair,
    step_up,
)

# ruff: noqa: F811  (the repo idiom: fixtures are imported by name and requested by parameter)

pytestmark = [pytest.mark.password_policy, pytest.mark.mandatory_mfa]

STEP_UP_FAILED = (403, b'{"detail":"step_up_failed"}')
NOT_FOUND = (404, b'{"detail":"Not found."}')


@pytest.fixture()
def hospital(env):
    return Hospital(env)


@pytest.fixture()
def admin(env, hospital, make_client):
    return logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)


def _roles(admin_client, user_id) -> list[str]:
    profile = admin_client.get(f"/admin/users/{user_id}")
    assert profile.status_code == 200, profile.text
    return sorted(r["role"] for r in profile.json()["roles"])


def _code(env, hospital) -> str:
    return step_up(env, hospital.admin, hospital.admin_secret)


def _reset_invitation(env, hospital, admin, user) -> dict:
    created = admin.post(f"/admin/users/{user}/password-reset-invitation", json={"totp_code": _code(env, hospital)})
    assert created.status_code == 201, created.text
    return created.json()


class TestAdministratorGrantByTheRoleRoute:
    def test_without_a_code_or_with_a_wrong_one_it_is_refused_and_with_a_good_one_granted(self, env, hospital, admin):
        user, _e, _s = env.user(hospital.org)
        since = env.last_log()
        without = admin.post(f"/admin/users/{user}/roles", json={"role": "Administrator"})
        assert pair(without) == STEP_UP_FAILED
        wrong = admin.post(f"/admin/users/{user}/roles", json={"role": "Administrator", "totp_code": "000000"})
        assert pair(wrong) == STEP_UP_FAILED
        assert _roles(admin, user) == []
        good = admin.post(f"/admin/users/{user}/roles", json={"role": "Administrator", "totp_code": _code(env, hospital)})
        assert good.status_code == 201, good.text
        assert _roles(admin, user) == ["Administrator"]
        verified = env.audit(hospital.org, "admin_step_up_verified", since)
        assert len(verified) == 1 and verified[0][5]["act"] == "administrator_grant" and verified[0][5]["target_id"] == str(user)
        reasons = [r[5]["reason"] for r in env.audit(hospital.org, "admin_step_up_refused", since)]
        assert sorted(reasons) == ["invalid_code", "ticket_missing"]
        assert env.audit_exposes("000000") == []

    def test_a_replayed_code_is_the_same_refusal(self, env, hospital, admin):
        first, _e, _s = env.user(hospital.org)
        second, _e2, _s2 = env.user(hospital.org)
        code = _code(env, hospital)
        assert admin.post(f"/admin/users/{first}/roles", json={"role": "Administrator", "totp_code": code}).status_code == 201
        replay = admin.post(f"/admin/users/{second}/roles", json={"role": "Administrator", "totp_code": code})
        assert pair(replay) == STEP_UP_FAILED
        assert _roles(admin, second) == []

    def test_somebody_elses_code_is_the_same_refusal(self, env, hospital, admin):
        user, _e, _s = env.user(hospital.org)
        _other, _e2, other_secret = env.user(hospital.org, roles=("Administrator",))
        other_id = env.scalar("SELECT user_id FROM users WHERE org_id = %s AND email = %s", (hospital.org, _e2))
        code = step_up(env, other_id, other_secret)
        assert pair(admin.post(f"/admin/users/{user}/roles", json={"role": "Administrator", "totp_code": code})) == STEP_UP_FAILED
        assert _roles(admin, user) == []

    def test_a_valid_code_does_not_reach_across_organisations(self, env, hospital, admin):
        other = Hospital(env)
        foreign, _e, _s = env.user(other.org)
        r = admin.post(f"/admin/users/{foreign}/roles", json={"role": "Administrator", "totp_code": _code(env, hospital)})
        assert pair(r) == NOT_FOUND
        assert env.scalar("SELECT count(*) FROM role_assignments WHERE user_id = %s", (foreign,)) == 0

    def test_ordinary_roles_and_the_approver_rules_are_unchanged(self, env, hospital, admin):
        user, _e, _s = env.user(hospital.org)
        assert admin.post(f"/admin/users/{user}/roles", json={"role": "Orderer"}).status_code == 201
        assert pair(admin.post(f"/admin/users/{user}/roles", json={"role": "Approver", "basis": "b"})) == STEP_UP_FAILED
        self_grant = admin.post(
            f"/admin/users/{hospital.admin}/roles",
            json={"role": "Approver", "basis": "b", "totp_code": _code(env, hospital)},
        )
        assert self_grant.status_code == 403 and "cannot grant themselves" in self_grant.json()["detail"]

    def test_the_revocation_of_administrator_is_still_gated_and_the_last_one_still_protected(self, env, hospital, admin):
        second, _e, _s = env.user(hospital.org, roles=("Administrator",))
        assert pair(admin.delete(f"/admin/users/{second}/roles/Administrator")) == STEP_UP_FAILED
        done = admin.request("DELETE", f"/admin/users/{second}/roles/Administrator", json={"totp_code": _code(env, hospital)})
        assert (done.status_code, done.json()) == (200, {"revoked": 1})
        last = admin.request("DELETE", f"/admin/users/{hospital.admin}/roles/Administrator", json={"totp_code": _code(env, hospital)})
        assert (last.status_code, last.json()) == (409, {"detail": "last_administrator"})


class TestAdministratorInvitationOverHttp:
    PAYLOAD = {"email": "new.admin@hospital.test", "roles": ["Administrator"]}

    def test_without_a_code_or_with_a_wrong_one_it_is_refused_and_with_a_good_one_issued(self, env, hospital, admin, make_client):
        assert pair(admin.post("/admin/invitations", json=self.PAYLOAD)) == STEP_UP_FAILED
        assert pair(admin.post("/admin/invitations", json={**self.PAYLOAD, "totp_code": "000000"})) == STEP_UP_FAILED
        assert env.scalar("SELECT count(*) FROM staff_invitations WHERE org_id = %s", (hospital.org,)) == 0
        since = env.last_log()
        good = admin.post("/admin/invitations", json={**self.PAYLOAD, "totp_code": _code(env, hospital)})
        assert good.status_code == 201, good.text
        verified = env.audit(hospital.org, "admin_step_up_verified", since)
        assert len(verified) == 1
        assert verified[0][5]["target_kind"] == "invitation" and verified[0][5]["target_id"] == good.json()["invitation_id"]
        assert good.json()["activation_token"] not in env.whole_audit_text()
        # the person who activates becomes an Administrator: the grant the step-up was for
        person = make_client()
        assert activate(env, person, good.json()["activation_token"])[0].status_code == 204
        assert _roles(admin, person.get("/auth/me").json()["user_id"]) == ["Administrator"]

    def test_a_replayed_code_and_administrator_with_approver(self, env, hospital, admin):
        code = _code(env, hospital)
        assert admin.post("/admin/invitations", json={**self.PAYLOAD, "totp_code": code}).status_code == 201
        replay = admin.post("/admin/invitations", json={"email": "x@hospital.test", "roles": ["Administrator"], "totp_code": code})
        assert pair(replay) == STEP_UP_FAILED
        both = {"email": "both@hospital.test", "roles": ["Administrator", "Approver"], "approver_basis": "Consultant geneticist, licence 7"}
        assert pair(admin.post("/admin/invitations", json=both)) == STEP_UP_FAILED
        assert admin.post("/admin/invitations", json={**both, "totp_code": _code(env, hospital)}).status_code == 201

    def test_other_invitations_are_not_newly_gated(self, env, hospital, admin):
        since = env.last_log()
        for index, roles in enumerate(([], ["Interpreter"], ["Orderer", "Auditor"])):
            r = admin.post("/admin/invitations", json={"email": f"p{index}@hospital.test", "roles": roles})
            assert r.status_code == 201, r.text
        assert env.audit(hospital.org, "admin_step_up_verified", since) == [] and env.audit(hospital.org, "admin_step_up_refused", since) == []


class TestPasswordResetResendOverHttp:
    def test_the_creation_is_still_gated_and_the_resend_now_is_too(self, env, hospital, admin):
        user, _e, _s = env.user(hospital.org)
        assert pair(admin.post(f"/admin/users/{user}/password-reset-invitation")) == STEP_UP_FAILED
        created = _reset_invitation(env, hospital, admin, user)
        invitation = created["invitation_id"]
        since = env.last_log()
        without = admin.post(f"/admin/invitations/{invitation}/resend")
        assert pair(without) == STEP_UP_FAILED
        wrong = admin.post(f"/admin/invitations/{invitation}/resend", json={"totp_code": "000000"})
        assert pair(wrong) == STEP_UP_FAILED
        assert env.scalar("SELECT resend_count FROM staff_invitations WHERE invitation_id = %s", (uuid.UUID(invitation),)) == 0
        good = admin.post(f"/admin/invitations/{invitation}/resend", json={"totp_code": _code(env, hospital)})
        assert good.status_code == 200, good.text
        assert good.json()["activation_token"] != created["activation_token"] and good.headers["cache-control"] == "no-store"
        verified = env.audit(hospital.org, "admin_step_up_verified", since)
        assert len(verified) == 1 and verified[0][5]["act"] == "privileged_invitation_resend" and verified[0][5]["target_id"] == invitation
        assert sorted(r[5]["reason"] for r in env.audit(hospital.org, "admin_step_up_refused", since)) == ["invalid_code", "ticket_missing"]
        assert good.json()["activation_token"] not in env.whole_audit_text()

    def test_a_replayed_code_is_the_same_refusal(self, env, hospital, admin):
        first, _e, _s = env.user(hospital.org)
        second, _e2, _s2 = env.user(hospital.org)
        one = _reset_invitation(env, hospital, admin, first)
        two = _reset_invitation(env, hospital, admin, second)
        code = _code(env, hospital)
        assert admin.post(f"/admin/invitations/{one['invitation_id']}/resend", json={"totp_code": code}).status_code == 200
        assert pair(admin.post(f"/admin/invitations/{two['invitation_id']}/resend", json={"totp_code": code})) == STEP_UP_FAILED

    def test_an_ordinary_resend_is_not_newly_gated(self, env, hospital, admin):
        first = admin.post("/admin/invitations", json={"email": "rot@hospital.test", "roles": ["Orderer"]}).json()
        since = env.last_log()
        resent = admin.post(f"/admin/invitations/{first['invitation_id']}/resend")
        assert resent.status_code == 200 and resent.json()["activation_token"] != first["activation_token"]
        assert env.audit(hospital.org, "admin_step_up_verified", since) == []

    def test_another_organisations_invitation_is_the_same_404(self, env, hospital, admin):
        other = Hospital(env)
        user, _e, _s = env.user(other.org)
        foreign = env.dao.invite_password_reset(other.session, user, other.ticket("password_reset_invite", str(user)))
        for body in (None, {"totp_code": _code(env, hospital)}):
            r = admin.post(f"/admin/invitations/{foreign.invitation_id}/resend", **({"json": body} if body else {}))
            assert pair(r) == NOT_FOUND


class TestTheActivityViewShowsTheStepUpWithoutASecret:
    def test_the_administrator_reads_who_confirmed_what(self, env, hospital, admin):
        user, _e, _s = env.user(hospital.org)
        admin.post(f"/admin/users/{user}/roles", json={"role": "Administrator"})
        admin.post(f"/admin/users/{user}/roles", json={"role": "Administrator", "totp_code": _code(env, hospital)})
        activity = admin.get("/admin/activity", params={"action": ["admin_step_up_verified", "admin_step_up_refused"]})
        assert activity.status_code == 200, activity.text
        text = activity.text
        assert "admin_step_up_verified" in text and "admin_step_up_refused" in text
        assert '"step_up_ref"' not in text and "totp" not in text
