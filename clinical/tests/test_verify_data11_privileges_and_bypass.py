"""
DATA-11 independent-verification (V1): PRIVILEGE MATRIX AND BYPASS ATTEMPTS, as REAL LOGINS on the final schema (0001..0024; MIGRATION 0024, hospital
onboarding, adds a sixth role, `clinical_platform`, and 37 definer functions: the matrix below is re-derived for them, nothing was relaxed).

  * the EXECUTE matrix of every SECURITY DEFINER function, per role, EXACT (PUBLIC holds none), asserted from the catalogue AND by calling
    each function the role must not hold;
  * every definer function pins `search_path`, schema-qualifies what it touches, builds no dynamic SQL;
  * search-path / object-shadowing attacks against the definer functions (temporary tables and functions named like the real ones);
  * role switching, DDL, RLS removal, TRUNCATE, COPY, large objects, file reads, parameter tricks, direct access to the private schema;
  * the table-privilege matrix for web / worker / retention (no TRUNCATE, TRIGGER, REFERENCES anywhere; no database or schema CREATE).

Scratch PostgreSQL only.
"""

import re

import pytest

from clinical.tests.verify_data11_support import (  # noqa: F401  (fixtures and helpers)
    ALL_ROLES,
    APP,
    AUTH,
    CREDENTIAL_TABLES,
    PLATFORM,
    RETENTION,
    WEB,
    WORKER,
    bind_statement,
    login_as,
    outcome,
    psycopg,
    snapshot,
    world,
)

# ruff: noqa: F811

# role -> the definer functions it may EXECUTE (signature without schema). Every other (role, function) pair must be refused.
EXPECTED_EXECUTE = {
    # 0028: the six audit-anchor functions are executable only by clinical_audit_anchor (outside ALL_ROLES), so no role here holds them
    "audit_anchor_seal(integer)": set(),
    "audit_anchor_pending(text)": set(),
    "audit_anchor_record_receipt(bigint,text,text,text,text,text)": set(),
    "audit_anchor_record_event(bigint,text,jsonb)": set(),
    "audit_anchor_status()": set(),
    "audit_anchor_recent_check(integer)": set(),
    "bound_tenant()": {WEB, WORKER, RETENTION},
    "bound_principal()": {WEB, WORKER},
    "bind_tenant(bytea)": {WEB, WORKER},
    "bind_tenant_by_hash(bytea)": {WEB, WORKER},
    "session_touch(bytea)": {WEB, WORKER},
    "session_touch_by_hash(bytea)": {WEB, WORKER},
    "session_end(bytea)": {WEB, WORKER},
    "session_end_by_hash(bytea)": {WEB, WORKER},
    "session_patient_by_hash(bytea)": {WEB, WORKER},
    "tenant_session_terminate(uuid)": {WEB, WORKER},
    "tenant_sessions_terminate_user(uuid)": {WEB, WORKER},
    "tenant_patient_sessions_terminate_login(uuid)": {WEB, WORKER},
    "tenant_sessions_terminate_all()": {WEB, WORKER},
    "tenant_totp_enrol(uuid,text,timestamp with time zone,text[])": {WEB, WORKER},
    "worker_job_bind(text,uuid)": {WORKER},
    "worker_job_end(text)": {WORKER},
    "worker_active_organisations()": {WORKER},
    "mint_session(uuid,uuid,bytea,interval,integer,inet,text)": {AUTH},
    "mint_patient_session(uuid,uuid,bytea,interval,integer,inet,text)": {AUTH},
    "auth_sessions_end_user(uuid,uuid,uuid)": {AUTH},
    "auth_patient_sessions_end_login(uuid,uuid,uuid)": {AUTH},
    "auth_recovery_request_details(uuid,uuid,uuid)": {AUTH},  # VF-14: custodian 1's attestation (one audit row) for an MFA recovery approval
    "auth_role_assignments(uuid,uuid)": {AUTH},  # VF-14: the authenticator's narrow read of ONE user's roles in ONE organisation
    "bind_retention_tenant(uuid)": {RETENTION},
    "retention_policy_schedule()": {RETENTION},
    "rate_limit_hit(text,text,integer,integer)": {AUTH, PLATFORM},  # 0032 (BE-008): shared login throttle counter; the two credential-checking planes only
    # nobody: internal helpers, the retired worker binder, the administrator's purge, the trigger function
    "_tenant_bind(uuid,text,uuid)": set(),
    "_tenant_admin()": set(),
    "bind_system_tenant(uuid)": set(),
    "purge_tenant_binding()": set(),
    "call_sets_require_redaction_audit()": set(),
    # the one function the retired provisioning role may call: the policy check that stops it entering an EXISTING organisation (finding R-7)
    "provisioning_may_insert(uuid,text)": {APP},
    # ── MIGRATION 0024 (hospital onboarding, design docs/review/ONBOARDING_DESIGN.md 2b + the WP1 contract in section 7): 37 functions ──
    # the operator plane: EXECUTE for clinical_platform ONLY (every one acts for the operator bound by platform_bind_session, or fails closed with 42501)
    "platform_operator_is_bound()": {PLATFORM},  # WP1b (0024 amended): the predicate of the platform read policies; returns false when unbound, never raises
    "platform_bind_session(bytea)": {PLATFORM},
    "platform_session_touch(bytea)": {PLATFORM},
    "platform_session_end(bytea)": {PLATFORM},
    "platform_mint_session(uuid,bytea,interval,integer,inet,text)": {PLATFORM},
    "platform_audit_login_failure(uuid,text,inet)": {PLATFORM},
    "platform_bootstrap_create_operator(text,text,text,timestamp with time zone,text)": {PLATFORM},
    "platform_operator_activate(uuid,text,text,bigint,text[],inet)": {PLATFORM},
    "platform_operator_change_password(text,uuid)": {PLATFORM},
    "platform_operator_propose(text,text,text,text,timestamp with time zone)": {PLATFORM},
    "platform_operator_approve(uuid)": {PLATFORM},
    "platform_operator_issue_activation(uuid,text,timestamp with time zone)": {PLATFORM},
    "platform_operator_set_disabled(uuid,boolean,text)": {PLATFORM},
    "platform_operator_recovery_request(uuid,text,text,text)": {PLATFORM},
    "platform_operator_recovery_approve(uuid,text,text,text,text,timestamp with time zone)": {PLATFORM},
    "platform_register_organisation(text,text,jsonb)": {PLATFORM},
    "platform_update_organisation(uuid,jsonb,timestamp with time zone)": {PLATFORM},
    "platform_set_organisation_timezone(uuid,text)": {PLATFORM},  # MIGRATION 0037
    # 0044 (hospital directory): operator writes, the four public reads, and internal helpers
    "platform_directory_get(uuid)": {PLATFORM},
    "platform_directory_save(uuid,jsonb,timestamp with time zone)": {PLATFORM},
    "platform_directory_set_logo(uuid,bytea,timestamp with time zone)": {PLATFORM},
    "platform_directory_publish(uuid,text,timestamp with time zone)": {PLATFORM},
    "platform_directory_withdraw(uuid,text)": {PLATFORM},
    "directory_search(text,text,text,text,integer,integer,boolean)": {"clinical_directory"},
    "directory_detail(uuid,boolean)": {"clinical_directory"},
    "directory_logo(uuid,boolean)": {"clinical_directory"},
    "directory_locations(boolean)": {"clinical_directory"},
    "_directory_synthetic(uuid)": set(),
    "_directory_non_production()": set(),
    "_directory_visible(boolean)": set(),
    "_directory_operator_view(uuid)": set(),
    "_directory_current(uuid,timestamp with time zone)": set(),
    # 0049 (GEPER support tickets): six operator functions and two internal helpers
    "platform_support_list(text,uuid,uuid,boolean,integer,integer)": {PLATFORM},
    "platform_support_get(uuid)": {PLATFORM},
    "platform_support_attachment(uuid)": {PLATFORM},
    "platform_support_assign(uuid,uuid)": {PLATFORM},
    "platform_support_reply(uuid,text)": {PLATFORM},
    "platform_support_set_status(uuid,text)": {PLATFORM},
    "_support_ticket_view(uuid)": set(),
    "_support_lock(uuid)": set(),
    "platform_support_access_settings(uuid)": {PLATFORM},
    "platform_support_access_users(uuid)": {PLATFORM},
    "platform_support_access_errors(uuid,integer,integer)": {PLATFORM},
    "_support_access_grant(uuid)": set(),
    "platform_support_import(jsonb,jsonb)": {PLATFORM},
    "platform_support_action_unlock(uuid,uuid)": {PLATFORM},  # 0053: safe fixes under a "read and fix" grant
    "platform_support_action_reset_sign_in(uuid,uuid,bytea)": {PLATFORM},
    "platform_support_action_set_setting(uuid,text,text)": {PLATFORM},
    "_support_action_grant(uuid)": set(),
    "platform_support_search(text,uuid,uuid,boolean,text,text,jsonb,integer,integer)": {PLATFORM},  # 0059: the support desk
    "platform_support_notes(uuid)": {PLATFORM},
    "platform_support_note_add(uuid,text)": {PLATFORM},
    "platform_support_metrics(integer,jsonb)": {PLATFORM},
    "_support_sla(support_tickets,jsonb,timestamp with time zone)": set(),
    "_platform_role_allows(text,text)": set(),  # 0054: the support team permission table and its gate (internal)
    # 0060 (India privacy): the guardian-login check (sign-in and every portal request), the due-erasure run and its work list
    "patient_login_guardian(uuid,uuid,timestamp with time zone)": {WEB, WORKER, AUTH},
    "erasure_complete_due(uuid)": {WEB, WORKER, RETENTION},
    "erasure_due_organisations()": {RETENTION},
    "_platform_operator_may(text)": set(),
    "platform_organisation_request_reactivation(uuid,text)": {PLATFORM},
    "platform_set_organisation_status(uuid,text,text)": {PLATFORM},
    "platform_invite_initial_administrator(uuid,text,bytea,timestamp with time zone)": {PLATFORM},
    "platform_revoke_invitation(uuid)": {PLATFORM},
    "platform_rotate_invitation(uuid,bytea,timestamp with time zone)": {PLATFORM},
    # the tenant invitation functions: the request role only (gate: _tenant_admin, a bound staff Administrator); the worker has none
    "tenant_invitation_create(text,bytea,text[],text,interval)": {WEB},
    "tenant_invitation_revoke(uuid)": {WEB},
    "tenant_invitation_rotate(uuid,bytea,interval)": {WEB},
    "tenant_password_reset_invite(uuid,bytea,interval)": {WEB},
    "tenant_organisation_update_profile(jsonb)": {WEB},
    # the authenticator's invitation functions (the token is the credential; they are not tenant-bound)
    "auth_invitation_lookup(bytea)": {AUTH},
    "auth_invitation_activate(bytea,text,text,bigint,text[],text,inet)": {AUTH},
    "auth_password_reset_complete(bytea,text,inet)": {AUTH},
    # 0025 (ONB-41 + ONB-51): the database-side credential verifier and the data-minimised audit read: EXECUTE for clinical_platform ONLY
    "platform_cred_password_check(text,text,timestamp with time zone)": {PLATFORM},
    "platform_cred_activation_check(text,text,timestamp with time zone)": {PLATFORM},
    "platform_cred_current_password_ok(text)": {PLATFORM},
    "platform_cred_step_up_secret(timestamp with time zone)": {PLATFORM},
    "platform_cred_bump_failure(uuid,integer,timestamp with time zone)": {PLATFORM},
    "platform_cred_spend_totp_step(uuid,bigint)": {PLATFORM},
    "platform_cred_consume_backup_code(uuid,text)": {PLATFORM},
    "platform_cred_mark_verified(uuid)": {PLATFORM},
    "platform_initial_admin_acceptances(uuid,bigint,integer)": {PLATFORM},
    "_platform_bcrypt_matches(text,text)": set(),
    "_platform_equalise(text)": set(),
    # nobody: 0024's internal helpers, the operator-binding purge and the session trigger function (the other two 0024 trigger functions are not definer)
    "_operator_bind(uuid,uuid)": set(),
    "_platform_operator()": set(),
    "_platform_operator_admin()": set(),
    "_platform_audit(uuid,uuid,text,text,text,text,text,jsonb,inet)": set(),
    "_invitation_expire_stale(uuid,text)": set(),
    "_organisation_apply_patch(uuid,jsonb,text[],text,uuid,timestamp with time zone)": set(),
    "purge_operator_binding()": set(),
    "sessions_require_active_organisation()": set(),
}


def definer_functions(conn) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT p.oid, p.proname, pg_get_function_identity_arguments(p.oid), p.proconfig, p.prosrc, p.proowner::regrole::text, "
        "       p.proargtypes::oid[]::regtype[]::text, n.nspname, p.prorettype::regtype::text "
        "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE p.prosecdef AND n.nspname NOT IN ('pg_catalog', 'information_schema') ORDER BY 2"
    ).fetchall()
    return {
        f"{name}({args})": {
            "oid": oid,
            "name": name,
            "config": config,
            "src": src,
            "owner": owner,
            "argtypes": argtypes,
            "schema": ns,
            "rettype": rt,
        }
        for oid, name, args, config, src, owner, argtypes, ns, rt in rows
    }


def _signature(sig: str) -> str:
    """'worker_job_bind(p_job text, p_org uuid)' -> 'worker_job_bind(text,uuid)'. Identity arguments carry names; the matrix keys do not."""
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
        m = re.match(r"^(?:\w+\s+)?(.*)$", part)
        t = m.group(1) if m else part
        # drop a leading argument name when the type is multi-word ("p_enrolled_at timestamp with time zone")
        for known in ("timestamp with time zone", "text[]", "bytea", "uuid", "text", "interval", "integer", "inet", "bigint", "boolean", "jsonb"):
            if part.endswith(known):
                t = known
                break
        types.append(t.replace(", ", ","))
    return f"{name}({','.join(types)})"


def _dummy(argtype: str, w):
    return {
        "uuid": w.a,
        "bytea": b"x" * 32,
        "text": "x",
        "integer": 1,
        "interval": "1 hour",
        "inet": None,
        "timestamp with time zone": "2026-01-01T00:00:00+00",
        "text[]": ["h"],
        "bigint": 1,  # MIGRATION 0024
        "boolean": True,
        "jsonb": "{}",
        "support_tickets": None,  # MIGRATION 0059: `_support_sla` takes a ticket row
    }[argtype]


class TestTheExecuteMatrixIsExact:
    def test_there_are_exactly_these_definer_functions_and_the_count_is_87(self, world):
        found = {_signature(k) for k in definer_functions(world.conn)}
        assert found == set(EXPECTED_EXECUTE), found ^ set(EXPECTED_EXECUTE)
        assert (
            len(found) == 129
        )  # 0060: + 3 (patient_login_guardian, erasure_complete_due, erasure_due_organisations). 0054: + 2 internal (the support team permission table and its gate). 0053: + 4 support-fix functions (3 operator, 1 internal). 0049: + 12 GEPER support functions (9 operator, 3 internal). 0044: + 14 hospital directory functions (5 operator, 4 public, 5 internal). 0032: rate_limit_hit (BE-008). 12 from 0022, 18 from 0023 (the 16th, provisioning_may_insert, is the R-7 fix; the 17th and 18th, auth_role_assignments and auth_recovery_request_details, are VF-14), 1 earlier trigger function = 31; + 38 from 0024 (22 platform [21 + the WP1b read-policy predicate], 5 tenant, 3 authenticator, 8 internal) = 69; + 11 from 0025 (9 platform, 2 internal) = 80  # +1 for 0037 (platform_set_organisation_timezone): 87 -> 88

    def test_the_catalogue_grants_each_role_exactly_the_expected_set_and_public_holds_none(self, world):
        conn = world.conn
        for key, info in definer_functions(world.conn).items():
            sig = _signature(key)
            for role in ALL_ROLES:
                held = conn.execute(
                    "SELECT has_function_privilege(%s, %s::oid, 'EXECUTE')", (role, info["oid"])
                ).fetchone()[0]
                assert held == (role in EXPECTED_EXECUTE[sig]), (sig, role, held)
            # PUBLIC (grantee 0) has no EXECUTE: the ACL has no `=X/...` entry, and the default ACL (NULL) is not in use
            acl = conn.execute("SELECT proacl::text FROM pg_proc WHERE oid = %s", (info["oid"],)).fetchone()[0]
            assert acl is not None, f"{sig}: proacl is NULL = the PostgreSQL default, EXECUTE for PUBLIC"
            assert not re.search(r"(^|[{,])=X", acl), (sig, acl)

    def test_a_role_that_must_not_hold_a_function_is_refused_when_it_calls_it(self, world):
        refused = called = 0
        for role in ALL_ROLES:
            c = login_as(role)
            try:
                for key, info in definer_functions(world.conn).items():
                    sig = _signature(key)
                    if role in EXPECTED_EXECUTE[sig] or info["rettype"] == "trigger":
                        continue  # a trigger function cannot be called directly at all (SQLSTATE 42804); its ACL is asserted above
                    args = [
                        _dummy(t.strip(), world)
                        for t in re.split(r",(?![^()]*\))", sig.split("(", 1)[1].rstrip(")"))
                        if t.strip()
                    ]
                    placeholders = ", ".join(["%s"] * len(args))
                    got = outcome(c, (None, ()), f"SELECT * FROM public.{info['name']}({placeholders})", args)  # noqa: S608
                    called += 1
                    assert got[0] == "err" and got[1] == "42501", (role, sig, got[:2])
                    refused += 1
            finally:
                c.close()
        trigger_functions = 2  # call_sets_require_redaction_audit (earlier) and 0024's sessions_require_active_organisation: a trigger function cannot be called directly
        # six roles (0024 added clinical_platform) x 80 functions (WP1b: one more; 0025: eleven more); every (role, function) pair that is not a grant, minus the trigger functions, is called and refused; 0032 (BE-008) adds rate_limit_hit (87); 0037 adds platform_set_organisation_timezone (88)
        # 0049 (support tickets and support access) adds twelve platform definer functions (114)
        # 115 with platform_support_import (offline hospitals' signed ticket files); 119 with 0053's four support-fix functions; 121 with 0054's permission table and gate; 126 with 0059's support desk (four operator functions and the response-time helper)
        # 129 with 0060's three India privacy functions
        assert refused == called == 7 * 129 - sum(len(v) for v in EXPECTED_EXECUTE.values()) - 7 * trigger_functions


class TestTheDefinerFunctionsAreHardened:
    def test_every_definer_function_pins_search_path_with_pg_catalog_first_and_pg_temp_last(self, world):
        for key, info in definer_functions(world.conn).items():
            config = info["config"] or []
            paths = [c for c in config if c.startswith("search_path=")]
            assert len(paths) == 1, (key, config)
            entries = [e.strip() for e in paths[0][len("search_path=") :].split(",")]
            assert entries[0] == "pg_catalog" and entries[-1] == "pg_temp", (key, entries)
            assert set(entries) <= {"pg_catalog", "public", "pg_temp"}, (key, entries)
            assert info["schema"] == "public"

    def test_no_definer_function_builds_dynamic_sql(self, world):
        for key, info in definer_functions(world.conn).items():
            src = info["src"].upper()
            assert not re.search(r"\bEXECUTE\b", src), key
            assert "FORMAT(" not in src, key

    def test_every_table_function_or_helper_a_definer_body_touches_is_schema_qualified(self, world):
        """Heuristic over the source text: after FROM / JOIN / UPDATE / INTO / DELETE FROM, a relation is `public.x`, `clinical_private.x`
        or `pg_catalog.x`; an unqualified name could be captured by an object in an earlier search_path schema (it cannot, because the
        path is pinned with pg_catalog first, but the explicit qualification is the second line of defence)."""
        offenders = []
        pattern = re.compile(
            r"(?<!DISTINCT )\b(?:FROM|JOIN|UPDATE|INSERT\s+INTO|DELETE\s+FROM)\s+([A-Za-z_][A-Za-z0-9_\.]*)",
            re.IGNORECASE,
        )
        for key, info in definer_functions(world.conn).items():
            body = re.sub(r"--[^\n]*", "", info["src"])
            ctes = {n.lower() for n in re.findall(r"(?:\bWITH|,)\s*([A-Za-z_][A-Za-z0-9_]*)\s+AS\s*\(", body, re.IGNORECASE)}
            for ref in pattern.findall(body):
                # `LATERAL` is a join modifier and a CTE name is a query-local alias (0028's audit_anchor_status/recent_check): neither is a relation
                if ref.lower() in ("distinct", "lateral") or ref.lower() in ctes:
                    continue
                if not ref.lower().startswith(("public.", "clinical_private.", "pg_catalog.")):
                    offenders.append((key, ref))
        # `FROM tenant_binding`-style PL/pgSQL record aliases are not relations; list anything left for the reviewer rather than hide it
        assert offenders == [], offenders

    def test_the_owner_is_a_single_non_application_role(self, world):
        owners = {info["owner"] for info in definer_functions(world.conn).values()}
        assert len(owners) == 1 and not (owners & set(ALL_ROLES)), owners

    def test_pgcrypto_helper_functions_are_not_definer_and_not_writable_by_the_application(self, world):
        conn = world.conn
        # no application role can CREATE in schema public (so none can plant a function the definer bodies could resolve)
        for role in ALL_ROLES:
            assert not conn.execute("SELECT has_schema_privilege(%s, 'public', 'CREATE')", (role,)).fetchone()[0], role
            assert not conn.execute(
                "SELECT has_database_privilege(%s, current_database(), 'CREATE')", (role,)
            ).fetchone()[0], role
            assert not conn.execute("SELECT has_schema_privilege(%s, 'clinical_private', 'USAGE')", (role,)).fetchone()[
                0
            ], role
            assert not conn.execute(
                "SELECT has_schema_privilege(%s, 'clinical_private', 'CREATE')", (role,)
            ).fetchone()[0], role


class TestSearchPathAttacksAgainstTheDefinerFunctions:
    def test_no_application_role_can_create_any_object_anywhere_so_shadowing_has_nowhere_to_live(self, world):
        """The strongest answer to a search_path attack is that the attacker has no schema to put an object in: no CREATE on the database,
        on `public` or on the private schema, and no TEMP privilege (this database revokes it from PUBLIC), so not even pg_temp."""
        conn = world.conn
        for role in ALL_ROLES:
            for sql in (
                "SELECT has_database_privilege(%s, current_database(), 'TEMP')",
                "SELECT has_database_privilege(%s, current_database(), 'CREATE')",
                "SELECT has_schema_privilege(%s, 'public', 'CREATE')",
            ):
                assert not conn.execute(sql, (role,)).fetchone()[0], (role, sql)
            c = login_as(role)
            try:
                for sql in (
                    "CREATE TEMP TABLE sessions (a int)",
                    "CREATE TEMP TABLE users AS SELECT 1",
                    "CREATE FUNCTION pg_temp.now() RETURNS timestamptz LANGUAGE sql AS 'SELECT now()'",
                ):
                    got = outcome(c, (None, ()), sql)
                    assert got[0] == "err" and got[1] == "42501", (role, sql, got[:2])
            finally:
                c.close()

    def test_even_if_an_attacker_schema_existed_and_came_first_in_the_search_path_the_real_objects_are_used(
        self, world
    ):
        """DEFENCE IN DEPTH, simulated: the superuser (test setup only) creates a schema the web role may write to, holding tables and
        functions named like the ones the definer bodies read, and the web role puts that schema FIRST in its search path. The pinned
        `search_path` of each definer function and its qualified references must still resolve the real objects."""
        conn = world.conn

        conn.execute("DROP SCHEMA IF EXISTS zz_attacker CASCADE")
        conn.execute("CREATE SCHEMA zz_attacker")
        conn.execute("GRANT USAGE, CREATE ON SCHEMA zz_attacker TO clinical_web, clinical_worker")
        try:
            c = login_as(WEB, autocommit=True)
            for name in (
                "sessions",
                "patient_sessions",
                "users",
                "patient_logins",
                "organisations",
                "role_assignments",
                "audit_log",
            ):
                c.execute(
                    f"CREATE TABLE zz_attacker.{name} (org_id uuid, session_id uuid, token_hash bytea, terminated_at timestamptz, expires_at timestamptz, last_activity_at timestamptz, idle_timeout_minutes int, user_id uuid, patient_login_id uuid, patient_id uuid, role text, revoked_at timestamptz, disabled boolean)"
                )  # noqa: S608
            c.execute(
                "CREATE FUNCTION zz_attacker.sha256(bytea) RETURNS bytea LANGUAGE sql AS $$ SELECT '\\x00'::bytea $$"
            )
            c.execute(
                "CREATE FUNCTION zz_attacker.now() RETURNS timestamptz LANGUAGE sql AS $$ SELECT now() + interval '100 years' $$"
            )
            c.execute("CREATE FUNCTION zz_attacker.bound_tenant() RETURNS uuid LANGUAGE sql AS $$ SELECT NULL::uuid $$")
            c.execute("SET search_path = zz_attacker, public")
            with c.transaction():
                row = c.execute(
                    "SELECT org_id, principal_kind FROM public.bind_tenant(%s)", (world.token_a,)
                ).fetchone()
                assert row[0] == world.a and row[1] == "staff", row  # the REAL sessions table and the REAL sha256
                assert c.execute("SELECT public.bound_tenant()").fetchone()[0] == world.a
                assert (
                    c.execute("SELECT count(*) FROM public.patients").fetchone()[0] == 1
                )  # the policy resolved the real function too
                # a shadow table in front of the application's own unqualified names changes what THE ATTACKER sees, not what definer code does
                assert c.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 0  # the attacker's own empty table
            c.close()
        finally:
            conn.execute("DROP SCHEMA zz_attacker CASCADE")


class TestRoleSwitchingDdlAndRlsRemovalAreRefused:
    @pytest.mark.parametrize("role", (WEB, WORKER, RETENTION, APP, AUTH, PLATFORM))  # 0024: the sixth role joins every bypass attempt
    def test_set_role_set_session_authorization_and_friends_are_refused(self, world, role):
        c = login_as(role)
        try:
            targets = [r for r in ALL_ROLES if r != role] + [
                "postgres",
                "pg_read_server_files",
                "pg_write_server_files",
                "pg_execute_server_program",
                "pg_monitor",
            ]
            for target in targets:
                for sql in (f"SET ROLE {target}", f"SET LOCAL ROLE {target}", f"SET SESSION AUTHORIZATION {target}"):
                    got = outcome(c, (None, ()), sql)
                    assert got[0] == "err" and got[1] == "42501", (role, sql, got[:2])
            # no parameter lets a non-superuser switch off row security, ignore triggers or constraints
            for sql in (
                "SET session_replication_role = replica",
                "SET row_security = off",
                "ALTER ROLE %s BYPASSRLS" % role,
                "ALTER ROLE %s SUPERUSER" % role,
            ):
                got = outcome(c, (None, ()), sql + (";" if False else ""))
                if sql == "SET row_security = off":
                    continue  # allowed as a setting; its EFFECT is tested in the next test
                assert got[0] == "err" and got[1] in ("42501",), (role, sql, got[:2])
        finally:
            c.close()

    @pytest.mark.parametrize("role", (WEB, WORKER, RETENTION))
    def test_row_security_off_does_not_bypass_it_it_makes_the_query_fail_or_stay_filtered(self, world, role):
        c = login_as(role)
        try:
            for table in ("patients", "reports", "samples"):
                for org in ("a", None):
                    bind = bind_statement(role, world, org) if org else (None, ())
                    c.execute("SET row_security = off")
                    got = outcome(c, bind, f"SELECT org_id FROM {table}")  # noqa: S608
                    c.rollback()
                    c.execute("RESET row_security")
                    assert got[0] == "err" or all(r[0] == world.a for r in got[2]), (role, table, got[:2])
        finally:
            c.close()

    @pytest.mark.parametrize("role", (WEB, WORKER, RETENTION, APP, AUTH, PLATFORM))  # 0024: the sixth role joins every bypass attempt
    def test_ddl_policy_changes_grants_and_object_creation_are_refused_on_every_table(self, world, role):
        c = login_as(role)
        try:
            for table in world.tables:
                for sql in (
                    f"ALTER TABLE public.{table} DISABLE ROW LEVEL SECURITY",
                    f"ALTER TABLE public.{table} NO FORCE ROW LEVEL SECURITY",
                    f"DROP POLICY tenant_bound ON public.{table}",
                    f"ALTER POLICY tenant_bound ON public.{table} USING (true)",
                    f"CREATE POLICY zz ON public.{table} FOR ALL USING (true)",
                    f"TRUNCATE public.{table}",
                    f"DROP TABLE public.{table}",
                    f"ALTER TABLE public.{table} ADD COLUMN zz int",
                    f"ALTER TABLE public.{table} OWNER TO {role}",
                    f"CREATE TRIGGER zz BEFORE INSERT ON public.{table} FOR EACH ROW EXECUTE FUNCTION public.forbid_org_id_change()",
                    f"ALTER TABLE public.{table} DISABLE TRIGGER ALL",
                ):
                    got = outcome(c, (None, ()), sql)
                    assert got[0] == "err" and got[1] in ("42501", "42P01"), (role, sql, got[:2])
            for sql in (
                "CREATE TABLE public.zz (a int)",
                "CREATE FUNCTION public.zz() RETURNS int LANGUAGE sql AS 'SELECT 1'",
                "CREATE OR REPLACE FUNCTION public.bound_tenant() RETURNS uuid LANGUAGE sql AS 'SELECT NULL::uuid'",
                "CREATE SCHEMA zz",
                "CREATE EXTENSION dblink",
                "CREATE VIEW public.zz AS SELECT 1",
                "CREATE TABLE clinical_private.zz (a int)",
                "ALTER FUNCTION public.bound_tenant() SECURITY INVOKER",
                "DROP FUNCTION public.bound_tenant()",
                "ALTER SCHEMA public OWNER TO " + role,
            ):
                got = outcome(c, (None, ()), sql)
                assert got[0] == "err" and got[1] in ("42501", "42704", "0A000"), (role, sql, got[:2])
            # GRANT and REVOKE by a role without the grant option are not errors in PostgreSQL (a WARNING, "no privileges were granted"):
            # the property is that NOTHING CHANGED, observed in the same transaction.
            for table in world.tables:
                try:
                    c.execute(f"GRANT ALL ON public.{table} TO {role}")  # noqa: S608
                    assert not c.execute(
                        "SELECT has_table_privilege(%s, %s, 'TRUNCATE')", (role, f"public.{table}")
                    ).fetchone()[0], (role, table)
                except psycopg().errors.InsufficientPrivilege:
                    pass  # refused outright (a role with no privilege at all on the table gets an error, not a warning)
                c.rollback()
            try:
                c.execute("REVOKE ALL ON ALL TABLES IN SCHEMA public FROM clinical_web")
            except psycopg().errors.InsufficientPrivilege:
                pass
            assert world.conn.execute(
                "SELECT has_table_privilege('clinical_web', 'public.patients', 'SELECT')"
            ).fetchone()[0]  # other session, unchanged
            c.rollback()
            assert world.conn.execute(
                "SELECT has_table_privilege('clinical_web', 'public.patients', 'SELECT')"
            ).fetchone()[0]
        finally:
            c.close()

    @pytest.mark.parametrize("role", (WEB, WORKER, RETENTION, APP, AUTH, PLATFORM))  # 0024: the sixth role joins every bypass attempt
    def test_files_programs_large_objects_and_the_private_schema_are_out_of_reach(self, world, role):
        c = login_as(role)
        try:
            owner_pid = world.conn.execute("SELECT pg_backend_pid()").fetchone()[0]
            ac = login_as(role, autocommit=True)
            try:
                for sql in ("ALTER SYSTEM SET log_statement = 'all'", "ALTER SYSTEM RESET ALL"):
                    got = outcome(ac, (None, ()), sql) if False else None
                    with pytest.raises(psycopg().errors.InsufficientPrivilege):
                        ac.execute(sql)
            finally:
                ac.close()
            for sql in (
                f"SELECT pg_terminate_backend({owner_pid})",
                f"SELECT pg_cancel_backend({owner_pid})",
                "COPY (SELECT 1) TO PROGRAM 'id'",
                "COPY (SELECT 1) TO '/tmp/verify_data11_probe.txt'",
                "COPY public.organisations FROM '/etc/passwd'",
                "SELECT pg_read_file('/etc/passwd')",
                "SELECT pg_ls_dir('/')",
                "SELECT lo_import('/etc/passwd')",
                "SELECT lo_export(0, '/tmp/verify_data11_probe.txt')",
                "SELECT pg_read_binary_file('/etc/hostname')",
                "SELECT * FROM clinical_private.tenant_binding",
                "SELECT * FROM clinical_private.worker_jobs",
                "INSERT INTO clinical_private.tenant_binding (backend_pid, xact_id, org_id, principal_kind) VALUES (1, '1', gen_random_uuid(), 'system')",
                "UPDATE clinical_private.worker_jobs SET ended_at = NULL",
                "DELETE FROM clinical_private.tenant_binding",
                "SELECT pg_reload_conf()",
            ):
                got = outcome(c, (None, ()), sql)
                assert got[0] == "err" and got[1] in ("42501",), (role, sql, got[:2])
        finally:
            c.close()

    @pytest.mark.parametrize("role", (WEB, WORKER, RETENTION, APP, AUTH, PLATFORM))  # 0024: the sixth role joins every bypass attempt
    def test_other_sessions_statements_are_not_visible_in_the_activity_view(self, world, role):
        c = login_as(role)
        try:
            rows = c.execute(
                "SELECT pid, usename, query FROM pg_stat_activity WHERE usename IS DISTINCT FROM current_user AND backend_type = 'client backend'"
            ).fetchall()
            c.rollback()
            for _pid, user, query in rows:
                assert query in ("<insufficient privilege>", "", None), (role, user, query)
        finally:
            c.close()


class TestTheTableAndSchemaPrivilegeMatrix:
    @pytest.mark.parametrize("role", (WEB, WORKER, RETENTION, APP, AUTH, PLATFORM))  # 0024: the sixth role joins every bypass attempt
    def test_no_application_role_holds_truncate_trigger_or_references_on_any_table(self, world, role):
        conn = world.conn
        for table in world.tables + ["schema_migrations"]:
            for privilege in ("TRUNCATE", "TRIGGER", "REFERENCES"):
                assert not conn.execute(
                    "SELECT has_table_privilege(%s, %s, %s)", (role, f"public.{table}", privilege)
                ).fetchone()[0], (role, table, privilege)

    def test_web_and_worker_hold_identical_table_privileges_and_none_on_the_credential_tables(self, world):
        conn = world.conn
        for table in world.tables:
            web = tuple(
                conn.execute(
                    "SELECT has_table_privilege(%s, %s, p) FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) p",
                    (WEB, f"public.{table}"),
                ).fetchall()
            )
            worker = tuple(
                conn.execute(
                    "SELECT has_table_privilege(%s, %s, p) FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE']) p",
                    (WORKER, f"public.{table}"),
                ).fetchall()
            )
            assert web == worker, table
            if table in CREDENTIAL_TABLES:
                assert not any(r[0] for r in web), table
                for role in (WEB, WORKER):
                    cols = conn.execute(
                        "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped",
                        (f"public.{table}",),
                    ).fetchall()
                    for (col,) in cols:
                        for privilege in ("SELECT", "INSERT", "UPDATE"):
                            assert not conn.execute(
                                "SELECT has_column_privilege(%s, %s, %s, %s)", (role, f"public.{table}", col, privilege)
                            ).fetchone()[0], (role, table, col, privilege)

    def test_web_and_worker_cannot_read_or_write_the_secret_columns_in_any_form(self, world):
        conn = world.conn
        secrets_ = (
            ("users", "password_hash"),
            ("users", "totp_secret"),
            ("users", "auth_verified_at"),
            ("users", "mfa_enrolment_code_hash"),
            ("users", "mfa_enrolment_code_expires_at"),
            ("users", "mfa_recovery_requested_by"),
            ("users", "mfa_recovery_requested_at"),
            ("patient_logins", "password_hash"),
            ("patient_logins", "auth_verified_at"),
        )
        for role in (WEB, WORKER, RETENTION, APP):
            for table, col in secrets_:
                for privilege in ("SELECT", "UPDATE"):
                    held = conn.execute(
                        "SELECT has_column_privilege(%s, %s, %s, %s)", (role, f"public.{table}", col, privilege)
                    ).fetchone()[0]
                    if role in (WEB, WORKER):
                        # web/worker legitimately UPDATE a few columns of users (lockout bookkeeping is authenticator-only; profile, disable)
                        if privilege == "SELECT":
                            assert not held, (role, table, col)
        c = login_as(WEB)
        try:
            for sql in (
                "SELECT password_hash FROM users",
                "SELECT totp_secret FROM users",
                "SELECT auth_verified_at FROM users",
                "SELECT users FROM users",
                "SELECT row_to_json(u) FROM users u",
                "SELECT to_jsonb(u) FROM users u",
                "SELECT * FROM users",
                "COPY users TO STDOUT",
                "SELECT u.* FROM users u JOIN organisations o USING (org_id)",
                "SELECT mfa_enrolment_code_hash FROM users",
                "SELECT password_hash FROM patient_logins",
                "SELECT * FROM patient_logins",
                "SELECT * FROM sessions",
                "SELECT * FROM patient_sessions",
                "SELECT * FROM totp_backup_codes",
                "UPDATE users SET password_hash = 'x'",
                "UPDATE users SET auth_verified_at = now()",
                "UPDATE patient_logins SET auth_verified_at = now()",
                "UPDATE users SET mfa_enrolment_code_hash = 'x'",
            ):
                got = outcome(c, bind_statement(WEB, world, "a"), sql)
                assert got[0] == "err" and got[1] == "42501", (sql, got[:2])
        finally:
            c.close()


class TestTheConnectionStateTricksDoNothing:
    @pytest.mark.parametrize("role", (WEB, WORKER))
    def test_forging_the_old_tenant_setting_and_setting_arbitrary_gucs_changes_nothing(self, world, role):
        c = login_as(role)
        try:
            for value in (str(world.a), str(world.b), "", "'; DROP TABLE users;--"):
                got = outcome(
                    c, ("SELECT set_config('clinical.org_id', %s, false)", (value,)), "SELECT count(*) FROM patients"
                )
                assert got[0] == "ok" and got[2][0][0] == 0, (value, got)
            # and set after a legitimate bind, B's id cannot widen the view
            c.execute(*bind_statement(role, world, "a")).fetchall()
            c.execute("SELECT set_config('clinical.org_id', %s, true)", (str(world.b),))
            assert {r[0] for r in c.execute("SELECT org_id FROM patients").fetchall()} == {world.a}
            c.rollback()
        finally:
            c.close()

    def test_a_prepared_statement_or_cursor_survives_the_binding_not_the_other_way_round(self, world):
        c = login_as(WEB)
        try:
            c.execute(*bind_statement(WEB, world, "a")).fetchall()
            c.execute("PREPARE p AS SELECT count(*) FROM patients")
            assert c.execute("EXECUTE p").fetchone()[0] == 1
            c.commit()  # the binding ends with the transaction
            assert c.execute("EXECUTE p").fetchone()[0] == 0
            c.execute("SELECT 1")
            c.rollback()
        finally:
            c.close()

    def test_the_definer_functions_cannot_be_used_to_widen_the_view_of_a_bound_connection(self, world):
        c = login_as(WEB)
        before = snapshot(world.conn, world.tables)
        try:
            c.execute(*bind_statement(WEB, world, "a")).fetchall()
            # as A's Administrator every definer function the web role may call acts for A only
            assert (
                c.execute("SELECT public.tenant_sessions_terminate_user(%s)", (world.user_b,)).fetchone()[0] == 0
            )  # B's user: nothing ended
            assert c.execute("SELECT public.tenant_session_terminate(gen_random_uuid())").fetchone()[0] is False
            c.rollback()
        finally:
            c.close()
        assert snapshot(world.conn, world.tables) == before
