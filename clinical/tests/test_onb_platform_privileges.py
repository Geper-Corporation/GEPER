"""
NEGATIVE PRIVILEGES of the platform role over a REAL connection (WP2; design 2a "No tenant data"): `clinical_platform`, a real LOGIN with a scratch
password, can read and write NO tenant table and call NO `tenant_*` / `auth_*` / `bind_tenant*` / `mint_*` / `worker_*` function, cannot become another
role, cannot forge a session or a binding, and every SQL statement the platform's own code sends is one it IS allowed.

A refusal test that passes because the connection is dead proves nothing, so each block first shows the same connection DOING something it may do.
Every refusal asserts the exact SQLSTATE 42501 (insufficient privilege).
"""

from __future__ import annotations

import ast
import pathlib
import re
import uuid

import pytest

from clinical.tests.onb_db_support import fresh_org, new_platform_session, platform_conn, run
from clinical.tests.platform_support import PlatformStack
from clinical.tests.verify_data11_support import PLATFORM, login_as

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")
ROOT = pathlib.Path(__file__).resolve().parents[2]

# What the platform role legitimately reaches DIRECTLY (everything else is refused): see migration 0024 section 11 and design 7.3.
READABLE = {
    "organisations",
    "audit_log",
    "staff_invitations",
    "platform_operators",
    "platform_operator_backup_codes",
    "schema_migrations",
}


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    a1, a2 = s.admin("priv-one"), s.admin("priv-two")
    s.cast = (a1, a2, s.operator(a1, a2, "priv-op"))
    fresh_org(s.su, "Tenant With Data")  # a real hospital with a user, role assignment and live session
    yield s
    s.close()


@pytest.fixture()
def conn(stack):
    c = login_as(PLATFORM)
    yield c
    c.rollback()
    c.close()


def tables(su):
    return [r[0] for r in su.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")]


class TestNoTenantTable:
    def test_the_connection_is_real_and_does_what_it_may(self, conn):
        assert conn.execute("SELECT current_user").fetchone()[0] == PLATFORM
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] >= 24
        # WP1b (migration 0024 amended): the organisations rows are visible only inside a transaction bound to an active operator; this login is
        # UNBOUND, so it sees none (before WP1b it saw every row: `>= 1`). The bound control below proves the connection is not simply dead.
        assert conn.execute("SELECT count(*) FROM organisations").fetchone()[0] == 0
        assert not conn.execute(
            "SELECT rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb FROM pg_roles WHERE rolname = current_user"
        ).fetchone()[0]

    def test_the_same_login_bound_to_an_operator_reads_the_organisations(self, stack):
        # WP1b control for the test above: the SAME role, bound through the database's own binder, sees the rows
        _a1, _a2, op = stack.cast
        token = new_platform_session(stack.su, op.operator_id)
        with platform_conn(token) as bound:
            assert bound.execute("SELECT count(*) FROM organisations").fetchone()[0] >= 1

    def test_every_other_table_is_closed_for_read_and_every_write_verb(self, stack, conn):
        others = [t for t in tables(stack.su) if t not in READABLE]
        assert len(others) >= 35 and {
            "patients",
            "users",
            "sessions",
            "role_assignments",
            "reports",
            "orders",
            "platform_sessions",
            "totp_backup_codes",
            "patient_logins",
        } <= set(others)
        failures = []
        for table in others:
            for sql in (
                f"SELECT count(*) FROM public.{table}",
                f"INSERT INTO public.{table} DEFAULT VALUES",
                f"UPDATE public.{table} SET org_id = NULL"
                if table not in ("platform_sessions", "audit_anchor_batches", "audit_anchor_receipts", "audit_anchor_events", "rate_limit_windows", "support_ticket_notes")
                else f"UPDATE public.{table} SET operator_id = NULL"
                if table == "platform_sessions"
                else f"UPDATE public.{table} SET attempts = 0"
                if table == "rate_limit_windows"  # 0032 (BE-008): counters for callers who belong to no organisation; the platform role has NO privilege on the table
                else f"UPDATE public.{table} SET body = 'x'"
                if table == "support_ticket_notes"  # 0059: GEPER's internal notes carry no org_id; the platform role reaches them only through definer functions
                else f"UPDATE public.{table} SET seq = NULL",  # 0028 ledger tables carry no org_id (exempt, see TABLES_EXEMPT_FROM_ORG_SCOPING)
                f"DELETE FROM public.{table}",
                f"TRUNCATE public.{table}",
            ):
                outcome = run(conn, sql)
                if outcome[0] != "err" or outcome[1] != "42501":
                    failures.append((sql, outcome))
        assert not failures, failures

    def test_the_readable_tables_are_read_only_and_column_limited(self, stack, conn):
        for sql in (
            "INSERT INTO organisations (name) VALUES ('Direct Insert')",
            "UPDATE organisations SET name = 'Hijacked'",
            "UPDATE organisations SET status = 'active'",
            "DELETE FROM organisations",
            "INSERT INTO audit_log (action) VALUES ('forged')",
            "UPDATE audit_log SET action = 'edited'",
            "DELETE FROM audit_log",
            "INSERT INTO staff_invitations (org_id) VALUES (gen_random_uuid())",
            "UPDATE staff_invitations SET status = 'accepted'",
            "SELECT token_hash FROM staff_invitations",
            "SELECT approver_basis FROM staff_invitations",
            "SELECT target_user_id FROM staff_invitations",
            "INSERT INTO platform_operators (email, display_name, role) VALUES ('x@y.test', 'X', 'support_admin')",
            "UPDATE platform_operators SET role = 'support_admin'",
            "UPDATE platform_operators SET status = 'active'",
            "UPDATE platform_operators SET password_hash = 'x'",
            "UPDATE platform_operators SET totp_secret = 'x'",
            "UPDATE platform_operators SET approved_by = operator_id",
            "DELETE FROM platform_operators",
            "INSERT INTO platform_operator_backup_codes (operator_id, code_hash) VALUES (gen_random_uuid(), 'x')",
            "DELETE FROM platform_operator_backup_codes",
            "UPDATE platform_operator_backup_codes SET code_hash = 'x'",
            "INSERT INTO schema_migrations (version, name, checksum) VALUES (999, 'x', 'x')",
            "DELETE FROM schema_migrations",
        ):
            outcome = run(conn, sql)
            assert outcome[0] == "err" and outcome[1] == "42501", (sql, outcome)

    def test_only_the_column_updates_the_application_uses_are_granted(self, stack, conn):
        # the five columns of the lock-out / replay bookkeeping: this is ALL the platform may UPDATE directly (a wrong guess of a credential column fails)
        allowed = [
            r[0]
            for r in conn.execute(
                "SELECT a.attname FROM pg_attribute a WHERE a.attrelid = 'public.platform_operators'::regclass AND a.attnum > 0 AND NOT a.attisdropped "
                "AND has_column_privilege(current_user, a.attrelid, a.attname, 'UPDATE') ORDER BY 1"
            )
        ]
        assert allowed == []  # ONB-41 (migration 0025): the platform role updates no operator column directly

    def test_row_policies_show_only_operator_origin_audit_rows_and_initial_administrator_invitations(self, stack, conn):
        a1, a2, op = stack.cast
        stack.su.execute(
            "INSERT INTO audit_log (org_id, \"timestamp\", actor_role, action, outcome, details) VALUES (NULL, now(), 'Interpreter', 'tenant_secret_event', 'success', '{}')"
        )
        stack.su.execute(
            "INSERT INTO audit_log (org_id, \"timestamp\", action, outcome, details) VALUES (NULL, now(), 'no_actor_event', 'success', '{}')"
        )
        # WP1b: the row policies hold only inside a bound transaction, so the row-shape assertions run through a BOUND login (the unbound login sees none:
        # `test_the_connection_is_real_and_does_what_it_may` and the WP1b module `test_onb_db_bound_reads.py` assert that side)
        assert conn.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 0
        token = new_platform_session(stack.su, op.operator_id)
        with platform_conn(token) as bound:
            roles = {r[0] for r in bound.execute("SELECT DISTINCT actor_role FROM audit_log")}
            assert roles <= {"PlatformOperator", "PlatformBootstrap"} and roles
            assert (
                bound.execute(
                    "SELECT count(*) FROM audit_log WHERE action IN ('tenant_secret_event', 'no_actor_event')"
                ).fetchone()[0]
                == 0
            )
            assert (
                stack.su.execute("SELECT count(*) FROM audit_log").fetchone()[0]
                > bound.execute("SELECT count(*) FROM audit_log").fetchone()[0]
            )
        # a staff invitation (a tenant act) is invisible
        org_id, admin, _ = fresh_org(stack.su, f"Invite Tenant {uuid.uuid4().hex[:6]}")
        stack.su.execute(
            "INSERT INTO staff_invitations (org_id, email, purpose, proposed_roles, token_hash, expires_at, created_by_user) "
            "VALUES (%s, 'staff@h.test', 'staff_member', ARRAY['Interpreter'], %s, now() + interval '1 day', %s)",
            (org_id, uuid.uuid4().bytes + uuid.uuid4().bytes, admin),
        )
        with platform_conn(token) as bound:
            assert (
                bound.execute(
                    "SELECT count(*) FROM staff_invitations WHERE purpose <> 'initial_administrator'"
                ).fetchone()[0]
                == 0
            )


class TestNoTenantFunction:
    def test_no_definer_function_outside_the_platform_family_is_executable(self, stack, conn):
        rows = conn.execute(
            "SELECT p.proname, p.oid::regprocedure::text, array_to_string(ARRAY(SELECT format_type(t, NULL) FROM unnest(p.proargtypes) t), ',') "
            "FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
            "WHERE n.nspname = 'public' AND p.prokind = 'f' AND p.prosecdef AND p.prorettype <> 'trigger'::regtype ORDER BY 1"
        ).fetchall()
        platform = [r for r in rows if r[0].startswith("platform_")]
        # MIGRATION 0032 (BE-008): the ONE named exception. The operator service throttles its own sign-in through `rate_limit_hit` (it counts hashed
        # attempts and touches nothing else), so the platform role is GRANTED it deliberately; asserted below, not skipped. Any other function stays refused.
        granted_exception = [r for r in rows if r[0] == "rate_limit_hit"]
        others = [r for r in rows if not r[0].startswith("platform_") and r[0] != "rate_limit_hit"]
        assert len(granted_exception) == 1 and conn.execute(
            "SELECT has_function_privilege(current_user, %s::regprocedure, 'EXECUTE')", (granted_exception[0][1],)
        ).fetchone()[0]
        # 37 since 0044 (five hospital directory listing functions); 32 since 0037 (platform_set_organisation_timezone); 31 since 0025: the 22 of WP1b plus the 8 ONB-41 credential-verifier functions plus the ONB-51 read
        # 46 since 0049 (six GEPER support ticket functions and three support-access reads)
        # 47 with platform_support_import (offline ticket files)
        # 54 with migration 0059 (support desk: search, notes, add a note, metrics)
        assert len(platform) == 54 and len(others) >= 40, (len(platform), len(others))
        for _name, ident, _args in platform:
            assert conn.execute(
                "SELECT has_function_privilege(current_user, %s::regprocedure, 'EXECUTE')", (ident,)
            ).fetchone()[0], ident
        for name, ident, argtypes in others:
            assert not conn.execute(
                "SELECT has_function_privilege(current_user, %s::regprocedure, 'EXECUTE')", (ident,)
            ).fetchone()[0], ident
            args = ", ".join(f"NULL::{t}" for t in argtypes.split(",") if t)
            outcome = run(conn, f"SELECT public.{name}({args})")
            assert outcome[0] == "err" and outcome[1] == "42501", (name, outcome)

    def test_the_named_families_are_refused_explicitly(self, stack, conn):
        for call in (
            "SELECT * FROM public.bind_tenant_by_hash('\\x00'::bytea)",
            "SELECT public.mint_session(gen_random_uuid(), gen_random_uuid(), '\\x00'::bytea, interval '1 hour', 30, NULL, NULL)",
            "SELECT public.tenant_invitation_create('a@b.test', '\\x00'::bytea, ARRAY['Interpreter'], NULL, NULL)",
            "SELECT * FROM public.auth_invitation_lookup('\\x00'::bytea)",
            "SELECT public.worker_active_organisations()",
            "SELECT public.purge_tenant_binding()",
            "SELECT public.purge_operator_binding()",
        ):
            outcome = run(conn, call)
            assert outcome[0] == "err" and outcome[1] in ("42501", "42883"), (call, outcome)
            if outcome[1] == "42883":  # a signature typo would hide a missing refusal
                pytest.fail(f"the probe names no function: {call}")

    def test_the_login_role_cannot_become_any_other_role_or_use_the_private_schema(self, stack, conn):
        for role in (
            "clinical_web",
            "clinical_auth",
            "clinical_worker",
            "clinical_app",
            "clinical_retention",
            "postgres",
        ):
            outcome = run(conn, f"SET ROLE {role}")
            assert outcome[0] == "err" and outcome[1] == "42501", (role, outcome)
        for sql in (
            "SELECT * FROM clinical_private.operator_binding",
            "INSERT INTO clinical_private.operator_binding (backend_pid, xact_id, operator_id, session_id) VALUES (1, '1', gen_random_uuid(), gen_random_uuid())",
            "SELECT * FROM clinical_private.tenant_binding",
            "INSERT INTO platform_sessions (operator_id, token_hash, expires_at) VALUES (gen_random_uuid(), '\\x00'::bytea, now())",
            "SELECT * FROM platform_sessions",
        ):
            outcome = run(conn, sql)
            assert outcome[0] == "err" and outcome[1] == "42501", (sql, outcome)

    def test_no_application_role_can_read_the_operator_tables_either(self, stack):
        """The mirror image: the tenant roles hold nothing on the operator namespace (so a tenant compromise reaches no operator credential)."""
        for role in ("clinical_web", "clinical_auth", "clinical_worker"):
            c = login_as(role)
            try:
                for table in ("platform_operators", "platform_operator_backup_codes", "platform_sessions"):
                    outcome = run(c, f"SELECT count(*) FROM {table}")
                    assert outcome[0] == "err" and outcome[1] == "42501", (role, table, outcome)
            finally:
                c.close()


class TestTheApplicationsOwnStatementsConform:
    def test_every_sql_literal_of_platform_access_is_allowed_for_the_platform_role(self, stack, conn):
        """The B11 idea, for the operator plane: each statement `platform_access.py` can send is PREPAREd and EXPLAINed under `SET LOCAL ROLE
        clinical_platform` (privileges are checked when the executor starts); a statement the role may not run would answer 42501 at run time."""
        source = (ROOT / "clinical/platform_access.py").read_text(encoding="utf-8")
        literals = []
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and re.match(r"\s*(SELECT|UPDATE|INSERT|DELETE|WITH)\b", node.value)
            ):
                text = " ".join(node.value.split())
                if len(text) > 15 and "{" not in text:
                    literals.append(text)
        assert len(set(literals)) >= 30, len(set(literals))
        checked = 0
        for text in sorted(set(literals)):
            numbered, n = re.subn(r"%s", lambda m, it=iter(range(1, 999)): f"${next(it)}", text)
            conn.execute("BEGIN") if False else None
            outcome_prepare = run(conn, f"PREPARE conform_stmt AS {numbered}")
            if outcome_prepare[0] == "err":
                # parameter typing of a statement written with `%s` placeholders is not always inferable: only a PRIVILEGE refusal is a failure here
                assert outcome_prepare[1] != "42501", (text, outcome_prepare)
                continue
            try:
                plan = run(
                    conn,
                    f"EXPLAIN EXECUTE conform_stmt({', '.join(['NULL'] * n)})" if n else "EXPLAIN EXECUTE conform_stmt",
                )
                assert not (plan[0] == "err" and plan[1] == "42501"), (text, plan)
                checked += 1
            finally:
                conn.execute("DEALLOCATE ALL")
                conn.rollback()
        assert checked >= 25, checked

    def test_the_sql_never_names_a_tenant_table_or_a_tenant_function(self):
        source = (ROOT / "clinical/platform_access.py").read_text(encoding="utf-8")
        allowed_relations = {
            "organisations",
            "audit_log",
            "staff_invitations",
            "platform_operators",
            "platform_operator_backup_codes",
            "platform_sessions",
        }
        relations, functions = set(), set()
        for node in ast.walk(ast.parse(source)):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and re.match(r"\s*(SELECT|UPDATE|INSERT|DELETE|WITH)\b", node.value)
            ):
                text = " ".join(node.value.split())
                relations |= set(
                    re.findall(r"\b(?:FROM|JOIN|UPDATE|INTO)\s+(?:public\.)?([a-z_]+)\b(?!\()", text, re.I)
                )
                functions |= set(re.findall(r"\b((?:platform|tenant|auth|bind|mint|worker)[a-z_]*)\(", text))
                assert not re.search(r"\b(INSERT\s+INTO|DELETE\s+FROM|TRUNCATE)\b", text, re.I), (
                    text
                )  # every write is a definer function or a granted column
        relations -= {"select", "set", "where", "values", "unnest", "jsonb_object_keys"}
        assert relations <= allowed_relations, relations - allowed_relations
        assert functions and all(f.startswith("platform_") for f in functions), functions
        assert {
            "platform_bind_session",
            "platform_mint_session",
            "platform_register_organisation",
            "platform_set_organisation_status",
        } <= functions
