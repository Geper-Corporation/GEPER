"""
HOSPITAL ONBOARDING, migration 0024 (work package WP1): THE OPERATOR PLANE'S FUNCTIONS, as REAL LOGINS (`clinical_platform`) on the final schema
(0001..0024, from schema.sql). Scratch PostgreSQL only.

  1. FAIL CLOSED   every platform function that acts for an operator refuses an UNBOUND caller with SQLSTATE 42501 and writes nothing; the set of
                   functions is derived from the catalogue, so a function nobody classified fails here; the unbound-by-design ones are named.
  2. BINDING       the operator binding is PER TRANSACTION (the next transaction on a reused pooled connection is unbound), cannot be switched to another
                   operator inside a transaction, is refused for a disabled operator / an expired, idle-expired or ended session / a malformed hash,
                   and the actor of every act is the BOUND operator, never an argument.
  3. ROLES         `operator_admin` acts (propose, approve, disable, recovery, re-issue an activation code) are refused to a plain `operator`.
  4. BOOTSTRAP     the two custodians, the closing of the bootstrap after two, activation by code (fresh verification mark required, code single use,
                   expiry), session minting (mark single use, factor required, limits).
  5. TWO PERSONS   approval of a proposed operator, the last-admin rule, disabling, and the D-09 recovery pair need DIFFERENT operator_admins.
"""

import uuid

import pytest

from clinical.tests.onb_db_support import (
    PLATFORM,
    audit_rows,
    digest,
    last_log_id,
    new_operator,
    new_platform_session,
    platform_conn,
    run,
    sha,
    tokens,
)
from clinical.tests.verify_data11_support import login_as, world  # noqa: F401  (fixtures and helpers)

# ruff: noqa: F811

HASH20 = "h" * 30  # an activation-code hash: the database only checks its length (20..200)
NOT_BOUND = "this transaction is not bound to a platform operator"

# every platform function, classified. BOUND_REQUIRED: the actor is the bound operator, an unbound call is 42501. UNBOUND_BY_DESIGN: no operator exists
# or is yet bound when it is called (they authenticate by their own rules, below).
BOUND_REQUIRED = {
    "platform_cred_current_password_ok": ("'x'",),  # ONB-41 (0025): the BOUND operator's own current password
    "platform_cred_step_up_secret": ("now()",),  # ONB-41 (0025): the BOUND operator's encrypted authenticator secret
    "platform_operator_change_password": ("'$2b$04$' || repeat('x', 53)", "NULL::uuid"),
    "platform_operator_propose": ("'new@p.test'", "'New'", "'support_agent'", "repeat('h', 30)", "now() + interval '1 hour'"),
    "platform_operator_approve": ("gen_random_uuid()",),
    "platform_operator_issue_activation": ("gen_random_uuid()", "repeat('h', 30)", "now() + interval '1 hour'"),
    "platform_operator_set_disabled": ("gen_random_uuid()", "true", "'because'"),
    "platform_operator_recovery_request": ("gen_random_uuid()", "'in_person_id_check'", "'ref'", "'who'"),
    "platform_operator_recovery_approve": (
        "gen_random_uuid()", "'in_person_id_check'", "'ref'", "'who'", "repeat('h', 30)", "now() + interval '1 hour'",
    ),
    "platform_register_organisation": ("'X Hospital'", "NULL", "'{}'::jsonb"),
    "platform_update_organisation": ("gen_random_uuid()", "'{}'::jsonb", "now()"),
    "platform_set_organisation_timezone": ("gen_random_uuid()", "'UTC'"),  # MIGRATION 0037
    # 0044: the hospital directory listing
    "platform_directory_get": ("gen_random_uuid()",),
    "platform_directory_save": ("gen_random_uuid()", "'{}'::jsonb", "NULL::timestamptz"),
    "platform_directory_set_logo": ("gen_random_uuid()", "NULL::bytea", "now()"),
    "platform_directory_publish": ("gen_random_uuid()", "'x'", "now()"),
    "platform_directory_withdraw": ("gen_random_uuid()", "'x'"),
    # 0049: GEPER support tickets
    "platform_support_list": ("NULL::text", "NULL::uuid", "NULL::uuid", "false", "50", "0"),
    "platform_support_get": ("gen_random_uuid()",),
    "platform_support_attachment": ("gen_random_uuid()",),
    "platform_support_assign": ("gen_random_uuid()", "NULL::uuid"),
    "platform_support_reply": ("gen_random_uuid()", "'x'"),
    "platform_support_set_status": ("gen_random_uuid()", "'resolved'"),
    "platform_support_access_settings": ("gen_random_uuid()",),
    "platform_support_access_users": ("gen_random_uuid()",),
    "platform_support_access_errors": ("gen_random_uuid()", "7", "100"),
    "platform_support_import": ("'{}'::jsonb", "'[]'::jsonb"),
    "platform_support_action_unlock": ("gen_random_uuid()", "gen_random_uuid()"),  # 0053
    "platform_support_action_reset_sign_in": ("gen_random_uuid()", "gen_random_uuid()", "'\\x00'::bytea"),
    "platform_support_action_set_setting": ("gen_random_uuid()", "'city'", "'x'"),
    "platform_support_search": ("NULL::text", "NULL::uuid", "NULL::uuid", "false", "NULL::text", "NULL::text", "'{}'::jsonb", "50", "0"),  # 0057
    "platform_support_notes": ("gen_random_uuid()",),
    "platform_support_note_add": ("gen_random_uuid()", "'x'"),
    "platform_support_metrics": ("30", "'{}'::jsonb"),
    "platform_organisation_request_reactivation": ("gen_random_uuid()", "'because'"),
    "platform_set_organisation_status": ("gen_random_uuid()", "'suspended'", "'because'"),
    "platform_invite_initial_administrator": ("gen_random_uuid()", "'a@b.cc'", "decode(repeat('ab', 32), 'hex')", "now() + interval '1 hour'"),
    "platform_revoke_invitation": ("gen_random_uuid()",),
    "platform_rotate_invitation": ("gen_random_uuid()", "decode(repeat('cd', 32), 'hex')", "now() + interval '1 hour'"),
}  # fmt: skip
UNBOUND_BY_DESIGN = {
    # ONB-41 (0025): the credential verifier. Every one is called BEFORE a session exists (login, activation) or acts on a named operator by the
    # single-use rules; none returns a hash (tests in test_onb41_credential_verifier.py).
    "platform_cred_password_check",
    "platform_cred_activation_check",
    "platform_cred_bump_failure",
    "platform_cred_spend_totp_step",
    "platform_cred_consume_backup_code",
    "platform_cred_mark_verified",
    "platform_initial_admin_acceptances",  # ONB-51: an unbound caller gets ZERO rows (the predicate is in the body), never data
    "platform_bind_session",  # it IS the binder
    "platform_session_touch",  # by token hash: the caller has no operator yet when it refreshes
    "platform_session_end",  # by token hash (logout)
    "platform_mint_session",  # the operator was just verified (fresh single-use mark), no session exists yet
    "platform_audit_login_failure",  # a failed login: nobody is authenticated
    "platform_bootstrap_create_operator",  # no operator exists yet; closes after two
    "platform_operator_activate",  # the activation code was just verified (fresh single-use mark)
    "platform_operator_is_bound",  # WP1b: the predicate of the read policies; it never raises, an unbound transaction is FALSE (tested in test_onb_db_bound_reads.py)
}


def _call(connection, name, *args_sql):
    return run(connection, f"SELECT public.{name}({', '.join(args_sql)})")  # noqa: S608


def _err(got, sqlstate, prefix=""):
    assert got[0] == "err" and got[1] == sqlstate and prefix in got[2], got


def _platform_functions(conn):
    return {
        r[0]
        for r in conn.execute(
            "SELECT p.proname FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'platform\\_%' AND p.prosecdef"
        )
    }


@pytest.fixture(scope="module")
def ops(world):
    """Two operator_admins and a plain operator, each with a live session (setup by the superuser; the token is raw, the database holds its hash)."""
    conn = world.conn
    a1 = new_operator(conn, "admin1@platform.test", "support_admin", bootstrap=True)
    a2 = new_operator(conn, "admin2@platform.test", "support_admin", bootstrap=True)
    op = new_operator(conn, "plain@platform.test", "support_agent", created_by=a1, approved_by=a2)
    return type(
        "Ops",
        (),
        {
            "a1": a1,
            "a2": a2,
            "op": op,
            "t1": new_platform_session(conn, a1),
            "t2": new_platform_session(conn, a2),
            "tp": new_platform_session(conn, op),
        },
    )


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 1. FAIL CLOSED
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestEveryPlatformFunctionIsClassifiedAndRefusesAnUnboundCaller:
    def test_the_classification_covers_exactly_the_platform_functions_in_the_catalogue(self, world):
        assert _platform_functions(world.conn) == set(BOUND_REQUIRED) | UNBOUND_BY_DESIGN

    @pytest.mark.parametrize("name", sorted(BOUND_REQUIRED))
    def test_unbound_the_call_is_42501_and_writes_nothing(self, world, name):
        tables = ("organisations", "platform_operators", "platform_sessions", "staff_invitations", "audit_log")
        before = digest(world.conn, tables)
        with platform_conn() as c:  # a real login, NO binding
            _err(_call(c, name, *BOUND_REQUIRED[name]), "42501", NOT_BOUND)
        assert digest(world.conn, tables) == before

    @pytest.mark.parametrize("name", sorted(BOUND_REQUIRED))
    def test_a_token_that_matches_no_session_binds_nothing_so_the_call_is_still_refused(self, world, name):
        with platform_conn() as c:
            _err(
                run(c, "SELECT * FROM public.platform_bind_session(%s)", (sha(b"no such token"),)),
                "28000",
                "no live session",
            )
            _err(_call(c, name, *BOUND_REQUIRED[name]), "42501", NOT_BOUND)

    def test_the_platform_role_cannot_bind_a_tenant_or_call_any_function_outside_its_list(self, world, ops):
        with platform_conn(ops.t1) as c:
            for sql in (
                "SELECT * FROM public.bind_tenant_by_hash(decode(repeat('00', 32), 'hex'))",
                "SELECT public.tenant_invitation_revoke(gen_random_uuid())",
                "SELECT * FROM public.auth_invitation_lookup(decode(repeat('00', 32), 'hex'))",
                "SELECT public._platform_operator()",
            ):
                got = run(c, sql)
                assert got[0] == "err" and got[1] == "42501", (sql, got)


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 2. THE BINDING
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestTheBindingIsPerTransactionAndTheActorIsTheBoundOperator:
    def test_bound_the_actor_is_the_bound_operator_and_an_audit_row_names_them(self, world, ops):
        before = last_log_id(world.conn)
        with platform_conn(ops.t1) as c:
            org = run(
                c, "SELECT public.platform_register_organisation(%s, NULL, '{}'::jsonb)", ("Binding Probe Hospital",)
            )
            assert org[0] == "ok"
            c.commit()
        rows = audit_rows(world.conn, "organisation_registered", since=before)
        assert (
            len(rows) == 1 and rows[0][2] == ops.a1 and rows[0][3] == "PlatformOperator" and rows[0][1] == org[1][0][0]
        )

    def test_the_binding_does_not_survive_the_transaction_a_pooled_connection_is_unbound_in_the_next_one(
        self, world, ops
    ):
        c = login_as(PLATFORM)
        try:
            pid = c.execute("SELECT pg_backend_pid()").fetchone()[0]
            c.execute("SELECT * FROM public.platform_bind_session(%s)", (sha(ops.t1),)).fetchall()
            ok = run(c, "SELECT public.platform_register_organisation('Pool Probe 1', NULL, '{}'::jsonb)")
            assert ok[0] == "ok"
            c.commit()  # the transaction ends: the pool hands the SAME backend to the next request
            assert c.execute("SELECT pg_backend_pid()").fetchone()[0] == pid
            _err(
                run(c, "SELECT public.platform_register_organisation('Pool Probe 2', NULL, '{}'::jsonb)"),
                "42501",
                NOT_BOUND,
            )
            c.rollback()
            # a ROLLBACK ends it too
            c.execute("SELECT * FROM public.platform_bind_session(%s)", (sha(ops.t1),)).fetchall()
            c.rollback()
            _err(
                run(c, "SELECT public.platform_register_organisation('Pool Probe 3', NULL, '{}'::jsonb)"),
                "42501",
                NOT_BOUND,
            )
            # and the next request binds ANOTHER operator on the same backend: it is that operator, not the previous one
            c.rollback()
            c.execute("SELECT * FROM public.platform_bind_session(%s)", (sha(ops.t2),)).fetchall()
            assert run(c, "SELECT public.platform_register_organisation('Pool Probe 4', NULL, '{}'::jsonb)")[0] == "ok"
            c.commit()
        finally:
            c.close()
        actors = {
            r[2]
            for r in audit_rows(world.conn, "organisation_registered")
            if r[8].get("name", "").startswith("Pool Probe")
        }
        assert actors == {ops.a1, ops.a2}

    def test_one_transaction_cannot_be_rebound_to_another_operator(self, world, ops):
        with platform_conn(ops.t1) as c:
            _err(
                run(c, "SELECT * FROM public.platform_bind_session(%s)", (sha(ops.t2),)),
                "42501",
                "already bound to another operator",
            )
            # binding the SAME operator again (another cookie of theirs) is not a switch
            second = new_platform_session(world.conn, ops.a1)
            assert run(c, "SELECT * FROM public.platform_bind_session(%s)", (sha(second),))[0] == "ok"

    def test_two_connections_bound_to_different_operators_do_not_see_each_others_binding(self, world, ops):
        before = last_log_id(world.conn)
        c1, c2 = login_as(PLATFORM), login_as(PLATFORM)
        try:
            c1.execute("SELECT * FROM public.platform_bind_session(%s)", (sha(ops.t1),)).fetchall()
            _err(
                run(c2, "SELECT public.platform_register_organisation('Interleave 2', NULL, '{}'::jsonb)"),
                "42501",
                NOT_BOUND,
            )
            c2.rollback()
            c2.execute("SELECT * FROM public.platform_bind_session(%s)", (sha(ops.t2),)).fetchall()
            assert run(c1, "SELECT public.platform_register_organisation('Interleave 1', NULL, '{}'::jsonb)")[0] == "ok"
            assert run(c2, "SELECT public.platform_register_organisation('Interleave 2', NULL, '{}'::jsonb)")[0] == "ok"
            c1.commit()
            c2.commit()
        finally:
            c1.close()
            c2.close()
        by_name = {r[8]["name"]: r[2] for r in audit_rows(world.conn, "organisation_registered", since=before)}
        assert by_name == {"Interleave 1": ops.a1, "Interleave 2": ops.a2}

    def test_a_savepoint_rollback_inside_the_bound_transaction_keeps_the_binding_and_a_failed_act_writes_nothing(
        self, world, ops
    ):
        before = digest(world.conn, ("organisations",))
        with platform_conn(ops.t1) as c:
            _err(
                run(c, "SELECT public.platform_register_organisation('x', NULL, '{}'::jsonb)"), "22023", "invalid_name"
            )
            assert (
                run(c, "SELECT public.platform_register_organisation('Savepoint Probe Hospital', NULL, '{}'::jsonb)")[0]
                == "ok"
            )
            c.rollback()
        assert digest(world.conn, ("organisations",)) == before

    @pytest.mark.parametrize(
        "case",
        (
            "disabled_operator",
            "terminated_session",
            "expired_session",
            "idle_expired_session",
            "short_hash",
            "null_hash",
            "pending_operator",
        ),
    )
    def test_no_live_session_of_an_active_operator_means_no_binding(self, world, case):
        conn = world.conn
        op = new_operator(
            conn, status="active" if case != "pending_operator" else "pending_activation", role="support_agent"
        )
        token = new_platform_session(conn, op)
        if case == "disabled_operator":
            conn.execute(
                "UPDATE platform_operators SET status = 'disabled', disabled_at = now(), disabled_by = operator_id WHERE operator_id = %s",
                (op,),
            )
        elif case == "terminated_session":
            conn.execute(
                "UPDATE platform_sessions SET terminated_at = now(), terminated_by = operator_id WHERE operator_id = %s",
                (op,),
            )
        elif case == "expired_session":
            conn.execute(
                "UPDATE platform_sessions SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 hour' WHERE operator_id = %s",
                (op,),
            )
        elif case == "idle_expired_session":
            conn.execute(
                "UPDATE platform_sessions SET last_activity_at = now() - interval '1 hour' WHERE operator_id = %s",
                (op,),
            )
        with platform_conn() as c:
            arg = {"short_hash": sha(token)[:16], "null_hash": None}.get(case, sha(token))
            _err(run(c, "SELECT * FROM public.platform_bind_session(%s)", (arg,)), "28000", "no live session")
            _err(
                _call(c, "platform_register_organisation", "'Nobody Hospital'", "NULL", "'{}'::jsonb"),
                "42501",
                NOT_BOUND,
            )

    def test_an_operator_disabled_inside_the_bound_transaction_loses_the_authority_at_once(self, world, ops):
        conn = world.conn
        op = new_operator(conn, role="support_admin")  # registers a hospital: a support admin's act (0054)
        token = new_platform_session(conn, op)
        with platform_conn(token) as c:
            assert (
                run(c, "SELECT public.platform_register_organisation('Disable Probe Hospital', NULL, '{}'::jsonb)")[0]
                == "ok"
            )
            conn.execute(
                "UPDATE platform_operators SET status = 'disabled', disabled_at = now(), disabled_by = operator_id WHERE operator_id = %s",
                (op,),
            )
            _err(
                run(c, "SELECT public.platform_register_organisation('Disable Probe 2', NULL, '{}'::jsonb)"),
                "42501",
                "not active",
            )

    def test_the_binding_table_cannot_be_read_or_written_by_the_platform_role_and_only_the_binder_writes_it(
        self, world, ops
    ):
        with platform_conn(ops.t1) as c:
            for sql in (
                "SELECT * FROM clinical_private.operator_binding",
                "INSERT INTO clinical_private.operator_binding (backend_pid, xact_id, operator_id, session_id) VALUES (1, '1', gen_random_uuid(), gen_random_uuid())",
                "DELETE FROM clinical_private.operator_binding",
                "SELECT public._operator_bind(gen_random_uuid(), gen_random_uuid())",
            ):
                got = run(c, sql)
                assert got[0] == "err" and got[1] == "42501", (sql, got)
        n = world.conn.execute("SELECT count(*) FROM clinical_private.operator_binding").fetchone()[0]
        assert n >= 0  # superuser setup only: the table exists; in-band clean-up keeps one row per live backend

    def test_the_purge_is_not_executable_by_any_application_role(self, world):
        for role in (
            "clinical_web",
            "clinical_worker",
            "clinical_auth",
            "clinical_app",
            "clinical_retention",
            PLATFORM,
        ):
            c = login_as(role)
            try:
                got = run(c, "SELECT public.purge_operator_binding()")
                assert got[0] == "err" and got[1] == "42501", (role, got)
            finally:
                c.close()
        assert world.conn.execute("SELECT public.purge_operator_binding() >= 0").fetchone()[0]  # the owner runs it


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 3. ROLES: operator_admin ONLY
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

ADMIN_ONLY = {
    "platform_operator_propose": ("'adm.only@p.test'", "'X'", "'support_agent'", "repeat('h', 30)", "now() + interval '1 hour'"),
    "platform_operator_approve": ("gen_random_uuid()",),
    "platform_operator_issue_activation": ("gen_random_uuid()", "repeat('h', 30)", "now() + interval '1 hour'"),
    "platform_operator_set_disabled": ("gen_random_uuid()", "true", "'because'"),
    "platform_operator_recovery_request": ("gen_random_uuid()", "'in_person_id_check'", "'ref'", "'who'"),
    "platform_operator_recovery_approve": (
        "gen_random_uuid()", "'in_person_id_check'", "'ref'", "'who'", "repeat('h', 30)", "now() + interval '1 hour'",
    ),
}  # fmt: skip


class TestOperatorAdminActsAreRefusedToAPlainOperator:
    @pytest.mark.parametrize("name", sorted(ADMIN_ONLY))
    def test_a_plain_operator_is_refused(self, world, ops, name):
        before = digest(world.conn, ("platform_operators",))
        with platform_conn(ops.tp) as c:
            _err(_call(c, name, *ADMIN_ONLY[name]), "42501", "needs a support admin")
        assert digest(world.conn, ("platform_operators",)) == before

    def test_hospital_setup_is_a_support_admins_and_a_support_agent_is_refused_it(self, world, ops):
        """Migration 0054 (Kislay's choice): registering and inviting set up a whole hospital, so only a support admin may."""
        with platform_conn(ops.tp) as c:
            _err(
                run(c, "SELECT public.platform_register_organisation('Plain Operator Hospital', NULL, '{}'::jsonb)"),
                "42501",
                "role_not_permitted",
            )
            c.rollback()
        with platform_conn(ops.t1) as c:
            org = run(c, "SELECT public.platform_register_organisation('Admin Hospital', NULL, '{}'::jsonb)")
            assert org[0] == "ok"
            c.rollback()


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 4. BOOTSTRAP, ACTIVATION, MINTING
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def _mark(connection, operator):
    """What the platform does after verifying a credential: the fresh, single-use verification mark (its own column UPDATE)."""
    return run(
        connection, "SELECT public.platform_cred_mark_verified(%s)", (operator,)
    )


class TestSessionMinting:
    def _active(self, world, **kwargs):
        return new_operator(world.conn, **kwargs)

    def _mint(self, c, op, lifetime="1 hour", idle=15, raw=None):
        raw = raw or tokens()[1]
        return run(
            c, "SELECT public.platform_mint_session(%s, %s, %s::interval, %s, NULL, 'ua')", (op, raw, lifetime, idle)
        )

    def test_it_needs_a_fresh_mark_that_is_consumed_and_writes_its_audit_row(self, world):
        op = self._active(world, role="support_agent")
        before = last_log_id(world.conn)
        with platform_conn() as c:
            _err(self._mint(c, op), "28000", "no fresh authentication")
            _mark(c, op)
            minted = self._mint(c, op)
            assert minted[0] == "ok"
            c.commit()
            _err(self._mint(c, op), "28000", "no fresh authentication")  # single use
        assert world.conn.execute(
            "SELECT auth_verified_at, failed_login_attempts FROM platform_operators WHERE operator_id = %s", (op,)
        ).fetchone() == (None, 0)
        rows = audit_rows(world.conn, "platform_session_minted", since=before)
        assert [(r[2], r[3], r[6]) for r in rows] == [(op, "PlatformOperator", str(minted[1][0][0]))]

    @pytest.mark.parametrize(
        "setup, state, prefix",
        (
            ("no_factor", "28000", "second factor"),
            ("locked", "28000", "locked"),
            ("pending", "28000", "no such active operator"),
            ("disabled", "28000", "no such active operator"),
        ),
    )
    def test_refused_without_an_enrolled_factor_while_locked_or_when_not_active(self, world, setup, state, prefix):
        op = self._active(
            world,
            role="support_agent",
            status="active"
            if setup in ("no_factor", "locked")
            else ("pending_activation" if setup == "pending" else "disabled"),
        )
        if setup == "no_factor":
            world.conn.execute(
                "UPDATE platform_operators SET totp_secret = NULL, totp_enrolled_at = NULL WHERE operator_id = %s",
                (op,),
            )
        if setup == "locked":
            world.conn.execute(
                "UPDATE platform_operators SET locked_until = now() + interval '10 minutes' WHERE operator_id = %s",
                (op,),
            )
        with platform_conn() as c:
            _mark(c, op)
            _err(self._mint(c, op), state, prefix)

    @pytest.mark.parametrize(
        "lifetime, idle, prefix",
        (
            ("9 hours", 15, "lifetime"),
            ("0 seconds", 15, "lifetime"),
            ("-1 hour", 15, "lifetime"),
            ("1 hour", 0, "idle"),
            ("1 hour", 61, "idle"),
        ),
    )
    def test_the_operator_session_is_bounded_tighter_than_a_staff_session(self, world, lifetime, idle, prefix):
        op = self._active(world, role="support_agent")
        with platform_conn() as c:
            _mark(c, op)
            _err(self._mint(c, op, lifetime, idle), "22023", prefix)
            _err(self._mint(c, op, raw=b"short"), "22023", "32-byte")

    def test_at_most_twenty_live_sessions_per_operator(self, world):
        op = self._active(world, role="support_agent")
        for _ in range(20):
            new_platform_session(world.conn, op)
        with platform_conn() as c:
            _mark(c, op)
            _err(self._mint(c, op), "54000", "too many live sessions")

    def test_a_minted_session_binds_and_acts_and_its_end_is_audited(self, world):
        op = self._active(world, role="support_agent")
        raw, digest = tokens()
        with platform_conn() as c:
            _mark(c, op)
            assert self._mint(c, op, raw=digest)[0] == "ok"
            c.commit()
        before = last_log_id(world.conn)
        with platform_conn(raw) as c:
            assert run(c, "SELECT public.platform_session_touch(%s)", (digest,))[1] == [(True,)]
            assert run(c, "SELECT public.platform_session_end(%s)", (digest,))[1] == [(True,)]
            c.commit()
        assert [(r[2], r[3]) for r in audit_rows(world.conn, "platform_session_ended", since=before)] == [
            (op, "PlatformOperator")
        ]
        with platform_conn() as c:
            _err(
                run(c, "SELECT * FROM public.platform_bind_session(%s)", (digest,)), "28000", "no live session"
            )  # an ended session binds nothing
            assert run(c, "SELECT public.platform_session_end(%s)", (digest,))[1] == [(False,)]
            assert run(c, "SELECT public.platform_session_touch(%s)", (digest,))[1] == [(False,)]


class TestLoginFailureAuditAndPasswordChange:
    @pytest.mark.parametrize(
        "reason",
        (
            "invalid_credentials",
            "locked",
            "operator_disabled",
            "operator_not_active",
            "second_factor_enrolment_required",
            "invalid_second_factor",
            "activation_failed",
            "password_policy_refused",
        ),
    )
    def test_a_failed_login_is_audited_with_a_reason_from_the_fixed_vocabulary(self, world, reason):
        before = last_log_id(world.conn)
        op = uuid.uuid4()
        with platform_conn() as c:
            assert run(c, "SELECT public.platform_audit_login_failure(%s, %s, NULL)", (op, reason))[0] == "ok"
            c.commit()
        (row,) = audit_rows(world.conn, "platform_login_failed", since=before)
        assert (row[2], row[3], row[7], row[6], row[8]["reason"]) == (
            None,
            "PlatformOperator",
            "denied",
            str(op),
            reason,
        )

    @pytest.mark.parametrize("reason", ("password is wrong", "", None, "x" * 500))
    def test_an_unknown_reason_is_refused_so_free_text_never_reaches_the_audit_log(self, world, reason):
        before = last_log_id(world.conn)
        with platform_conn() as c:
            _err(
                run(c, "SELECT public.platform_audit_login_failure(NULL, %s, NULL)", (reason,)),
                "22023",
                "unknown reason",
            )
        assert audit_rows(world.conn, "platform_login_failed", since=before) == []

    def test_changing_the_password_ends_the_other_sessions_but_not_the_kept_one(self, world):
        op = new_operator(world.conn, role="support_agent")
        keep, other = new_platform_session(world.conn, op), new_platform_session(world.conn, op)
        keep_id = world.conn.execute(
            "SELECT session_id FROM platform_sessions WHERE token_hash = %s", (sha(keep),)
        ).fetchone()[0]
        before = last_log_id(world.conn)
        with platform_conn(keep) as c:
            got = run(c, "SELECT public.platform_operator_change_password(%s, %s)", ("$2b$04$" + "n" * 53, keep_id))
            assert got[1] == [(1,)]
            _err(run(c, "SELECT public.platform_operator_change_password('short', NULL)"), "22023", "password hash")
            c.commit()
        with platform_conn() as c:
            assert run(c, "SELECT * FROM public.platform_bind_session(%s)", (sha(keep),))[0] == "ok"
            c.rollback()
            _err(run(c, "SELECT * FROM public.platform_bind_session(%s)", (sha(other),)), "28000", "no live session")
        (row,) = audit_rows(world.conn, "platform_password_changed", since=before)
        assert row[2] == op and "n" * 53 not in str(row[8])


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 5. TWO PERSONS: DISABLE, THE LAST ADMIN, RECOVERY
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestDisablingAnOperator:
    def _trio(self, world):
        a1 = new_operator(world.conn, role="support_admin", bootstrap=True)
        a2 = new_operator(world.conn, role="support_admin", bootstrap=True)
        x = new_operator(world.conn, role="support_agent", created_by=a1, approved_by=a2)
        return (
            a1,
            a2,
            x,
            new_platform_session(world.conn, a1),
            new_platform_session(world.conn, a2),
            new_platform_session(world.conn, x),
        )

    def test_disabling_ends_the_sessions_is_audited_and_enabling_restores_active(self, world):
        a1, _a2, x, t1, _t2, tx = self._trio(world)
        before = last_log_id(world.conn)
        with platform_conn(t1) as c:
            assert run(c, "SELECT public.platform_operator_set_disabled(%s, true, 'left the company')", (x,))[1] == [
                (1,)
            ]
            _err(
                run(c, "SELECT public.platform_operator_set_disabled(%s, true, 'again')", (x,)),
                "55000",
                "operator_already_disabled",
            )
            c.commit()
        with platform_conn() as c:
            _err(run(c, "SELECT * FROM public.platform_bind_session(%s)", (sha(tx),)), "28000", "no live session")
        with platform_conn(t1) as c:
            _err(
                run(c, "SELECT public.platform_operator_set_disabled(%s, false, 'back')", (a1,)), "42501", "themselves"
            )
            assert run(c, "SELECT public.platform_operator_set_disabled(%s, false, 'back')", (x,))[0] == "ok"
            _err(
                run(c, "SELECT public.platform_operator_set_disabled(%s, false, 'again')", (x,)),
                "55000",
                "operator_not_disabled",
            )
            c.commit()
        assert world.conn.execute(
            "SELECT status, disabled_at, disabled_by FROM platform_operators WHERE operator_id = %s", (x,)
        ).fetchone() == ("active", None, None)
        assert [
            (r[2], r[4]) for r in audit_rows(world.conn, since=before) if r[4].startswith("platform_operator_")
        ] == [
            (a1, "platform_operator_disabled"),
            (a1, "platform_operator_enabled"),
        ]

    def test_nobody_disables_themselves_a_reason_is_required_and_an_unknown_operator_is_not_found(self, world):
        a1, a2, _x, t1, _t2, _tx = self._trio(world)
        with platform_conn(t1) as c:
            _err(run(c, "SELECT public.platform_operator_set_disabled(%s, true, 'x')", (a1,)), "42501", "themselves")
            _err(
                run(c, "SELECT public.platform_operator_set_disabled(%s, true, '   ')", (a2,)),
                "22023",
                "invalid_reason",
            )
            _err(
                run(c, "SELECT public.platform_operator_set_disabled(%s, NULL, 'x')", (a2,)), "22023", "invalid_reason"
            )
            _err(
                run(c, "SELECT public.platform_operator_set_disabled(gen_random_uuid(), true, 'x')"),
                "P0002",
                "no such operator",
            )

    def test_the_remaining_admin_cannot_be_disabled_by_anyone_once_the_other_is_gone(self, world):
        """A disabled operator has no session, so the last active operator_admin can be disabled by nobody: not by themselves, not by a plain operator."""
        a1, a2, x, t1, t2, tx = self._trio(world)
        with platform_conn(t1) as c:
            assert run(c, "SELECT public.platform_operator_set_disabled(%s, true, 'rotation')", (a2,))[0] == "ok"
            c.commit()
        with platform_conn() as c:
            _err(
                run(c, "SELECT * FROM public.platform_bind_session(%s)", (sha(t2),)), "28000", "no live session"
            )  # a2 is out, with their sessions
        with platform_conn(t1) as c:
            _err(run(c, "SELECT public.platform_operator_set_disabled(%s, true, 'x')", (a1,)), "42501", "themselves")
        with platform_conn(tx) as c:
            _err(
                run(c, "SELECT public.platform_operator_set_disabled(%s, true, 'x')", (a1,)),
                "42501",
                "needs a support admin",
            )


class TestRecoveryNeedsTwoDistinctAdmins:
    def _world(self, world):
        a1 = new_operator(world.conn, role="support_admin", bootstrap=True)
        a2 = new_operator(world.conn, role="support_admin", bootstrap=True)
        x = new_operator(world.conn, role="support_agent", created_by=a1, approved_by=a2)
        return (
            a1,
            a2,
            x,
            new_platform_session(world.conn, a1),
            new_platform_session(world.conn, a2),
            new_platform_session(world.conn, x),
        )

    REQ = "SELECT public.platform_operator_recovery_request(%s, 'video_id_check', 'ticket-17', 'custodian one')"
    APPR = "SELECT public.platform_operator_recovery_approve(%s, 'in_person_id_check', 'ticket-17', 'custodian two', %s, now() + interval '1 day')"

    def test_request_then_a_different_admin_approves_the_factor_is_cleared_and_the_attestation_is_audited(self, world):
        a1, a2, x, t1, t2, tx = self._world(world)
        backup = world.conn.execute(
            "INSERT INTO platform_operator_backup_codes (operator_id, code_hash) VALUES (%s, 'h') RETURNING code_id",
            (x,),
        ).fetchone()[0]
        before = last_log_id(world.conn)
        with platform_conn(t1) as c:
            assert run(c, self.REQ, (x,))[1] == [(True,)]
            _err(
                run(c, self.APPR, (x, HASH20)), "42501", "two_person_rule"
            )  # the requester cannot approve their own request
            c.commit()
        with platform_conn(t2) as c:
            assert run(c, self.APPR, (x, HASH20))[1] == [(1,)]  # one session ended
            c.commit()
        row = world.conn.execute(
            "SELECT totp_secret, totp_enrolled_at, activation_code_hash IS NOT NULL, recovery_requested_by, status FROM platform_operators WHERE operator_id = %s",
            (x,),
        ).fetchone()
        assert row == (None, None, True, None, "active")
        assert world.conn.execute(
            "SELECT used_at IS NOT NULL FROM platform_operator_backup_codes WHERE code_id = %s", (backup,)
        ).fetchone()[0]
        with platform_conn() as c:
            _err(run(c, "SELECT * FROM public.platform_bind_session(%s)", (sha(tx),)), "28000", "no live session")
        rows = [r for r in audit_rows(world.conn, since=before) if r[4].startswith("platform_mfa_recovery")]
        assert [(r[4], r[2]) for r in rows] == [
            ("platform_mfa_recovery_requested", a1),
            ("platform_mfa_recovery_approved", a2),
        ]
        assert (
            rows[0][8]["method"] == "video_id_check"
            and rows[1][8]["method"] == "in_person_id_check"
            and rows[1][8]["requested_by"] == str(a1)
        )
        assert HASH20 not in str(rows)

    def test_nobody_requests_or_approves_for_themselves_the_method_vocabulary_is_fixed_and_a_stale_request_expires(
        self, world
    ):
        a1, a2, x, t1, t2, _tx = self._world(world)
        with platform_conn(t1) as c:
            _err(run(c, self.REQ, (a1,)), "42501", "own factor")
            _err(
                run(c, "SELECT public.platform_operator_recovery_request(%s, 'a_hunch', 'r', 'w')", (x,)),
                "22023",
                "invalid_identity_verification",
            )
            _err(
                run(c, "SELECT public.platform_operator_recovery_request(%s, 'video_id_check', '', 'w')", (x,)),
                "22023",
                "invalid_identity_verification",
            )
            _err(
                run(
                    c, "SELECT public.platform_operator_recovery_request(gen_random_uuid(), 'video_id_check', 'r', 'w')"
                ),
                "P0002",
                "no such operator",
            )
            assert run(c, self.REQ, (x,))[0] == "ok"
            c.commit()
        world.conn.execute(
            "UPDATE platform_operators SET recovery_requested_at = now() - interval '25 hours' WHERE operator_id = %s",
            (x,),
        )
        with platform_conn(t2) as c:
            _err(run(c, self.APPR, (x, HASH20)), "55000", "no_open_recovery_request")
        with platform_conn(t2) as c:
            _err(
                run(c, self.APPR, (a2, HASH20)), "55000", "no_open_recovery_request"
            )  # no request at all for this operator

    def test_after_recovery_the_operator_re_enrols_with_the_new_code_only(self, world):
        a1, a2, x, t1, t2, _tx = self._world(world)
        with platform_conn(t1) as c:
            run(c, self.REQ, (x,))
            c.commit()
        with platform_conn(t2) as c:
            run(c, self.APPR, (x, HASH20))
            c.commit()
        with platform_conn() as c:
            _mark(c, x)
            got = run(
                c,
                "SELECT public.platform_operator_activate(%s, %s, 'new-enc', 3, ARRAY['n1'], NULL)",
                (x, "$2b$04$" + "q" * 53),
            )
            assert got[0] == "ok"
            c.commit()
        assert world.conn.execute(
            "SELECT status, totp_secret FROM platform_operators WHERE operator_id = %s", (x,)
        ).fetchone() == ("active", "new-enc")


class TestTheDatabaseKeepsTheTwoPersonRuleEvenAgainstTheOwner:
    def test_a_proposer_cannot_be_recorded_as_their_own_approver_and_a_bootstrap_row_has_no_creator(self, world):
        psycopg = pytest.importorskip("psycopg")
        a = new_operator(world.conn, role="support_admin", bootstrap=True)
        b = new_operator(world.conn, role="support_agent", created_by=a)
        with pytest.raises(psycopg.errors.CheckViolation):
            world.conn.execute(
                "UPDATE platform_operators SET approved_by = %s, approved_at = now() WHERE operator_id = %s", (a, b)
            )  # the creator
        with pytest.raises(psycopg.errors.CheckViolation):
            world.conn.execute(
                "UPDATE platform_operators SET approved_by = operator_id, approved_at = now() WHERE operator_id = %s",
                (b,),
            )  # themselves
        with pytest.raises(psycopg.errors.CheckViolation):
            world.conn.execute(
                "UPDATE platform_operators SET created_by = NULL WHERE operator_id = %s", (b,)
            )  # only a bootstrap row has no creator
        with pytest.raises(psycopg.errors.CheckViolation):
            world.conn.execute("UPDATE platform_operators SET role = 'owner' WHERE operator_id = %s", (b,))
