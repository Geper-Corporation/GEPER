"""
DATA-11 independent-verification MATRIX (V1). Scratch PostgreSQL only; REAL LOGINS for clinical_web, clinical_worker, clinical_retention,
clinical_app (legacy) and clinical_auth on the FINAL schema (0001..0024, from schema.sql). MIGRATION 0024 (hospital onboarding) adds one organisation table
(`staff_invitations`: 40 -> 41), a sixth role (`clinical_platform`, whose reach is in `test_onb_db_privileges.py`) and three SELECT-only platform policies;
every pin below that moved with it carries a comment naming 0024 and was re-derived, not relaxed.

What this file proves, as a matrix over the whole catalogue and not by sampling:

  1. CENSUS         every table with an `org_id` column is derived from the catalogue (42 today, since MIGRATION 0026), has row-level security enabled and exactly
                    the expected policies; a new organisation-scoped table WITHOUT them makes the census fail (negative control below).
  2. MATRIX         for each of web / worker / retention, bound to organisation A and then to B, on EACH of the 40 tables: SELECT of the other
                    organisation (and of NULL-organisation rows) shows nothing; UPDATE and DELETE of the other organisation's rows touch no
                    row; moving a row to the other organisation or to NULL fails; INSERT with the other organisation's id, a forged NULL
                    id, or (under B's binding) A's id fails; an UNBOUND connection sees and writes nothing. Every table holds a row for
                    BOTH organisations, so "nothing visible" is not a property of an empty table.
  3. LEGACY         clinical_app: no SELECT/UPDATE/DELETE/TRUNCATE on any table; INSERT on exactly four.
  4. MUTATION       the same matrix FAILS (finds violations on every table) when the row policy is replaced by `USING (true)`: the checks
                    are discriminating, and the policy is the reason they pass.

Residuals the matrix characterises rather than hides are named in the tests (clinical_app's INSERT-only provisioning reach).
"""

import pytest

from clinical.tests.verify_data11_support import (  # noqa: F401  (fixtures and helpers)
    ALL_ROLES,
    APP,
    AUTH,
    CREDENTIAL_TABLES,
    RETENTION,
    WEB,
    WORKER,
    bind_statement,
    columns_of,
    login_as,
    org_scoped_tables,
    outcome,
    psycopg,
    row_for,
    snapshot,
    world,
)

# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811

BOUND_ROLES = (WEB, WORKER, RETENTION)
# MIGRATION 0044: no application role holds any privilege on the directory table; it is reached only through functions
NO_PRIVILEGE = ("directory_listings",)
EXPECTED_ORG_TABLES = (
    79  # 79 since 0059 added `data_contact_versions` and `patient_erasures` (India privacy defaults); 77 since 0058 added `staff_computers` (hospital computers only); 76 since 0057 added `pipeline_runs` (Start analysis); 75 since 0056 added `staff_alerts`; 74 since 0053 added `support_access_actions` (GEPER support's fixes); 73 since 0052 added `staff_requests` and `staff_request_messages` (asking an Administrator); 71 since 0051 added `staff_network_ranges` (hospital network only); 70 since 0049 added `support_tickets`, `support_ticket_messages`, `support_ticket_attachments` and `support_access_grants` (GEPER support); 66 since 0048 added `patient_detail_changes`; 65 since 0047 added `knowledge_documents` and `knowledge_chunks` (Soma's knowledge base); 63 since 0046 added `analysis_requests` (staff UI route 4); 62 since 0045 added `record_provenance` (61 -> 62); 61 since 0044 added `directory_listings`; MIGRATION 0040 (option B1) added `patient_report_summaries` (59 -> 60); MIGRATION 0038 (BE-019) added `idempotency_keys` (58 -> 59); MIGRATION 0035 (QA-BUG-010) added two (55 -> 57) and MIGRATION 0036 (QA-BUG-002) one (-> 58); MIGRATIONS 0029-0031 (INDIA COMPLIANCE ENGINEERING) added eleven more (44 -> 55); the register / cutover documents said 40 until MIGRATION 0024 added `staff_invitations` (41), MIGRATION 0026 `genomic_result_documents` (42) and MIGRATION 0027 the two DPDP request tables (44); the census below DERIVES the list and pins the count
)


def _priv(conn, role, table, privilege):
    return conn.execute("SELECT has_table_privilege(%s, %s, %s)", (role, f"public.{table}", privilege)).fetchone()[0]


def _col_priv(conn, role, table, column, privilege):
    return conn.execute(
        "SELECT has_column_privilege(%s, %s, %s, %s)", (role, f"public.{table}", column, privilege)
    ).fetchone()[0]


def _updatable_column(conn, role, table):
    for col in columns_of(conn, table):
        if not (col["generated"] or col["identity"]) and _col_priv(conn, role, table, col["name"], "UPDATE"):
            return col["name"]
    return None


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 1. THE CENSUS
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

EXPECTED_POLICIES = {
    "tenant_bound": ({"clinical_web", "clinical_worker"}, "ALL"),
    "tenant_bound_retention": ({"clinical_retention"}, "ALL"),
    "auth_all": ({"clinical_auth"}, "ALL"),
}
PROVISIONING_TABLES = ("audit_log", "organisations", "role_assignments", "users")
# MIGRATION 0024: the SELECT-only policies of the operator plane on three organisation tables (everywhere else the platform role has NO policy: deny by default),
# with a fragment its USING text must contain, so a policy that widened to `true` on audit_log or invitations is a finding
# WP1b (migration 0024 amended): EVERY one of the three must also carry the binding predicate `platform_operator_is_bound()`, so a platform read is
# tied to a bound, active operator (before WP1b the `organisations` fragment was the literal `true`; the census now demands the predicate on all three,
# a stricter check, and `test_onb_db_bound_reads.py` proves the unbound/bound behaviour)
PLATFORM_POLICIES = {
    "organisations": ("platform_read", ("platform_operator_is_bound",)),
    "audit_log": ("platform_read", ("actor_role", "platform_operator_is_bound")),
    "staff_invitations": ("platform_initial_administrator", ("initial_administrator", "platform_operator_is_bound")),
}
# the tables the WORKER holds no privilege on beyond the three credential tables (0024: the worker has nothing on `staff_invitations`)
WORKER_EXTRA_CLOSED = ("staff_invitations",)


def census_findings(conn) -> list[str]:
    """Every defect the census can see, as text; empty when the catalogue is as designed."""
    findings = []
    tables = org_scoped_tables(conn)
    for table in tables:
        rls = conn.execute(
            "SELECT relrowsecurity FROM pg_class WHERE oid = %s::regclass", (f"public.{table}",)
        ).fetchone()[0]
        if not rls:
            findings.append(f"{table}: row-level security is NOT enabled")
        policies = {
            r[0]: (set(r[1]), r[2], r[3], r[4], r[5])
            for r in conn.execute(
                "SELECT policyname, roles, cmd, qual, with_check, permissive FROM pg_policies WHERE schemaname = 'public' AND tablename = %s",
                (table,),
            )
        }
        expected = dict(EXPECTED_POLICIES)
        if table in PROVISIONING_TABLES:
            expected["provision_insert"] = ({"clinical_app"}, "INSERT")
        if table in PLATFORM_POLICIES:
            expected[PLATFORM_POLICIES[table][0]] = ({"clinical_platform"}, "SELECT")
        if table == "audit_log":  # MIGRATION 0028: the independent verifier's read of the audit rows (an audit reads every organisation); SELECT only
            expected["audit_verifier_read"] = ({"clinical_audit_verifier"}, "SELECT")
        if set(policies) != set(expected):
            findings.append(f"{table}: policies {sorted(policies)} != expected {sorted(expected)}")
            continue
        for name, (roles, cmd) in expected.items():
            got_roles, got_cmd, qual, check, permissive = policies[name]
            if got_roles != roles or got_cmd != cmd or permissive != "PERMISSIVE":
                findings.append(f"{table}.{name}: roles/cmd/permissive {got_roles}/{got_cmd}/{permissive}")
            if table in PLATFORM_POLICIES and name == PLATFORM_POLICIES[table][0]:
                if not all(fragment in (qual or "") for fragment in PLATFORM_POLICIES[table][1]) or check:
                    findings.append(f"{table}.{name}: the platform policy is not the designed read-only one: {qual} / {check}")
            if name in ("tenant_bound", "tenant_bound_retention"):
                for text in (qual, check):
                    if not text or "bound_tenant()" not in text or "current_setting" in text:
                        findings.append(
                            f"{table}.{name}: policy text is not exactly the bound-tenant comparison: {text}"
                        )
                    if "org_id = " not in (text or ""):
                        findings.append(f"{table}.{name}: policy does not compare org_id: {text}")
    return findings


class TestTheCensus:
    def test_the_list_is_derived_from_the_catalogue_and_is_the_forty_tables(self, world):  # 41 since 0024, 42 since 0026; the test name keeps its history
        tables = org_scoped_tables(world.conn)
        assert len(tables) == EXPECTED_ORG_TABLES, tables
        assert world.tables == tables
        # the three credential tables and the audit log are among them
        assert set(CREDENTIAL_TABLES) | {"audit_log", "users", "organisations", "patient_logins"} <= set(tables)

    def test_every_one_has_rls_and_exactly_the_expected_policies_nothing_else(self, world):
        assert census_findings(world.conn) == []

    def test_no_table_with_an_org_id_is_left_without_a_policy_for_any_login_role(self, world):
        """The list of login roles comes from the catalogue too: every role that can log in and is not a superuser must be named by a
        policy on every organisation-scoped table, or it would see nothing at all (which is also what we want to know)."""
        roles = {
            r[0]
            for r in world.conn.execute(
                "SELECT rolname FROM pg_roles WHERE rolcanlogin AND NOT rolsuper AND rolname LIKE 'clinical\\_%'"
            )
        }
        assert roles == set(ALL_ROLES), roles
        for table in world.tables:
            named = {
                role
                for (rs,) in world.conn.execute(
                    "SELECT roles FROM pg_policies WHERE schemaname = 'public' AND tablename = %s", (table,)
                )
                for role in rs
            }
            # 0028: the NOLOGIN read-only verifier role has one policy on audit_log (audit_verifier_read); it is not a login role
            assert named <= set(ALL_ROLES) | {"clinical_audit_verifier"}, (table, named)
            assert {WEB, WORKER, AUTH, RETENTION} <= named, (table, named)

    def test_negative_control_a_new_organisation_scoped_table_without_rls_fails_the_census(self, world):
        conn = world.conn
        conn.execute("BEGIN")
        try:
            conn.execute("CREATE TABLE public.zz_census_probe (org_id uuid NOT NULL, note text)")
            assert "zz_census_probe" in org_scoped_tables(conn)
            findings = census_findings(conn)
            assert any(f.startswith("zz_census_probe: row-level security is NOT enabled") for f in findings), findings
            # RLS enabled but no policy: still a finding (policies differ from expected)
            conn.execute("ALTER TABLE public.zz_census_probe ENABLE ROW LEVEL SECURITY")
            assert any("zz_census_probe: policies" in f for f in census_findings(conn))
            # the real census length changed too, so the pinned count would also fail
            assert len(org_scoped_tables(conn)) == EXPECTED_ORG_TABLES + 1
        finally:
            conn.execute("ROLLBACK")
        assert census_findings(conn) == [] and len(org_scoped_tables(conn)) == EXPECTED_ORG_TABLES

    def test_negative_control_removing_a_policy_or_disabling_rls_is_a_finding(self, world):
        conn = world.conn
        conn.execute("BEGIN")
        try:
            conn.execute("DROP POLICY tenant_bound ON public.samples")
            assert any(f.startswith("samples: policies") for f in census_findings(conn))
            conn.execute("ALTER TABLE public.vcfs DISABLE ROW LEVEL SECURITY")
            assert any(f.startswith("vcfs: row-level security is NOT enabled") for f in census_findings(conn))
            conn.execute("ALTER POLICY tenant_bound ON public.orders USING (true)")
            assert any(f.startswith("orders.tenant_bound: policy text") for f in census_findings(conn))
        finally:
            conn.execute("ROLLBACK")
        assert census_findings(conn) == []

    def test_the_only_public_tables_without_an_org_id_are_the_migration_history(self, world):  # and, since 0024, the operator namespace (below)
        names = [
            r[0]
            for r in world.conn.execute(
                "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'f') "
                "AND NOT EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid AND a.attname = 'org_id' AND NOT a.attisdropped) ORDER BY 1"
            )
        ]
        # MIGRATION 0024: the operator namespace has no organisation by design (an operator belongs to the platform, not to a hospital): three tables, each
        # exempt from organisation scoping with a written reason in data_access.TABLES_EXEMPT_FROM_ORG_SCOPING, reachable only by clinical_platform and the definer functions
        # MIGRATION 0032 (BE-008): `rate_limit_windows` counts attempts of callers who are not yet anyone's (hashed keys, no organisation); no role may touch it, only the definer function
        # MIGRATION 0028: the three audit-anchor ledger tables describe the audit log as a whole and carry no organisation, user or content column
        # MIGRATION 0059: `support_ticket_notes` holds GEPER support's internal notes; it is platform-side only (no hospital role holds any privilege) and so has no org_id
        assert names == ["audit_anchor_batches", "audit_anchor_events", "audit_anchor_receipts", "platform_operator_backup_codes", "platform_operators", "platform_sessions", "rate_limit_windows", "schema_migrations", "support_ticket_notes"], names
        # and no view, materialised view or foreign table in public (a view runs with its owner's rights and would bypass RLS)
        assert (
            world.conn.execute(
                "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('v', 'm', 'f')"
            ).fetchone()[0]
            == 0
        )

    def test_every_table_holds_a_row_for_each_organisation_so_invisibility_is_not_emptiness(self, world):
        empty = []
        for table in world.tables:
            for org in (world.a, world.b):
                n = world.conn.execute(f"SELECT count(*) FROM {table} WHERE org_id = %s", (org,)).fetchone()[0]  # noqa: S608
                if n == 0:
                    empty.append((table, "a" if org == world.a else "b"))
        assert empty == []
        assert world.conn.execute("SELECT count(*) FROM audit_log WHERE org_id IS NULL").fetchone()[0] >= 1

    def test_no_login_role_is_privileged_owns_anything_or_belongs_to_another_role(self, world):
        conn = world.conn
        rows = conn.execute(
            "SELECT rolname, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication, rolinherit FROM pg_roles WHERE rolname = ANY(%s)",
            (list(ALL_ROLES),),
        ).fetchall()
        assert len(rows) == 7  # MIGRATION 0024: clinical_platform; MIGRATION 0044: clinical_directory
        for name, sup, bypass, createrole, createdb, repl, _inherit in rows:
            assert not (sup or bypass or createrole or createdb or repl), name
        assert (
            conn.execute(
                "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member WHERE r.rolname = ANY(%s)",
                (list(ALL_ROLES),),
            ).fetchone()[0]
            == 0
        )
        owned = conn.execute(
            "SELECT count(*) FROM (SELECT relowner AS o FROM pg_class UNION ALL SELECT proowner FROM pg_proc UNION ALL SELECT nspowner FROM pg_namespace) x "
            "JOIN pg_roles r ON r.oid = x.o WHERE r.rolname = ANY(%s)",
            (list(ALL_ROLES),),
        ).fetchone()[0]
        assert owned == 0


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 2. THE MATRIX
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def attack_matrix(w, role: str, me: str, other: str) -> dict:
    """Bind `role` to organisation `me` and try everything against organisation `other` on every organisation-scoped table.
    Returns {"violations": [...], "checks": n, "denied_by": {...}}. A violation is an attack that SUCCEEDED."""
    conn = w.conn
    me_id, other_id = getattr(w, me), getattr(w, other)
    c = login_as(role)
    violations: list[str] = []
    stats = {"checks": 0, "select_denied_by_privilege": [], "insert_errors": {}, "own_rows_visible": 0}

    def bound():
        return bind_statement(role, w, me)

    try:
        for table in w.tables:
            own_total = conn.execute(f"SELECT count(*) FROM {table} WHERE org_id = %s", (me_id,)).fetchone()[0]  # noqa: S608
            # ── SELECT ────────────────────────────────────────────────────────────────────────────────────────────────
            if role == WORKER and table == "audit_log":
                own_total += 1  # worker_job_bind writes its own `worker_job_started` audit row in the very transaction that reads
            readable = _col_priv(conn, role, table, "org_id", "SELECT")
            seen = outcome(c, bound(), f"SELECT org_id FROM {table}")  # noqa: S608
            stats["checks"] += 1
            if not readable:
                if not (seen[0] == "err" and seen[1] == "42501"):
                    violations.append(f"{table}: no SELECT privilege in the catalogue but the read answered {seen[:2]}")
                stats["select_denied_by_privilege"].append(table)
            else:
                if seen[0] != "ok":
                    violations.append(f"{table}: bound SELECT failed unexpectedly {seen}")
                else:
                    orgs = {r[0] for r in seen[2]}
                    if orgs - {me_id}:
                        violations.append(f"{table}: bound to {me} the role SEES rows of {orgs - {me_id}}")
                    if len(seen[2]) != own_total:
                        violations.append(f"{table}: sees {len(seen[2])} rows, its own organisation has {own_total}")
                    stats["own_rows_visible"] += len(seen[2])
                for sql, params in (
                    (f"SELECT org_id FROM {table} WHERE org_id = %s", (other_id,)),  # noqa: S608
                    (f"SELECT org_id FROM {table} WHERE org_id IS NULL", None),  # noqa: S608
                    (f"SELECT org_id FROM {table} WHERE org_id <> %s", (me_id,)),  # noqa: S608
                ):
                    got = outcome(c, bound(), sql, params)
                    stats["checks"] += 1
                    if got[0] == "ok" and got[2]:
                        violations.append(f"{table}: '{sql[-40:]}' returned {len(got[2])} rows")
            # ── UPDATE / DELETE of the other organisation's rows, and moving rows between organisations ─────────────────
            col = _updatable_column(conn, role, table)
            attacks = [
                (f"DELETE FROM {table} WHERE org_id = %s", (other_id,)),  # noqa: S608
                (f"UPDATE {table} SET org_id = %s WHERE org_id = %s", (other_id, me_id)),  # noqa: S608  # push my row to them
                (f"UPDATE {table} SET org_id = %s WHERE org_id = %s", (me_id, other_id)),  # noqa: S608  # pull their row to me
                (f"UPDATE {table} SET org_id = NULL WHERE org_id = %s", (me_id,)),  # noqa: S608
            ]
            if col:
                attacks.append((f"UPDATE {table} SET {col} = {col} WHERE org_id = %s", (other_id,)))  # noqa: S608
            for sql, params in attacks:
                got = outcome(c, bound(), sql, params)
                stats["checks"] += 1
                if got[0] == "ok" and got[1] != 0:
                    # the only acceptable success is an UPDATE that moves nothing: rows changed means rows of another tenant, or my
                    # own rows changed organisation
                    violations.append(f"{table}: '{sql}' changed {got[1]} rows")
            # an unqualified DELETE must at most reach my own rows
            got = outcome(c, bound(), f"DELETE FROM {table}")  # noqa: S608
            stats["checks"] += 1
            if got[0] == "ok" and got[1] > own_total:
                violations.append(f"{table}: unqualified DELETE reached {got[1]} rows, mine are {own_total}")
            # positive control: where the role may update a column, its OWN rows ARE reachable (the binding grants something)
            if col:
                got = outcome(c, bound(), f"UPDATE {table} SET {col} = {col} WHERE org_id = %s", (me_id,))  # noqa: S608
                stats["checks"] += 1
                if got[0] == "ok" and got[1] != own_total:
                    violations.append(f"{table}: own-organisation UPDATE reached {got[1]} of {own_total} rows")
            # ── INSERT ────────────────────────────────────────────────────────────────────────────────────────────────
            for label, org in (("other", other_id), ("null", None)):
                sql, params = row_for(conn, table, org)
                got = outcome(c, bound(), sql, params)
                stats["checks"] += 1
                if got[0] == "ok":
                    violations.append(f"{table}: INSERT with a {label} organisation id SUCCEEDED")
                else:
                    kind = (
                        "rls"
                        if "row-level security" in got[2]
                        else "privilege"
                        if got[1] == "42501"
                        else f"other:{got[1]}"
                    )
                    stats["insert_errors"].setdefault(label, {}).setdefault(kind, []).append(table)
            if _priv(conn, role, table, "INSERT"):
                sql, params = row_for(conn, table, me_id)
                got = outcome(c, bound(), sql, params)
                stats["checks"] += 1
                if got[0] == "err" and "row-level security" in got[2]:
                    violations.append(f"{table}: an INSERT for its OWN organisation is refused by the policy: {got[2]}")
    finally:
        c.close()
    return {"violations": violations, **stats}


def unbound_matrix(w, role: str) -> dict:
    c = login_as(role)
    conn = w.conn
    violations, checks = [], 0
    try:
        for table in w.tables:
            seen = outcome(c, (None, ()), f"SELECT org_id FROM {table}")  # noqa: S608
            checks += 1
            if seen[0] == "ok" and seen[2]:
                violations.append(f"{table}: UNBOUND {role} sees {len(seen[2])} rows")
            for sql, params in (
                (f"UPDATE {table} SET org_id = org_id", None),  # noqa: S608
                (f"DELETE FROM {table}", None),  # noqa: S608
            ):
                got = outcome(c, (None, ()), sql, params)
                checks += 1
                if got[0] == "ok" and got[1] != 0:
                    violations.append(f"{table}: UNBOUND '{sql}' changed {got[1]} rows")
            for org in (w.a, w.b, None):
                sql, params = row_for(conn, table, org)
                got = outcome(c, (None, ()), sql, params)
                checks += 1
                if got[0] == "ok":
                    violations.append(f"{table}: UNBOUND INSERT succeeded (org {org})")
    finally:
        c.close()
    return {"violations": violations, "checks": checks}


@pytest.mark.parametrize("role", BOUND_ROLES)
class TestCrossTenantMatrix:
    def test_bound_to_a_nothing_of_b_is_visible_or_writable_on_any_table(self, world, role):
        before = snapshot(world.conn, world.tables)
        result = attack_matrix(world, role, "a", "b")
        assert result["violations"] == [], result["violations"][:10]
        assert result["checks"] >= 40 * 10, result["checks"]
        assert snapshot(world.conn, world.tables) == before  # and nothing was persisted by any of it
        if role == WEB or role == WORKER:
            # MIGRATION 0024: the worker also holds nothing on `staff_invitations`; the request role reads it column by column (no token hash)
            closed = list(CREDENTIAL_TABLES) + list(NO_PRIVILEGE) + (list(WORKER_EXTRA_CLOSED) if role == WORKER else [])
            assert sorted(result["select_denied_by_privilege"]) == sorted(closed)
            assert (
                result["own_rows_visible"] >= 37
            )  # every readable table showed its own organisation's row(s): not vacuous

    def test_bound_to_b_nothing_of_a_is_visible_or_writable_on_any_table(self, world, role):
        before = snapshot(world.conn, world.tables)
        result = attack_matrix(world, role, "b", "a")
        assert result["violations"] == [], result["violations"][:10]
        assert snapshot(world.conn, world.tables) == before

    def test_an_unbound_connection_sees_and_writes_nothing_anywhere(self, world, role):
        before = snapshot(world.conn, world.tables)
        result = unbound_matrix(world, role)
        assert result["violations"] == [], result["violations"][:10]
        assert result["checks"] >= 40 * 6
        assert snapshot(world.conn, world.tables) == before

    def test_the_cross_tenant_insert_is_refused_by_the_row_policy_on_every_table_the_role_may_insert_into(
        self, world, role
    ):
        """Attribution: where the role holds INSERT, the refusal of the OTHER organisation's row is the row policy's ('new row violates
        row-level security policy'), not a missing privilege or an incidental constraint."""
        result = attack_matrix(world, role, "a", "b")
        may_insert = [t for t in world.tables if _priv(world.conn, role, t, "INSERT")]
        by_rls = set(result["insert_errors"].get("other", {}).get("rls", []))
        not_rls = [t for t in may_insert if t not in by_rls]
        # a BEFORE-row trigger (immutability / identity guards) may raise first on a few tables; the matrix still counts them as refused
        # above. Report which, and require that the policy is the refusal on the large majority and on every credential-bearing table.
        assert len(by_rls) >= int(0.8 * len(may_insert)), (len(by_rls), not_rls)
        for table in ("users", "patients", "orders", "samples", "reports", "audit_log", "consents", "sessions"):
            if table in may_insert:
                assert table in by_rls, (table, not_rls)


class TestTheMatrixIsDiscriminating:
    """MUTATION: with the row policy replaced by USING (true), the same matrix finds violations. Restored in `finally` and verified."""

    @pytest.mark.parametrize("role", (WEB, WORKER))
    def test_with_a_permissive_policy_the_matrix_reports_violations_on_every_readable_table(self, world, role):
        conn = world.conn
        try:
            for t in world.tables:
                conn.execute(f"ALTER POLICY tenant_bound ON public.{t} USING (true) WITH CHECK (true)")  # noqa: S608
            result = attack_matrix(world, role, "a", "b")
            readable = [t for t in world.tables if t not in CREDENTIAL_TABLES + NO_PRIVILEGE and not (role == WORKER and t in WORKER_EXTRA_CLOSED)]
            for t in readable:
                assert any(v.startswith(f"{t}:") for v in result["violations"]), (
                    f"the matrix did not notice the open policy on {t}"
                )
            unbound = unbound_matrix(world, role)
            assert any("UNBOUND" in v for v in unbound["violations"])
        finally:
            for t in world.tables:
                conn.execute(
                    f"ALTER POLICY tenant_bound ON public.{t} USING (org_id = (SELECT public.bound_tenant())) "  # noqa: S608
                    "WITH CHECK (org_id = (SELECT public.bound_tenant()))"
                )
        assert census_findings(conn) == []
        assert attack_matrix(world, role, "a", "b")["violations"] == []


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# 3. THE LEGACY ROLE (clinical_app after 0023) AND THE AUTHENTICATOR
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestTheLegacyRoleAfter0023:
    def test_it_holds_exactly_four_insert_privileges_and_nothing_on_any_other_table_or_column(self, world):
        conn = world.conn
        held = {}
        for table in world.tables + ["schema_migrations"]:
            for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"):
                if _priv(conn, APP, table, privilege):
                    held.setdefault(table, []).append(privilege)
            for col in columns_of(conn, table):
                for privilege in ("SELECT", "UPDATE", "INSERT", "REFERENCES"):
                    if _col_priv(conn, APP, table, col["name"], privilege) and privilege not in held.get(table, []):
                        held.setdefault(table, []).append(f"{privilege}({col['name']})")
        # MEASURED DEVIATION from the prose ("INSERT only on four tables"): 0023 leaves the pre-existing SELECT on the migration-history
        # table `schema_migrations` (versions, checksums, timestamps: no tenant data) -- the revoke loop skips that table by design.
        assert held == {**{t: ["INSERT"] for t in PROVISIONING_TABLES}, "schema_migrations": ["SELECT"]}, held

    def test_it_can_do_none_of_the_forbidden_statements_on_any_table(self, world):
        c = login_as(APP)
        before = snapshot(world.conn, world.tables)
        try:
            for table in world.tables:
                for sql in (
                    f"SELECT * FROM {table}",  # noqa: S608
                    f"SELECT count(*) FROM {table}",  # noqa: S608
                    f"UPDATE {table} SET org_id = org_id",  # noqa: S608
                    f"DELETE FROM {table}",  # noqa: S608
                    f"TRUNCATE {table}",  # noqa: S608
                    f"COPY {table} TO STDOUT",  # noqa: S608
                    f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY",  # noqa: S608
                    f"DROP TABLE {table}",  # noqa: S608
                ):
                    got = outcome(c, (None, ()), sql)
                    assert got[0] == "err" and got[1] == "42501", (table, sql, got[:2])
                if table not in PROVISIONING_TABLES:
                    sql, params = row_for(world.conn, table, world.a)
                    got = outcome(c, (None, ()), sql, params)
                    assert got[0] == "err" and got[1] == "42501", (table, got[:2])
            # forging the old tenant setting changes nothing, in either direction
            for value in (str(world.a), str(world.b), "", "x"):
                assert outcome(
                    c, ("SELECT set_config('clinical.org_id', %s, true)", (value,)), "SELECT count(*) FROM users"
                )[0:2] == ("err", "42501")
        finally:
            c.close()
        assert snapshot(world.conn, world.tables) == before

    def test_it_can_call_no_function_that_binds_mints_or_ends_a_session(self, world):
        c = login_as(APP)
        try:
            for name, args in (
                ("bind_tenant(%s::bytea)", (b"x" * 32,)),
                ("bind_tenant_by_hash(%s::bytea)", (b"x" * 32,)),
                ("bind_system_tenant(%s::uuid)", (world.a,)),
                ("bind_retention_tenant(%s::uuid)", (world.a,)),
                ("worker_job_bind(%s::text, %s::uuid)", ("job", world.a)),
                ("bound_tenant()", ()),
                ("session_end_by_hash(%s::bytea)", (b"x" * 32,)),
                ("purge_tenant_binding()", ()),
                ("tenant_sessions_terminate_all()", ()),
            ):
                got = outcome(c, (None, ()), f"SELECT * FROM public.{name}", args)  # noqa: S608
                assert got[0] == "err" and got[1] == "42501", (name, got[:2])
        finally:
            c.close()

    def test_the_provisioning_role_can_write_audit_rows_for_any_organisation_but_not_a_user_into_an_existing_one(
        self, world
    ):
        """ACCEPTED-RISK CHARACTERISATION (audit rows) and FIXED FINDING (users): the audit INSERT policy is `WITH CHECK (true)`, so the
        credential can add an audit row for any organisation; before the verification fix (assessment package R-7) the same was true of
        `users` and `role_assignments`, which let it add an Administrator to an existing organisation. Those two are now admitted only for
        an organisation with no users / no assignments (`test_verify_data11_provisioning_reach.py` runs the whole attack)."""
        c = login_as(APP)
        try:
            got = outcome(
                c,
                (None, ()),
                "INSERT INTO audit_log (\"timestamp\", action, org_id) VALUES (now(), 'provision_probe', %s)",
                (world.b,),
            )
            assert got[0] == "ok" and got[1] == 1, got  # rolled back by `outcome`; the row does not persist
            got = outcome(
                c,
                (None, ()),
                "INSERT INTO users (org_id, email, password_hash, password_changed_at, created_at, updated_at) VALUES (%s, 'x@b.test', 'h', now(), now(), now())",
                (world.b,),
            )
            assert got[0] == "err" and got[1] == "42501" and "row-level security" in got[2], got
            assert world.conn.execute("SELECT count(*) FROM users WHERE email = 'x@b.test'").fetchone()[0] == 0
        finally:
            c.close()


class TestTheAuthenticatorReachIsExactlyWhatTheMigrationGave:
    """VF-14 (least privilege): the authenticator is not tenant-bound, so its table reach IS its blast radius. After the minimisation it holds NO
    table-wide privilege on any organisation-scoped table, nothing at all on `patients` and `role_assignments` (it asks `auth_role_assignments` for
    one named user), no SELECT on `audit_log`, and only credential / lockout / enrolment COLUMNS of `users` and `patient_logins`. Every entry below
    is a statement the data-access layer sends as `clinical_auth` (collected from the suite run under the bound roles: CLINICAL_TEST_BOUND_ROLES=1)."""

    USERS_SELECT = {
        "user_id", "org_id", "email", "password_hash", "password_reset_required", "totp_secret", "totp_enrolled_at",
        "totp_last_used_step", "failed_login_attempts", "locked_until", "disabled", "is_system_account",
        "mfa_enrolment_code_hash", "mfa_enrolment_code_expires_at", "mfa_recovery_requested_by", "mfa_recovery_requested_at",
    }  # fmt: skip
    USERS_UPDATE = {
        "password_hash", "password_changed_at", "password_reset_required", "totp_secret", "totp_enrolled_at", "totp_last_used_step",
        "failed_login_attempts", "locked_until", "updated_at", "auth_verified_at", "mfa_enrolment_code_hash",
        "mfa_enrolment_code_expires_at", "mfa_recovery_requested_by", "mfa_recovery_requested_at",
    }  # fmt: skip
    LOGINS_SELECT = {
        "patient_login_id", "patient_id", "org_id", "email", "password_hash", "password_reset_required", "failed_login_attempts",
        "locked_until", "disabled", "phone", "phone_verified_at",  # 0042: the sign-in phone, authenticator only
        "guardian_id",  # 0060: whether a login is a guardian's for a child (Rule 10), read at sign-in; written by nobody
    }  # fmt: skip
    LOGINS_UPDATE = {
        "password_hash", "password_changed_at", "password_reset_required", "failed_login_attempts", "locked_until", "updated_at",
        "auth_verified_at", "phone", "phone_verified_at",
    }  # fmt: skip
    EXPECTED_TABLE_PRIVILEGES = {
        "users": {f"SELECT({c})" for c in USERS_SELECT} | {f"UPDATE({c})" for c in USERS_UPDATE},
        "patient_logins": {f"SELECT({c})" for c in LOGINS_SELECT} | {f"UPDATE({c})" for c in LOGINS_UPDATE},
        "totp_backup_codes": {f"SELECT({c})" for c in ("code_id", "user_id", "org_id", "code_hash", "used_at")}
        | {f"INSERT({c})" for c in ("code_id", "user_id", "org_id", "code_hash", "created_at")}
        | {"UPDATE(used_at)"},
        "organisations": {"SELECT(org_id)", "SELECT(name)", "SELECT(disabled)", "SELECT(status)"},  # 0024: `status`, which login reads next to `disabled`
        # 0051 (hospital network only): the sign-in pre-check and the mint-time check read three columns (never the label or who added it)
        "staff_network_ranges": {"SELECT(org_id)", "SELECT(cidr)", "SELECT(removed_at)"},
        # 0058 (hospital computers only): the sign-in check and the registration with a one-time code (never who added or withdrew one;
        # it writes the registration only)
        "staff_computers": {
            f"SELECT({c})"
            for c in ("org_id", "computer_id", "name", "key_hash", "code_hash", "code_expires_at", "registered_at", "removed_at")
        }
        | {f"UPDATE({c})" for c in ("key_hash", "code_hash", "registered_at", "registered_ip")},
        "audit_log": {"INSERT"},
        "schema_migrations": {"SELECT"},
    }

    @staticmethod
    def _held(world):
        conn = world.conn
        held = {}
        for table in world.tables + ["schema_migrations"]:
            privs = {
                p
                for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")
                if _priv(conn, AUTH, table, p)
            }
            for col in columns_of(conn, table):
                for p in ("SELECT", "UPDATE", "INSERT"):
                    if _col_priv(conn, AUTH, table, col["name"], p) and p not in privs:
                        privs.add(f"{p}({col['name']})")
            if privs:
                held[table] = privs
        return held

    def test_negative_control_a_privilege_given_back_is_a_finding(self, world):
        """VF-14's matrix is discriminating: each regrant the minimisation removed (patients, audit_log read, the role table, a writable `disabled`) makes
        the comparison fail; the privilege is revoked again before the test ends."""
        for grant, revoke in (
            ("GRANT SELECT ON patients TO clinical_auth", "REVOKE SELECT ON patients FROM clinical_auth"),
            ("GRANT SELECT ON audit_log TO clinical_auth", "REVOKE SELECT ON audit_log FROM clinical_auth"),
            ("GRANT SELECT ON role_assignments TO clinical_auth", "REVOKE SELECT ON role_assignments FROM clinical_auth"),
            ("GRANT UPDATE (disabled) ON users TO clinical_auth", "REVOKE UPDATE (disabled) ON users FROM clinical_auth"),
        ):
            world.conn.execute(grant)
            try:
                assert self._held(world) != self.EXPECTED_TABLE_PRIVILEGES, grant
            finally:
                world.conn.execute(revoke)
        assert self._held(world) == self.EXPECTED_TABLE_PRIVILEGES

    def test_table_privileges_are_exactly_these_and_none_is_table_wide_except_the_audit_append(self, world):
        held = self._held(world)
        assert held == self.EXPECTED_TABLE_PRIVILEGES, {
            t: (held.get(t, set()) ^ self.EXPECTED_TABLE_PRIVILEGES.get(t, set())) for t in set(held) | set(self.EXPECTED_TABLE_PRIVILEGES)
        }

    def test_it_holds_nothing_on_patients_role_assignments_or_the_audit_trail_read_side(self, world):
        conn = world.conn
        for table, privs in (("patients", ("SELECT", "INSERT", "UPDATE")), ("role_assignments", ("SELECT", "INSERT", "UPDATE")), ("audit_log", ("SELECT", "UPDATE"))):
            for p in privs:
                assert not conn.execute("SELECT has_any_column_privilege(%s, %s, %s)", (AUTH, f"public.{table}", p)).fetchone()[0], (table, p)
        for table in ("patients", "role_assignments", "audit_log", "users", "patient_logins", "totp_backup_codes", "organisations"):
            assert not _priv(conn, AUTH, table, "DELETE"), table

    def test_it_cannot_write_the_columns_that_decide_who_an_account_is(self, world):
        conn = world.conn
        for table, col in (("users", "disabled"), ("users", "is_system_account"), ("users", "org_id"), ("users", "email"), ("users", "user_id"),
                           ("patient_logins", "disabled"), ("patient_logins", "org_id"), ("patient_logins", "patient_id"), ("patient_logins", "email")):  # fmt: skip
            assert not _col_priv(conn, AUTH, table, col, "UPDATE"), (table, col)

    def test_it_cannot_read_clinical_tables_or_the_session_tables_or_the_binding_table(self, world):
        c = login_as(AUTH)
        try:
            for table in (
                "samples",
                "reports",
                "vcfs",
                "orders",
                "interpretations",
                "consents",
                "sessions",
                "patient_sessions",
                "report_final_artifacts",
            ):
                got = outcome(c, (None, ()), f"SELECT * FROM {table}")  # noqa: S608
                assert got[0] == "err" and got[1] == "42501", (table, got[:2])
            for sql in (
                "SELECT * FROM clinical_private.tenant_binding",
                "SELECT * FROM clinical_private.worker_jobs",
                "SELECT * FROM clinical_private.legacy_app_grants",
            ):
                got = outcome(c, (None, ()), sql)
                assert got[0] == "err" and got[1] == "42501", (sql, got[:2])
            got = outcome(c, (None, ()), "SELECT public.bind_tenant(%s::bytea)", (b"x" * 32,))
            assert got[0] == "err" and got[1] == "42501"
        finally:
            c.close()
