"""
HOSPITAL ONBOARDING, migration 0024 (work package WP1): THE PRIVILEGE MATRIX OF THE SIXTH ROLE AND OF THE NEW FUNCTIONS, from the catalogue AND
as REAL LOGINS on the final schema (0001..0024, from schema.sql). Scratch PostgreSQL only.

What this file proves (the design is docs/review/ONBOARDING_DESIGN.md sections 2a/2b and the WP1 contract in section 7):

  1. `clinical_platform` holds NO privilege of any kind on any table that is not in the short list below, for ANY of SELECT / INSERT / UPDATE /
     DELETE / TRUNCATE / REFERENCES / TRIGGER, column-level privileges included. The list of what it may touch is exact in both directions,
     and it is derived from the catalogue (a new table is covered the day it exists: it must be argued into the list or it fails here).
  2. The NEGATIVE privileges the design names, as real statements under a real login: `patients`, `users`, `sessions`, `role_assignments`,
     `reports`, `patient_logins`, `totp_backup_codes` ... are refused with 42501, the invitation `token_hash` is refused, the operator-session
     table is refused; `clinical_private` cannot be opened; no sequence, no SET ROLE, no CREATE.
  3. The EXECUTE matrix of every NEW function is exact (and PUBLIC holds none): which role may call which, derived from the catalogue so a
     function nobody classified fails.
  4. The explicit narrowing of `clinical_web` / `clinical_worker` on `organisations` (no INSERT, no table-wide UPDATE, no operator-only
     columns; `clinical_web` keeps UPDATE (disabled) and nothing else) and the authenticator's one new column.
  5. Row-level security: the platform sees every organisation row but only operator-written audit rows and initial-administrator invitations;
     the other organisation tables give it no rows even if a privilege were added (RLS is deny-by-default for it).
"""

import pytest

from clinical.tests.onb_db_support import PLATFORM, new_operator, new_platform_session, sha
from clinical.tests.verify_data11_support import (  # noqa: F401  (fixtures and helpers)
    ALL_ROLES,
    APP,
    AUTH,
    RETENTION,
    WEB,
    WORKER,
    bind_statement,
    login_as,
    outcome,
    world,
)

# ruff: noqa: F811

PLATFORM_FUNCTIONS = {
    # ONB-41 (migration 0025): the credential verifier (password, activation code, backup codes, counters, single-use marks)
    "platform_cred_password_check(text,text,timestamp with time zone)",
    "platform_cred_activation_check(text,text,timestamp with time zone)",
    "platform_cred_current_password_ok(text)",
    "platform_cred_step_up_secret(timestamp with time zone)",
    "platform_cred_bump_failure(uuid,integer,timestamp with time zone)",
    "platform_cred_spend_totp_step(uuid,bigint)",
    "platform_cred_consume_backup_code(uuid,text)",
    "platform_cred_mark_verified(uuid)",
    "platform_initial_admin_acceptances(uuid,bigint,integer)",  # ONB-51 (0025): data-minimised read of one hospital event
    "platform_operator_is_bound()",  # WP1b: the predicate of the platform read policies (migration 0024 amended); EXECUTE for clinical_platform only
    "platform_bind_session(bytea)",
    "platform_session_touch(bytea)",
    "platform_session_end(bytea)",
    "platform_mint_session(uuid,bytea,interval,integer,inet,text)",
    "platform_audit_login_failure(uuid,text,inet)",
    "platform_bootstrap_create_operator(text,text,text,timestamp with time zone,text)",
    "platform_operator_activate(uuid,text,text,bigint,text[],inet)",
    "platform_operator_change_password(text,uuid)",
    "platform_operator_propose(text,text,text,text,timestamp with time zone)",
    "platform_operator_approve(uuid)",
    "platform_operator_issue_activation(uuid,text,timestamp with time zone)",
    "platform_operator_set_disabled(uuid,boolean,text)",
    "platform_operator_recovery_request(uuid,text,text,text)",
    "platform_operator_recovery_approve(uuid,text,text,text,text,timestamp with time zone)",
    "platform_register_organisation(text,text,jsonb)",
    "platform_update_organisation(uuid,jsonb,timestamp with time zone)",
    "platform_set_organisation_timezone(uuid,text)",  # MIGRATION 0037
    # 0044: the hospital directory listing
    "platform_directory_get(uuid)",
    "platform_directory_save(uuid,jsonb,timestamp with time zone)",
    "platform_directory_set_logo(uuid,bytea,timestamp with time zone)",
    "platform_directory_publish(uuid,text,timestamp with time zone)",
    "platform_directory_withdraw(uuid,text)",
    # 0049: GEPER support tickets (any active operator; the support tables only)
    "platform_support_list(text,uuid,uuid,boolean,integer,integer)",
    "platform_support_get(uuid)",
    "platform_support_attachment(uuid)",
    "platform_support_assign(uuid,uuid)",
    "platform_support_reply(uuid,text)",
    "platform_support_set_status(uuid,text)",
    "platform_support_access_settings(uuid)",  # support access: read only, only under the hospital's live grant
    "platform_support_access_users(uuid)",
    "platform_support_access_errors(uuid,integer,integer)",
    "platform_support_import(jsonb,jsonb)",  # offline hospitals' signed ticket files
    "platform_support_action_unlock(uuid,uuid)",  # 0053: safe fixes, only under the hospital's live "read and fix" grant
    "platform_support_action_reset_sign_in(uuid,uuid,bytea)",
    "platform_support_action_set_setting(uuid,text,text)",
    "platform_support_search(text,uuid,uuid,boolean,text,text,jsonb,integer,integer)",  # 0057: the support desk (search, notes, metrics)
    "platform_support_notes(uuid)",
    "platform_support_note_add(uuid,text)",
    "platform_support_metrics(integer,jsonb)",
    "platform_organisation_request_reactivation(uuid,text)",
    "platform_set_organisation_status(uuid,text,text)",
    "platform_invite_initial_administrator(uuid,text,bytea,timestamp with time zone)",
    "platform_revoke_invitation(uuid)",
    "platform_rotate_invitation(uuid,bytea,timestamp with time zone)",
}
TENANT_FUNCTIONS = {
    "tenant_invitation_create(text,bytea,text[],text,interval)",
    "tenant_invitation_revoke(uuid)",
    "tenant_invitation_rotate(uuid,bytea,interval)",
    "tenant_password_reset_invite(uuid,bytea,interval)",
    "tenant_organisation_update_profile(jsonb)",
}
AUTH_FUNCTIONS = {
    "auth_invitation_lookup(bytea)",
    "auth_invitation_activate(bytea,text,text,bigint,text[],text,inet)",
    "auth_password_reset_complete(bytea,text,inet)",
}
INTERNAL_FUNCTIONS = {  # nobody holds EXECUTE: helpers, the maintenance purge, trigger functions
    "_operator_bind(uuid,uuid)",
    "_platform_operator()",
    "_platform_operator_admin()",
    "_platform_audit(uuid,uuid,text,text,text,text,text,jsonb,inet)",
    "_invitation_expire_stale(uuid,text)",
    "_organisation_apply_patch(uuid,jsonb,text[],text,uuid,timestamp with time zone)",
    "purge_operator_binding()",
    "_platform_bcrypt_matches(text,text)",  # ONB-41 (0025): the one bcrypt comparison; only the definer functions call it
    "_platform_equalise(text)",  # ONB-41 (0025): the equalising bcrypt operation of an unknown / locked / code-less case
    "sessions_require_active_organisation()",
    "organisations_maintain()",
    "role_assignments_no_self_approver()",
    "_directory_synthetic(uuid)",  # 0044
    "_directory_non_production()",  # 0044
    "_directory_visible(boolean)",  # 0044
    "_directory_operator_view(uuid)",  # 0044
    "_directory_current(uuid,timestamp with time zone)",  # 0044
    "_support_ticket_view(uuid)",  # 0049
    "_support_lock(uuid)",  # 0049
    "_support_access_grant(uuid)",  # 0049
    "_support_action_grant(uuid)",  # 0053
    "_platform_role_allows(text,text)",  # 0054: the support team permission table
    "_platform_operator_may(text)",  # 0054: the role gate
    "_support_sla(support_tickets,jsonb,timestamp with time zone)",  # 0057: a ticket's response-time clock
}
NEW_FUNCTIONS = PLATFORM_FUNCTIONS | TENANT_FUNCTIONS | AUTH_FUNCTIONS | INTERNAL_FUNCTIONS

# what clinical_platform may reach, per privilege: derived expectations the catalogue must equal EXACTLY
PLATFORM_SELECT = {
    "organisations",
    "audit_log",
    "staff_invitations",
    "platform_operators",  # COLUMN reach only since 0025 (never password_hash, totp_secret, activation_code_hash)
    "schema_migrations",
}
PLATFORM_UPDATE: set = set()  # ONB-41 (0025): the platform role writes NOTHING directly; the counters and marks are definer functions
PLATFORM_UPDATE_COLUMNS = {
    "platform_operators": set(),
    "platform_operator_backup_codes": set(),
}
TABLE_PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


def _tables(conn):
    return [
        r[0]
        for r in conn.execute(
            "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') ORDER BY 1"
        )
    ]


def _any_column(conn, role, table, privilege):
    """The privilege at table level or on ANY column. DELETE, TRUNCATE and TRIGGER exist at table level only."""
    if privilege not in ("SELECT", "INSERT", "UPDATE", "REFERENCES"):
        return conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"public.{table}", privilege)).fetchone()[
            0
        ]
    return conn.execute(
        "SELECT has_table_privilege(%s, %s, %s) OR has_any_column_privilege(%s, %s, %s)",
        (role, f"public.{table}", privilege, role, f"public.{table}", privilege),
    ).fetchone()[0]


def _columns(conn, table):
    return [
        r[0]
        for r in conn.execute(
            "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped ORDER BY attnum",
            (f"public.{table}",),
        )
    ]


def _definer_functions(conn):
    rows = conn.execute(
        "SELECT p.oid, p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')' FROM pg_proc p "
        "WHERE p.pronamespace = 'public'::regnamespace AND p.prokind = 'f'"
    ).fetchall()
    return {oid: _normalise(sig) for oid, sig in rows}


def _normalise(sig: str) -> str:
    """'platform_bind_session(p_hash bytea)' -> 'platform_bind_session(bytea)' (identity arguments carry names; the matrix keys do not)."""
    name, rest = sig.split("(", 1)
    rest = rest.rstrip(")")
    parts, depth, cur = [], 0, ""
    for ch in rest:
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur:
        parts.append(cur)
    types = []
    for part in parts:
        part = part.strip()
        for known in (
            "timestamp with time zone",
            "text[]",
            "bytea",
            "uuid",
            "text",
            "interval",
            "integer",
            "inet",
            "bigint",
            "boolean",
            "jsonb",
            "support_tickets",  # 0057: `_support_sla` takes a ticket row
        ):
            if part.endswith(known):
                types.append(known)
                break
        else:
            types.append(part)
    return f"{name}({','.join(types)})"


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 1. THE PLATFORM ROLE'S TABLE REACH IS EXACT, FROM THE CATALOGUE
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestThePlatformRoleHoldsNothingOnTenantData:
    def test_the_role_exists_and_cannot_log_in_until_a_dba_says_so_in_a_migrated_database_but_never_owns_or_bypasses(
        self, world
    ):
        row = world.conn.execute(
            "SELECT rolcanlogin, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication, rolinherit FROM pg_roles WHERE rolname = %s",
            (PLATFORM,),
        ).fetchone()
        assert row is not None
        # the test fixture gives every role a LOGIN and a scratch password (like the five before it); what matters is what the role is NOT
        assert not any(row[1:6]), row  # no superuser, no RLS bypass, no CREATEROLE / CREATEDB / REPLICATION
        owned = world.conn.execute(
            "SELECT count(*) FROM pg_class WHERE relowner = %s::regrole", (PLATFORM,)
        ).fetchone()[0]
        assert owned == 0
        assert (
            world.conn.execute(
                "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member WHERE r.rolname = %s",
                (PLATFORM,),
            ).fetchone()[0]
            == 0
        )  # a member of no role: nothing is inherited

    def test_every_table_privilege_of_the_platform_role_is_exactly_the_list_and_every_other_table_has_none(self, world):
        conn = world.conn
        violations = []
        for table in _tables(conn):
            for privilege in TABLE_PRIVILEGES:
                held = _any_column(conn, PLATFORM, table, privilege)
                expected = (privilege == "SELECT" and table in PLATFORM_SELECT) or (
                    privilege == "UPDATE" and table in PLATFORM_UPDATE
                )
                if held != expected:
                    violations.append((table, privilege, held))
        assert violations == []

    def test_no_table_level_privilege_is_held_except_select_on_the_operator_tables_and_the_history(self, world):
        conn = world.conn
        table_level = {
            (t, p)
            for t in _tables(conn)
            for p in TABLE_PRIVILEGES
            if conn.execute("SELECT has_table_privilege(%s, %s, %s)", (PLATFORM, f"public.{t}", p)).fetchone()[0]
        }
        # table-wide SELECT only on the history (ONB-41, 0025: platform_operators is a COLUMN list now, so a credential column added later is NOT
        # readable). On organisations, audit_log, staff_invitations and platform_operators the reach is a COLUMN list.
        assert table_level == {("schema_migrations", "SELECT")}, table_level

    def test_the_column_level_reach_is_the_documented_one(self, world):
        conn = world.conn
        for table, allowed in PLATFORM_UPDATE_COLUMNS.items():
            updatable = {
                c
                for c in _columns(conn, table)
                if conn.execute(
                    "SELECT has_column_privilege(%s, %s, %s, 'UPDATE')", (PLATFORM, f"public.{table}", c)
                ).fetchone()[0]
            }
            assert updatable == allowed, (table, updatable ^ allowed)
        # the secrets of the invitation table and the clinical identity of its creators are not readable
        for table, hidden in {
            "staff_invitations": {
                "token_hash",
                "target_user_id",
                "approver_basis",
                "created_by_user",
                "revoked_by_user",
            },
            "organisations": set(),
            "platform_operators": {"password_hash", "totp_secret", "activation_code_hash"},  # ONB-41 (0025)
            "platform_operator_backup_codes": {"code_id", "operator_id", "code_hash", "created_at", "used_at"},  # ONB-41 (0025)
        }.items():
            for column in hidden:
                assert not conn.execute(
                    "SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (PLATFORM, f"public.{table}", column)
                ).fetchone()[0], (table, column)
        # every organisations column is readable (none is a secret): the list is complete, so a new column is a conscious decision
        readable = {
            c
            for c in _columns(conn, "organisations")
            if conn.execute(
                "SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (PLATFORM, "public.organisations", c)
            ).fetchone()[0]
        }
        assert readable == set(_columns(conn, "organisations")), set(_columns(conn, "organisations")) ^ readable

    def test_no_sequence_no_schema_create_no_private_schema_no_database_create_no_temp(self, world):
        conn = world.conn
        for seq in [
            r[0]
            for r in conn.execute(
                "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'S'"
            )
        ]:
            for privilege in ("USAGE", "SELECT", "UPDATE"):
                assert not conn.execute(
                    "SELECT has_sequence_privilege(%s, %s, %s)", (PLATFORM, f"public.{seq}", privilege)
                ).fetchone()[0], (seq, privilege)
        assert conn.execute("SELECT has_schema_privilege(%s, 'public', 'USAGE')", (PLATFORM,)).fetchone()[0]
        assert not conn.execute("SELECT has_schema_privilege(%s, 'public', 'CREATE')", (PLATFORM,)).fetchone()[0]
        for privilege in ("USAGE", "CREATE"):
            assert not conn.execute(
                "SELECT has_schema_privilege(%s, 'clinical_private', %s)", (PLATFORM, privilege)
            ).fetchone()[0]
        for table in ("operator_binding", "tenant_binding", "worker_jobs", "legacy_app_grants"):
            if conn.execute("SELECT to_regclass(%s)", (f"clinical_private.{table}",)).fetchone()[0]:
                for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
                    assert not conn.execute(
                        "SELECT has_table_privilege(%s, %s, %s)", (PLATFORM, f"clinical_private.{table}", privilege)
                    ).fetchone()[0], (table, privilege)
        for privilege in ("CREATE", "TEMP"):
            assert not conn.execute(
                "SELECT has_database_privilege(%s, current_database(), %s)", (PLATFORM, privilege)
            ).fetchone()[0], privilege


class TestTheNegativePrivilegesAsARealLogin:
    """The design's no-tenant-data boundary, executed: every table the platform may not touch REFUSES it under a real login."""

    def test_every_table_outside_the_list_is_refused_for_select_with_42501(self, world):
        c = login_as(PLATFORM)
        try:
            refused = 0
            for table in _tables(world.conn):
                if table in PLATFORM_SELECT:
                    continue
                got = outcome(c, (None, ()), f"SELECT * FROM public.{table} LIMIT 1")  # noqa: S608
                assert got[0] == "err" and got[1] == "42501", (table, got[:2])
                refused += 1
            # every table but the six it may read: the 41 organisation tables minus organisations / audit_log / staff_invitations, plus platform_sessions
            assert refused == len(_tables(world.conn)) - len(PLATFORM_SELECT) and refused >= 38, refused
        finally:
            c.close()

    @pytest.mark.parametrize(
        "sql",
        (
            "SELECT count(*) FROM public.patients",
            "SELECT email FROM public.users",
            "SELECT 1 FROM public.sessions",
            "SELECT 1 FROM public.role_assignments",
            "SELECT 1 FROM public.reports",
            "SELECT 1 FROM public.patient_logins",
            "SELECT 1 FROM public.totp_backup_codes",
            "SELECT token_hash FROM public.staff_invitations",
            "SELECT * FROM public.staff_invitations",  # SELECT * names token_hash: refused as a whole
            "SELECT 1 FROM public.platform_sessions",
            "SELECT 1 FROM clinical_private.operator_binding",
            "SELECT 1 FROM clinical_private.tenant_binding",
            "UPDATE public.organisations SET name = 'x'",
            "UPDATE public.organisations SET disabled = false",
            "INSERT INTO public.organisations (name, created_at) VALUES ('x', now())",
            "DELETE FROM public.organisations",
            "UPDATE public.staff_invitations SET status = 'accepted'",
            "INSERT INTO public.audit_log (\"timestamp\", action) VALUES (now(), 'forged')",
            "DELETE FROM public.audit_log",
            "INSERT INTO public.platform_operators (email, display_name, role) VALUES ('a@b.cc', 'x', 'support_admin')",
            "UPDATE public.platform_operators SET role = 'support_admin'",
            "UPDATE public.platform_operators SET status = 'active'",
            "UPDATE public.platform_operators SET password_hash = 'x'",
            "DELETE FROM public.platform_operators",
            "INSERT INTO public.platform_operator_backup_codes (operator_id, code_hash) VALUES (gen_random_uuid(), 'x')",
            "TRUNCATE public.organisations",
            "TRUNCATE public.platform_operators",
            "SELECT public.bind_tenant_by_hash(decode(repeat('00', 32), 'hex'))",
            "SELECT public.bind_tenant(decode(repeat('00', 32), 'hex'))",
            "SELECT public.mint_session(gen_random_uuid(), gen_random_uuid(), decode(repeat('00', 32), 'hex'), interval '1 hour', 30, NULL, NULL)",
            "SELECT public.worker_job_bind('j', gen_random_uuid())",
            "SELECT public.bind_retention_tenant(gen_random_uuid())",
            "SELECT public.tenant_sessions_terminate_all()",
            "SELECT * FROM public.auth_role_assignments(gen_random_uuid(), gen_random_uuid())",
            "SELECT public._platform_operator()",
            "SELECT public._operator_bind(gen_random_uuid(), gen_random_uuid())",
            "SELECT public._platform_audit(NULL, NULL, 'x', 'forged', 'x', 'x', 'success', '{}', NULL)",
            "SELECT public.purge_operator_binding()",
            "SET ROLE clinical_web",
            "SET ROLE postgres",
            "SET SESSION AUTHORIZATION postgres",
            "CREATE TABLE public.zz_probe (a int)",
            "CREATE TEMP TABLE zz_probe (a int)",
            "CREATE SCHEMA zz_probe",
            "ALTER TABLE public.organisations DISABLE ROW LEVEL SECURITY",
            "DROP TABLE public.organisations",
        ),
    )
    def test_each_forbidden_statement_is_refused_with_42501(self, world, sql):
        c = login_as(PLATFORM)
        try:
            got = outcome(c, (None, ()), sql)
            assert got[0] == "err" and got[1] in ("42501", "42P01"), (sql, got[:2])
            # 42P01 only for a schema the role cannot even name; anything that reached a table must be a privilege refusal
            if got[1] == "42P01":
                assert "clinical_private" in sql
        finally:
            c.close()

    def test_what_the_role_may_read_it_reads_and_row_level_security_narrows_the_rows(self, world):
        conn = world.conn
        conn.execute(
            "INSERT INTO audit_log (org_id, \"timestamp\", actor_role, action) VALUES (%s, now(), 'PlatformOperator', 'onb_probe_operator_row')",
            (world.a,),
        )
        conn.execute(
            "INSERT INTO audit_log (org_id, \"timestamp\", actor_role, action) VALUES (%s, now(), 'Administrator', 'onb_probe_tenant_row')",
            (world.a,),
        )
        # WP1b: the platform role's reads are tied to the operator binding. This login is UNBOUND: it sees nothing (the old assertions, which read the
        # rows unbound, now run through a BOUND login of the same role; the unbound/bound contrast per table is `test_onb_db_bound_reads.py`).
        c = login_as(PLATFORM)
        try:
            assert outcome(c, (None, ()), "SELECT org_id FROM public.organisations")[2] == []
            assert outcome(c, (None, ()), "SELECT action FROM public.audit_log")[2] == []
        finally:
            c.close()
        # `outcome` rolls back after every statement, so each bound statement carries its own bind (`platform_bind_session`, the database's binder)
        operator = new_operator(conn, role="support_admin", bootstrap=True)
        bind = ("SELECT * FROM public.platform_bind_session(%s)", (sha(new_platform_session(conn, operator)),))
        c = login_as(PLATFORM)
        try:
            orgs = outcome(c, bind, "SELECT org_id FROM public.organisations")
            assert orgs[0] == "ok" and {r[0] for r in orgs[2]} >= {world.a, world.b}
            rows = outcome(c, bind, "SELECT action, actor_role FROM public.audit_log")
            assert rows[0] == "ok"
            assert ("onb_probe_operator_row", "PlatformOperator") in {tuple(r) for r in rows[2]}
            assert all(r[1] in ("PlatformOperator", "PlatformBootstrap") for r in rows[2]), (
                "a tenant audit row is visible to the platform role"
            )
            assert not any(r[0] == "onb_probe_tenant_row" for r in rows[2])
            assert outcome(
                c, bind, "SELECT count(*) FROM public.audit_log WHERE org_id IS NULL AND actor_role IS NULL"
            )[2] == [(0,)]
        finally:
            c.close()

    def test_row_level_security_alone_would_also_hide_every_other_organisation_table_from_the_platform_role(
        self, world
    ):
        """DEFENCE IN DEPTH: even if a SELECT privilege were granted to the platform role by mistake, no policy names it on any other table, so it
        sees no row. (A superuser grants it for the duration of one assertion and takes it back.)"""
        conn = world.conn
        tables = [t for t in _tables(conn) if t not in PLATFORM_SELECT]
        org_tables = [
            r[0]
            for r in conn.execute(
                "SELECT c.relname FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'org_id' AND NOT a.attisdropped "
                "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r'"
            )
            if r[0] in tables
        ]
        assert "patients" in org_tables and "users" in org_tables and len(org_tables) >= 38
        c = login_as(PLATFORM)
        try:
            for table in org_tables:
                conn.execute(f"GRANT SELECT ON public.{table} TO clinical_platform")  # noqa: S608
                try:
                    got = outcome(c, (None, ()), f"SELECT count(*) FROM public.{table}")  # noqa: S608
                    assert got[0] == "ok" and got[2] == [(0,)], (table, got[:2])
                finally:
                    conn.execute(f"REVOKE SELECT ON public.{table} FROM clinical_platform")  # noqa: S608
        finally:
            c.close()


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 3. THE EXECUTE MATRIX OF THE NEW FUNCTIONS
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def _expected_holders(signature: str) -> set[str]:
    if signature in PLATFORM_FUNCTIONS:
        return {PLATFORM}
    if signature in TENANT_FUNCTIONS:
        return {WEB}
    if signature in AUTH_FUNCTIONS:
        return {AUTH}
    return set()


class TestTheNewFunctionsHaveExactlyTheDesignedExecuteGrants:
    def test_the_set_of_new_functions_is_exactly_the_classified_set(self, world):
        existing_before_0024 = {
            "bound_tenant()",
            "bound_principal()",
            "bind_tenant(bytea)",
            "bind_tenant_by_hash(bytea)",
            "session_touch(bytea)",
            "session_touch_by_hash(bytea)",
            "session_end(bytea)",
            "session_end_by_hash(bytea)",
            "session_patient_by_hash(bytea)",
            "tenant_session_terminate(uuid)",
            "tenant_sessions_terminate_user(uuid)",
            "tenant_patient_sessions_terminate_login(uuid)",
            "tenant_sessions_terminate_all()",
            "tenant_totp_enrol(uuid,text,timestamp with time zone,text[])",
            "worker_job_bind(text,uuid)",
            "worker_job_end(text)",
            "worker_active_organisations()",
            "mint_session(uuid,uuid,bytea,interval,integer,inet,text)",
            "mint_patient_session(uuid,uuid,bytea,interval,integer,inet,text)",
            "auth_sessions_end_user(uuid,uuid,uuid)",
            "auth_patient_sessions_end_login(uuid,uuid,uuid)",
            "auth_recovery_request_details(uuid,uuid,uuid)",
            "auth_role_assignments(uuid,uuid)",
            "bind_retention_tenant(uuid)",
            "retention_policy_schedule()",
            "_tenant_bind(uuid,text,uuid)",
            "_tenant_admin()",
            "bind_system_tenant(uuid)",
            "purge_tenant_binding()",
            "call_sets_require_redaction_audit()",
            "provisioning_may_insert(uuid,text)",
        }
        functions = set(_definer_functions(world.conn).values())
        # pgcrypto's functions live in public too: keep to what this repository's migrations created
        created_here = {
            f
            for f in functions
            if f.split("(")[0].startswith(
                ("platform_", "tenant_", "auth_", "_", "purge_", "organisations_", "sessions_", "role_assignments_")
            )
            or f in existing_before_0024
        }
        new = created_here - existing_before_0024
        assert new == NEW_FUNCTIONS, new ^ NEW_FUNCTIONS
        assert (
            len(PLATFORM_FUNCTIONS) == 54  # +4 support desk (0057: search, notes, add a note, metrics); +3 safe fixes (0053); +1 platform_support_import (offline ticket files); +9 GEPER support (0049: six for tickets, three support-access reads); +5 directory listing (0044); +1 for 0037 (platform_set_organisation_timezone); 21 + the WP1b read-policy predicate + the 8 ONB-41 credential functions + the ONB-51 read (0025)
            and len(TENANT_FUNCTIONS) == 5
            and len(AUTH_FUNCTIONS) == 3
            and len(INTERNAL_FUNCTIONS) == 24  # +1 the response-time clock (0057); +2 the support team permission table and its gate (0054); +1 the fix gate (0053); +3 GEPER support helpers (0049)
        )

    def test_each_new_function_is_executable_by_exactly_its_designed_role_and_public_holds_none(self, world):
        conn = world.conn
        by_oid = _definer_functions(world.conn)
        checked = 0
        for oid, signature in by_oid.items():
            if signature not in NEW_FUNCTIONS:
                continue
            for role in ALL_ROLES:
                held = conn.execute("SELECT has_function_privilege(%s, %s::oid, 'EXECUTE')", (role, oid)).fetchone()[0]
                assert held == (role in _expected_holders(signature)), (signature, role, held)
            acl = conn.execute("SELECT proacl::text FROM pg_proc WHERE oid = %s", (oid,)).fetchone()[0]
            assert acl is not None, f"{signature}: proacl is NULL = the PostgreSQL default, EXECUTE for PUBLIC"
            assert not any(entry.startswith("=") for entry in acl.strip("{}").split(",")), (
                signature,
                acl,
            )  # no `=X/...` entry: PUBLIC holds none
            checked += 1
        assert checked == len(NEW_FUNCTIONS)

    def test_the_platform_role_can_execute_nothing_but_its_23_functions(self, world):
        conn = world.conn
        held = {
            sig
            for oid, sig in _definer_functions(world.conn).items()
            if conn.execute("SELECT has_function_privilege(%s, %s::oid, 'EXECUTE')", (PLATFORM, oid)).fetchone()[0]
            and conn.execute("SELECT prosecdef FROM pg_proc WHERE oid = %s", (oid,)).fetchone()[0]
        }
        # MIGRATION 0032 (BE-008): the operator service throttles its own sign-in through the one counter function, so the platform role holds EXACTLY
        # that one function beyond its own family (named here, not subtracted: any other addition still fails).
        throttle = {"rate_limit_hit(text,text,integer,integer)"}
        assert held == PLATFORM_FUNCTIONS | throttle, held ^ (PLATFORM_FUNCTIONS | throttle)

    def test_no_other_role_can_execute_a_platform_function_and_a_refused_call_is_42501_before_the_body_runs(
        self, world
    ):
        for role in (WEB, WORKER, AUTH, APP, RETENTION):
            c = login_as(role)
            try:
                got = outcome(
                    c, (None, ()), "SELECT * FROM public.platform_bind_session(decode(repeat('00', 32), 'hex'))"
                )
                assert got[0] == "err" and got[1] == "42501", (role, got[:2])
                got = outcome(c, (None, ()), "SELECT public.platform_register_organisation('x', NULL, '{}'::jsonb)")
                assert got[0] == "err" and got[1] == "42501", (role, got[:2])
            finally:
                c.close()

    def test_the_worker_the_authenticator_and_the_platform_cannot_call_the_tenant_invitation_functions(self, world):
        for role in (WORKER, AUTH, APP, RETENTION, PLATFORM):
            c = login_as(role)
            try:
                got = outcome(c, (None, ()), "SELECT public.tenant_invitation_revoke(gen_random_uuid())")
                assert got[0] == "err" and got[1] == "42501", (role, got[:2])
            finally:
                c.close()

    def test_the_web_the_worker_and_the_platform_cannot_call_the_activation_functions(self, world):
        for role in (WEB, WORKER, APP, RETENTION, PLATFORM):
            c = login_as(role)
            try:
                got = outcome(
                    c,
                    (None, ()),
                    "SELECT * FROM public.auth_invitation_activate(decode(repeat('00', 32), 'hex'), 'h', 's', 1, ARRAY['c'], NULL, NULL)",
                )
                assert got[0] == "err" and got[1] == "42501", (role, got[:2])
                got = outcome(
                    c, (None, ()), "SELECT * FROM public.auth_invitation_lookup(decode(repeat('00', 32), 'hex'))"
                )
                assert got[0] == "err" and got[1] == "42501", (role, got[:2])
            finally:
                c.close()


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 4. THE NARROWING OF web / worker ON organisations, AND THE AUTHENTICATOR'S ONE NEW COLUMN
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

OPERATOR_ONLY_COLUMNS = {
    "deployment_label",
    "deployment_notes",
    "created_by_operator",
    "status_changed_by_operator",
    "status_reason",
    "reactivation_requested_by",
    "reactivation_requested_at",
    "reactivation_reason",
}


class TestTheRequestAndBackgroundRolesLoseTheirTableWideWritesOnOrganisations:
    def test_no_insert_and_no_table_wide_privilege_other_than_select_columns(self, world):
        conn = world.conn
        for role in (WEB, WORKER):
            for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                assert not conn.execute(
                    "SELECT has_table_privilege(%s, 'public.organisations', %s)", (role, privilege)
                ).fetchone()[0], (role, privilege)
            assert not conn.execute(
                "SELECT has_table_privilege(%s, 'public.organisations', 'SELECT')", (role,)
            ).fetchone()[0], role  # columns only
            assert not conn.execute(
                "SELECT has_any_column_privilege(%s, 'public.organisations', 'INSERT')", (role,)
            ).fetchone()[0], role

    def test_select_reaches_every_column_except_the_operator_only_ones(self, world):
        conn = world.conn
        every = set(_columns(conn, "organisations"))
        for role in (WEB, WORKER):
            readable = {
                c
                for c in every
                if conn.execute(
                    "SELECT has_column_privilege(%s, 'public.organisations', %s, 'SELECT')", (role, c)
                ).fetchone()[0]
            }
            assert readable == every - OPERATOR_ONLY_COLUMNS, (role, readable ^ (every - OPERATOR_ONLY_COLUMNS))
        authenticator = {
            c
            for c in every
            if conn.execute(
                "SELECT has_column_privilege('clinical_auth', 'public.organisations', %s, 'SELECT')", (c,)
            ).fetchone()[0]
        }
        assert authenticator == {"org_id", "name", "disabled", "status"}, authenticator
        assert not conn.execute(
            "SELECT has_any_column_privilege('clinical_auth', 'public.organisations', 'UPDATE')"
        ).fetchone()[0]

    def test_only_the_request_role_may_update_one_column_and_only_the_disabled_flag(self, world):
        conn = world.conn
        every = set(_columns(conn, "organisations"))
        updatable = {
            c
            for c in every
            if conn.execute(
                "SELECT has_column_privilege('clinical_web', 'public.organisations', %s, 'UPDATE')", (c,)
            ).fetchone()[0]
        }
        assert updatable == {"disabled"}, updatable
        assert not conn.execute(
            "SELECT has_any_column_privilege('clinical_worker', 'public.organisations', 'UPDATE')"
        ).fetchone()[0]
        assert not conn.execute(
            "SELECT has_column_privilege('clinical_web', 'public.organisations', 'status', 'UPDATE')"
        ).fetchone()[0]

    def test_real_statements_as_the_bound_request_role(self, world):
        c = login_as(WEB)
        try:
            bind = bind_statement(WEB, world, "a")
            assert outcome(c, bind, "SELECT org_id, name, status, org_code FROM public.organisations")[0] == "ok"
            for sql in (
                "SELECT deployment_notes FROM public.organisations",
                "SELECT * FROM public.organisations",
                "SELECT status_reason FROM public.organisations",
                "UPDATE public.organisations SET name = 'renamed'",
                "UPDATE public.organisations SET status = 'suspended'",
                "UPDATE public.organisations SET org_code = 'taken-over'",
                "INSERT INTO public.organisations (name, created_at) VALUES ('forged', now())",
                "DELETE FROM public.organisations",
            ):
                got = outcome(c, bind, sql)
                assert got[0] == "err" and got[1] == "42501", (sql, got[:2])
            # the one write the application makes (disable_organisation) still works for the bound organisation, and only for it
            got = outcome(c, bind, "UPDATE public.organisations SET disabled = true")
            assert got == ("ok", 1, None), got
        finally:
            c.close()

    def test_real_statements_as_the_worker_and_the_authenticator(self, world):
        w = login_as(WORKER)
        a = login_as(AUTH)
        try:
            bind = bind_statement(WORKER, world, "a")
            assert outcome(w, bind, "SELECT org_id, disabled FROM public.organisations")[0] == "ok"
            for sql in (
                "UPDATE public.organisations SET disabled = true",
                "INSERT INTO public.organisations (name, created_at) VALUES ('forged', now())",
                "SELECT deployment_label FROM public.organisations",
            ):
                got = outcome(w, bind, sql)
                assert got[0] == "err" and got[1] == "42501", (sql, got[:2])
            assert outcome(a, (None, ()), "SELECT org_id, name, disabled, status FROM public.organisations")[0] == "ok"
            for sql in (
                "SELECT created_at FROM public.organisations",
                "UPDATE public.organisations SET status = 'active'",
                "SELECT org_code FROM public.organisations",
            ):
                got = outcome(a, (None, ()), sql)
                assert got[0] == "err" and got[1] == "42501", (sql, got[:2])
        finally:
            w.close()
            a.close()

    def test_the_legacy_provisioning_credential_keeps_exactly_its_insert_only_reach_on_organisations(self, world):
        conn = world.conn
        assert conn.execute("SELECT has_table_privilege('clinical_app', 'public.organisations', 'INSERT')").fetchone()[
            0
        ]
        for privilege in ("SELECT", "UPDATE", "DELETE"):
            assert not conn.execute(
                "SELECT has_table_privilege('clinical_app', 'public.organisations', %s)", (privilege,)
            ).fetchone()[0]
        assert not conn.execute(
            "SELECT has_any_column_privilege('clinical_app', 'public.staff_invitations', 'SELECT')"
        ).fetchone()[0]
        assert not conn.execute(
            "SELECT has_any_column_privilege('clinical_retention', 'public.staff_invitations', 'SELECT')"
        ).fetchone()[0]
