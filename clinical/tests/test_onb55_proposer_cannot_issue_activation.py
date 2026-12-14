"""
ONB-55: the operator_admin who PROPOSED an operator cannot issue (and therefore hold) that operator's activation code.

The rule is the application's (`PlatformAccess.issue_activation_code`); migration 0024's `platform_operator_issue_activation` is frozen and has no
such rule, which is stated here on purpose: the last test pins that the DATABASE function still accepts the proposer, so nobody reads this rule as
a database guarantee. Real scratch PostgreSQL, the real roles, the real HTTP app.
"""

from __future__ import annotations

import uuid

import pytest

from clinical.tests.platform_support import PlatformStack, audit_for, last_log_id

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="module")
def cast(stack):
    return stack.admin("admin-a"), stack.admin("admin-b")


def _propose_and_approve(stack, proposer, approver, role="support_agent"):
    email = f"onb55-{uuid.uuid4().hex[:8]}@platform.test"
    proposed = proposer.client.post("/platform/operators", json={"email": email, "display_name": "P", "role": role, **proposer.step()})
    assert proposed.status_code == 201, proposed.text
    operator_id = proposed.json()["operator_id"]
    approved = approver.client.post(f"/platform/operators/{operator_id}/approval", json=approver.step())
    assert approved.status_code == 204, approved.text
    return operator_id, email


def _hash(stack, operator_id):
    return stack.su.execute("SELECT activation_code_hash FROM platform_operators WHERE operator_id = %s", (operator_id,)).fetchone()[0]


class TestTheProposerCannotHoldTheCode:
    def test_the_proposer_is_refused_and_nothing_changes(self, stack, cast):
        a1, a2 = cast
        operator_id, _ = _propose_and_approve(stack, a1, a2)
        before, since = _hash(stack, operator_id), last_log_id(stack.su)
        refused = a1.client.post(f"/platform/operators/{operator_id}/activation-code", json=a1.step())
        assert refused.status_code == 403 and refused.json() == {"detail": "two_person_rule"}
        assert "activation_code" not in refused.text
        assert _hash(stack, operator_id) == before
        assert audit_for(stack.su, "platform_operator_activation_reissued", since) == []

    def test_the_approver_issues_and_the_code_activates(self, stack, cast):
        a1, a2 = cast
        operator_id, email = _propose_and_approve(stack, a1, a2)
        assert a1.client.post(f"/platform/operators/{operator_id}/activation-code", json=a1.step()).status_code == 403
        since = last_log_id(stack.su)
        issued = a2.client.post(f"/platform/operators/{operator_id}/activation-code", json=a2.step())
        assert issued.status_code == 201, issued.text
        rows = audit_for(stack.su, "platform_operator_activation_reissued", since)
        assert len(rows) == 1 and str(rows[0][2]) == str(a2.operator_id)  # the audit row names the issuer: the approver
        operator = stack.activate(uuid.UUID(operator_id), email, issued.json()["activation_code"], role="support_agent")
        assert stack.su.execute("SELECT status FROM platform_operators WHERE operator_id = %s", (operator.operator_id,)).fetchone()[0] == "active"

    def test_a_third_operator_admin_can_issue_for_an_operator_the_first_proposed(self, stack, cast):
        a1, a2 = cast
        a3 = stack.operator(a1, a2, "third-admin", role="support_admin")
        operator_id, _ = _propose_and_approve(stack, a1, a2)
        assert a3.client.post(f"/platform/operators/{operator_id}/activation-code", json=a3.step()).status_code == 201
        # and the third admin, who proposes, is refused for their own proposal, while the first admin may issue for it
        email = f"onb55-{uuid.uuid4().hex[:8]}@platform.test"
        proposed = a3.client.post("/platform/operators", json={"email": email, "display_name": "P3", "role": "support_agent", **a3.step()})
        other = proposed.json()["operator_id"]
        assert a1.client.post(f"/platform/operators/{other}/approval", json=a1.step()).status_code == 204
        assert a3.client.post(f"/platform/operators/{other}/activation-code", json=a3.step()).json() == {"detail": "two_person_rule"}
        assert a1.client.post(f"/platform/operators/{other}/activation-code", json=a1.step()).status_code == 201

    def test_the_other_answers_are_unchanged(self, stack, cast):
        a1, a2 = cast
        # not approved yet: the proposer gets the database's 409, as before (the rule applies to what is awaiting a code the proposer could hold,
        # after the fresh second factor; an unapproved proposal is refused by the database either way)
        email = f"onb55-{uuid.uuid4().hex[:8]}@platform.test"
        operator_id = a1.client.post("/platform/operators", json={"email": email, "display_name": "U", "role": "support_agent", **a1.step()}).json()["operator_id"]
        early = a2.client.post(f"/platform/operators/{operator_id}/activation-code", json=a2.step())
        assert early.status_code == 409 and early.json() == {"detail": "operator_not_awaiting_activation"}
        assert a1.client.post(f"/platform/operators/{uuid.uuid4()}/activation-code", json=a1.step()).status_code == 404
        # a missing / wrong second factor is the step-up refusal, not the two-person one (nothing is learned without it)
        approved_id, _ = _propose_and_approve(stack, a1, a2)
        wrong = a1.client.post(f"/platform/operators/{approved_id}/activation-code", json={"totp_code": "000000"})
        assert wrong.status_code == 403 and wrong.json() == {"detail": "step_up_failed"}
        # (a bootstrap operator has no proposer, `created_by` IS NULL, and is unaffected: test_onb_platform_bootstrap_recovery.py issues for one)

    def test_the_database_function_itself_still_accepts_the_proposer(self, stack, cast):
        """DOCUMENTED LIMIT, pinned: the rule is the application's. Migration 0024 is frozen; a caller that bypassed the application and called
        `platform_operator_issue_activation` as the proposer would not be stopped by the database."""
        a1, a2 = cast
        operator_id, _ = _propose_and_approve(stack, a1, a2)
        proposer_of = stack.su.execute("SELECT created_by FROM platform_operators WHERE operator_id = %s", (operator_id,)).fetchone()[0]
        assert str(proposer_of) == str(a1.operator_id)
        source = stack.su.execute("SELECT prosrc FROM pg_proc WHERE proname = 'platform_operator_issue_activation'").fetchone()[0]
        assert "created_by" not in source and "two_person" not in source


class TestTheBootstrapSaysWhatToDoNext:
    """ONB-42 (operations): with only the two bootstrap operator_admins nobody can approve the recovery of a lost authenticator. The runbook step
    exists (PLATFORM_OPERATOR_GUIDE section 5) and the bootstrap CLI now says so where the operator reads it: next to the printed code."""

    def test_the_cli_names_the_third_operator_admin_step_and_the_guide_has_it(self):
        import pathlib

        from clinical.tests.test_onb_platform_operators import run_cli

        s = PlatformStack()
        try:
            code, out, err = run_cli(
                s, "--email", f"first-{uuid.uuid4().hex[:6]}@platform.test", "--display-name", "First", "--operating-context", "ticket", "--yes"
            )
            assert code == 0, err
            assert "NEXT STEP" in err and "THIRD support admin" in err and "PLATFORM_OPERATOR_GUIDE.md section 5" in err
            assert "NEXT STEP" not in out
            printed = [line.strip() for line in err.splitlines() if line.startswith("    ")]
            assert len(printed) == 1 and printed[0] not in out  # the one-time code is still printed once, to stderr only
        finally:
            s.close()
        guide = (pathlib.Path(__file__).resolve().parents[2] / "docs" / "onboarding" / "PLATFORM_OPERATOR_GUIDE.md").read_text(encoding="utf-8")
        assert "## 5. Right after the bootstrap: add a third support admin" in guide and "Do this while both custodians are active" in guide
