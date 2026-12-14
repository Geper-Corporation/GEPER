"""
B11 -- STATIC CONFORMANCE of every SQL statement the application can send against the PRIVILEGES the restricted roles actually hold.

THE CLASS OF DEFECT. The independent census found three retraction routes answering HTTP 500 under the bound roles: they took
`SELECT ... FOR UPDATE` on append-only tables, which needs the UPDATE privilege `clinical_web` does not hold. Nothing in the suite noticed
because the suite ran as the database owner. A test of one route does not find the next instance; a test of the CLASS does. This module
does, in two ways, on the final schema (`schema.sql`, 0001..0024), scratch PostgreSQL only:

  1. LOCKING. Every string literal in the data-access layer, the retention library and the two workers that contains a row-lock clause
     (`FOR UPDATE`, `FOR NO KEY UPDATE`, `FOR SHARE`, `FOR KEY SHARE`) or `LOCK TABLE` is parsed; every table it locks must be one on
     which each request role holds UPDATE on at least one column (PostgreSQL's requirement for every row-lock clause). A new locking
     statement on an append-only table fails here, before any route is run. Advisory locks are `pg_advisory_xact_lock` and need no privilege
     beyond EXECUTE on a pg_catalog function; asserted.
  2. EVERY LITERAL. Each distinct SQL literal (SELECT / INSERT / UPDATE / DELETE / WITH) is PREPAREd and EXPLAINed under `SET LOCAL ROLE
     clinical_web | clinical_worker | clinical_auth`. PostgreSQL checks privileges when the executor starts, EXPLAIN without ANALYZE
     included, so a statement that role may not run is reported `42501` without running it. The refusals are then compared with the
     documented partition of work (credential plane = authenticator only; session minting = authenticator only; worker binding =
     worker only; the legacy single-connection branch = owner only): a refusal that is NOT explained by it is a defect (a request path
     that cannot work under the bound roles).

LIMITS, stated: literals assembled from several fragments or f-strings are not whole statements and are counted as `fragments` (the
dynamic suite run under the bound roles, `CLINICAL_TEST_BOUND_ROLES=1`, covers those); a statement the role cannot reach because of
the application's own branching (for instance the legacy-mode branches) is explained by the partition, not proved unreachable.
"""

from __future__ import annotations

import ast
import pathlib
import re

import pytest

from clinical.tests.verify_data11_support import AUTH, WEB, WORKER, build_database, psycopg

ROOT = pathlib.Path(__file__).resolve().parents[2]
SOURCES = (
    "clinical/data_access.py",
    # MIGRATION 0024 (hospital onboarding, WP2): the operator plane's data layer joins the census. Every statement it sends names a `platform_*` table or
    # function (the operator plane's, closed to web / worker / auth by design: see `_explained_for_request_role`); the same statements are EXPLAINed under
    # the platform role itself in test_onb_platform_privileges.py
    "clinical/platform_access.py",
    "clinical/retention.py",
    "clinical/maintenance.py",
    "geper/api/submission_worker.py",
    "geper/api/exception_retry_worker.py",
)
SQL_START = re.compile(r"^\s*(WITH|SELECT|INSERT\s+INTO|UPDATE|DELETE\s+FROM)\b", re.I)
LOCKING = re.compile(r"\bFOR\s+(NO\s+KEY\s+UPDATE|UPDATE|KEY\s+SHARE|SHARE)\b|\bLOCK\s+TABLE\b", re.I)

# The tables of the credential plane and of session minting: only the authenticator reaches them (migration 0022 / 0023).
CREDENTIAL_PLANE = (
    "users",
    "patient_logins",
    "sessions",
    "patient_sessions",
    "totp_backup_codes",
)
AUTHENTICATOR_FUNCTIONS = (
    "mint_session",
    "mint_patient_session",
    "auth_sessions_end_user",
    "auth_patient_sessions_end_login",
    "auth_role_assignments",
    "auth_recovery_request_details",
    # MIGRATION 0024: the invitation lookup / activation and the invitation-based password reset are the authenticator's (the token is the credential)
    "auth_invitation_lookup",
    "auth_invitation_activate",
    "auth_password_reset_complete",
)
WORKER_FUNCTIONS = ("worker_job_bind", "worker_active_organisations")
# MIGRATION 0024 (hospital onboarding, design docs/review/ONBOARDING_DESIGN.md 2b "grant tightening"): `clinical_web` and `clinical_worker` LOST their table-wide INSERT
# and UPDATE on `organisations` (they would otherwise be able to write every column the migration adds). Two application statements are therefore refused by
# design, each for exactly the roles named: organisation CREATION is the platform operator's act (`platform_register_organisation`) or the provisioning
# credential's (`clinical.provision`); `create_organisation` is a test-fixture helper with no production caller. `disable_organisation`'s UPDATE stays
# allowed for `clinical_web` (UPDATE (disabled) is the one write kept) and is refused only for the worker, which never runs it; a refusal of it for
# the request role would still be a defect and still fails this test.
ORGANISATION_WRITES_CLOSED_BY_0024 = {
    "insert into organisations": (WEB, WORKER),
    "update organisations set disabled": (WORKER,),
}
# MIGRATION 0024, WP3 (hospital onboarding, docs/review/ONBOARDING_DESIGN.md section 9): the invitation functions and table are the REQUEST role's alone. 0024 grants
# EXECUTE of `tenant_invitation_*`, `tenant_password_reset_invite` and `tenant_organisation_update_profile` to `clinical_web` only ("the worker has none"), and SELECT of
# `staff_invitations` (without `token_hash`) to `clinical_web` only; a refusal of those statements for `clinical_worker` is by design (the worker never invites or reads
# invitations), a refusal for `clinical_web` would still be a defect and still fails this test. `_tenant_bind` is the database's INTERNAL binder, executable by NO application
# role (0022): the LEGACY test mode (the owner's connection, no token to bind from) calls it so that the very same `tenant_*` function runs there; it is unreachable on a
# restricted connection, where it fails closed, and production never uses the legacy mode.
WEB_ONLY_FUNCTIONS_0024 = (
    "tenant_invitation_create",
    "tenant_invitation_revoke",
    "tenant_invitation_rotate",
    "tenant_password_reset_invite",
    "tenant_organisation_update_profile",
)
INVITATION_TABLE_0024 = "staff_invitations"
# MIGRATION 0026: analysis-layer result documents are written by the pipeline worker's System principal only
# (DataAccess.record_genomic_result_documents). 0026 grants column INSERT on `genomic_result_documents` to `clinical_worker` and only
# SELECT to `clinical_web`; a refusal of the INSERT for the request role is by design (no web route writes a result document).
GENOMIC_RESULT_INSERT_0026 = "insert into genomic_result_documents"
LEGACY_MODE_INTERNAL_BINDER = "_tenant_bind"
PRIVATE_SCHEMA = "clinical_private"


def sql_literals() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for rel in SOURCES:
        tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and len(node.value) > 15:
                if SQL_START.match(node.value) or re.match(r"\s*LOCK\s+TABLE\b", node.value, re.I):
                    out.setdefault(" ".join(node.value.split()), []).append(f"{rel}:{node.lineno}")
    return out


@pytest.fixture(scope="module")
def db():
    connection = build_database()
    yield connection
    connection.close()


def _tables_locked(sql: str) -> list[str]:
    """The tables a locking statement locks: `FOR UPDATE OF t` names them; otherwise every table in the statement's FROM / JOIN lists."""
    of = re.search(r"\bFOR\s+(?:NO\s+KEY\s+UPDATE|UPDATE|KEY\s+SHARE|SHARE)\s+OF\s+([a-z_][a-z0-9_, ]*)", sql, re.I)
    if of:
        return [t.strip() for t in of.group(1).split(",")]
    return [m.group(1) for m in re.finditer(r"\b(?:FROM|JOIN)\s+(?:public\.)?([a-z_][a-z0-9_]*)", sql, re.I)]


def _any_column_update(db, role: str, table: str) -> bool:
    return bool(
        db.execute(
            "SELECT has_table_privilege(%s, %s, 'UPDATE') OR EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = %s::regclass "
            "AND a.attnum > 0 AND NOT a.attisdropped AND has_column_privilege(%s, %s::regclass, a.attname, 'UPDATE'))",
            (role, f"public.{table}", f"public.{table}", role, f"public.{table}"),
        ).fetchone()[0]
    )


class TestEveryRowLockIsHeldByARoleThatMayTakeIt:
    def test_the_census_finds_the_locking_statements_it_is_meant_to_find(self):
        locking = [s for s in sql_literals() if LOCKING.search(s)]
        # a floor, not an exact count: the census must not silently find nothing (a regex that stops matching would pass every test below)
        assert len(locking) >= 12, locking
        assert any("FROM reports" in s and "FOR UPDATE" in s for s in locking)

    def test_every_table_a_request_or_worker_statement_locks_is_updatable_by_both_roles(self, db):
        failures = []
        for sql, where in sql_literals().items():
            if not LOCKING.search(sql) or sql.upper().startswith("LOCK TABLE"):
                continue
            for table in _tables_locked(sql):
                if not db.execute("SELECT to_regclass(%s)", (f"public.{table}",)).fetchone()[0]:
                    continue  # a CTE or alias, not a table
                for role in (WEB, WORKER):
                    if not _any_column_update(db, role, table):
                        failures.append((role, table, where[0], sql[:140]))
        assert not failures, (
            "a row-lock clause needs UPDATE on at least one column of the locked table; these statements would answer 42501 "
            f"(HTTP 500) under the bound roles: {failures}"
        )

    def test_no_application_statement_takes_a_table_lock(self):
        assert [s for s in sql_literals() if re.search(r"\bLOCK\s+TABLE\b", s, re.I)] == []

    def test_advisory_locks_need_nothing_the_roles_lack(self, db):
        for role in (WEB, WORKER, AUTH):
            assert db.execute(
                "SELECT has_function_privilege(%s, 'pg_catalog.pg_advisory_xact_lock(bigint)', 'EXECUTE')", (role,)
            ).fetchone()[0], role

    def test_negative_control_the_check_fails_on_the_defect_it_exists_for(self, db):
        # the three retraction routes before the fix: locking an append-only table. The role may not UPDATE it.
        assert not _any_column_update(db, WEB, "report_retractions")
        assert not _any_column_update(db, WORKER, "audit_log")
        assert _tables_locked("SELECT 1 FROM report_retractions WHERE id = %s FOR UPDATE") == ["report_retractions"]


class TestEveryStatementIsExplainedByTheDocumentedPartition:
    @pytest.fixture(scope="class")
    def refusals(self, db):
        ps = psycopg()
        connection = db  # an autocommit superuser connection (build_database)
        result: dict[str, list[tuple[str, str, str]]] = {WEB: [], WORKER: [], AUTH: []}
        counts = {"statements": 0, "fragments": 0}
        for sql, where in sql_literals().items():
            if "%(" in sql or "{" in sql:
                counts["fragments"] += 1
                continue
            numbered, n = re.subn(r"%s", lambda m, i=iter(range(1, 999)): f"${next(i)}", sql)
            counts["statements"] += 1
            for role in (WEB, WORKER, AUTH):
                connection.execute("BEGIN")
                try:
                    connection.execute(f"SET LOCAL ROLE {role}")
                    try:
                        connection.execute(f"PREPARE b11stmt AS {numbered}")
                    except ps.Error as exc:
                        if exc.sqlstate == "42501":  # PREPARE already refused it: a schema / function privilege
                            result[role].append((where[0], exc.sqlstate, sql))
                        else:
                            counts["fragments"] += (
                                1  # not a whole statement (syntax / parameter typing): see the module docstring
                            )
                        continue
                    try:
                        connection.execute("SET LOCAL plan_cache_mode = force_generic_plan")
                        args = ", ".join(["NULL"] * n)
                        connection.execute(f"EXPLAIN EXECUTE b11stmt{'(' + args + ')' if n else ''}")
                    except ps.Error as exc:
                        if exc.sqlstate == "42501":
                            result[role].append((where[0], exc.sqlstate, sql))
                finally:
                    connection.execute("ROLLBACK")
                    try:
                        connection.execute("DEALLOCATE b11stmt")
                    except ps.Error:
                        pass
        result["_counts"] = [(str(counts), "", "")]  # type: ignore[assignment]
        return result

    @staticmethod
    def _explained_for_request_role(where: str, sql: str, role: str | None = None) -> str | None:
        low = sql.lower()
        for fragment, roles in ORGANISATION_WRITES_CLOSED_BY_0024.items():
            if low.startswith(fragment) and role in roles:
                return f"organisation write closed to {role} by 0024 (the platform operator / provisioning creates, only the request role disables)"
        if role == WORKER and (any(f in low for f in WEB_ONLY_FUNCTIONS_0024) or re.search(rf"\bfrom\s+(?:public\.)?{INVITATION_TABLE_0024}\b", low)):
            return "0024: the invitation functions and table are granted to the request role (clinical_web) only; the worker has none"
        if role == WEB and low.startswith(GENOMIC_RESULT_INSERT_0026):
            return "0026: genomic result documents are inserted by the worker (System principal) only; clinical_web holds SELECT"
        if LEGACY_MODE_INTERNAL_BINDER in low:
            return "legacy test mode only: the internal tenant binder, executable by no application role (0022); fails closed on a restricted connection"
        if where.startswith(("clinical/retention.py", "clinical/maintenance.py")):
            return "retention library (clinical_retention) / DBA maintenance: roles of their own"
        if low.startswith("update staff_computers set key_hash"):
            return "0056: redeeming a registration code (the key and its hash are written) is the authenticator's, before anyone is signed in; web and worker may only update the withdrawal columns"
        for table in CREDENTIAL_PLANE:
            if re.search(rf"\b(?:from|into|update|join)\s+(?:public\.)?{table}\b", low):
                return f"credential plane ({table}): the authenticator's table, closed to web and worker"
        for fn in AUTHENTICATOR_FUNCTIONS:
            if fn in low:
                return f"authenticator-only function {fn}"
        # MIGRATION 0024: when `clinical/platform_access.py` joins SOURCES, every statement that names a platform table or function is the operator
        # plane's (clinical_platform) and the request / background / authentication roles are refused it by design
        if re.search(r"\bplatform_[a-z_]+", low):
            return "operator plane (clinical_platform) only"
        if any(f in low for f in WORKER_FUNCTIONS):
            return "worker-only binding function"
        return None

    def test_every_refusal_for_the_request_roles_is_the_credential_plane_or_a_role_specific_function(self, refusals):
        unexplained = [
            (where, sql[:160])
            for role in (WEB, WORKER)
            for where, _state, sql in refusals[role]
            if self._explained_for_request_role(where, sql, role) is None
        ]
        assert not unexplained, (
            f"statements the request role is refused and the partition does not explain: {unexplained}"
        )

    def test_the_authenticator_is_refused_every_clinical_table_statement(self, refusals):
        # it must be refused far more than web: a census that found no refusal for it would be measuring nothing
        assert len(refusals[AUTH]) > len(refusals[WEB]) + 50

    def test_the_census_is_not_vacuous(self, refusals):
        counts = eval(refusals["_counts"][0][0])  # noqa: S307 -- our own dict literal
        assert counts["statements"] > 250, counts
        assert len(refusals[WEB]) > 20  # the partition really does refuse web something (credential plane)
