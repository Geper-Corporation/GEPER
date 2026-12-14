"""
Migration 0025 (ONB-51 and ONB-41, founder decisions of 2026-12-02), exercised as REAL `clinical_platform` logins on scratch PostgreSQL.

PART A, ONB-51: the platform reads EXACTLY ONE hospital-side event, through a DATA-MINIMISED function (no user_id, no ip_address, no details).
  * `invitation_accepted` of an INITIAL-ADMINISTRATOR invitation (actor role NULL, resource_type `staff_invitation`, resource_id naming an invitation of
    the same organisation) is visible to a bound operator, and to nobody else;
  * every neighbour is invisible: the same action for a staff-member or password-reset invitation, another action (`user_activated`,
    `second_factor_enrolled`, `role_assigned`) for the same initial-administrator invitation, a row whose actor role is set, a row whose resource_id
    names no invitation, and a row that names the invitation of ANOTHER organisation;
  * an unbound transaction reads nothing at all.

PART B, ONB-41: the credential verifier.
  * the platform role cannot read `password_hash`, `totp_secret`, `activation_code_hash` or the backup-code table, nor write a counter or a mark, by
    table, by column or through `SELECT *`; the non-secret columns stay readable;
  * EXISTING bcrypt hashes keep verifying: `$2b$` (what the Python library writes), `$2a$`, `$2y$`, the AUTH-14 long-password form `$gs256$`, non-ASCII
    passwords, and the cost the stored hash was made with; a wrong password, an over-long password against a plain hash and NUL-free garbage verify as no;
  * the encrypted authenticator secret is released ONLY for a verified password on an active, unlocked, enrolled operator;
  * a backup code is single-use; an authenticator step is single-use and monotone; the lockout counts and locks at the configured maximum;
  * the activation check releases its fingerprint only for a live, correct code; no function returns a stored hash.
The HTTP flows (login, activation, MFA enrolment and verification, recovery, change password, break-glass re-issue) are exercised end to end by the
existing `test_onb_platform_*` and `test_onb_db_*` files, which this change leaves green (see the 0025 report).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import uuid

import pytest

from clinical.data_access import BcryptHasher
from clinical.tests.onb_db_support import new_operator, new_platform_session, platform_conn, run
from clinical.tests.verify_data11_support import world  # noqa: F401  (fixture)

# ruff: noqa: F811

HASHER = BcryptHasher(rounds=4)
PASSWORD = "correct horse battery staple 42"
NOW = dt.datetime.now(dt.timezone.utc)


def _row(got):
    assert got[0] == "ok", got
    return got[1]


def _operator(conn, *, password=PASSWORD, status="active", code=None, totp="enc-secret", locked=None, hash_override=None, expires=None):
    """SETUP ONLY (superuser): an operator whose password hash is a REAL bcrypt hash of `password` (or `hash_override`)."""
    operator = new_operator(conn, None, "support_admin", status, bootstrap=True)
    conn.execute(
        "UPDATE platform_operators SET password_hash = %s, totp_secret = %s, totp_enrolled_at = CASE WHEN %s::text IS NULL THEN NULL ELSE now() END, "
        "  locked_until = %s, activation_code_hash = %s, activation_code_expires_at = %s WHERE operator_id = %s",
        (
            hash_override if hash_override is not None else (HASHER.hash(password) if password is not None else None),
            totp,
            totp,
            locked,
            HASHER.hash(code) if code else None,
            expires,
            operator,
        ),
    )
    email = conn.execute("SELECT email FROM platform_operators WHERE operator_id = %s", (operator,)).fetchone()[0]
    return operator, email


def _check(email, password, now=None):
    with platform_conn() as c:
        return _row(run(c, "SELECT * FROM public.platform_cred_password_check(%s, %s, %s)", (email, password, now or NOW)))


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# PART A: ONB-51
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def _visible_log_ids(token, ids):
    """The rows of the DATA-MINIMISED function, restricted to `ids`."""
    with platform_conn(token) as c:
        return {r[0] for r in c.execute("SELECT log_id FROM public.platform_initial_admin_acceptances(NULL, NULL, 500) WHERE log_id = ANY(%s)", (list(ids),)).fetchall()}


def _table_visible_log_ids(token, ids):
    with platform_conn(token) as c:
        return {r[0] for r in c.execute("SELECT log_id FROM audit_log WHERE log_id = ANY(%s)", (list(ids),)).fetchall()}


class TestOnb51TheOneHospitalEventTheOperatorMaySee:
    @pytest.fixture()
    def scene(self, world):
        conn = world.conn
        admin = new_operator(conn, None, "support_admin", bootstrap=True)
        token = new_platform_session(conn, admin)
        org = conn.execute(
            "INSERT INTO organisations (org_id, name, created_at) VALUES (gen_random_uuid(), %s, now()) RETURNING org_id", (f"H-{uuid.uuid4().hex[:6]}",)
        ).fetchone()[0]
        other_org = conn.execute(
            "INSERT INTO organisations (org_id, name, created_at) VALUES (gen_random_uuid(), %s, now()) RETURNING org_id", (f"O-{uuid.uuid4().hex[:6]}",)
        ).fetchone()[0]

        def invitation(org_id, purpose):
            row = conn.execute(
                "INSERT INTO staff_invitations (org_id, email, purpose, proposed_roles, token_hash, expires_at, created_by_operator) "
                "VALUES (%s, %s, %s, %s, %s, now() + interval '1 day', %s) RETURNING invitation_id",
                (org_id, f"x-{uuid.uuid4().hex[:6]}@h.test", purpose, ["Administrator"] if purpose == "initial_administrator" else [], uuid.uuid4().bytes * 2, admin),
            ).fetchone()
            return row[0]

        def invitation_staff(org_id):  # created by a hospital user, not an operator: needs a user in that org
            user = conn.execute(
                "INSERT INTO users (org_id, email, password_hash, password_changed_at, created_at, updated_at) VALUES (%s, %s, 'x', now(), now(), now()) RETURNING user_id", (org_id, f"u-{uuid.uuid4().hex[:6]}@h.test")
            ).fetchone()[0]
            return conn.execute(
                "INSERT INTO staff_invitations (org_id, email, purpose, proposed_roles, token_hash, expires_at, created_by_user) "
                "VALUES (%s, %s, 'staff_member', %s, %s, now() + interval '1 day', %s) RETURNING invitation_id",
                (org_id, f"s-{uuid.uuid4().hex[:6]}@h.test", ["Orderer"], uuid.uuid4().bytes * 2, user),
            ).fetchone()[0]

        def audit(org_id, action, resource, actor_role=None, resource_type="staff_invitation"):
            return conn.execute(
                'INSERT INTO audit_log (org_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details) '
                "VALUES (%s, now(), %s, %s, %s, %s, 'success', '{}'::jsonb) RETURNING log_id",
                (org_id, actor_role, action, resource_type, str(resource)),
            ).fetchone()[0]

        return type("Scene", (), dict(conn=conn, token=token, org=org, other_org=other_org, invitation=staticmethod(invitation),
                                     invitation_staff=staticmethod(invitation_staff), audit=staticmethod(audit)))

    def test_the_accepted_row_of_an_initial_administrator_invitation_is_returned_to_a_bound_operator_only(self, scene):
        inv = scene.invitation(scene.org, "initial_administrator")
        row = scene.audit(scene.org, "invitation_accepted", inv)
        assert _visible_log_ids(scene.token, [row]) == {row}
        with platform_conn() as unbound:  # no binding: zero rows, never an error
            assert unbound.execute("SELECT count(*) FROM public.platform_initial_admin_acceptances(NULL, NULL, 500)").fetchone()[0] == 0

    def test_data_minimisation_only_five_columns_and_no_user_or_address(self, scene):
        inv = scene.invitation(scene.org, "initial_administrator")
        user = scene.conn.execute(
            "INSERT INTO users (org_id, email, password_hash, password_changed_at, created_at, updated_at) VALUES (%s, %s, 'x', now(), now(), now()) RETURNING user_id",
            (scene.org, f"a-{uuid.uuid4().hex[:6]}@h.test"),
        ).fetchone()[0]
        row = scene.conn.execute(
            'INSERT INTO audit_log (org_id, user_id, "timestamp", action, resource_type, resource_id, outcome, details, ip_address) '
            "VALUES (%s, %s, now(), 'invitation_accepted', 'staff_invitation', %s, 'success', '{\"secret\": \"nope\"}'::jsonb, '203.0.113.9') RETURNING log_id",
            (scene.org, user, str(inv)),
        ).fetchone()[0]
        with platform_conn(scene.token) as c:
            cur = c.execute("SELECT * FROM public.platform_initial_admin_acceptances(%s, NULL, 10)", (scene.org,))
            names = [d.name for d in cur.description]
            rows = cur.fetchall()
        assert names == ["log_id", "org_id", "timestamp", "invitation_id", "outcome"]
        assert [r[0] for r in rows] == [row] and str(user) not in repr(rows) and "203.0.113.9" not in repr(rows) and "nope" not in repr(rows)

    def test_the_table_itself_still_shows_the_operator_no_hospital_row_and_the_policy_is_unchanged_from_0024(self, scene, world):
        inv = scene.invitation(scene.org, "initial_administrator")
        row = scene.audit(scene.org, "invitation_accepted", inv)
        assert _table_visible_log_ids(scene.token, [row]) == set()      # user_id / ip_address of that row are NOT reachable through the table
        policy = world.conn.execute("SELECT qual FROM pg_policies WHERE tablename = 'audit_log' AND policyname = 'platform_read'").fetchone()[0]
        assert "invitation_accepted" not in policy and "PlatformOperator" in policy and "platform_operator_is_bound" in policy

    def test_every_neighbour_of_that_row_is_not_returned(self, scene):
        inv = scene.invitation(scene.org, "initial_administrator")
        staff = scene.invitation_staff(scene.org)
        foreign = scene.invitation(scene.other_org, "initial_administrator")
        hidden = {
            "staff-member invitation": scene.audit(scene.org, "invitation_accepted", staff),
            "other action, same invitation": scene.audit(scene.org, "user_activated", inv),
            "second factor enrolled": scene.audit(scene.org, "second_factor_enrolled", inv),
            "role assigned": scene.audit(scene.org, "role_assigned", inv),
            "an actor role is set": scene.audit(scene.org, "invitation_accepted", inv, actor_role="Administrator"),
            "another resource type": scene.audit(scene.org, "invitation_accepted", inv, resource_type="user"),
            "names no invitation": scene.audit(scene.org, "invitation_accepted", uuid.uuid4()),
            "not a uuid": scene.audit(scene.org, "invitation_accepted", "onb51-probe"),
            "invitation of another organisation": scene.audit(scene.org, "invitation_accepted", foreign),
            "no organisation": scene.audit(None, "invitation_accepted", inv),
        }
        got = _visible_log_ids(scene.token, hidden.values())
        assert got == set(), {k for k, v in hidden.items() if v in got}

    def test_organisation_isolation_the_filter_and_the_invitation_must_agree(self, scene):
        inv_a = scene.invitation(scene.org, "initial_administrator")
        inv_b = scene.invitation(scene.other_org, "initial_administrator")
        row_a = scene.audit(scene.org, "invitation_accepted", inv_a)
        row_b = scene.audit(scene.other_org, "invitation_accepted", inv_b)
        with platform_conn(scene.token) as c:
            only_a = {r[0] for r in c.execute("SELECT log_id FROM public.platform_initial_admin_acceptances(%s, NULL, 500)", (scene.org,)).fetchall()}
            only_b = {r[0] for r in c.execute("SELECT log_id FROM public.platform_initial_admin_acceptances(%s, NULL, 500)", (scene.other_org,)).fetchall()}
            nobody = {r[0] for r in c.execute("SELECT log_id FROM public.platform_initial_admin_acceptances(%s, NULL, 500)", (uuid.uuid4(),)).fetchall()}
        assert row_a in only_a and row_b not in only_a and row_b in only_b and row_a not in only_b and nobody == set()

    def test_paging_and_limit_are_bounded(self, scene):
        ids = [scene.audit(scene.org, "invitation_accepted", scene.invitation(scene.org, "initial_administrator")) for _ in range(3)]
        with platform_conn(scene.token) as c:
            page = [r[0] for r in c.execute("SELECT log_id FROM public.platform_initial_admin_acceptances(%s, NULL, 2)", (scene.org,)).fetchall()]
            older = [r[0] for r in c.execute("SELECT log_id FROM public.platform_initial_admin_acceptances(%s, %s, 2)", (scene.org, page[-1])).fetchall()]
            zero = c.execute("SELECT count(*) FROM public.platform_initial_admin_acceptances(%s, NULL, 0)", (scene.org,)).fetchone()[0]
        assert page == sorted(ids, reverse=True)[:2] and older == [min(ids)] and zero == 1   # a limit below 1 is raised to 1

    def test_a_disabled_operator_cannot_bind_and_other_roles_cannot_execute(self, scene):
        inv = scene.invitation(scene.org, "initial_administrator")
        scene.audit(scene.org, "invitation_accepted", inv)
        scene.conn.execute(
            "UPDATE platform_operators SET status = 'disabled', disabled_at = now(), disabled_by = operator_id "
            "WHERE operator_id = (SELECT operator_id FROM platform_sessions ORDER BY created_at DESC LIMIT 1)"
        )
        import psycopg

        with pytest.raises(psycopg.errors.InvalidAuthorizationSpecification):   # a disabled operator cannot bind, so the function is out of reach
            with platform_conn(scene.token):
                pass
        for role in ("clinical_app", "clinical_retention", "PUBLIC"):
            if role == "PUBLIC" or scene.conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,)).fetchone():
                holds = scene.conn.execute(
                    "SELECT has_function_privilege(%s, 'public.platform_initial_admin_acceptances(uuid,bigint,integer)', 'EXECUTE')", (role,)
                ).fetchone()[0] if role != "PUBLIC" else scene.conn.execute(
                    "SELECT EXISTS (SELECT 1 FROM pg_proc p, aclexplode(p.proacl) a WHERE p.proname = 'platform_initial_admin_acceptances' AND a.grantee = 0)"
                ).fetchone()[0]
                assert holds is False, role

    def test_operator_origin_rows_stay_visible_through_the_table_exactly_as_before(self, scene):
        a = scene.audit(None, "platform_session_minted", uuid.uuid4(), actor_role="PlatformOperator", resource_type="platform_session")
        b = scene.audit(None, "platform_bootstrap_code_reissued", uuid.uuid4(), actor_role="PlatformBootstrap", resource_type="platform_operator")
        c = scene.audit(scene.org, "something_tenant", uuid.uuid4(), actor_role="Interpreter", resource_type="report")
        assert _table_visible_log_ids(scene.token, [a, b, c]) == {a, b}


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# PART B: ONB-41
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestOnb41TheCredentialsAreUnreachableForThePlatformRole:
    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT password_hash FROM public.platform_operators",
            "SELECT totp_secret FROM public.platform_operators",
            "SELECT activation_code_hash FROM public.platform_operators",
            "SELECT * FROM public.platform_operators",
            "SELECT o.* FROM public.platform_operators o",
            "SELECT count(*) FROM public.platform_operator_backup_codes",
            "SELECT code_hash FROM public.platform_operator_backup_codes",
            "UPDATE public.platform_operators SET failed_login_attempts = 0",
            "UPDATE public.platform_operators SET locked_until = NULL",
            "UPDATE public.platform_operators SET auth_verified_at = now()",
            "UPDATE public.platform_operators SET totp_last_used_step = 1",
            "UPDATE public.platform_operators SET password_hash = 'x'",
            "UPDATE public.platform_operator_backup_codes SET used_at = now()",
            "INSERT INTO public.platform_operator_backup_codes (operator_id, code_hash) VALUES (gen_random_uuid(), 'x')",
            "DELETE FROM public.platform_operator_backup_codes",
        ],
    )
    def test_direct_access_is_refused_with_42501(self, world, sql):
        _operator(world.conn)
        with platform_conn() as c:
            got = run(c, sql)
        assert got[0] == "err" and got[1] == "42501", (sql, got)

    def test_the_bound_operator_has_no_more_reach_than_the_unbound_one(self, world):
        operator, _ = _operator(world.conn)
        token = new_platform_session(world.conn, operator)
        with platform_conn(token) as c:
            for sql in (
                "SELECT password_hash FROM public.platform_operators",
                "SELECT totp_secret FROM public.platform_operators",
                "SELECT activation_code_hash FROM public.platform_operators",
                "SELECT code_hash FROM public.platform_operator_backup_codes",
                "UPDATE public.platform_operators SET failed_login_attempts = 0",
            ):
                got = run(c, sql)
                assert got[0] == "err" and got[1] == "42501", (sql, got)

    def test_the_non_secret_columns_stay_readable_and_activation_code_set_is_a_fact_not_a_hash(self, world):
        operator, email = _operator(world.conn, code="an-activation-code-1234567890", expires=NOW + dt.timedelta(hours=1))
        with platform_conn() as c:
            got = _row(run(c, "SELECT email, status, locked_until, activation_code_set, totp_enrolled_at IS NOT NULL FROM public.platform_operators WHERE operator_id = %s", (operator,)))
        assert got == [(email, "active", None, True, True)]

    def test_the_generated_column_follows_the_hash(self, world):
        operator, _ = _operator(world.conn, code=None)
        assert world.conn.execute("SELECT activation_code_set FROM platform_operators WHERE operator_id = %s", (operator,)).fetchone()[0] is False
        world.conn.execute(
            "UPDATE platform_operators SET activation_code_hash = 'x', activation_code_expires_at = now() + interval '1 hour' WHERE operator_id = %s",
            (operator,),
        )
        assert world.conn.execute("SELECT activation_code_set FROM platform_operators WHERE operator_id = %s", (operator,)).fetchone()[0] is True


class TestOnb41ExistingBcryptHashesKeepVerifying:
    def test_the_python_bcrypt_hash_verifies_in_the_database_and_a_wrong_password_does_not(self, world):
        _op, email = _operator(world.conn)
        assert HASHER.hash(PASSWORD).startswith("$2b$")  # what existing operators hold
        ok = _check(email, PASSWORD)
        assert len(ok) == 1 and ok[0][4] is True and ok[0][6] == "enc-secret"
        bad = _check(email, PASSWORD + "x")
        assert bad[0][4] is False and bad[0][6] is None

    @pytest.mark.parametrize("prefix", ["$2a$", "$2y$", "$2b$"])
    def test_the_bcrypt_prefix_variants_verify(self, world, prefix):
        import bcrypt

        raw = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(4)).decode()
        stored = prefix + raw[4:]
        _op, email = _operator(world.conn, hash_override=stored)
        assert _check(email, PASSWORD)[0][4] is True and _check(email, "nope-nope-nope-1")[0][4] is False

    @pytest.mark.parametrize("password", ["pässword-Ω-ключ-密码-123", "a" * 72, "b" * 73, "c" * 200, "tab\tand space and éè"])
    def test_non_ascii_and_over_72_byte_passwords_verify_exactly_as_the_application_stores_them(self, world, password):
        _op, email = _operator(world.conn, password=password)
        assert _check(email, password)[0][4] is True
        assert _check(email, password + "!")[0][4] is False
        assert _check(email, password[:-1])[0][4] is False

    def test_the_long_form_is_the_gs256_prefix_and_two_passphrases_equal_in_72_bytes_differ(self, world):
        long_a, long_b = "x" * 72 + "A", "x" * 72 + "B"
        stored = HASHER.hash(long_a)
        assert stored.startswith("$gs256$")
        _op, email = _operator(world.conn, hash_override=stored)
        assert _check(email, long_a)[0][4] is True and _check(email, long_b)[0][4] is False

    def test_an_over_long_candidate_never_matches_a_plain_hash_by_truncation(self, world):
        plain = "p" * 72
        _op, email = _operator(world.conn, password=plain)
        assert _check(email, plain)[0][4] is True
        assert _check(email, plain + "tail")[0][4] is False

    def test_garbage_in_the_hash_column_is_no_match_and_never_an_error(self, world):
        for junk in ("not-a-hash", "$2b$04$short", "$gs256$", "$gs256$not-bcrypt", " "):
            _op, email = _operator(world.conn, hash_override=junk)
            assert _check(email, PASSWORD)[0][4] is False, junk

    def test_cost_12_hashes_verify_too(self, world):
        stored = BcryptHasher(rounds=12).hash(PASSWORD)
        _op, email = _operator(world.conn, hash_override=stored)
        assert _check(email, PASSWORD)[0][4] is True


class TestOnb41TheEncryptedSecretIsReleasedOnlyAfterAVerifiedPassword:
    def test_unknown_operator_returns_no_row(self, world):
        assert _check("nobody@platform.test", PASSWORD) == []

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"locked": NOW + dt.timedelta(minutes=10)},  # locked at the service's clock
            {"status": "pending_activation", "totp": None},  # not active
        ],
    )
    def test_a_correct_password_on_a_locked_or_inactive_operator_releases_nothing(self, world, kwargs):
        _op, email = _operator(world.conn, **kwargs)
        got = _check(email, PASSWORD)
        assert got and got[0][6] is None

    def test_a_disabled_operator_releases_nothing(self, world):
        op, email = _operator(world.conn)
        world.conn.execute("UPDATE platform_operators SET status = 'disabled', disabled_at = now(), disabled_by = operator_id WHERE operator_id = %s", (op,))
        got = _check(email, PASSWORD)
        assert got[0][1] == "disabled" and got[0][6] is None

    def test_the_lock_is_judged_at_the_callers_clock(self, world):
        _op, email = _operator(world.conn, locked=NOW + dt.timedelta(minutes=10))
        assert _check(email, PASSWORD, now=NOW)[0][6] is None  # still locked
        assert _check(email, PASSWORD, now=NOW + dt.timedelta(minutes=11))[0][6] == "enc-secret"  # the lock has passed

    def test_an_operator_without_a_second_factor_reports_it_and_releases_nothing(self, world):
        _op, email = _operator(world.conn, totp=None)
        got = _check(email, PASSWORD)[0]
        assert got[5] is False and got[6] is None and got[4] is True

    def test_no_function_result_contains_a_stored_hash(self, world):
        _op, email = _operator(world.conn, code="an-activation-code-1234567890", expires=NOW + dt.timedelta(hours=1))
        stored = world.conn.execute("SELECT password_hash, activation_code_hash FROM platform_operators WHERE email = %s", (email,)).fetchone()
        shown = repr(_check(email, PASSWORD)) + repr(_check(email, "wrong-wrong-1"))
        with platform_conn() as c:
            shown += repr(_row(run(c, "SELECT * FROM public.platform_cred_activation_check(%s, %s, %s)", (email, "an-activation-code-1234567890", NOW))))
        assert stored[0] not in shown and stored[1] not in shown and "$2" not in shown


class TestOnb41SingleUseAndCounters:
    def test_a_backup_code_is_consumed_once_and_only_by_its_own_operator(self, world):
        op, _ = _operator(world.conn)
        other, _ = _operator(world.conn)
        for who in (op, other):
            world.conn.execute(
                "INSERT INTO platform_operator_backup_codes (operator_id, code_hash) VALUES (%s, %s), (%s, %s)",
                (who, HASHER.hash("abcde12345"), who, HASHER.hash("fedcb54321")),
            )
        with platform_conn() as c:
            assert _row(run(c, "SELECT public.platform_cred_consume_backup_code(%s, %s)", (op, "abcde12345"))) == [(True,)]
            c.commit()
        with platform_conn() as c:
            assert _row(run(c, "SELECT public.platform_cred_consume_backup_code(%s, %s)", (op, "abcde12345"))) == [(False,)]  # replay
            assert _row(run(c, "SELECT public.platform_cred_consume_backup_code(%s, %s)", (op, "nope000000"))) == [(False,)]
            assert _row(run(c, "SELECT public.platform_cred_consume_backup_code(%s, %s)", (op, "fedcb54321"))) == [(True,)]  # the second code still works
            c.commit()
        used = world.conn.execute("SELECT operator_id, count(*) FROM platform_operator_backup_codes WHERE used_at IS NOT NULL GROUP BY 1").fetchall()
        assert dict(used).get(op) == 2 and other not in dict(used)

    def test_an_operator_with_no_codes_left_is_refused_without_error(self, world):
        op, _ = _operator(world.conn)
        with platform_conn() as c:
            assert _row(run(c, "SELECT public.platform_cred_consume_backup_code(%s, %s)", (op, "anything-1"))) == [(False,)]

    def test_an_authenticator_step_is_single_use_and_monotone(self, world):
        op, _ = _operator(world.conn)
        with platform_conn() as c:
            assert _row(run(c, "SELECT public.platform_cred_spend_totp_step(%s, %s)", (op, 100))) == [(True,)]
            assert _row(run(c, "SELECT public.platform_cred_spend_totp_step(%s, %s)", (op, 100))) == [(False,)]  # replay
            assert _row(run(c, "SELECT public.platform_cred_spend_totp_step(%s, %s)", (op, 99))) == [(False,)]  # older
            assert _row(run(c, "SELECT public.platform_cred_spend_totp_step(%s, %s)", (op, 101))) == [(True,)]

    def test_the_failure_counter_locks_at_the_maximum_and_only_that_operator(self, world):
        op, _ = _operator(world.conn)
        other, _ = _operator(world.conn)
        until = NOW + dt.timedelta(minutes=30)
        with platform_conn() as c:
            for _ in range(4):
                run(c, "SELECT public.platform_cred_bump_failure(%s, 5, %s)", (op, until))
            c.commit()
        row = world.conn.execute("SELECT failed_login_attempts, locked_until FROM platform_operators WHERE operator_id = %s", (op,)).fetchone()
        assert row == (4, None)
        with platform_conn() as c:
            run(c, "SELECT public.platform_cred_bump_failure(%s, 5, %s)", (op, until))
            c.commit()
        row = world.conn.execute("SELECT failed_login_attempts, locked_until FROM platform_operators WHERE operator_id = %s", (op,)).fetchone()
        assert row[0] == 5 and row[1] is not None
        assert world.conn.execute("SELECT failed_login_attempts, locked_until FROM platform_operators WHERE operator_id = %s", (other,)).fetchone() == (0, None)

    def test_the_fresh_mark_is_the_one_the_session_minting_demands(self, world):
        op, _ = _operator(world.conn)
        with platform_conn() as c:
            token_hash = hashlib.sha256(b"t" * 32).digest()
            args = (op, token_hash, dt.timedelta(hours=1), 15, None, None)
            got = run(c, "SELECT public.platform_mint_session(%s, %s, %s, %s, %s::inet, %s)", args)
            assert got[0] == "err" and got[1] == "28000", got  # no mark yet
            _row(run(c, "SELECT public.platform_cred_mark_verified(%s)", (op,)))
            assert run(c, "SELECT public.platform_mint_session(%s, %s, %s, %s, %s::inet, %s)", args)[0] == "ok"


class TestOnb41ActivationCheck:
    def test_a_live_correct_code_is_eligible_ok_and_carries_the_fingerprint_of_the_stored_hash(self, world):
        code = "an-activation-code-1234567890"
        op, email = _operator(world.conn, status="pending_activation", password=None, totp=None, code=code, expires=NOW + dt.timedelta(hours=1))
        stored = world.conn.execute("SELECT activation_code_hash FROM platform_operators WHERE operator_id = %s", (op,)).fetchone()[0]
        with platform_conn() as c:
            row = _row(run(c, "SELECT * FROM public.platform_cred_activation_check(%s, %s, %s)", (email, code, NOW)))[0]
            wrong = _row(run(c, "SELECT * FROM public.platform_cred_activation_check(%s, %s, %s)", (email, code + "x", NOW)))[0]
            expired = _row(run(c, "SELECT * FROM public.platform_cred_activation_check(%s, %s, %s)", (email, code, NOW + dt.timedelta(hours=2))))[0]
            unknown = _row(run(c, "SELECT * FROM public.platform_cred_activation_check(%s, %s, %s)", ("nobody@platform.test", code, NOW)))
        assert (row[2], row[3], row[4]) == (True, True, hashlib.sha256(stored.encode()).hexdigest())
        assert (wrong[2], wrong[3], wrong[4]) == (True, False, None)
        assert (expired[2], expired[3], expired[4]) == (False, False, None)
        assert unknown == []

    def test_a_proposed_operator_nobody_approved_is_not_eligible(self, world):
        code = "an-activation-code-1234567890"
        op = new_operator(world.conn, None, "support_agent", "pending_activation", created_by=None)  # created_by itself, no approver
        world.conn.execute(
            "UPDATE platform_operators SET activation_code_hash = %s, activation_code_expires_at = %s WHERE operator_id = %s",
            (HASHER.hash(code), NOW + dt.timedelta(hours=1), op),
        )
        email = world.conn.execute("SELECT email FROM platform_operators WHERE operator_id = %s", (op,)).fetchone()[0]
        with platform_conn() as c:
            row = _row(run(c, "SELECT * FROM public.platform_cred_activation_check(%s, %s, %s)", (email, code, NOW)))[0]
        assert row[2] is False and row[3] is False and row[4] is None


class TestOnb41TheBoundFunctions:
    def test_current_password_and_step_up_secret_serve_only_the_bound_operator(self, world):
        op, _ = _operator(world.conn)
        other, _ = _operator(world.conn, password="a-different-password-77")
        token = new_platform_session(world.conn, op)
        with platform_conn(token) as c:
            assert _row(run(c, "SELECT public.platform_cred_current_password_ok(%s)", (PASSWORD,))) == [(True,)]
            assert _row(run(c, "SELECT public.platform_cred_current_password_ok(%s)", ("a-different-password-77",))) == [(False,)]  # another operator's
            assert _row(run(c, "SELECT public.platform_cred_step_up_secret(%s)", (NOW,))) == [("enc-secret",)]
            assert _row(run(c, "SELECT public.platform_cred_step_up_secret(%s)", (NOW,))) == [("enc-secret",)]
        world.conn.execute("UPDATE platform_operators SET locked_until = %s WHERE operator_id = %s", (NOW + dt.timedelta(hours=1), op))
        with platform_conn(token) as c:
            assert _row(run(c, "SELECT public.platform_cred_step_up_secret(%s)", (NOW,))) == [(None,)]
        with platform_conn() as c:  # unbound: refused
            assert run(c, "SELECT public.platform_cred_step_up_secret(%s)", (NOW,))[1] == "42501"

    def test_no_other_role_can_execute_any_of_them(self, world):
        names = (
            "platform_cred_password_check(text,text,timestamptz)",
            "platform_cred_activation_check(text,text,timestamptz)",
            "platform_cred_current_password_ok(text)",
            "platform_cred_step_up_secret(timestamptz)",
            "platform_cred_bump_failure(uuid,integer,timestamptz)",
            "platform_cred_spend_totp_step(uuid,bigint)",
            "platform_cred_consume_backup_code(uuid,text)",
            "platform_cred_mark_verified(uuid)",
            "_platform_bcrypt_matches(text,text)",
            "_platform_equalise(text)",
        )
        for role in ("clinical_web", "clinical_worker", "clinical_auth", "clinical_app", "clinical_retention"):
            held = [
                n for n in names
                if world.conn.execute("SELECT has_function_privilege(%s, %s::regprocedure, 'EXECUTE')", (role, f"public.{n}")).fetchone()[0]
            ]
            assert held == [], (role, held)
        public = [
            n for n in names
            if world.conn.execute("SELECT has_function_privilege('public', %s::regprocedure, 'EXECUTE')", (f"public.{n}",)).fetchone()[0]
        ]
        assert public == []
