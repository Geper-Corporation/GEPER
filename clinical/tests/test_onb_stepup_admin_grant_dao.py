"""
WP9 (final engineering freeze, founder decision 2026-11-29): THE FRESH SECOND-FACTOR STEP-UP (design D5) NOW ALSO GATES

  (a) EVERY grant of the Administrator role to anyone: the role method (`assign_role_confirmed`; the plain `assign_role` can no longer grant it at all) and a
      tenant staff invitation whose proposed roles include Administrator (ticket purpose `administrator_grant`);
  (b) the RESEND (rotation) of a password-reset invitation (ticket purpose `privileged_invitation_resend`, target = the invitation id), and, as the same act in
      substance, the resend of a pending invitation that proposes Administrator (a new token is a new credential for an Administrator grant).

THE DATA LAYER DECIDES (the HTTP layer holds no list of which acts need a code). Each ticket is bound to the actor, the organisation, the ACT and the TARGET,
expires after `STEP_UP_TICKET_SECONDS`, and is SINGLE USE (the act that spends it records the ticket's random reference in its own audit row).

AUDIT, read for real from `audit_log`: a successful step-up-gated act writes `admin_step_up_verified` in the act's own transaction (the act, the target's kind and
id, the outcome, the ticket's random reference; NEVER a code, a ticket or any secret); a refused step-up writes `admin_step_up_refused` (the same fields and a
fixed reason word).

Real PostgreSQL, the real `DataAccess`; the SAME file runs in the default mode and under the bound-role harness (`CLINICAL_TEST_BOUND_ROLES=1`, `_MFA=1`).
"""

from __future__ import annotations

import re
import uuid

import pytest

import clinical.data_access as da
from clinical.data_access import (
    ADMIN_ACTIVITY_ACTIONS,
    ADMIN_STEP_UP_ACTIVITY_DETAIL_KEYS,
    LastAdministratorError,
    NotFoundError,
    SelfRoleGrantError,
    StepUpVerificationError,
)
from clinical.tests.onb_dao_support import Hospital, env, hospital, two_hospitals  # noqa: F401  (fixtures and helpers)

# ruff: noqa: F811

BASIS = "Consultant clinical geneticist, licence B-4411"
REF = re.compile(r"^[0-9a-f]{32}$")


def _roles(env, session, user_id):
    return sorted(r.role for r in env.dao.get_user_roles(session, user_id))


def _count_admin_rows(env, user_id) -> int:
    return env.scalar(
        "SELECT count(*) FROM role_assignments WHERE user_id = %s AND role = 'Administrator' AND revoked_at IS NULL", (user_id,)
    )


def _verified(env, org, since=0):
    return env.audit(org, "admin_step_up_verified", since)


def _refused(env, org, since=0):
    return env.audit(org, "admin_step_up_refused", since)


def _reset_invitation(env, hospital, person):
    """A password-reset invitation for `person`, created the one allowed way (with its own ticket). Returns the InvitationIssued."""
    return env.dao.invite_password_reset(hospital.session, person, hospital.ticket("password_reset_invite", str(person)))


# ═══ (a1) the role method ═══════════════════════════════════════════════════════════════════════════════════════════════════


class TestAdministratorGrantByAssign:
    def test_with_a_fresh_code_it_is_granted_and_the_step_up_is_audited_in_the_same_transaction(self, env, hospital):
        person, _, _, _ = hospital.staff("Interpreter")
        since = env.last_log()
        ticket = hospital.ticket("administrator_grant", str(person))
        assignment = env.dao.assign_role_confirmed(hospital.session, person, "Administrator", None, ticket)
        assert isinstance(assignment, uuid.UUID)
        assert _roles(env, hospital.session, person) == ["Administrator", "Interpreter"]
        assert env.scalar("SELECT assigned_by FROM role_assignments WHERE assignment_id = %s", (assignment,)) == hospital.admin
        # the act's own row (unchanged) AND the step-up row, both there, one each
        assert len(env.audit(hospital.org, "role_assigned", since)) == 1
        rows = _verified(env, hospital.org, since)
        assert len(rows) == 1
        _, actor, actor_role, outcome, resource_id, details = rows[0]
        assert (actor, actor_role, outcome, resource_id) == (hospital.admin, "Administrator", "success", str(person))
        ref = details.pop("step_up_ref")
        assert REF.match(ref)
        assert details == {
            "act": "administrator_grant",
            "target_kind": "user",
            "target_id": str(person),
            "outcome": "verified",
            "role": "Administrator",
        }
        # same transaction: the two rows were committed together with the grant (nothing of either is left if the act is rolled back: see the next class)
        assert env.scalar(
            "SELECT count(*) FROM audit_log WHERE org_id = %s AND log_id > %s AND action IN ('role_assigned', 'admin_step_up_verified')",
            (hospital.org, since),
        ) == 2

    def test_the_audit_rows_name_no_code_ticket_or_secret(self, env, hospital):
        person, _, _, _ = hospital.staff()
        env.clear_replay_guard(hospital.admin)
        code = env.code(hospital.admin_secret)
        ticket = env.dao.issue_admin_step_up(hospital.session, code, "administrator_grant", str(person))
        env.dao.assign_role_confirmed(hospital.session, person, "Administrator", None, ticket)
        with pytest.raises(StepUpVerificationError):  # a refusal too: the same ticket again
            env.dao.assign_role_confirmed(hospital.session, person, "Administrator", None, ticket)
        everything = env.whole_audit_text()
        assert ticket not in everything and code not in everything and hospital.admin_secret not in everything
        for row in _verified(env, hospital.org) + _refused(env, hospital.org):  # no KEY names a secret (the one reference key is `step_up_ref`, a random id)
            assert not [k for k in row[5] if re.search(r"ticket|token|secret|passw|hash|totp|code", k)], row[5]

    def test_without_a_ticket_it_is_refused_changes_nothing_and_the_refusal_is_audited(self, env, hospital):
        person, _, _, _ = hospital.staff("Interpreter")
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.assign_role_confirmed(hospital.session, person, "Administrator", None, None)
        assert _roles(env, hospital.session, person) == ["Interpreter"]
        assert _verified(env, hospital.org, since) == []
        refused = _refused(env, hospital.org, since)
        assert len(refused) == 1
        _, actor, actor_role, outcome, resource_id, details = refused[0]
        assert (actor, actor_role, outcome, resource_id) == (hospital.admin, "Administrator", "denied", str(person))
        assert details == {
            "act": "administrator_grant",
            "target_kind": "user",
            "target_id": str(person),
            "outcome": "refused",
            "reason": "ticket_missing",
        }
        # the act's own refusal row (a `denied` role_assigned) is still written, as for every refused act
        assert any(r[3] == "denied" for r in env.audit(hospital.org, "role_assigned", since))

    @pytest.mark.parametrize("bad", ["", "x" * 10, "x" * 9000, 12345, b"bytes"])
    def test_a_malformed_ticket_is_the_same_refusal(self, env, hospital, bad):
        person, _, _, _ = hospital.staff()
        with pytest.raises(StepUpVerificationError):
            env.dao.assign_role_confirmed(hospital.session, person, "Administrator", None, bad)
        assert "Administrator" not in _roles(env, hospital.session, person)

    def test_a_wrong_code_cannot_obtain_a_ticket_and_is_audited_with_its_act(self, env, hospital):
        person, _, _, _ = hospital.staff()
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.issue_admin_step_up(hospital.session, "000000", "administrator_grant", str(person))
        refused = _refused(env, hospital.org, since)
        assert len(refused) == 1 and refused[0][5]["reason"] == "invalid_code"
        assert refused[0][5]["act"] == "administrator_grant" and refused[0][5]["target_id"] == str(person)
        assert env.audit_exposes("000000") == []
        # the existing code-check row is unchanged: a reason and nothing else
        failed = env.audit(hospital.org, "mfa_step_up_failed", since)
        assert failed and all(set(r[5]) == {"reason"} for r in failed)

    def test_a_replayed_code_cannot_obtain_a_second_ticket(self, env, hospital):
        person, _, _, _ = hospital.staff()
        env.clear_replay_guard(hospital.admin)
        code = env.code(hospital.admin_secret)
        assert env.dao.issue_admin_step_up(hospital.session, code, "administrator_grant", str(person))
        with pytest.raises(StepUpVerificationError):
            env.dao.issue_admin_step_up(hospital.session, code, "administrator_grant", str(person))
        assert _refused(env, hospital.org)[-1][5]["reason"] == "replayed_code"

    def test_a_replayed_ticket_is_refused_and_grants_nothing_twice(self, env, hospital):
        person, _, _, _ = hospital.staff()
        ticket = hospital.ticket("administrator_grant", str(person))
        env.dao.assign_role_confirmed(hospital.session, person, "Administrator", None, ticket)
        assert _count_admin_rows(env, person) == 1
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.assign_role_confirmed(hospital.session, person, "Administrator", None, ticket)
        assert _count_admin_rows(env, person) == 1
        assert [r[5]["reason"] for r in _refused(env, hospital.org, since)] == ["ticket_replayed"]
        assert _verified(env, hospital.org, since) == []

    def test_a_ticket_for_another_target_is_refused(self, env, hospital):
        person, _, _, _ = hospital.staff()
        other, _, _, _ = hospital.staff()
        ticket = hospital.ticket("administrator_grant", str(other))
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.assign_role_confirmed(hospital.session, person, "Administrator", None, ticket)
        assert "Administrator" not in _roles(env, hospital.session, person)
        assert [r[5]["reason"] for r in _refused(env, hospital.org, since)] == ["ticket_wrong_target"]
        # ... and the ticket was not spent by the refusal: it still serves the person it was issued for
        env.dao.assign_role_confirmed(hospital.session, other, "Administrator", None, ticket)
        assert _count_admin_rows(env, other) == 1

    def test_a_ticket_for_another_act_is_refused(self, env, hospital):
        person, _, _, _ = hospital.staff()
        for purpose in ("approver_grant", "administrator_revoke", "password_reset_invite", "privileged_invitation_resend"):
            with pytest.raises(StepUpVerificationError):
                env.dao.assign_role_confirmed(
                    hospital.session, person, "Administrator", None, hospital.ticket(purpose, str(person))
                )
        assert "Administrator" not in _roles(env, hospital.session, person)

    def test_a_ticket_of_another_actor_or_another_organisation_is_refused(self, env, hospital, two_hospitals):
        person, _, _, _ = hospital.staff()
        _, _, second_secret, second = hospital.staff("Administrator")  # a second Administrator of the SAME organisation
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.assign_role_confirmed(
                hospital.session,
                person,
                "Administrator",
                None,
                hospital.ticket("administrator_grant", str(person), session=second, secret=second_secret),
            )
        elsewhere = Hospital(env)
        with pytest.raises(StepUpVerificationError):
            env.dao.assign_role_confirmed(
                hospital.session, person, "Administrator", None, elsewhere.ticket("administrator_grant", str(person))
            )
        assert "Administrator" not in _roles(env, hospital.session, person)
        assert [r[5]["reason"] for r in _refused(env, hospital.org, since)] == ["ticket_wrong_user", "ticket_wrong_user"]

    def test_an_expired_ticket_is_refused(self, env, hospital, monkeypatch):
        person, _, _, _ = hospital.staff()
        monkeypatch.setattr(da, "STEP_UP_TICKET_SECONDS", -5)  # already expired when issued
        expired = hospital.ticket("administrator_grant", str(person))
        monkeypatch.undo()
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.assign_role_confirmed(hospital.session, person, "Administrator", None, expired)
        assert "Administrator" not in _roles(env, hospital.session, person)
        assert [r[5]["reason"] for r in _refused(env, hospital.org, since)] == ["ticket_expired"]

    def test_the_plain_assign_role_can_no_longer_grant_administrator_at_all(self, env, hospital):
        person, _, _, _ = hospital.staff("Interpreter")
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):  # the very error the Approver path gives without a ticket
            env.dao.assign_role(hospital.session, person, "Administrator")
        assert _roles(env, hospital.session, person) == ["Interpreter"]
        assert [r[5]["reason"] for r in _refused(env, hospital.org, since)] == ["confirmation_required"]
        # the confirmation of ONE grant is not a licence for the next plain call, nor for another person's
        other, _, _, _ = hospital.staff()
        env.dao.assign_role_confirmed(
            hospital.session, person, "Administrator", None, hospital.ticket("administrator_grant", str(person))
        )
        with pytest.raises(StepUpVerificationError):
            env.dao.assign_role(hospital.session, other, "Administrator")
        with pytest.raises(StepUpVerificationError):
            env.dao.assign_role(hospital.session, person, "Administrator")
        assert _count_admin_rows(env, other) == 0 and _count_admin_rows(env, person) == 1

    def test_the_other_roles_are_not_newly_gated(self, env, hospital):
        person, _, _, _ = hospital.staff()
        since = env.last_log()
        env.dao.assign_role(hospital.session, person, "Interpreter")
        env.dao.assign_role_confirmed(hospital.session, person, "Orderer", None, None)
        env.dao.assign_role(hospital.session, person, "Approver", BASIS)  # the plain method's Approver behaviour is unchanged (D5 gates the confirmed path)
        assert _roles(env, hospital.session, person) == ["Approver", "Interpreter", "Orderer"]
        assert _verified(env, hospital.org, since) == [] and _refused(env, hospital.org, since) == []

    def test_a_non_administrator_is_refused_first_and_learns_nothing_about_the_step_up(self, env, hospital):
        _, _, _, interpreter = hospital.staff("Interpreter")
        person, _, _, _ = hospital.staff()
        since = env.last_log()
        with pytest.raises(da.AuthorizationError) as refused:
            env.dao.assign_role_confirmed(interpreter, person, "Administrator", None, None)
        assert not isinstance(refused.value, StepUpVerificationError)
        assert _refused(env, hospital.org, since) == []


class TestTheSeparationOfDutiesAndTheLastAdministratorAreUnchanged:
    def test_no_self_grant_of_approver_even_with_a_ticket(self, env, hospital):
        with pytest.raises(SelfRoleGrantError):
            env.dao.assign_role_confirmed(
                hospital.session, hospital.admin, "Approver", BASIS, hospital.ticket("approver_grant", str(hospital.admin))
            )
        assert "Approver" not in _roles(env, hospital.session, hospital.admin)

    def test_a_valid_ticket_does_not_reach_across_organisations_and_leaves_no_verified_row(self, env, two_hospitals):
        a, b = two_hospitals
        foreign, _, _, _ = b.staff("Interpreter")
        since = env.last_log()
        with pytest.raises(NotFoundError):
            env.dao.assign_role_confirmed(
                a.session, foreign, "Administrator", None, a.ticket("administrator_grant", str(foreign))
            )
        assert _roles(env, b.session, foreign) == ["Interpreter"]
        # the act failed, so its transaction (and the step-up row it would have written) is gone; nothing says a step-up was verified for it
        assert _verified(env, a.org, since) == [] and _verified(env, b.org, since) == []

    def test_a_missing_target_with_a_valid_ticket_is_the_same_not_found_as_before(self, env, hospital):
        ghost = uuid.uuid4()
        with pytest.raises(NotFoundError):
            env.dao.assign_role_confirmed(
                hospital.session, ghost, "Administrator", None, hospital.ticket("administrator_grant", str(ghost))
            )

    def test_the_last_administrator_guard_is_unchanged(self, env, hospital):
        second, _, _, _ = hospital.staff("Administrator")
        env.dao.revoke_role_confirmed(hospital.session, second, "Administrator", hospital.ticket("administrator_revoke", str(second)))
        with pytest.raises(LastAdministratorError):
            env.dao.revoke_role_confirmed(
                hospital.session, hospital.admin, "Administrator", hospital.ticket("administrator_revoke", str(hospital.admin))
            )
        assert "Administrator" in _roles(env, hospital.session, hospital.admin)
        # and a freshly granted Administrator lets the first one go (the guard counts the new one)
        env.dao.assign_role_confirmed(
            hospital.session, second, "Administrator", None, hospital.ticket("administrator_grant", str(second))
        )
        assert env.dao.revoke_role_confirmed(
            hospital.session, hospital.admin, "Administrator", hospital.ticket("administrator_revoke", str(hospital.admin))
        ) == 1

    def test_the_revocation_of_administrator_now_records_the_verified_step_up_too(self, env, hospital):
        second, _, _, _ = hospital.staff("Administrator")
        since = env.last_log()
        env.dao.revoke_role_confirmed(hospital.session, second, "Administrator", hospital.ticket("administrator_revoke", str(second)))
        rows = _verified(env, hospital.org, since)
        assert len(rows) == 1 and rows[0][5]["act"] == "administrator_revoke" and rows[0][5]["target_id"] == str(second)
        assert rows[0][5]["role"] == "Administrator"


# ═══ (a2) the invitation ═════════════════════════════════════════════════════════════════════════════════════════════════════


class TestAdministratorInvitation:
    def test_with_a_fresh_code_it_is_issued_and_audited_against_the_invitation(self, env, hospital):
        since = env.last_log()
        issued = env.dao.invite_staff(
            hospital.session,
            "New.Admin@Hospital.test",
            ["Administrator"],
            step_up_ticket=hospital.ticket("administrator_grant", "new.admin@hospital.test"),  # bound to the LOWER-CASED address
        )
        assert issued.roles == ["Administrator"] and issued.purpose == "staff_member"
        rows = _verified(env, hospital.org, since)
        assert len(rows) == 1
        _, actor, actor_role, outcome, resource_id, details = rows[0]
        assert (actor, actor_role, outcome, resource_id) == (hospital.admin, "Administrator", "success", str(issued.invitation_id))
        assert REF.match(details.pop("step_up_ref"))
        assert details == {
            "act": "administrator_grant",
            "target_kind": "invitation",
            "target_id": str(issued.invitation_id),
            "outcome": "verified",
            "roles": ["Administrator"],
        }
        assert "hospital.test" not in str(details) and issued.token not in env.whole_audit_text()  # no address, no token in the step-up row
        assert len(env.audit(hospital.org, "staff_invited", since)) == 1  # the 0024 function's own row, unchanged

    def test_administrator_with_approver_is_one_ticket_for_the_strongest_act(self, env, hospital):
        address = "both@hospital.test"
        with pytest.raises(StepUpVerificationError):  # an Approver-purpose ticket does not cover an Administrator grant
            env.dao.invite_staff(
                hospital.session,
                address,
                ["Approver", "Administrator"],
                approver_basis=BASIS,
                step_up_ticket=hospital.ticket("approver_grant", address),
            )
        issued = env.dao.invite_staff(
            hospital.session,
            address,
            ["Approver", "Administrator"],
            approver_basis=BASIS,
            step_up_ticket=hospital.ticket("administrator_grant", address),
        )
        assert sorted(issued.roles) == ["Administrator", "Approver"]

    def test_the_approver_only_invitation_is_unchanged(self, env, hospital):
        address = "ap@hospital.test"
        with pytest.raises(StepUpVerificationError):
            env.dao.invite_staff(hospital.session, address, ["Approver"], approver_basis=BASIS)
        with pytest.raises(StepUpVerificationError):  # the Administrator-grant ticket is not an Approver-grant ticket
            env.dao.invite_staff(
                hospital.session, address, ["Approver"], approver_basis=BASIS, step_up_ticket=hospital.ticket("administrator_grant", address)
            )
        env.dao.invite_staff(
            hospital.session, address, ["Approver"], approver_basis=BASIS, step_up_ticket=hospital.ticket("approver_grant", address)
        )

    def test_without_a_ticket_it_is_refused_creates_nothing_and_is_audited(self, env, hospital):
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.invite_staff(hospital.session, "none@hospital.test", ["Administrator"])
        assert env.scalar("SELECT count(*) FROM staff_invitations WHERE org_id = %s", (hospital.org,)) == 0
        refused = _refused(env, hospital.org, since)
        assert len(refused) == 1
        assert refused[0][5] == {
            "act": "administrator_grant",
            "target_kind": "invitee_address",
            "outcome": "refused",
            "reason": "ticket_missing",
        }  # an address is not recorded
        assert refused[0][4] == "<none>"
        assert "none@hospital.test" not in str([r[5] for r in refused])

    def test_a_wrong_or_replayed_code_cannot_obtain_the_ticket(self, env, hospital):
        with pytest.raises(StepUpVerificationError):
            env.dao.issue_admin_step_up(hospital.session, "000000", "administrator_grant", "w@hospital.test")
        env.clear_replay_guard(hospital.admin)
        code = env.code(hospital.admin_secret)
        assert env.dao.issue_admin_step_up(hospital.session, code, "administrator_grant", "w@hospital.test")
        with pytest.raises(StepUpVerificationError):
            env.dao.issue_admin_step_up(hospital.session, code, "administrator_grant", "w@hospital.test")

    def test_a_replayed_ticket_is_refused(self, env, hospital):
        address = "once@hospital.test"
        ticket = hospital.ticket("administrator_grant", address)
        first = env.dao.invite_staff(hospital.session, address, ["Administrator"], step_up_ticket=ticket)
        env.dao.revoke_invitation(hospital.session, first.invitation_id)  # the address is free again: only the ticket stands in the way
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.invite_staff(hospital.session, address, ["Administrator"], step_up_ticket=ticket)
        assert [r[5]["reason"] for r in _refused(env, hospital.org, since)] == ["ticket_replayed"]
        assert env.scalar("SELECT count(*) FROM staff_invitations WHERE org_id = %s AND status = 'pending'", (hospital.org,)) == 0

    def test_a_ticket_for_another_address_or_act_is_refused(self, env, hospital):
        ticket = hospital.ticket("administrator_grant", "someone@hospital.test")
        with pytest.raises(StepUpVerificationError):
            env.dao.invite_staff(hospital.session, "else@hospital.test", ["Administrator"], step_up_ticket=ticket)
        for purpose in ("contact_change", "administrator_revoke", "password_reset_invite"):
            with pytest.raises(StepUpVerificationError):
                env.dao.invite_staff(
                    hospital.session, "else@hospital.test", ["Administrator"], step_up_ticket=hospital.ticket(purpose, "else@hospital.test")
                )
        assert env.scalar("SELECT count(*) FROM staff_invitations WHERE org_id = %s", (hospital.org,)) == 0

    def test_a_ticket_of_another_actor_is_refused(self, env, hospital):
        _, _, second_secret, second = hospital.staff("Administrator")
        with pytest.raises(StepUpVerificationError):
            env.dao.invite_staff(
                hospital.session,
                "z@hospital.test",
                ["Administrator"],
                step_up_ticket=hospital.ticket("administrator_grant", "z@hospital.test", session=second, secret=second_secret),
            )
        elsewhere = Hospital(env)
        with pytest.raises(StepUpVerificationError):
            env.dao.invite_staff(
                hospital.session, "z@hospital.test", ["Administrator"], step_up_ticket=elsewhere.ticket("administrator_grant", "z@hospital.test")
            )

    def test_an_expired_ticket_is_refused(self, env, hospital, monkeypatch):
        monkeypatch.setattr(da, "STEP_UP_TICKET_SECONDS", -5)
        expired = hospital.ticket("administrator_grant", "late@hospital.test")
        monkeypatch.undo()
        with pytest.raises(StepUpVerificationError):
            env.dao.invite_staff(hospital.session, "late@hospital.test", ["Administrator"], step_up_ticket=expired)

    @pytest.mark.parametrize("roles", [[], ["Interpreter"], ["Orderer", "Auditor"], ["Lab technician", "Interpreter"]])
    def test_an_invitation_without_administrator_or_approver_is_not_newly_gated(self, env, hospital, roles):
        since = env.last_log()
        env.dao.invite_staff(hospital.session, f"plain{len(roles)}@hospital.test", roles)
        assert _verified(env, hospital.org, since) == [] and _refused(env, hospital.org, since) == []

    def test_a_refusal_for_a_role_that_does_not_exist_is_still_the_role_refusal(self, env, hospital):
        from clinical.data_access import OnboardingInputError

        with pytest.raises(OnboardingInputError) as refused:
            env.dao.invite_staff(hospital.session, "r@hospital.test", ["Administrator", "System"])
        assert refused.value.reason == "invalid_role"


# ═══ (b) the resend of a password-reset invitation ══════════════════════════════════════════════════════════════════════════


class TestPasswordResetInvitationResend:
    def test_the_creation_is_still_gated(self, env, hospital):
        person, _, _, _ = hospital.staff()
        with pytest.raises(StepUpVerificationError):
            env.dao.invite_password_reset(hospital.session, person, None)
        _reset_invitation(env, hospital, person)

    def test_the_creation_records_its_verified_step_up_against_the_user_and_the_invitation(self, env, hospital):
        person, _, _, _ = hospital.staff()
        since = env.last_log()
        issued = _reset_invitation(env, hospital, person)
        rows = _verified(env, hospital.org, since)
        assert len(rows) == 1
        details = dict(rows[0][5])
        assert REF.match(details.pop("step_up_ref"))
        assert details == {
            "act": "password_reset_invite",
            "target_kind": "user",
            "target_id": str(person),
            "outcome": "verified",
            "invitation_id": str(issued.invitation_id),
        }
        assert issued.token not in env.whole_audit_text()

    def test_with_a_fresh_code_the_resend_rotates_the_token_and_is_audited(self, env, hospital):
        person, _, _, _ = hospital.staff()
        issued = _reset_invitation(env, hospital, person)
        since = env.last_log()
        resent = env.dao.resend_invitation(
            hospital.session, issued.invitation_id, None, hospital.ticket("privileged_invitation_resend", str(issued.invitation_id))
        )
        assert resent.token != issued.token and resent.purpose == "password_reset"
        assert env.scalar("SELECT resend_count FROM staff_invitations WHERE invitation_id = %s", (issued.invitation_id,)) == 1
        assert len(env.audit(hospital.org, "invitation_resent", since)) == 1  # the 0024 function's row, unchanged
        rows = _verified(env, hospital.org, since)
        assert len(rows) == 1
        details = dict(rows[0][5])
        assert REF.match(details.pop("step_up_ref"))
        assert details == {
            "act": "privileged_invitation_resend",
            "target_kind": "invitation",
            "target_id": str(issued.invitation_id),
            "outcome": "verified",
            "invitation_purpose": "password_reset",
        }
        assert (rows[0][1], rows[0][2], rows[0][3], rows[0][4]) == (hospital.admin, "Administrator", "success", str(issued.invitation_id))
        assert resent.token not in env.whole_audit_text() and issued.token not in env.whole_audit_text()

    def test_without_a_ticket_the_resend_is_refused_and_the_old_token_still_stands(self, env, hospital):
        person, _, _, _ = hospital.staff()
        issued = _reset_invitation(env, hospital, person)
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.resend_invitation(hospital.session, issued.invitation_id, None)
        with pytest.raises(StepUpVerificationError):
            env.dao.resend_invitation(hospital.session, issued.invitation_id, None, None)
        assert env.scalar("SELECT resend_count FROM staff_invitations WHERE invitation_id = %s", (issued.invitation_id,)) == 0
        assert [r for r in env.audit(hospital.org, "invitation_resent", since) if r[3] == "success"] == []  # (a `denied` row of the act's own refusal is expected)
        assert _verified(env, hospital.org, since) == []
        refused = _refused(env, hospital.org, since)
        assert [r[5] for r in refused] == [
            {
                "act": "privileged_invitation_resend",
                "target_kind": "invitation",
                "target_id": str(issued.invitation_id),
                "outcome": "refused",
                "reason": "ticket_missing",
            }
        ] * 2
        # the old token is still alive (the refusal rotated nothing)
        assert env.dao.inspect_invitation(issued.token).purpose == "password_reset"

    def test_a_wrong_or_replayed_code_cannot_obtain_the_ticket(self, env, hospital):
        person, _, _, _ = hospital.staff()
        issued = _reset_invitation(env, hospital, person)
        with pytest.raises(StepUpVerificationError):
            env.dao.issue_admin_step_up(hospital.session, "000000", "privileged_invitation_resend", str(issued.invitation_id))
        env.clear_replay_guard(hospital.admin)
        code = env.code(hospital.admin_secret)
        assert env.dao.issue_admin_step_up(hospital.session, code, "privileged_invitation_resend", str(issued.invitation_id))
        with pytest.raises(StepUpVerificationError):
            env.dao.issue_admin_step_up(hospital.session, code, "privileged_invitation_resend", str(issued.invitation_id))

    def test_a_replayed_ticket_is_refused(self, env, hospital):
        person, _, _, _ = hospital.staff()
        issued = _reset_invitation(env, hospital, person)
        ticket = hospital.ticket("privileged_invitation_resend", str(issued.invitation_id))
        first = env.dao.resend_invitation(hospital.session, issued.invitation_id, None, ticket)
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.resend_invitation(hospital.session, issued.invitation_id, None, ticket)
        assert env.scalar("SELECT resend_count FROM staff_invitations WHERE invitation_id = %s", (issued.invitation_id,)) == 1
        assert [r[5]["reason"] for r in _refused(env, hospital.org, since)] == ["ticket_replayed"]
        assert env.dao.inspect_invitation(first.token).purpose == "password_reset"  # the first resend's token is the live one

    def test_a_ticket_for_another_invitation_or_act_is_refused(self, env, hospital):
        first, _, _, _ = hospital.staff()
        second, _, _, _ = hospital.staff()
        one = _reset_invitation(env, hospital, first)
        two = _reset_invitation(env, hospital, second)
        with pytest.raises(StepUpVerificationError):
            env.dao.resend_invitation(
                hospital.session, one.invitation_id, None, hospital.ticket("privileged_invitation_resend", str(two.invitation_id))
            )
        for purpose in ("password_reset_invite", "administrator_grant", "approver_grant"):
            with pytest.raises(StepUpVerificationError):
                env.dao.resend_invitation(hospital.session, one.invitation_id, None, hospital.ticket(purpose, str(one.invitation_id)))
        assert env.scalar("SELECT resend_count FROM staff_invitations WHERE invitation_id = %s", (one.invitation_id,)) == 0

    def test_a_ticket_of_another_actor_is_refused(self, env, hospital):
        person, _, _, _ = hospital.staff()
        issued = _reset_invitation(env, hospital, person)
        _, _, second_secret, second = hospital.staff("Administrator")
        with pytest.raises(StepUpVerificationError):
            env.dao.resend_invitation(
                hospital.session,
                issued.invitation_id,
                None,
                hospital.ticket("privileged_invitation_resend", str(issued.invitation_id), session=second, secret=second_secret),
            )
        assert env.scalar("SELECT resend_count FROM staff_invitations WHERE invitation_id = %s", (issued.invitation_id,)) == 0

    def test_an_expired_ticket_is_refused(self, env, hospital, monkeypatch):
        person, _, _, _ = hospital.staff()
        issued = _reset_invitation(env, hospital, person)
        monkeypatch.setattr(da, "STEP_UP_TICKET_SECONDS", -5)
        expired = hospital.ticket("privileged_invitation_resend", str(issued.invitation_id))
        monkeypatch.undo()
        with pytest.raises(StepUpVerificationError):
            env.dao.resend_invitation(hospital.session, issued.invitation_id, None, expired)

    def test_an_expired_reset_invitation_is_revived_only_with_the_step_up_too(self, env, hospital):
        person, _, _, _ = hospital.staff()
        issued = _reset_invitation(env, hospital, person)
        env.expire_invitation(issued.invitation_id)
        with pytest.raises(StepUpVerificationError):
            env.dao.resend_invitation(hospital.session, issued.invitation_id, None)
        revived = env.dao.resend_invitation(
            hospital.session, issued.invitation_id, None, hospital.ticket("privileged_invitation_resend", str(issued.invitation_id))
        )
        assert env.dao.inspect_invitation(revived.token).purpose == "password_reset"

    def test_an_ordinary_resend_is_not_newly_gated(self, env, hospital):
        invited = env.dao.invite_staff(hospital.session, "ord@hospital.test", ["Orderer"])
        approver = env.dao.invite_staff(
            hospital.session, "app@hospital.test", ["Approver"], approver_basis=BASIS, step_up_ticket=hospital.ticket("approver_grant", "app@hospital.test")
        )
        since = env.last_log()
        for invitation in (invited, approver):
            again = env.dao.resend_invitation(hospital.session, invitation.invitation_id, None)
            assert again.token != invitation.token
        assert _verified(env, hospital.org, since) == [] and _refused(env, hospital.org, since) == []
        assert len(env.audit(hospital.org, "invitation_resent", since)) == 2

    def test_a_pending_administrator_invitation_is_resent_only_with_the_step_up(self, env, hospital):
        """The resend of an invitation that PROPOSES ADMINISTRATOR is a new credential for an Administrator grant: gating only the first issue would leave the grant
        reachable by rotation (WP9 decision, reported to the founder with the two named acts)."""
        address = "pend.admin@hospital.test"
        issued = env.dao.invite_staff(hospital.session, address, ["Administrator"], step_up_ticket=hospital.ticket("administrator_grant", address))
        with pytest.raises(StepUpVerificationError):
            env.dao.resend_invitation(hospital.session, issued.invitation_id, None)
        again = env.dao.resend_invitation(
            hospital.session, issued.invitation_id, None, hospital.ticket("privileged_invitation_resend", str(issued.invitation_id))
        )
        assert again.token != issued.token and again.roles == ["Administrator"]

    def test_an_id_that_is_not_this_organisations_is_the_same_not_found_with_or_without_a_ticket(self, env, two_hospitals):
        a, b = two_hospitals
        person, _, _, _ = b.staff()
        foreign = _reset_invitation(env, b, person)
        since = env.last_log()
        with pytest.raises(NotFoundError):
            env.dao.resend_invitation(a.session, foreign.invitation_id, None)  # the gate does not look at another organisation's invitation
        with pytest.raises(NotFoundError):
            env.dao.resend_invitation(a.session, foreign.invitation_id, None, a.ticket("privileged_invitation_resend", str(foreign.invitation_id)))
        with pytest.raises(NotFoundError):
            env.dao.resend_invitation(a.session, uuid.uuid4(), None)
        assert _refused(env, a.org, since) == [] and _verified(env, a.org, since) == []
        assert env.scalar("SELECT resend_count FROM staff_invitations WHERE invitation_id = %s", (foreign.invitation_id,)) == 0


# ═══ the audit rows as an Administrator reads them, and the single place that writes them ═══════════════════════════════


class TestTheAuditRowsAndTheActivityView:
    def test_both_actions_are_in_the_administration_activity_allow_list_with_only_safe_keys(self, env, hospital):
        assert {"admin_step_up_verified", "admin_step_up_refused"} <= set(ADMIN_ACTIVITY_ACTIONS)
        for keys in ADMIN_STEP_UP_ACTIVITY_DETAIL_KEYS.values():
            for key in keys:
                assert not re.search(r"passw|secret|token|hash|backup|totp|enrol|credential|ticket|email|name|code|ref", key), key
        person, _, _, _ = hospital.staff()
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.assign_role_confirmed(hospital.session, person, "Administrator", None, None)
        env.dao.assign_role_confirmed(
            hospital.session, person, "Administrator", None, hospital.ticket("administrator_grant", str(person))
        )
        seen = env.dao.read_administration_activity(
            hospital.session, 50, None, ["admin_step_up_verified", "admin_step_up_refused"]
        )["items"]
        by_action = {i["action"]: i for i in seen if i["log_id"] > since}
        assert set(by_action) == {"admin_step_up_verified", "admin_step_up_refused"}
        assert set(by_action["admin_step_up_verified"]["details"]) == {"act", "target_kind", "target_id", "role"}
        assert set(by_action["admin_step_up_refused"]["details"]) == {"act", "target_kind", "target_id", "reason"}
        assert all("step_up_ref" not in i["details"] for i in seen) and by_action["admin_step_up_refused"]["outcome"] == "denied"

    def test_another_organisation_does_not_see_them(self, env, two_hospitals):
        a, b = two_hospitals
        person, _, _, _ = a.staff()
        env.dao.assign_role_confirmed(a.session, person, "Administrator", None, a.ticket("administrator_grant", str(person)))
        assert env.dao.read_administration_activity(b.session, 50, None, ["admin_step_up_verified"])["items"] == []

    def test_the_vocabulary_names_every_gated_act(self):
        assert da.STEP_UP_PURPOSES[:4] == ("approver_grant", "administrator_revoke", "password_reset_invite", "contact_change")
        assert da.STEP_UP_PURPOSES[4:] == (
            "administrator_grant",
            "privileged_invitation_resend",
            "retention_policy_change",  # ONB-53 appended
            "network_range_change",  # migration 0051 (hospital network only) appended
            "computer_change",  # migration 0056 (hospital computers only) appended the last
        )
        assert da.role_grant_step_up_purpose("Administrator") == "administrator_grant"
        assert da.role_grant_step_up_purpose("Approver") == da.role_grant_step_up_purpose("Orderer") == "approver_grant"
        assert da.invitation_step_up_purpose(["Interpreter", "Administrator"]) == "administrator_grant"
        assert da.invitation_step_up_purpose(["Approver"]) == da.invitation_step_up_purpose(None) == "approver_grant"

    def test_the_contact_change_records_its_verified_step_up_too(self, env, hospital):
        since = env.last_log()
        env.dao.update_organisation_profile(
            hospital.session, {"phone": "+44 20 7946 0000"}, hospital.ticket("contact_change", "organisation")
        )
        rows = _verified(env, hospital.org, since)
        assert len(rows) == 1 and rows[0][4] == str(hospital.org)
        assert rows[0][5]["act"] == "contact_change" and rows[0][5]["target_kind"] == "organisation"
        with pytest.raises(StepUpVerificationError):
            env.dao.update_organisation_profile(hospital.session, {"phone": "+44 20 7946 0001"}, None)
        assert _refused(env, hospital.org, since)[-1][5]["reason"] == "ticket_missing"
        env.dao.update_organisation_profile(hospital.session, {"city": "Leeds"}, None)  # a non-contact field: not newly gated, not audited as a step-up
        assert len(_verified(env, hospital.org, since)) == 1
