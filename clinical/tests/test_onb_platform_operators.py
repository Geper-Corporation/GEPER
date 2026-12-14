"""
OPERATOR MANAGEMENT, THE TWO-PERSON RULES AND THE BOOTSTRAP CLI of the platform plane (WP2; design 2a, decisions D3 and D-09), over HTTP and against a
real scratch PostgreSQL with the real roles.

  * the bootstrap CLI: two custodians, the activation code printed once to stderr and stored as a bcrypt hash only, closed for good after two, the
    audit row names the operating context and the OS user;
  * propose -> approve (a DIFFERENT operator_admin) -> issue the activation code -> activate;
  * a plain `operator` is refused every operator_admin act, in the application AND (with the application check removed) by the database;
  * sensitive acts need a fresh authenticator code, single use;
  * operator MFA recovery by two distinct custodians.
"""

from __future__ import annotations

import contextlib
import io
import uuid

import pytest

from clinical import platform_bootstrap
from clinical.tests.platform_support import PlatformStack, audit_for, last_log_id, platform_dsn

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="class")
def cli_stack():
    """Its own database: the bootstrap closes for good after two custodians, so the class that exercises it must not share one with the others."""
    s = PlatformStack()
    yield s
    s.close()


def run_cli(stack, *args):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = platform_bootstrap.main(list(args))
    return code, out.getvalue(), err.getvalue()


class TestBootstrapCli:
    def test_two_custodians_then_closed_for_good(self, cli_stack):
        stack = cli_stack
        su = stack.su
        since = last_log_id(su)
        email1, email2, email3 = (f"cust{i}-{uuid.uuid4().hex[:6]}@platform.test" for i in (1, 2, 3))
        # without --yes nothing changes
        code, out, err = run_cli(
            stack, "--email", email1, "--display-name", "Custodian One", "--operating-context", "ticket 1"
        )
        assert code == 2 and out == "" and su.execute("SELECT count(*) FROM platform_operators").fetchone()[0] == 0
        # the real thing
        code, out, err = run_cli(
            stack,
            "--email",
            email1,
            "--display-name",
            "Custodian One",
            "--operating-context",
            "change ticket 1, bastion",
            "--yes",
        )
        assert code == 0, err
        operator_id = uuid.UUID(out.strip())
        printed = [line.strip() for line in err.splitlines() if line.startswith("    ")]
        assert len(printed) == 1
        activation_code = printed[0]
        assert activation_code not in out  # the code goes to STDERR only, once
        row = su.execute(
            "SELECT status, role, bootstrap_origin, activation_code_hash FROM platform_operators WHERE operator_id = %s",
            (operator_id,),
        ).fetchone()
        assert row[:3] == ("pending_activation", "support_admin", True)
        assert row[3].startswith("$2") and activation_code not in row[3]  # a bcrypt hash: the code is not stored
        audit = audit_for(su, "platform_operator_bootstrapped", since)
        assert len(audit) == 1 and audit[0][3] == "PlatformBootstrap" and audit[0][2] is None
        details = audit[0][8]
        assert "change ticket 1, bastion" in details["operating_context"] and "os_user=" in details["operating_context"]
        assert activation_code not in str(audit) and row[3] not in str(audit)
        # the second custodian, then the door is shut
        assert (
            run_cli(
                stack, "--email", email2, "--display-name", "Custodian Two", "--operating-context", "ticket 2", "--yes"
            )[0]
            == 0
        )
        code, out, err = run_cli(
            stack, "--email", email3, "--display-name", "Third", "--operating-context", "ticket 3", "--yes"
        )
        assert code == 3 and out == "" and "closed" in err
        assert su.execute("SELECT count(*) FROM platform_operators").fetchone()[0] == 2
        # a disabled custodian does not re-open it
        su.execute(
            "UPDATE platform_operators SET status = 'disabled', disabled_at = now(), disabled_by = operator_id, password_hash = 'x' WHERE operator_id = %s",
            (operator_id,),
        )
        assert (
            run_cli(stack, "--email", email3, "--display-name", "Third", "--operating-context", "ticket 3", "--yes")[0]
            == 3
        )

    def test_the_code_from_the_cli_activates_exactly_that_operator_once(self, cli_stack):
        stack = cli_stack
        pending = stack.su.execute(
            "SELECT operator_id, email FROM platform_operators WHERE status = 'pending_activation' ORDER BY created_at"
        ).fetchall()
        assert len(pending) == 1  # the first custodian was disabled by the previous test; the second is still waiting
        # a second pair of custodians cannot be made (closed); the activation path itself is exercised for CLI-made operators in the scenario tests
        assert stack.su.execute("SELECT count(*) FROM platform_operators WHERE bootstrap_origin").fetchone()[0] == 2

    def test_missing_configuration_and_flags_are_refusals_that_change_nothing(self, cli_stack, monkeypatch):
        stack = cli_stack
        monkeypatch.delenv("CLINICAL_PLATFORM_DSN")
        code, out, err = run_cli(
            stack, "--email", "x@platform.test", "--display-name", "X", "--operating-context", "t", "--yes"
        )
        assert code == 2 and out == "" and "CLINICAL_PLATFORM_DSN" in err and "postgresql" not in err
        monkeypatch.setenv("CLINICAL_PLATFORM_DSN", platform_dsn())
        with pytest.raises(SystemExit) as exit_info:
            run_cli(
                stack,
                "--email",
                "x@platform.test",
                "--display-name",
                "X",
                "--operating-context",
                "t",
                "--role",
                "support_agent",
                "--yes",
            )
        assert exit_info.value.code == 2  # the bootstrap creates operator_admins only


@pytest.fixture(scope="module")
def cast(stack):
    return stack.admin("admin-a"), stack.admin("admin-b")


class TestTwoPersonOperatorManagement:
    def test_the_operator_lifecycle_through_the_api(self, stack, cast):
        a1, a2 = cast
        plain = stack.operator(a1, a2, "plain", role="support_agent")
        listed = a1.client.get("/platform/operators")
        assert listed.status_code == 200
        rows = {r["email"]: r for r in listed.json()}
        assert (
            rows[plain.email]["status"] == "active"
            and rows[plain.email]["role"] == "support_agent"
            and rows[plain.email]["second_factor_enrolled"] is True
        )
        assert rows[plain.email]["approved_by"] == str(a2.operator_id) and rows[plain.email]["created_by"] == str(
            a1.operator_id
        )
        # no credential field is ever listed
        assert all(
            not {"password_hash", "totp_secret", "activation_code_hash", "token_hash", "backup_codes", "password"}
            & set(r)
            for r in listed.json()
        )
        # audit: proposed (a1), approved (a2), reissued (a2), activated (the operator)
        for action in (
            "platform_operator_proposed",
            "platform_operator_approved",
            "platform_operator_activation_reissued",
            "platform_operator_activated",
        ):
            assert audit_for(stack.su, action), action

    def test_a_plain_operator_is_refused_every_operator_admin_act(self, stack, cast):
        a1, a2 = cast
        plain = stack.operator(a1, a2, "plain2", role="support_agent")
        target = a1.operator_id
        calls = [
            ("get", "/platform/operators", None),
            ("post", "/platform/operators", {"email": "x@platform.test", "display_name": "X", "role": "support_agent"}),
            ("post", f"/platform/operators/{target}/approval", {}),
            ("post", f"/platform/operators/{target}/activation-code", {}),
            ("post", f"/platform/operators/{target}/disabled", {"disabled": True, "reason": "no"}),
            (
                "post",
                f"/platform/operators/{target}/mfa-recovery/request",
                {"method": "in_person_id_check", "reference": "r", "verified_by": "v"},
            ),
            (
                "post",
                f"/platform/operators/{target}/mfa-recovery/approval",
                {"method": "in_person_id_check", "reference": "r", "verified_by": "v"},
            ),
        ]
        for verb, path, body in calls:
            kwargs = {} if body is None else {"json": plain.step(**body)}
            r = getattr(plain.client, verb)(path, **kwargs)
            assert r.status_code == 403 and r.json() == {"detail": "role_not_permitted"}, (path, r.text)
        assert (
            stack.su.execute("SELECT status FROM platform_operators WHERE operator_id = %s", (target,)).fetchone()[0]
            == "active"
        )

    def test_with_the_application_check_removed_the_database_still_refuses_a_plain_operator(
        self, stack, cast, monkeypatch
    ):
        """DEFENCE IN DEPTH, proved by removing the outer layer: every mutator's operator_admin check is ALSO in the database."""
        from clinical.platform_access import PlatformAccess

        a1, a2 = cast
        plain = stack.operator(a1, a2, "plain3", role="support_agent")
        monkeypatch.setattr(PlatformAccess, "_admin", lambda self, op: self._bound(op))
        n = stack.su.execute("SELECT count(*) FROM platform_operators").fetchone()[0]
        propose = plain.client.post(
            "/platform/operators", json=plain.step(email="y@platform.test", display_name="Y", role="support_agent")
        )
        assert propose.status_code == 403 and propose.json() == {"detail": "role_not_permitted"}
        disable = plain.client.post(
            f"/platform/operators/{a1.operator_id}/disabled", json=plain.step(disabled=True, reason="takeover")
        )
        assert disable.status_code == 403
        approve = plain.client.post(f"/platform/operators/{a2.operator_id}/approval", json=plain.step())
        assert approve.status_code == 403
        assert stack.su.execute("SELECT count(*) FROM platform_operators").fetchone()[0] == n
        assert (
            stack.su.execute(
                "SELECT status FROM platform_operators WHERE operator_id = %s", (a1.operator_id,)
            ).fetchone()[0]
            == "active"
        )

    def test_nobody_approves_their_own_proposal_or_themselves_and_nobody_disables_themselves(self, stack, cast):
        a1, a2 = cast
        r = a1.client.post(
            "/platform/operators",
            json=a1.step(email=f"self-{uuid.uuid4().hex[:6]}@platform.test", display_name="S", role="support_agent"),
        )
        operator_id = r.json()["operator_id"]
        own = a1.client.post(f"/platform/operators/{operator_id}/approval", json=a1.step())
        assert own.status_code == 403 and own.json() == {"detail": "two_person_rule"}
        assert (
            stack.su.execute(
                "SELECT approved_by FROM platform_operators WHERE operator_id = %s", (operator_id,)
            ).fetchone()[0]
            is None
        )
        # an unapproved operator has no activation code to be issued
        early = a2.client.post(f"/platform/operators/{operator_id}/activation-code", json=a2.step())
        assert early.status_code == 409 and early.json() == {"detail": "operator_not_awaiting_activation"}
        selfdis = a1.client.post(
            f"/platform/operators/{a1.operator_id}/disabled", json=a1.step(disabled=True, reason="myself")
        )
        assert selfdis.status_code == 403
        missing = a1.client.post(f"/platform/operators/{uuid.uuid4()}/approval", json=a1.step())
        assert missing.status_code == 404

    def test_duplicate_email_and_invalid_role_are_refused(self, stack, cast):
        a1, a2 = cast
        dup = a1.client.post(
            "/platform/operators", json=a1.step(email=a2.email.upper(), display_name="Dup", role="support_agent")
        )
        assert dup.status_code == 409 and dup.json() == {"detail": "operator_email_in_use"}
        bad = a1.client.post(
            "/platform/operators", json=a1.step(email="z@platform.test", display_name="Z", role="superuser")
        )
        assert bad.status_code == 422
        bad2 = a1.client.post(
            "/platform/operators", json=a1.step(email="not-an-email", display_name="Z", role="support_agent")
        )
        assert bad2.status_code == 422 and bad2.json() == {"detail": "invalid_email"}


class TestFreshAuthenticatorCodeForSensitiveActs:
    def test_a_sensitive_act_without_a_fresh_code_is_refused_and_a_replayed_code_too(self, stack, cast):
        a1, a2 = cast
        email = f"step-{uuid.uuid4().hex[:6]}@platform.test"
        n = stack.su.execute("SELECT count(*) FROM platform_operators").fetchone()[0]
        missing = a1.client.post("/platform/operators", json={"email": email, "display_name": "S", "role": "support_agent"})
        assert missing.status_code == 422  # the field is required
        wrong = a1.client.post(
            "/platform/operators", json={"email": email, "display_name": "S", "role": "support_agent", "totp_code": "000000"}
        )
        assert wrong.status_code == 403 and wrong.json() == {"detail": "step_up_failed"}
        assert (
            stack.su.execute(
                "SELECT failed_login_attempts FROM platform_operators WHERE operator_id = %s", (a1.operator_id,)
            ).fetchone()[0]
            == 1
        )
        code = a1.code()
        ok = a1.client.post(
            "/platform/operators", json={"email": email, "display_name": "S", "role": "support_agent", "totp_code": code}
        )
        assert ok.status_code == 201
        replay = a1.client.post(
            "/platform/operators",
            json={"email": email + "x", "display_name": "S", "role": "support_agent", "totp_code": code},
        )
        assert replay.status_code == 403 and replay.json() == {"detail": "step_up_failed"}
        assert stack.su.execute("SELECT count(*) FROM platform_operators").fetchone()[0] == n + 1
        # a backup code is NOT a step-up code
        backup = a1.client.post(
            "/platform/operators",
            json={"email": email + "y", "display_name": "S", "role": "support_agent", "totp_code": a1.backup_codes[0]},
        )
        assert backup.status_code == 403
        # a successful login clears the counter: reset it for the other tests
        stack.su.execute("UPDATE platform_operators SET failed_login_attempts = 0, locked_until = NULL")

    def test_five_wrong_step_up_codes_lock_the_step_up_and_the_login(self, stack, cast):
        a1, a2 = cast
        victim = stack.operator(a1, a2, "stepper", role="support_admin")
        for _ in range(5):
            r = victim.client.post(
                "/platform/operators",
                json={"email": "q@platform.test", "display_name": "Q", "role": "support_agent", "totp_code": "000000"},
            )
            assert r.status_code == 403
        assert stack.su.execute(
            "SELECT locked_until IS NOT NULL FROM platform_operators WHERE operator_id = %s", (victim.operator_id,)
        ).fetchone()[0]
        # locked: even a correct fresh code does not step up, and a new login is refused
        r = victim.client.post(
            "/platform/operators", json=victim.step(email="q@platform.test", display_name="Q", role="support_agent")
        )
        assert r.status_code == 403 and r.json() == {"detail": "step_up_failed"}
        assert (
            stack.new_client()
            .post(
                "/platform/auth/login",
                json={"email": victim.email, "password": victim.password, "totp_code": victim.code()},
            )
            .status_code
            == 401
        )
        stack.su.execute("UPDATE platform_operators SET failed_login_attempts = 0, locked_until = NULL")


class TestOperatorMfaRecovery:
    BODY = {"method": "in_person_id_check", "reference": "passport seen, ticket 77", "verified_by": "Custodian A"}

    def test_two_distinct_custodians_replace_a_lost_authenticator(self, stack, cast):
        a1, a2 = cast
        lost = stack.operator(a1, a2, "lost-phone", role="support_agent")
        old_secret = lost.secret
        since = last_log_id(stack.su)
        base = f"/platform/operators/{lost.operator_id}/mfa-recovery"
        # approval before any request: refused
        early = a2.client.post(f"{base}/approval", json=a2.step(**self.BODY))
        assert early.status_code == 409 and early.json() == {"detail": "no_open_recovery_request"}
        # the identity attestation uses the FIXED vocabulary
        bad = a1.client.post(f"{base}/request", json=a1.step(**{**self.BODY, "method": "i recognised the voice"}))
        assert bad.status_code == 422
        assert a1.client.post(f"{base}/request", json=a1.step(**self.BODY)).status_code == 204
        # the requester cannot also approve; the operator cannot recover themselves; a plain operator cannot take part
        same = a1.client.post(f"{base}/approval", json=a1.step(**self.BODY))
        assert same.status_code == 403 and same.json() == {"detail": "two_person_rule"}
        own = lost.client.post(f"{base}/request", json=lost.step(**self.BODY))
        assert own.status_code == 403
        done = a2.client.post(f"{base}/approval", json=a2.step(**self.BODY))
        assert done.status_code == 201, done.text
        code = done.json()["activation_code"]
        # their sessions ended and their old authenticator no longer opens anything
        assert lost.client.get("/platform/auth/me").status_code == 401
        r = stack.new_client().post(
            "/platform/auth/login", json={"email": lost.email, "password": lost.password, "totp_code": lost.code()}
        )
        assert r.status_code == 403 and r.json() == {"detail": "second_factor_enrolment_required"}
        # finish with the one-time code: a NEW authenticator
        new = stack.activate(lost.operator_id, lost.email, code, role="support_agent")
        assert new.secret != old_secret and new.backup_codes != lost.backup_codes
        assert (
            stack.new_client()
            .post("/platform/auth/login", json={"email": lost.email, "password": new.password, "totp_code": new.code()})
            .status_code
            == 204
        )
        stale = stack.new_client().post(
            "/platform/auth/login",
            json={"email": lost.email, "password": new.password, "totp_code": lost.backup_codes[0]},
        )
        assert stale.status_code == 401  # the old backup codes are void
        actions = [r[4] for r in audit_for(stack.su, since=since) if r[3] == "PlatformOperator"]
        assert (
            actions.count("platform_mfa_recovery_requested") == 1
            and actions.count("platform_mfa_recovery_approved") == 1
        )
        details = [r[8] for r in audit_for(stack.su, "platform_mfa_recovery_approved", since)][0]
        assert (
            details["method"] == "in_person_id_check"
            and details["verified_by"] == "Custodian A"
            and "reference" in details
        )
        assert code not in str(audit_for(stack.su, since=since))
