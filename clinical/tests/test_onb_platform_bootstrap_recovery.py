"""
THE BREAK-GLASS RE-ISSUE OF A BOOTSTRAP ACTIVATION CODE (WP10; finding F-6: `python -m clinical.platform_bootstrap reissue-code`), against a real scratch
PostgreSQL with the real roles and the real activation path over HTTP.

The gap: the two bootstrap custodians' codes are valid at most 72 hours; once both lapse (or one is lost) before the custodian activates, no operator_admin exists to
issue a new one (`platform_operator_issue_activation` needs one) and the bootstrap function is closed for good. The command re-issues the code of ONE bootstrap
operator who never activated, with the ADMINISTRATIVE DSN only, two named attesters and an operating context, audited in the same transaction.

Every scenario that needs "no active operator_admin" has its own database (`PlatformStack` builds one): the bootstrap closes for good after two custodians.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import uuid

import pytest

from clinical import platform_bootstrap, platform_access
from clinical.platform_access import PlatformError
from clinical.tests.platform_support import PlatformStack, audit_for, last_log_id, strong_password
from clinical.tests.test_privilege_boundary import _LOCAL_TEST_PASSWORD
from clinical.tests.verify_data11_support import DSN

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

REISSUED = "platform_bootstrap_code_reissued"
REFUSED = "platform_bootstrap_reissue_refused"
HOSPITAL = ("--hospital-authoriser", "Dr Alice Hospital", "--hospital-authorisation-reference", "HOSP-AUTH-2026-11-29-01")
GEPER = ("--geper-security-verifier", "Bob Security", "--geper-security-verification-reference", "SEC-VERIF-0042")
ATTESTERS = HOSPITAL + GEPER


@pytest.fixture()
def world(monkeypatch):
    """A fresh database, the administrative DSN in the environment (the OWNER, here the scratch superuser) and TWO bootstrap custodians that never activated."""
    stack = PlatformStack()
    stack.mp.setenv("CLINICAL_BOOTSTRAP_DSN", DSN)
    custodians = []
    for index in (1, 2):
        email = f"custodian{index}-{uuid.uuid4().hex[:6]}@platform.test"
        operator_id, code = stack.bootstrap(email, f"Custodian {index}")
        custodians.append((operator_id, email, code))
    try:
        yield stack, custodians
    finally:
        stack.close()


def run(*args, capsys, context="Recovery, ticket OPS-77, from the bastion", attesters=ATTESTERS, yes=True, email=None):
    """Run the CLI in-process; returns (exit code, stdout, stderr)."""
    argv = [platform_bootstrap.REISSUE_COMMAND]
    if email is not None:
        argv += ["--email", email]
    if context is not None:
        argv += ["--operating-context", context]
    argv += list(attesters)
    if yes:
        argv.append("--yes")
    argv += list(args)
    capsys.readouterr()
    code = platform_bootstrap.main(argv)
    out, err = capsys.readouterr()
    return code, out, err


def printed_code(err):
    lines = [line.strip() for line in err.splitlines() if line.startswith("    ")]
    assert len(lines) == 1, err
    return lines[0]


def expire_all(su):
    su.execute("UPDATE platform_operators SET activation_code_expires_at = now() - interval '2 days' WHERE bootstrap_origin")


def row_of(su, operator_id):
    return su.execute(
        "SELECT status, activation_code_hash, activation_code_expires_at, password_hash, totp_secret FROM platform_operators WHERE operator_id = %s",
        (operator_id,),
    ).fetchone()


def refuse_activation(stack, email, code):
    response = stack.new_client().post(
        "/platform/auth/activate/begin", json={"email": email, "activation_code": code, "password": strong_password()}
    )
    assert response.status_code == 401, response.text


def audit_dump(su):
    return su.execute("SELECT coalesce(string_agg(row_to_json(a)::text, E'\\n'), '') FROM audit_log a").fetchone()[0]


class TestSuccessPath:
    def test_two_lapsed_codes_one_recovery_and_the_real_activation_with_the_new_code(self, world, capsys, caplog):
        stack, ((id1, email1, old1), (id2, email2, old2)) = world
        su = stack.su
        caplog.set_level(logging.DEBUG)
        expire_all(su)
        refuse_activation(stack, email1, old1)  # the lapsed code is dead
        refuse_activation(stack, email2, old2)
        before = row_of(su, id1)
        before2 = row_of(su, id2)
        since = last_log_id(su)

        code, out, err = run(capsys=capsys, email=email1)
        assert code == 0, err
        assert uuid.UUID(out.strip()) == id1
        new = printed_code(err)
        assert new not in out and err.count(new) == 1  # once, on stderr
        assert len(new) >= 43 and re.fullmatch(r"[A-Za-z0-9_-]+", new)  # 256 bits of URL-safe text

        status, new_hash, expires, password, totp = row_of(su, id1)
        assert status == "pending_activation" and password is None and totp is None
        assert new_hash != before[1] and new_hash.startswith("$2") and new not in new_hash
        assert 0 < (expires - dt.datetime.now(dt.timezone.utc)).total_seconds() <= 72 * 3600
        assert su.execute(
            "SELECT activation_code_expires_at <= now() + interval '72 hours' AND activation_code_expires_at > now() FROM platform_operators WHERE operator_id = %s",
            (id1,),
        ).fetchone()[0]
        # the other custodian is untouched
        assert row_of(su, id2) == before2 and row_of(su, id2)[2] < dt.datetime.now(dt.timezone.utc)

        # the OLD code is refused, the NEW code activates through the real activation path (password, authenticator, backup codes)
        refuse_activation(stack, email1, old1)
        operator = stack.activate(id1, email1, new)
        assert operator.client.get("/platform/auth/me").json()["operator_id"] == str(id1)
        assert su.execute("SELECT status, activation_code_hash FROM platform_operators WHERE operator_id = %s", (id1,)).fetchone() == ("active", None)

        # exactly one audit row for the re-issue, secret-free
        rows = audit_for(su, REISSUED, since)
        assert len(rows) == 1
        _, org_id, user_id, actor_role, action, resource_type, resource_id, outcome, details = rows[0]
        assert (org_id, user_id, actor_role, resource_type, resource_id, outcome) == (None, None, "PlatformBootstrap", "platform_operator", str(id1), "success")
        assert details["operator_id"] == str(id1) and details["reissue_number"] == 1
        assert details["operating_context"] == "Recovery, ticket OPS-77, from the bastion"
        assert details["hospital_authoriser"] == "Dr Alice Hospital" and details["hospital_authorisation_reference"] == "HOSP-AUTH-2026-11-29-01"
        assert details["geper_security_verifier"] == "Bob Security" and details["geper_security_verification_reference"] == "SEC-VERIF-0042"
        assert dt.datetime.fromisoformat(details["expires_at"]) == expires and details["os_user"] and details["host"]
        # THE CODE IS NEVER ANYWHERE BUT THE ONE-TIME PRINT: not in the audit trail, not in a log, not on stdout; nor is its hash in the audit trail
        dump = audit_dump(su)
        for secret in (new, new_hash, old1, old2):
            assert secret not in dump
        assert new not in caplog.text and new not in out and new_hash not in caplog.text and new_hash not in out and new_hash not in err

        # THE BOOTSTRAP FUNCTION STAYS CLOSED (a third custodian cannot be made, by function or by the CLI)
        with pytest.raises(PlatformError) as closed:
            stack.bootstrap(f"third-{uuid.uuid4().hex[:6]}@platform.test")
        assert closed.value.code == "bootstrap_closed"
        assert su.execute("SELECT count(*) FROM platform_operators").fetchone()[0] == 2

        # NOW an active operator_admin exists: the break-glass refuses for the second custodian and names the normal route
        code, out, err = run(capsys=capsys, email=email2)
        assert code == 3 and out == "" and "POST /platform/operators/{operator_id}/activation-code" in err
        refused = audit_for(su, REFUSED, since)
        assert [r[8]["reason"] for r in refused] == ["active_operator_admin_exists"] and refused[0][3] == "PlatformBootstrap" and refused[0][2] is None
        # ... and that normal, authenticated route works for that custodian
        issued = operator.client.post(f"/platform/operators/{id2}/activation-code", json=operator.step())
        assert issued.status_code == 201, issued.text
        stack.activate(id2, email2, issued.json()["activation_code"])

    def test_one_lost_code_with_the_other_custodian_still_waiting(self, world, capsys):
        """The second case of the finding: ONE code lost (not both lapsed). The command works on the one custodian only; nothing else changes."""
        stack, ((id1, email1, old1), (id2, email2, old2)) = world
        before2 = row_of(stack.su, id2)
        code, out, err = run(capsys=capsys, email=email1.upper())  # the address is matched case-insensitively
        assert code == 0, err
        assert row_of(stack.su, id2) == before2
        stack.activate(id1, email1, printed_code(err))


class TestRefusals:
    def refused(self, world, capsys, reason, exit_code=3, **kwargs):
        stack, _ = world
        since = last_log_id(stack.su)
        before = stack.su.execute("SELECT operator_id, activation_code_hash, activation_code_expires_at, status FROM platform_operators ORDER BY email").fetchall()
        code, out, err = run(capsys=capsys, **kwargs)
        assert code == exit_code and out == "", (code, err)
        assert "Nothing was changed" in err and not re.search(r"^    \S{40,}$", err, re.M)  # no code was printed
        assert stack.su.execute("SELECT operator_id, activation_code_hash, activation_code_expires_at, status FROM platform_operators ORDER BY email").fetchall() == before
        assert audit_for(stack.su, REISSUED, since) == []
        rows = audit_for(stack.su, REFUSED, since)
        assert len(rows) == 1 and rows[0][3] == "PlatformBootstrap" and rows[0][2] is None and rows[0][7] == "denied"
        assert rows[0][8]["reason"] == reason
        assert set(rows[0][8]) <= {"actor_kind", "reason", "os_user", "host"}  # reason only: no attester, no context, no e-mail, no secret
        return rows[0]

    def test_an_unknown_address(self, world, capsys):
        row = self.refused(world, capsys, "operator_not_found", email="nobody@platform.test")
        assert row[6] is None

    def test_a_disabled_operator(self, world, capsys):
        stack, ((id1, email1, _), _) = world
        stack.su.execute(
            "UPDATE platform_operators SET status = 'disabled', disabled_at = now(), disabled_by = operator_id, password_hash = 'x' WHERE operator_id = %s", (id1,)
        )
        row = self.refused(world, capsys, "operator_disabled", email=email1)
        assert row[6] == str(id1)

    def test_a_non_bootstrap_operator(self, world, capsys):
        stack, ((id1, _, _), (id2, _, _)) = world
        extra = str(uuid.uuid4())
        stack.su.execute(
            "INSERT INTO platform_operators (operator_id, email, display_name, role, status, activation_code_hash, activation_code_expires_at, created_by, approved_by, approved_at) "
            "VALUES (%s, 'proposed@platform.test', 'Proposed', 'support_admin', 'pending_activation', %s, now() + interval '1 day', %s, %s, now())",
            (extra, "$2b$04$" + "a" * 53, id1, id2),
        )
        self.refused(world, capsys, "operator_not_bootstrap_origin", email="proposed@platform.test")

    @pytest.mark.parametrize(
        "update",
        [
            "password_hash = 'x'",  # has a password
            "totp_secret = 'x', totp_enrolled_at = now()",  # has an authenticator
            "status = 'active', password_hash = 'x', role = 'support_agent'",  # active (a non-admin, so no admin exists: the activation check alone refuses)
        ],
    )
    def test_an_operator_that_has_activated_or_started_to(self, world, capsys, update):
        stack, ((id1, email1, _), _) = world
        stack.su.execute(f"UPDATE platform_operators SET {update} WHERE operator_id = %s", (id1,))  # noqa: S608 -- test-owned constants
        self.refused(world, capsys, "operator_already_activated", email=email1)

    def test_an_operator_who_ever_held_a_session(self, world, capsys):
        stack, ((id1, email1, _), _) = world
        stack.su.execute(
            "INSERT INTO platform_sessions (operator_id, token_hash, expires_at) VALUES (%s, %s, now() + interval '1 hour')", (id1, b"\x01" * 32)
        )
        self.refused(world, capsys, "operator_already_activated", email=email1)

    def test_an_active_operator_admin_means_the_normal_route_only(self, world, capsys):
        stack, ((id1, email1, _), (id2, email2, _)) = world
        stack.su.execute("UPDATE platform_operators SET status = 'active', password_hash = 'x' WHERE operator_id = %s", (id1,))
        row = self.refused(world, capsys, "active_operator_admin_exists", email=email2)
        assert row[6] == str(id2)
        code, out, err = run(capsys=capsys, email=email2)
        assert "activation-code" in err and "authenticated route" in err

    @pytest.mark.parametrize(
        "kwargs, reason",
        [
            ({"attesters": ()}, "hospital_authorisation_missing"),  # neither role
            ({"attesters": GEPER}, "hospital_authorisation_missing"),  # no hospital authorisation
            ({"attesters": HOSPITAL}, "geper_security_verification_missing"),  # no independent GEPER Security verification
            ({"attesters": HOSPITAL[:2] + GEPER}, "hospital_authorisation_missing"),  # the hospital's reference is missing
            ({"attesters": HOSPITAL + GEPER[:2]}, "geper_security_verification_missing"),  # the GEPER reference is missing
            ({"attesters": HOSPITAL[:3] + ("  ",) + GEPER}, "hospital_authorisation_missing"),  # a blank reference
            ({"attesters": HOSPITAL[:1] + ("  ",) + HOSPITAL[2:] + GEPER}, "hospital_authorisation_missing"),  # a blank name
            (
                {"attesters": HOSPITAL + ("--geper-security-verifier", "dr   ALICE hospital", "--geper-security-verification-reference", "SEC-1")},
                "attesters_not_distinct",
            ),  # the same person in both slots (case and spacing do not make two people)
            (
                {"attesters": HOSPITAL + ("--geper-security-verifier", "Bob Security", "--geper-security-verification-reference", "hosp-auth-2026-11-29-01")},
                "attestation_references_not_distinct",
            ),  # one record cited twice
            ({"attesters": HOSPITAL + GEPER[:1] + ("B" * 121,) + GEPER[2:]}, "invalid_attestation"),
            ({"attesters": HOSPITAL[:3] + ("R" * 201,) + GEPER}, "invalid_attestation"),
            ({"attesters": ("--hospital-authoriser", "A\x00B") + HOSPITAL[2:] + GEPER}, "invalid_attestation"),
            ({"context": "c" * 501}, "invalid_operating_context"),
            ({"context": "   "}, "invalid_operating_context"),
            ({"context": None}, "invalid_operating_context"),
            ({"context": "line one\nline two"}, "invalid_operating_context"),
        ],
    )
    def test_missing_swapped_duplicate_or_malformed_attestations_and_contexts(self, world, capsys, kwargs, reason):
        stack, ((id1, email1, _), _) = world
        self.refused(world, capsys, reason, exit_code=4, email=email1, **kwargs)

    def test_the_old_two_unnamed_attesters_form_no_longer_exists(self, world, capsys):
        stack, ((id1, email1, _), _) = world
        with pytest.raises(SystemExit) as exit_info:
            run("--attested-by", "A", "--attested-by", "B", capsys=capsys, email=email1)
        assert exit_info.value.code == 2

    def test_each_role_is_recorded_under_its_own_name_and_a_swap_is_visible(self, world, capsys):
        """The names are never interchangeable: the audit row keeps which person stood in which role."""
        stack, ((id1, email1, _), _) = world
        swapped = ("--hospital-authoriser", "Bob Security", "--hospital-authorisation-reference", "SEC-VERIF-0042",
                   "--geper-security-verifier", "Dr Alice Hospital", "--geper-security-verification-reference", "HOSP-AUTH-2026-11-29-01")
        assert run(capsys=capsys, email=email1, attesters=swapped)[0] == 0
        details = audit_for(stack.su, REISSUED)[0][8]
        assert details["hospital_authoriser"] == "Bob Security" and details["geper_security_verifier"] == "Dr Alice Hospital"  # recorded as typed: the HUMAN procedure verifies the roles

    def test_a_missing_or_malformed_address(self, world, capsys):
        self.refused(world, capsys, "invalid_email", exit_code=4, email=None)
        self.refused(world, capsys, "invalid_email", exit_code=4, email="not-an-address")

    def test_a_context_of_exactly_500_characters_is_accepted(self, world, capsys):
        stack, ((id1, email1, _), _) = world
        code, out, err = run(capsys=capsys, email=email1, context="x" * 500)
        assert code == 0, err
        assert audit_for(stack.su, REISSUED)[0][8]["operating_context"] == "x" * 500

    def test_the_limit_of_reissues_per_operator(self, world, capsys):
        stack, ((id1, email1, old), (id2, email2, _)) = world
        assert platform_bootstrap.MAX_REISSUES_PER_OPERATOR == 3
        seen = [old]
        for number in (1, 2, 3):
            code, out, err = run(capsys=capsys, email=email1)
            assert code == 0, err
            seen.append(printed_code(err))
            assert audit_for(stack.su, REISSUED)[-1][8]["reissue_number"] == number
        assert len(set(seen)) == 4
        for dead in seen[:-1]:  # every earlier code died when the next one was issued
            refuse_activation(stack, email1, dead)
        hash_before = row_of(stack.su, id1)[1]
        row = self.refused(world, capsys, "reissue_limit_reached", email=email1)
        assert row[6] == str(id1) and row_of(stack.su, id1)[1] == hash_before
        code, out, err = run(capsys=capsys, email=email1)
        assert "database administrator" in err and "founder" in err
        # the limit is PER operator: the other custodian can still be re-issued
        assert run(capsys=capsys, email=email2)[0] == 0
        # the last code that was issued still activates
        stack.activate(id1, email1, seen[-1])


class TestWhoMayRunIt:
    @pytest.mark.parametrize(
        "role", ["clinical_platform", "clinical_web", "clinical_worker", "clinical_auth", "clinical_app", "clinical_retention"]
    )
    def test_no_application_role_can_run_it(self, world, capsys, monkeypatch, role):
        from psycopg.conninfo import make_conninfo

        stack, ((id1, email1, _), _) = world
        monkeypatch.setenv("CLINICAL_BOOTSTRAP_DSN", make_conninfo(DSN, user=role, password=_LOCAL_TEST_PASSWORD))
        before = row_of(stack.su, id1)
        since = last_log_id(stack.su)
        code, out, err = run(capsys=capsys, email=email1)
        assert code == 2 and out == "" and "REFUSED" in err and "administrative" in err and "Nothing was changed" in err
        assert row_of(stack.su, id1) == before
        assert audit_for(stack.su, None, since) == []  # such a role cannot (and must not) write the audit row; nothing happened

    def test_a_login_role_without_the_owner_privileges_is_refused(self, world, capsys, monkeypatch):
        from psycopg.conninfo import make_conninfo

        stack, ((id1, email1, _), _) = world
        stack.su.execute(f"DROP ROLE IF EXISTS wp10_nopriv; CREATE ROLE wp10_nopriv LOGIN PASSWORD '{_LOCAL_TEST_PASSWORD}'")  # noqa: S608
        try:
            monkeypatch.setenv("CLINICAL_BOOTSTRAP_DSN", make_conninfo(DSN, user="wp10_nopriv", password=_LOCAL_TEST_PASSWORD))
            before = row_of(stack.su, id1)
            code, out, err = run(capsys=capsys, email=email1)
            assert code == 2 and "OWNER" in err and row_of(stack.su, id1) == before
        finally:
            stack.su.execute("DROP ROLE IF EXISTS wp10_nopriv")

    def test_a_role_with_every_grant_but_subject_to_row_security_is_refused_because_the_decision_would_fail_open(self, world, capsys, monkeypatch):
        """Row policies hide `platform_operators` / `audit_log` rows from a non-owner: the checks "no active operator_admin" and "re-issue count" would read nothing."""
        from psycopg.conninfo import make_conninfo

        stack, ((id1, email1, _), _) = world
        su = stack.su
        su.execute(f"DROP ROLE IF EXISTS wp10_granted; CREATE ROLE wp10_granted LOGIN PASSWORD '{_LOCAL_TEST_PASSWORD}'")  # noqa: S608
        su.execute("GRANT USAGE ON SCHEMA public TO wp10_granted")
        su.execute("GRANT SELECT, UPDATE ON platform_operators TO wp10_granted; GRANT SELECT ON audit_log, platform_sessions TO wp10_granted")
        su.execute("GRANT EXECUTE ON FUNCTION public._platform_audit(uuid,uuid,text,text,text,text,text,jsonb,inet) TO wp10_granted")
        try:
            monkeypatch.setenv("CLINICAL_BOOTSTRAP_DSN", make_conninfo(DSN, user="wp10_granted", password=_LOCAL_TEST_PASSWORD))
            before = row_of(su, id1)
            code, out, err = run(capsys=capsys, email=email1)
            assert code == 2 and "OWNER" in err and row_of(su, id1) == before
        finally:
            su.execute("REASSIGN OWNED BY wp10_granted TO postgres; DROP OWNED BY wp10_granted; DROP ROLE IF EXISTS wp10_granted")

    def test_a_non_superuser_that_owns_the_objects_works_and_nothing_else_is_needed(self, world, capsys, monkeypatch):
        """The least privilege that works: the OWNER of the three tables and the audit helper (the role that applied the migrations), not a superuser."""
        from psycopg.conninfo import make_conninfo

        stack, ((id1, email1, _), _) = world
        su = stack.su
        su.execute(f"DROP ROLE IF EXISTS wp10_owner; CREATE ROLE wp10_owner LOGIN PASSWORD '{_LOCAL_TEST_PASSWORD}'")  # noqa: S608
        su.execute("GRANT USAGE ON SCHEMA public TO wp10_owner")
        for table in ("platform_operators", "audit_log", "platform_sessions"):
            su.execute(f"ALTER TABLE public.{table} OWNER TO wp10_owner")  # noqa: S608
        su.execute("ALTER FUNCTION public._platform_audit(uuid,uuid,text,text,text,text,text,jsonb,inet) OWNER TO wp10_owner")
        try:
            assert not su.execute("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = 'wp10_owner'").fetchone()[0]
            monkeypatch.setenv("CLINICAL_BOOTSTRAP_DSN", make_conninfo(DSN, user="wp10_owner", password=_LOCAL_TEST_PASSWORD))
            code, out, err = run(capsys=capsys, email=email1)
            assert code == 0, err
            assert len(audit_for(su, REISSUED)) == 1
        finally:
            su.execute("REASSIGN OWNED BY wp10_owner TO postgres; DROP OWNED BY wp10_owner; DROP ROLE IF EXISTS wp10_owner")

    def test_the_platform_dsn_is_never_a_substitute_and_a_missing_dsn_or_confirmation_changes_nothing(self, world, capsys, monkeypatch):
        stack, ((id1, email1, _), _) = world
        monkeypatch.delenv("CLINICAL_BOOTSTRAP_DSN")
        from clinical.tests.platform_support import platform_dsn

        monkeypatch.setenv("CLINICAL_PLATFORM_DSN", platform_dsn())  # present, and not read
        before = row_of(stack.su, id1)
        code, out, err = run(capsys=capsys, email=email1)
        assert code == 2 and out == "" and "CLINICAL_BOOTSTRAP_DSN" in err and "postgresql" not in err
        monkeypatch.setenv("CLINICAL_BOOTSTRAP_DSN", DSN)
        code, out, err = run(capsys=capsys, email=email1, yes=False)
        assert code == 2 and out == "" and "--yes" in err and DSN not in err
        assert row_of(stack.su, id1) == before and audit_for(stack.su, REISSUED) == []

    def test_a_connection_failure_changes_nothing_and_prints_no_dsn(self, world, capsys, monkeypatch):
        monkeypatch.setenv("CLINICAL_BOOTSTRAP_DSN", "postgresql://nobody:hunter2@127.0.0.1:1/none")
        code, out, err = run(capsys=capsys, email="x@platform.test")
        assert code == 1 and "hunter2" not in err and "postgresql://" not in err and "SQLSTATE" in err

    def test_the_old_bootstrap_command_line_is_unchanged(self, world, capsys):
        """No subcommand: the original two-custodian bootstrap, with the platform DSN (the Compose job's command)."""
        stack, _ = world
        capsys.readouterr()
        code = platform_bootstrap.main(["--email", "third@platform.test", "--display-name", "Third", "--operating-context", "t", "--yes"])
        out, err = capsys.readouterr()
        assert code == 3 and "closed" in err


class TestOneTransaction:
    def test_a_failing_audit_write_rolls_the_update_back(self, world, capsys, monkeypatch):
        stack, ((id1, email1, _), _) = world
        before = row_of(stack.su, id1)
        since = last_log_id(stack.su)
        real = platform_bootstrap._audit

        def failing(connection, action, *rest):
            if action == REISSUED:
                raise RuntimeError("injected failure after the update")
            return real(connection, action, *rest)

        monkeypatch.setattr(platform_bootstrap, "_audit", failing)
        code, out, err = run(capsys=capsys, email=email1)
        assert code == 1 and out == "" and "RuntimeError" in err
        assert not re.search(r"^    \S{40,}$", err, re.M)  # the code was not printed
        assert row_of(stack.su, id1) == before and audit_for(stack.su, None, since) == []

    def test_a_database_failure_of_the_audit_insert_rolls_the_update_back(self, world, capsys):
        stack, ((id1, email1, _), _) = world
        su = stack.su
        su.execute(
            "CREATE FUNCTION public.wp10_inject() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.action = 'platform_bootstrap_code_reissued' THEN "
            "RAISE EXCEPTION 'injected' USING ERRCODE = 'XX001'; END IF; RETURN NEW; END $$"
        )
        su.execute("CREATE TRIGGER wp10_inject BEFORE INSERT ON public.audit_log FOR EACH ROW EXECUTE FUNCTION public.wp10_inject()")
        before = row_of(su, id1)
        since = last_log_id(su)
        code, out, err = run(capsys=capsys, email=email1)
        assert code == 1 and out == "" and "SQLSTATE XX001" in err and "Nothing was changed" in err
        assert row_of(su, id1) == before and audit_for(su, None, since) == []
        su.execute("DROP TRIGGER wp10_inject ON public.audit_log")
        assert run(capsys=capsys, email=email1)[0] == 0  # the same command succeeds once the injected fault is gone
        assert len(audit_for(su, REISSUED, since)) == 1

    def test_a_refusal_that_cannot_be_recorded_is_a_failure_not_a_clean_refusal(self, world, capsys, monkeypatch):
        stack, _ = world
        monkeypatch.setattr(platform_bootstrap, "_audit", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("audit down")))
        code, out, err = run(capsys=capsys, email="nobody@platform.test")
        assert code == 1 and "failed (RuntimeError)" in err


class TestExpiryCap:
    def test_every_reissue_expires_within_72_hours_whatever_the_number_of_reissues(self, world, capsys):
        stack, ((id1, email1, _), _) = world
        assert 0 < platform_access.ACTIVATION_CODE_HOURS <= 72
        for _ in range(platform_bootstrap.MAX_REISSUES_PER_OPERATOR):
            assert run(capsys=capsys, email=email1)[0] == 0
            assert stack.su.execute(
                "SELECT activation_code_expires_at <= now() + interval '72 hours' AND activation_code_expires_at > now() + interval '23 hours' "
                "FROM platform_operators WHERE operator_id = %s",
                (id1,),
            ).fetchone()[0]

    def test_the_stored_code_is_exactly_what_the_existing_activation_path_verifies(self, world, capsys):
        """bcrypt text within the 20..200 characters the 0024 functions require; verified by the production hasher."""
        from clinical.data_access import BcryptHasher

        stack, ((id1, email1, _), _) = world
        code, out, err = run(capsys=capsys, email=email1)
        stored = row_of(stack.su, id1)[1]
        assert 20 <= len(stored) <= 200 and BcryptHasher().verify(printed_code(err), stored)


class TestStructure:
    def test_it_is_not_a_route_and_the_bootstrap_job_cannot_run_it(self):
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[2]
        for name in ("platform_endpoints.py", "platform_app.py", "platform_access.py"):
            text = (root / "clinical" / name).read_text(encoding="utf-8")
            assert "reissue-code" not in text and "reissue_main" not in text and "REISSUE_COMMAND" not in text, name
            assert "import platform_bootstrap" not in text and "from clinical.platform_bootstrap" not in text, name
        compose = (root / "docker-compose.clinical.yml").read_text(encoding="utf-8")
        job = compose.split("clinical-platform-bootstrap:")[1].split("clinical-platform-recovery")[0]  # the routine custodian job only (the separate break-glass job follows it: final freeze)
        assert "clinical_bootstrap_dsn" not in job and "CLINICAL_BOOTSTRAP_DSN" not in job  # the routine custodian job holds no administrative credential

    def test_the_command_reads_only_the_administrative_dsn_and_never_the_platform_one(self):
        import inspect

        source = inspect.getsource(platform_bootstrap.reissue_main)
        assert "ADMIN_DSN_ENV" in source and "dsn_for" not in source and "CLINICAL_PLATFORM_DSN" not in source
        assert platform_bootstrap.ADMIN_DSN_ENV == "CLINICAL_BOOTSTRAP_DSN"
        assert {"clinical_platform", "clinical_web", "clinical_worker", "clinical_auth", "clinical_app", "clinical_retention"} == set(platform_bootstrap._REFUSED_ROLES)

    def test_the_administrative_dsn_is_read_in_exactly_one_place_and_only_by_this_module_of_the_platform_family(self):
        import ast
        import inspect
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[2]
        for path in sorted((root / "clinical").glob("platform_*.py")):
            text = path.read_text(encoding="utf-8")
            assert ("CLINICAL_BOOTSTRAP_DSN" in text) == (path.name == "platform_bootstrap.py"), path.name
        tree = ast.parse(inspect.getsource(platform_bootstrap))
        readers = [
            fn.name
            for fn in ast.walk(tree)
            if isinstance(fn, ast.FunctionDef)
            for node in ast.walk(fn)
            if isinstance(node, ast.Name) and node.id == "ADMIN_DSN_ENV" and isinstance(node.ctx, ast.Load)
        ]
        assert set(readers) == {"reissue_main"}, readers

    def test_the_audit_goes_through_the_one_internal_helper_and_the_update_and_audit_share_the_transaction(self):
        import inspect

        helper = inspect.getsource(platform_bootstrap._audit)
        assert "public._platform_audit" in helper and "INSERT" not in helper.upper().replace("INSERT_", "")
        body = inspect.getsource(platform_bootstrap.reissue_main)
        update, audit, commit = body.index("UPDATE public.platform_operators"), body.index("REISSUE_ACTION,"), body.index("connection.commit()")
        assert update < audit < commit  # the update, then its audit row, then ONE commit
        assert body.count("connection.commit()") == 1  # the only commit in the function body (the refusal's own commit lives in _record_refusal)

    def test_the_audit_details_never_name_a_secret(self):
        """The helper's own guard refuses these keys; the command's keys must not trip it."""
        key = re.compile("(passw|secret|token|hash|backup|totp|enrol|activation|credential)", re.I)
        import inspect

        source = inspect.getsource(platform_bootstrap)
        for literal in re.findall(r'"([a-z_]+)":', source):
            assert not key.search(literal), literal
